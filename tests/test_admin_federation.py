"""The admin's federation pages: the allow and block lists and other federation settings, community preload, and ban
list import and export (`import_bans_task`).

The allow and block lists the settings page writes are what `instance_banned()` and `instance_allowed()` read on every
inbound activity and outbound delivery. How those two match a domain (wildcards, trailing dots) is tested in
test_instance_ban_matching.py."""
import io
import json
import os
from unittest.mock import Mock, patch

import pytest

from app import cache, db
from app.activitypub.inboxes import hosted_inbox_hosts
from app.models import (AllowedInstances, BannedInstances,
                        DefederationSubscription, Domain, Site, Tag, User)
from app.utils import get_setting
from app.capped_fetch import LEMMYVERSE_MAX_BYTES, LEMMYVERSE_MAX_SECONDS
from tests.factories import grant_permission, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

MEDIA = 'app/static/media'


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1  # user 1 passes every permission check
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    return instance, ordinary


def _settings_admin(instance, name='settingsadmin'):
    """An admin holding only 'change instance settings'. Not user 1, who passes every check."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, 'change instance settings')
    return user


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture
def admin_client(app, db_session):
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    return client, csrf(app, client)


@pytest.fixture(autouse=True)
def no_memoized_answers():
    """instance_banned and instance_allowed are memoized, and these tests write exactly what those two read."""
    cache.clear()
    yield
    cache.clear()


def _federation_payload(token, **overrides):
    data = {'federation_mode': 'blocklist', 'allowlist': '', 'allowlist_mode': '0',
            'blocklist': '', 'defederation_subscription': '',
            'blocked_phrases': '', 'blocked_actors': '', 'blocked_bio': '',
            'cross_origin_delete_delay': '90',
            'submit': 'Save', 'csrf_token': token}
    data.update(overrides)
    return data


def _post(client, token, path='/admin/federation', **overrides):
    """Post the federation form. The template is patched out, so the render mock shows the form it was given."""
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.post(path, data=_federation_payload(token, **overrides))
    return response, render


@pytest.mark.parametrize('path', ['/admin/federation', '/admin/federation/preload',
                                  '/admin/federation/ban_lists'])
def test_the_federation_pages_need_the_settings_permission(app, db_session, path):
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get(path)

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_the_blocklist_is_stored_lowercased_and_stripped(admin_client):
    """The rows must match the form a peer's domain is normalised to when it is looked up."""
    client, token = admin_client

    _post(client, token, blocklist='Evil.COM\n  spam.example  \n\n\nthird.example\n')

    domains = sorted(row.domain for row in BannedInstances.query.all())
    assert domains == ['evil.com', 'spam.example', 'third.example']


def test_a_blank_line_in_the_blocklist_does_not_become_a_row(admin_client):
    """An empty domain would make `instance_banned('')` ambiguous."""
    client, token = admin_client

    _post(client, token, blocklist='\n\n   \n\n')

    assert BannedInstances.query.count() == 0


def test_saving_the_form_replaces_the_previous_blocklist(admin_client):
    """The box is the whole list, not an addition to it: a domain taken out of it stops being banned."""
    client, token = admin_client
    db.session.add(BannedInstances(domain='was.banned'))
    db.session.commit()

    _post(client, token, blocklist='now.banned')

    domains = [row.domain for row in BannedInstances.query.all()]
    assert domains == ['now.banned']


def test_a_subscription_sourced_ban_is_replaced_by_its_own_download(admin_client):
    """Bans with a `subscription_id` are not in the textarea, so the admin's own list never wipes them; a
    subscription still listed is downloaded again, replacing its bans only once the new list is in hand
    (app.shared.admin.sync_defederation_subscriptions)."""
    client, token = admin_client
    subscription = DefederationSubscription(domain='source.example')
    db.session.add(subscription)
    db.session.commit()
    db.session.add(BannedInstances(domain='from.subscription',
                                   subscription_id=subscription.id))
    db.session.commit()

    with patch('app.shared.admin.download_defeds') as download:
        _post(client, token, blocklist='typed.by.hand',
              defederation_subscription='source.example')

    # The old bans stay until the new list is in hand, so a failed download never unbans.
    assert sorted(row.domain for row in BannedInstances.query.all()) == ['from.subscription', 'typed.by.hand']
    assert download.call_count == 1
    assert DefederationSubscription.query.one().id == subscription.id
    assert download.call_args.args == (subscription.id, 'source.example')
    assert download.call_args.kwargs == {'replace': True}


def test_the_allowlist_is_stored_the_same_way(admin_client):
    client, token = admin_client

    _post(client, token, federation_mode='allowlist',
          allowlist='Good.COM\n  fine.example  \n\n')

    assert sorted(row.domain for row in AllowedInstances.query.all()) == [
        'fine.example', 'good.com']


def test_the_federation_mode_is_stored_as_a_boolean_setting(admin_client):
    from app.utils import get_setting

    client, token = admin_client

    _post(client, token, federation_mode='allowlist')
    assert get_setting('use_allowlist', None) is True

    _post(client, token, federation_mode='blocklist')
    assert get_setting('use_allowlist', None) is False


def test_the_remaining_federation_settings_are_stored(admin_client):
    from app.utils import get_setting

    client, token = admin_client

    _post(client, token, allowlist_mode='2', blocked_phrases='one\ntwo',
          blocked_actors='spammer', blocked_bio='crypto',
          auto_add_remote_communities='y')

    db.session.expire_all()
    site = db.session.get(Site, 1)
    assert site.allowlist_mode == 2
    assert site.blocked_phrases == 'one\ntwo'
    assert get_setting('actor_blocked_words', '') == 'spammer'
    assert get_setting('actor_bio_blocked_words', '') == 'crypto'
    assert get_setting('auto_add_remote_communities', None) is True


def test_saving_the_form_invalidates_the_phrase_caches(admin_client):
    """Both are memoized and read on every inbound post, so a phrase added here must take effect now rather than when
    the cache expires."""
    from app.utils import blocked_phrases, stored_setting

    client, token = admin_client

    with patch('app.admin.routes.cache.delete_memoized') as delete_memoized:
        _post(client, token, blocked_phrases='a banned phrase')

    invalidated = [call.args for call in delete_memoized.call_args_list]
    assert (blocked_phrases,) in invalidated
    assert (stored_setting, 'actor_blocked_words') in invalidated


def test_each_domain_is_normalised_once_for_its_row_and_its_cache_key(admin_client):
    """An entry is normalised by the helper the lookups use before it is stored and before its memoized lookup is
    dropped. Dropping the text as typed would miss the entry the lookup had cached."""
    from app.utils import instance_allowed, instance_banned

    client, token = admin_client

    with patch('app.admin.routes.cache.delete_memoized') as delete_memoized:
        _post(client, token, blocklist='  Evil.COM \nhttps://Spam.Example/\n',
              allowlist=' Friendly.EXAMPLE\n')

    invalidated = [call.args for call in delete_memoized.call_args_list]
    assert (instance_banned, 'evil.com') in invalidated
    assert (instance_banned, 'spam.example') in invalidated
    assert (instance_allowed, 'friendly.example') in invalidated
    assert sorted(row.domain for row in BannedInstances.query.all()) == ['evil.com', 'spam.example']
    assert [row.domain for row in AllowedInstances.query.all()] == ['friendly.example']


def test_the_form_is_prefilled_from_what_is_stored(admin_client):
    """The blocklist box shows only the admin's own bans: a subscribed ban shown there would be saved again as a
    hand-typed one and lose its subscription_id."""
    from app.utils import set_setting

    client, token = admin_client
    subscription = DefederationSubscription(domain='source.example')
    db.session.add_all([subscription, BannedInstances(domain='typed.example'),
                        AllowedInstances(domain='allowed.example')])
    db.session.commit()
    db.session.add(BannedInstances(domain='subscribed.example',
                                   subscription_id=subscription.id))
    site = db.session.get(Site, 1)
    site.blocked_phrases = 'stored phrase'
    site.allowlist_mode = 1
    db.session.commit()
    set_setting('use_allowlist', True)
    set_setting('actor_blocked_words', 'stored actor')
    set_setting('actor_bio_blocked_words', 'stored bio')

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/federation')

    form = render.call_args.kwargs['form']
    assert form.federation_mode.data == 'allowlist'
    assert form.blocklist.data == 'typed.example'
    assert form.allowlist.data == 'allowed.example'
    assert form.allowlist_mode.data == '1'
    assert form.defederation_subscription.data == 'source.example'
    assert form.blocked_phrases.data == 'stored phrase'
    assert form.blocked_actors.data == 'stored actor'
    assert form.blocked_bio.data == 'stored bio'


def test_the_blocklist_reaches_instance_banned(admin_client):
    """End to end: what is typed into the box is what the federation gate reads."""
    from app.utils import instance_banned

    client, token = admin_client

    _post(client, token, blocklist='Evil.COM\nev*l.example')
    cache.clear()

    assert instance_banned('evil.com') is True
    assert instance_banned('https://EVIL.COM./inbox') is True
    assert instance_banned('evXl.example') is True
    assert instance_banned('elsewhere.example') is False


def _community(url, baseurl, name='general', nsfw=False, posts=1000,
               active=1000):
    """One entry of the lemmyverse list. The default counts pass every preload filter."""
    return {'url': url, 'baseurl': baseurl, 'name': name, 'nsfw': nsfw,
            'counts': {'posts': posts, 'users_active_week': active}}


@pytest.fixture
def lemmyverse():
    """Stands in for the fetch of the lemmyverse community list, leaving the route's own parsing and filtering to
    run."""
    with patch('app.admin.routes.get_request') as get_request:
        yield get_request


def _preload(client, token, communities, **form):
    """Post the preload form and return the response and the patched `flash`. Set `lemmyverse` for the list it sees."""
    data = {'communities_num': '25', 'pre_load_submit': 'Add Communities',
            'csrf_token': token}
    data.update(form)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        with patch('app.admin.routes.flash') as flashed:
            response = client.post('/admin/federation/preload', data=data)
    return response, flashed


def _flashes(flashed):
    return [call.args[0] for call in flashed.call_args_list]


@pytest.mark.parametrize('community, reason', [
    (_community('https://a.example/c/known', 'a.example'), 'already known'),
    (_community('https://b.example/c/x', 'b.example', nsfw=True), 'nsfw'),
    (_community('https://c.example/c/x', 'c.example', posts=99), 'too few posts'),
    (_community('https://d.example/c/x', 'd.example', active=499), 'too few active'),
])
def test_each_preload_filter_excludes_its_own_case(admin_client, lemmyverse,
                                                   community, reason):
    """Asserted through the count in the flash message, because a filtered community has no other observable effect."""
    from app.models import Community

    client, token = admin_client
    if reason == 'already known':
        db.session.add(Community(name='known', ap_public_url=community['url'],
                                 title='known'))
        db.session.commit()
    lemmyverse.return_value.json.return_value = [community]

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value = None
        _response, flashed = _preload(client, token, [community])

    assert '1 out of 1 communities were excluded using current filters' in \
        ' '.join(_flashes(flashed))


def test_the_lemmyverse_list_is_fetched_under_its_own_bigger_cap(admin_client, lemmyverse):
    """The list is larger than get_request's default cap allows."""
    client, token = admin_client
    lemmyverse.return_value.json.return_value = []

    _preload(client, token, [])

    assert lemmyverse.call_args.kwargs == {'max_bytes': LEMMYVERSE_MAX_BYTES, 'max_seconds': LEMMYVERSE_MAX_SECONDS}
    assert (LEMMYVERSE_MAX_BYTES, LEMMYVERSE_MAX_SECONDS) == (32 * 1024 * 1024, 120)


@pytest.mark.parametrize('posts, active, included', [
    (100, 1000, True),
    (99, 1000, False),
    (1000, 500, True),
    (1000, 499, False),
])
def test_the_preload_thresholds_are_strict(admin_client, lemmyverse, posts,
                                           active, included):
    """A community exactly on a threshold is included."""
    client, token = admin_client
    community = _community('https://edge.example/c/x', 'edge.example',
                           posts=posts, active=active)
    lemmyverse.return_value.json.return_value = [community]

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value = Mock(ap_id='found')
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _preload(client, token, [community])

    assert (subscribe.delay.call_count == 1) is included


def test_a_community_on_a_banned_instance_is_excluded(admin_client, lemmyverse):
    """A wildcard ban is a pattern, not a domain, so comparing the domain with the stored rows would miss it and
    subscribe this instance to one it has defederated. A plain ban is asserted beside it."""
    client, token = admin_client
    db.session.add_all([BannedInstances(domain='plain.example'),
                        BannedInstances(domain='wild*.example')])
    db.session.commit()
    cache.clear()

    communities = [_community('https://plain.example/c/x', 'plain.example'),
                   _community('https://wildX.example/c/x', 'wildX.example')]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value = None
        _response, flashed = _preload(client, token, communities)

    assert '2 out of 2 communities were excluded using current filters' in \
        ' '.join(_flashes(flashed))
    assert search.call_args_list == []


def test_a_community_whose_name_is_a_bad_word_is_excluded(admin_client,
                                                           lemmyverse):
    client, token = admin_client
    community = _community('https://e.example/c/x', 'e.example', name='badname')
    lemmyverse.return_value.json.return_value = [community]

    with patch('app.admin.routes.is_bad_name', return_value=True):
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = None
            _response, flashed = _preload(client, token, [community])

    assert '1 out of 1 communities were excluded' in ' '.join(_flashes(flashed))
    assert search.call_args_list == []


def test_the_candidates_are_subscribed_most_active_first(admin_client,
                                                          lemmyverse):
    """Asking for two out of three must take the two busiest, so the order is asserted as well as the count."""
    client, token = admin_client
    communities = [
        _community('https://quiet.example/c/x', 'quiet.example', active=600),
        _community('https://busy.example/c/x', 'busy.example', active=5000),
        _community('https://middling.example/c/x', 'middling.example', active=2000),
    ]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value.ap_id = 'found'
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _preload(client, token, communities, communities_num='2')

    assert [call.args[0] for call in search.call_args_list] == [
        '!x@busy.example', '!x@middling.example']
    assert subscribe.delay.call_count == 2
    # Without admin_preload the subscription uses the admin's alt_profile, but 'Leave' sends the main user name, so
    # unsubscribing never succeeds.
    assert all(call.kwargs == {'admin_preload': True}
               for call in subscribe.delay.call_args_list)


def test_asking_for_more_communities_than_exist_takes_all_of_them(
        admin_client, lemmyverse):
    client, token = admin_client
    communities = [_community('https://only.example/c/x', 'only.example')]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value.ap_id = 'found'
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _preload(client, token, communities, communities_num='500')

    assert subscribe.delay.call_count == 1


def test_a_community_that_cannot_be_found_is_skipped(admin_client, lemmyverse):
    """search_for_community reaches the remote instance, so a candidate that passed every filter can still be
    unreachable. That must not stop the rest."""
    client, token = admin_client
    communities = [_community('https://gone.example/c/x', 'gone.example', active=5000),
                   _community('https://here.example/c/y', 'here.example', active=1000)]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.side_effect = [None, Mock(ap_id='here.example/c/y')]
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _preload(client, token, communities)

    assert subscribe.delay.call_count == 1
    assert subscribe.delay.call_args.args == ('here.example/c/y', 1)


def test_the_preload_runs_inline_and_reports_results_in_debug(app, admin_client,
                                                              lemmyverse):
    """A debug run subscribes synchronously and flashes each result, so an operator can see why one failed."""
    client, token = admin_client
    communities = [_community('https://here.example/c/x', 'here.example')]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value = Mock(ap_id='found')
        with patch('app.admin.routes.do_subscribe',
                   return_value='subscribed ok') as subscribe:
            # current_app.debug reads this key. Patching current_app would replace every other config lookup too.
            with patch.dict(app.config, {'DEBUG': True}):
                _response, flashed = _preload(client, token, communities)

    assert subscribe.call_args.args == ('found', 1)
    assert subscribe.call_args.kwargs == {'admin_preload': True}
    assert any('subscribed ok' in message for message in _flashes(flashed))


def test_a_preload_asking_for_zero_communities_adds_twenty_five(admin_client,
                                                                lemmyverse):
    """Zero means "use the default", not "add none". A blank field is a validation error and a missing one takes the
    field's default, so an explicit 0 is the only way to reach this branch."""
    client, token = admin_client
    communities = [_community(f'https://n{i}.example/c/x', f'n{i}.example',
                              active=1000 + i) for i in range(30)]
    lemmyverse.return_value.json.return_value = communities

    with patch('app.admin.routes.search_for_community') as search:
        search.return_value.ap_id = 'found'
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _preload(client, token, communities, communities_num='0')

    assert subscribe.delay.call_count == 25


def test_a_refused_federation_post_keeps_what_was_submitted(admin_client):
    """A refused form must come back with what the admin typed, not the stored list, which would silently discard the
    edit. An unknown `federation_mode` is what makes the form refuse it."""
    client, token = admin_client
    db.session.add(BannedInstances(domain='stored.example'))
    db.session.commit()

    _response, render = _post(client, token, federation_mode='nonsense',
                              blocklist='typed.example')

    form = render.call_args.kwargs['form']
    assert 'federation_mode' in form.errors
    assert form.blocklist.data == 'typed.example'
    assert [row.domain for row in BannedInstances.query.all()] == ['stored.example']


def test_the_preload_page_renders_without_a_submission(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/federation/preload')

    assert response.status_code == 200
    assert render.call_args.args == ('admin/federation_preload.html',)
    assert render.call_args.kwargs['preload_form'] is not None


@pytest.fixture
def media_is_clean():
    """Remove any JSON file a test leaves in the served media directory."""
    import glob

    before = set(glob.glob(f'{MEDIA}/*.json'))
    yield
    for path in set(glob.glob(f'{MEDIA}/*.json')) - before:
        os.unlink(path)


def _import(client, token, payload, filename='bans.json'):
    """Upload `payload` (bytes as they are, anything else as JSON) as a ban list; returns the response and patched
    `flash`."""
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    with patch('app.admin.routes.render_template', return_value='rendered'):
        with patch('app.admin.routes.flash') as flashed:
            response = client.post(
                '/admin/federation/ban_lists',
                data={'import_file': (io.BytesIO(body), filename),
                      'import_submit': 'Import', 'csrf_token': token},
                content_type='multipart/form-data')
    return response, flashed


def test_an_import_with_no_file_says_so(admin_client, media_is_clean):
    client, token = admin_client

    _response, flashed = _import(client, token, {}, filename='')

    assert _flashes(flashed) == ['Ban imports requested, but no json provided.']


def test_an_import_of_something_that_is_not_json_is_refused(admin_client,
                                                            media_is_clean):
    """Nothing may be written to the media directory either: it is served."""
    import glob

    client, token = admin_client

    response, _flashed = _import(client, token, {}, filename='bans.txt')

    assert response.status_code == 400
    assert glob.glob(f'{MEDIA}/*.json') == []


def test_an_import_named_with_an_uppercase_extension_is_accepted(
        admin_client, media_is_clean):
    client, token = admin_client

    with patch('app.admin.routes.import_bans_task') as task:
        response, _flashed = _import(client, token, {'banned_instances': []},
                                     filename='BANS.JSON')

    assert response.status_code == 302
    assert task.delay.call_count == 1


def test_an_import_hands_the_task_the_contents_and_writes_no_file(
        admin_client, media_is_clean):
    """The media directory is served, so an upload saved there would publish the instance's ban list. The route hands
    the task the text instead."""
    import glob

    client, token = admin_client
    before = set(glob.glob(f'{MEDIA}/**', recursive=True))

    with patch('app.admin.routes.import_bans_task') as task:
        _response, flashed = _import(client, token, {'banned_instances': ['x.example']})

    assert _flashes(flashed) == ['Ban imports started in a background process.']
    assert json.loads(task.delay.call_args.args[0]) == {'banned_instances': ['x.example']}
    assert set(glob.glob(f'{MEDIA}/**', recursive=True)) == before


@pytest.mark.parametrize('body', [
    b'["evil.example"]',
    b'"evil.example"',
    b'{"banned_instances": ["evil.example"]',
    b'{"banned_instances": ["\xd1vil.example"]}',
    b'[' * 100000,
], ids=['a_list', 'a_string', 'truncated', 'not_utf8', 'nested_past_the_decoder_stack'])
def test_a_file_that_is_not_a_ban_list_is_refused_with_a_message(admin_client, media_is_clean, body):
    """The file is checked before anything is queued: the admin gets a message rather than a 500, or a failure hidden in
    a background worker."""
    client, token = admin_client

    with patch('app.admin.routes.import_bans_task') as task:
        response, flashed = _import(client, token, body)

    assert response.status_code == 302
    assert task.delay.call_count == 0
    assert _flashes(flashed) == ['That file is not a ban list. Import a .json file exported from this page.']


def test_an_export_sends_the_blocklist_as_a_json_download(admin_client):
    """Only the list in force is exported: the other would publish the opposite of the instance's policy."""
    client, token = admin_client
    db.session.add_all([BannedInstances(domain='banned.example'),
                        AllowedInstances(domain='allowed.example'),
                        Domain(name='baddomain.example', banned=True),
                        Tag(name='badtag', display_as='BadTag', banned=True)])
    db.session.commit()
    banned_user = make_user(make_instance('remote.example'), 'bad', local=False)
    banned_user.banned = True
    db.session.commit()

    response = client.post('/admin/federation/ban_lists',
                           data={'export_submit': 'Export', 'csrf_token': token})

    assert response.status_code == 200
    assert response.mimetype == 'application/json'
    assert 'attachment' in response.headers['Content-Disposition']
    exported = json.loads(response.get_data())
    assert exported['banned_instances'] == ['banned.example']
    assert 'allowed_instances' not in exported
    assert exported['banned_domains'] == ['baddomain.example']
    assert exported['banned_tags'] == [{'name': 'badtag', 'display_as': 'BadTag'}]
    assert exported['banned_users'] == [banned_user.ap_id]


def test_an_export_in_allowlist_mode_sends_the_allowlist_instead(admin_client):
    from app.utils import set_setting

    client, token = admin_client
    set_setting('use_allowlist', True)
    db.session.add_all([BannedInstances(domain='banned.example'),
                        AllowedInstances(domain='allowed.example')])
    db.session.commit()

    response = client.post('/admin/federation/ban_lists',
                           data={'export_submit': 'Export', 'csrf_token': token})

    exported = json.loads(response.get_data())
    assert exported['allowed_instances'] == ['allowed.example']
    assert 'banned_instances' not in exported


def test_an_export_with_nothing_banned_is_still_a_valid_file(admin_client):
    """An empty instance must export a file with every key, which the import side can read."""
    client, token = admin_client

    response = client.post('/admin/federation/ban_lists',
                           data={'export_submit': 'Export', 'csrf_token': token})

    exported = json.loads(response.get_data())
    assert exported == {'banned_instances': [], 'banned_domains': [],
                        'banned_tags': [], 'banned_users': []}


def test_the_ban_lists_page_renders_without_a_submission(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/federation/ban_lists')

    assert response.status_code == 200
    assert render.call_args.args == ('admin/federation_ban_lists.html',)


def test_an_import_in_debug_runs_inline_instead_of_queueing(app, admin_client,
                                                            media_is_clean):
    client, token = admin_client

    with patch.dict(app.config, {'DEBUG': True}):
        response, flashed = _import(client, token,
                                    {'banned_instances': ['evil.example']})

    assert response.status_code == 302
    assert '/admin/federation/ban_lists' in response.headers['Location']
    assert [row.domain for row in BannedInstances.query.all()] == ['evil.example']
    assert _flashes(flashed) == []


@pytest.fixture
def bans_file():
    """Turns a ban list into the text the route hands `import_bans_task`."""
    def write(payload):
        return json.dumps(payload)
    return write


def test_importing_an_allowlist_actually_imports_it(app, db_session, bans_file):
    """An allowlist instance federates with nobody it has not listed, so an import that silently did nothing would leave
    the operator believing their peers were allowed."""
    from app.admin.routes import import_bans_task
    from app.utils import set_setting

    _seed()
    set_setting('use_allowlist', True)
    path = bans_file({'allowed_instances': ['friend.example', 'other.example']})

    import_bans_task(path)

    assert sorted(row.domain for row in AllowedInstances.query.all()) == [
        'friend.example', 'other.example']


def test_importing_an_allowlist_skips_what_is_already_allowed(app, db_session,
                                                              bans_file):
    from app.admin.routes import import_bans_task
    from app.utils import set_setting

    _seed()
    set_setting('use_allowlist', True)
    db.session.add(AllowedInstances(domain='friend.example'))
    db.session.commit()

    import_bans_task(bans_file({'allowed_instances': ['friend.example',
                                                      'new.example']}))

    assert sorted(row.domain for row in AllowedInstances.query.all()) == [
        'friend.example', 'new.example']


def test_importing_a_blocklist_adds_the_instances(app, db_session, bans_file):
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({'banned_instances': ['evil.example',
                                                     'spam.example']}))

    assert sorted(row.domain for row in BannedInstances.query.all()) == [
        'evil.example', 'spam.example']


def test_importing_a_blocklist_skips_what_is_already_banned(app, db_session,
                                                            bans_file):
    from app.admin.routes import import_bans_task

    _seed()
    db.session.add(BannedInstances(domain='evil.example'))
    db.session.commit()

    import_bans_task(bans_file({'banned_instances': ['evil.example',
                                                     'new.example']}))

    assert sorted(row.domain for row in BannedInstances.query.all()) == [
        'evil.example', 'new.example']


def test_importing_domains_tags_and_users(app, db_session, bans_file):
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({
        'banned_instances': [],
        'banned_domains': ['bad.example'],
        'banned_tags': [{'name': 'badtag', 'display_as': 'BadTag'}],
        'banned_users': ['someone@remote.example'],
    }))

    assert [row.name for row in Domain.query.filter_by(banned=True)] == ['bad.example']
    tag = Tag.query.filter_by(banned=True).one()
    assert (tag.name, tag.display_as) == ('badtag', 'BadTag')
    user = User.query.filter_by(banned=True).one()
    assert (user.user_name, user.ap_id) == ('someone', 'someone@remote.example')


def test_importing_skips_domains_tags_and_users_already_banned(app, db_session,
                                                                bans_file):
    from app.admin.routes import import_bans_task

    instance, ordinary = _seed()
    existing_user = make_user(make_instance('remote.example'), 'someone',
                              local=False)
    existing_user.banned = True
    db.session.add_all([Domain(name='bad.example', banned=True),
                        Tag(name='badtag', display_as='BadTag', banned=True)])
    db.session.commit()

    import_bans_task(bans_file({
        'banned_instances': [],
        'banned_domains': ['bad.example'],
        'banned_tags': [{'name': 'badtag', 'display_as': 'BadTag'}],
        'banned_users': [existing_user.ap_id],
    }))

    assert Domain.query.filter_by(banned=True).count() == 1
    assert Tag.query.filter_by(banned=True).count() == 1
    assert User.query.filter_by(banned=True).count() == 1


def test_ipv6_spellings_are_stored_and_compared_in_one_form(app, db_session, bans_file):
    """[0:0::1], 0:0:0:0:0:0:0:1 and ::1 are one address, and lookups compare its canonical spelling. Entries are stored
    in that form, compared with the stored names in it, and added once however often the file repeats them."""
    from app.admin.routes import import_bans_task

    _seed()
    db.session.add_all([BannedInstances(domain='::1'), Domain(name='0:0::2', banned=True)])
    db.session.commit()

    import_bans_task(bans_file({'banned_instances': ['[0:0::1]', '[::3]', '0:0:0:0:0:0:0:3', 'evil.example'],
                                'banned_domains': ['[0::2]', '[::4]', '::0:4', 'bad.example']}))

    assert sorted(row.domain for row in BannedInstances.query.all()) == ['::1', '::3', 'evil.example']
    assert sorted(row.name for row in Domain.query.filter_by(banned=True)) == ['0:0::2', '::4', 'bad.example']


def test_ipv6_spellings_are_allowed_in_one_form(app, db_session, bans_file):
    from app.admin.routes import import_bans_task
    from app.utils import set_setting

    _seed()
    set_setting('use_allowlist', True)
    db.session.add(AllowedInstances(domain='::1'))
    db.session.commit()

    import_bans_task(bans_file({'allowed_instances': ['[0:0::1]', '[::5]', '0::5']}))

    assert sorted(row.domain for row in AllowedInstances.query.all()) == ['::1', '::5']


def test_a_file_missing_a_section_imports_the_rest(app, db_session, bans_file):
    """Each section commits on its own, so raising on a missing key would leave a half-applied import."""
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({'banned_instances': ['evil.example']}))

    assert [row.domain for row in BannedInstances.query.all()] == ['evil.example']
    assert Domain.query.filter_by(banned=True).count() == 0
    assert User.query.filter_by(banned=True).count() == 0


def test_a_section_that_is_not_a_list_is_ignored(app, db_session, bans_file):
    """The file may come from another instance's export, so a section of the wrong shape is skipped, not iterated."""
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({'banned_instances': 'evil.example',
                                'banned_domains': {'bad': True}}))

    assert BannedInstances.query.count() == 0
    assert Domain.query.filter_by(banned=True).count() == 0


def test_an_empty_section_is_ignored(app, db_session, bans_file):
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({'banned_instances': [], 'banned_domains': [],
                                'banned_tags': [], 'banned_users': []}))

    assert BannedInstances.query.count() == 0


def test_a_failed_import_rolls_back_and_re_raises(app, db_session, bans_file):
    """The task holds its own session: without a rollback a failure would poison it for whatever that worker ran
    next."""
    from app.admin.routes import import_bans_task

    _seed()

    with patch('app.admin.routes.Domain', side_effect=ValueError('boom')):
        with pytest.raises(ValueError):
            import_bans_task(bans_file({'banned_instances': ['evil.example'],
                                        'banned_domains': ['bad.example']}))

    db.session.rollback()
    assert [row.domain for row in BannedInstances.query.all()] == ['evil.example']
    assert Domain.query.count() == 0


def test_a_task_given_a_file_that_is_not_a_ban_list_imports_nothing(app, db_session):
    """The view refuses such a file before queueing. A task handed one some other way must not raise."""
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task('["evil.example"]')

    assert BannedInstances.query.count() == 0


def test_malformed_entries_are_skipped_and_the_rest_imported(app, db_session, bans_file):
    """Entries the export would never write are skipped: raising on one would come after earlier sections had
    committed."""
    from app.admin.routes import import_bans_task

    _seed()

    import_bans_task(bans_file({
        'banned_instances': [42, None, '', 'x' * 256, ['evil.example'], 'evil.example'],
        'banned_domains': [{'name': 'bad.example'}, 'bad.example'],
        'banned_tags': ['badtag', {'display_as': 'NoName'}, {'name': 7}, {'name': 'x', 'display_as': 7},
                        {'name': 'nodisplay'}, {'name': 'badtag', 'display_as': 'BadTag'}],
        'banned_users': [3.5, 'bad@remote.example'],
    }))

    assert [row.domain for row in BannedInstances.query.all()] == ['evil.example']
    assert [row.name for row in Domain.query.filter_by(banned=True)] == ['bad.example']
    assert sorted((tag.name, tag.display_as) for tag in Tag.query.filter_by(banned=True)) == [
        ('badtag', 'BadTag'), ('nodisplay', None)]
    assert [user.ap_id for user in User.query.filter_by(banned=True)] == ['bad@remote.example']


def test_the_cross_origin_delete_delay_is_stored(admin_client):
    from app.utils import get_setting

    client, token = admin_client

    _post(client, token, cross_origin_delete_delay='30')

    assert get_setting('cross_origin_delete_delay', None) == 30


@pytest.mark.parametrize('value', ['-1', '3601', 'soon', ''])
def test_an_out_of_range_cross_origin_delete_delay_saves_nothing(admin_client, value):
    from app.utils import get_setting

    client, token = admin_client

    _response, render = _post(client, token, cross_origin_delete_delay=value)

    assert get_setting('cross_origin_delete_delay', None) is None
    assert render.call_args.kwargs['form'].cross_origin_delete_delay.errors


@pytest.mark.parametrize('sent, stored', [({'block_pages_dev': 'y'}, True), ({}, False)])
def test_the_pages_dev_rule_is_stored(admin_client, sent, stored):
    client, token = admin_client

    _post(client, token, **sent)

    assert get_setting('block_pages_dev', None) is stored


@pytest.mark.parametrize('stored, shown', [(None, True), (False, False), (True, True)])
def test_the_form_shows_the_pages_dev_rule_on_until_it_is_turned_off(admin_client, stored, shown):
    from app.utils import set_setting

    client, _token = admin_client
    if stored is not None:
        set_setting('block_pages_dev', stored)

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/federation')

    assert render.call_args.kwargs['form'].block_pages_dev.data is shown


@pytest.mark.parametrize('stored, shown', [(None, 90), (120, 120)])
def test_the_form_shows_the_current_cross_origin_delete_delay(admin_client, stored, shown):
    from app.utils import set_setting

    client, _token = admin_client
    if stored is not None:
        set_setting('cross_origin_delete_delay', stored)

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/federation')

    assert render.call_args.kwargs['form'].cross_origin_delete_delay.data == shown


def test_secure_mode_is_saved_from_the_federation_form(admin_client):
    client, token = admin_client

    _post(client, token, require_signed_fetch='y')

    db.session.expire_all()
    assert db.session.get(Site, 1).require_signed_fetch is True


def test_secure_mode_is_turned_off_when_the_box_is_unticked(admin_client):
    client, token = admin_client
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()

    _post(client, token)

    db.session.expire_all()
    assert db.session.get(Site, 1).require_signed_fetch is False


def test_the_federation_form_shows_the_stored_secure_mode(admin_client):
    client, token = admin_client
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/federation')

    assert render.call_args.kwargs['form'].require_signed_fetch.data is True


def test_saving_the_federation_form_drops_the_memoized_site(admin_client, monkeypatch):
    """g.site comes from get_site_as_dict, memoized for 60 s: without this, secure mode would lag the checkbox."""
    client, token = admin_client
    dropped = []
    monkeypatch.setattr('app.admin.routes.cache.delete_memoized',
                        lambda function, *args: dropped.append(getattr(function, '__name__', function)))

    _post(client, token)

    assert 'get_site_as_dict' in dropped


def test_the_hosted_inbox_platforms_are_stored_and_take_effect_now(admin_client):
    """The list is memoized and read on every actor fetch, so a saved list must apply now, not when the cache
    expires."""
    client, token = admin_client
    assert hosted_inbox_hosts() == frozenset({'public-api.wordpress.com', 'micro.blog'})

    _post(client, token, hosted_inbox_hosts='micro.blog\nwrite.as')

    assert get_setting('hosted_inbox_hosts') == 'micro.blog\nwrite.as'
    assert hosted_inbox_hosts() == frozenset({'micro.blog', 'write.as'})


def test_the_form_shows_the_hosted_inbox_platforms_in_force(admin_client):
    client, _token = admin_client

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/federation')

    assert render.call_args.kwargs['form'].hosted_inbox_hosts.data == 'micro.blog\npublic-api.wordpress.com'


def test_a_subscription_line_that_names_no_server_is_named_and_not_kept(admin_client):
    client, token = admin_client
    with patch('app.shared.admin.download_defeds'), patch('app.admin.routes.flash') as flashed:
        _post(client, token, defederation_subscription='good.example\nnot a server')
    assert [row.domain for row in DefederationSubscription.query.all()] == ['good.example']
    assert any('not a server' in str(call.args[0]) for call in flashed.call_args_list)
