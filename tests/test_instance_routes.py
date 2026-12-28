"""app/instance/routes.py: the list of instances and its filters, an instance's people and posts, following many people
at once, and blocking an instance.

`render_template` is usually patched, so the tests read what the page was given and not its HTML. POST requests need a
real CSRF token. A cookie must be set for the app's own SERVER_NAME.
"""
import io

import pytest
from unittest.mock import patch

from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import POST_STATUS_REVIEWING
from app.models import (AllowedInstances, BannedInstances, Instance, InstanceBlock, Post,
                        Site, User, utcnow)
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def _seed():
    """The local instance (id 1), a first user nobody uses, because user 1 is special in places, and two local users.
    Returns (instance, alice, bob).
    """
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    bob = make_user(instance, 'bob', local=True)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return instance, alice, bob


def _submitter(user):
    """Make the user one who may add people: verified, and with a private key, which approval gives."""
    user.verified = True
    user.private_key = 'a-private-key'
    db.session.commit()
    return user


def _make_admin(user):
    """Give the user the Admin role, and create the role if needed."""
    from app.models import Role, role_grant
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def test_unblocking_over_htmx_without_a_current_url_names_a_real_page(app, db_session):
    """A missing header must not become the text 'None', which htmx would open as a page."""
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    db.session.add(InstanceBlock(user_id=alice.id, instance_id=peer.id))
    db.session.commit()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/instance/{peer.id}/unblock', data={'csrf_token': token},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == f'/instance/{peer.domain}'
    assert InstanceBlock.query.count() == 0


def test_unblocking_over_htmx_returns_the_reader_where_they_were(app, db_session):
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/instance/{peer.id}/unblock', data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': 'https://test.piefed.local/u/bob'})

    assert response.headers['HX-Redirect'] == 'https://test.piefed.local/u/bob'


def _instance(domain, **kwargs):
    instance = make_instance(domain, software=kwargs.pop('software', 'lemmy'))
    for key, value in kwargs.items():
        setattr(instance, key, value)
    db.session.commit()
    return instance


def _domains(render):
    return [row.domain for row in render.call_args.kwargs['instances'].items]


def test_the_instance_list_shows_every_instance_in_domain_order(app, db_session):
    instance, alice, bob = _seed()
    _instance('zebra.example')
    _instance('antelope.example')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instances')

    assert response.status_code == 200
    assert _domains(render) == ['antelope.example', 'test.piefed.local', 'zebra.example']
    assert render.call_args.kwargs['allowed_or_blocked'] is False


def test_the_instance_list_can_be_searched(app, db_session):
    """The query has another case than the domain."""
    instance, alice, bob = _seed()
    _instance('news.example')
    _instance('sport.example')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances?search=NEWS')

    assert _domains(render) == ['news.example']
    assert render.call_args.kwargs['search'] == 'NEWS'


def test_a_duplicated_filter_disables_itself_and_redirects(app, db_session):
    """A page link turns a filter off by adding it a second time. The redirect leads to the address without it."""
    instance, alice, bob = _seed()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered'):
        response = client.get('/instances?filters=trusted&filters=trusted')

    assert response.status_code == 302
    assert 'filters' not in response.headers['Location']


def test_a_filter_given_once_is_kept(app, db_session):
    instance, alice, bob = _seed()
    _instance('trusted.example', trusted=True)
    _instance('ordinary.example', trusted=False)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instances?filters=trusted')

    assert response.status_code == 200
    assert _domains(render) == ['trusted.example']


@pytest.mark.parametrize('filter_name, wanted', [
    ('trusted', ['trusted.example']),
    ('silenced', ['silenced.example']),
    # this server's own instance is online too
    ('online', ['online.example', 'test.piefed.local']),
    ('dormant', ['dormant.example']),
    ('gone_forever', ['gone.example', 'silenced.example', 'trusted.example']),
])
def test_each_state_filter_narrows_the_list(app, db_session, filter_name, wanted):
    """The whole list is compared, so a filter that stops excluding something is noticed."""
    instance, alice, bob = _seed()
    _instance('trusted.example', trusted=True, dormant=True, gone_forever=True)
    _instance('silenced.example', silenced=True, dormant=True, gone_forever=True)
    _instance('online.example', dormant=False, gone_forever=False)
    _instance('dormant.example', dormant=True, gone_forever=False)
    _instance('gone.example', dormant=False, gone_forever=True)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get(f'/instances?filters={filter_name}')

    assert sorted(_domains(render)) == sorted(wanted)


def test_the_federated_filter_excludes_this_server(app, db_session):
    instance, alice, bob = _seed()
    _instance('peer.example', dormant=False, gone_forever=False)
    _instance('gone.example', gone_forever=True)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances?filters=federated')

    assert _domains(render) == ['peer.example']


def test_two_state_filters_narrow_together(app, db_session):
    instance, alice, bob = _seed()
    _instance('both.example', trusted=True, silenced=True)
    _instance('trusted.example', trusted=True, silenced=False)
    _instance('silenced.example', trusted=False, silenced=True)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances?filters=trusted&filters=silenced')

    assert _domains(render) == ['both.example']


def test_the_allowed_filter_lists_the_allowlist_instead(app, db_session):
    """The rows come from AllowedInstances, not from Instance."""
    instance, alice, bob = _seed()
    _instance('peer.example')
    db.session.add(AllowedInstances(domain='allowed.example'))
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances?filters=allowed')

    assert _domains(render) == ['allowed.example']
    assert render.call_args.kwargs['allowed_or_blocked'] is True


def test_the_blocked_filter_lists_the_banlist_instead(app, db_session):
    instance, alice, bob = _seed()
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances?filters=blocked')

    assert _domains(render) == ['banned.example']


@pytest.mark.parametrize('mode', ['allowed', 'blocked'])
def test_those_lists_can_be_searched_too(app, db_session, mode):
    instance, alice, bob = _seed()
    model = AllowedInstances if mode == 'allowed' else BannedInstances
    db.session.add(model(domain='news.example'))
    db.session.add(model(domain='sport.example'))
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get(f'/instances?filters={mode}&search=NEWS')

    assert _domains(render) == ['news.example']


@pytest.mark.parametrize('mode', ['allowed', 'blocked'])
def test_a_state_filter_beside_allowed_or_blocked_is_dropped_with_a_warning(app, db_session, mode):
    """The allowlist and the ban list have no columns for these states."""
    instance, alice, bob = _seed()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.flash') as flashed:
        response = client.get(f'/instances?filters={mode}&filters=trusted')

    assert response.status_code == 302
    assert f'filters={mode}' in response.headers['Location']
    assert 'trusted' not in response.headers['Location']
    assert flashed.call_count == 1
    assert str(flashed.call_args.args[0]) == f'Limiting results to {mode} instances disables filters other than search'


def test_asking_for_allowed_and_blocked_at_once_gives_nothing(app, db_session):
    instance, alice, bob = _seed()
    db.session.add(AllowedInstances(domain='allowed.example'))
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instances?filters=allowed&filters=blocked')

    assert response.status_code == 200
    assert _domains(render) == []


def test_the_page_says_which_lists_have_anything_in_them(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances')
        empty = render.call_args.kwargs
        assert (empty['allowed'], empty['blocked'], empty['trusted'], empty['silenced']) == \
            (False, False, False, False)

        db.session.add(AllowedInstances(domain='allowed.example'))
        db.session.add(BannedInstances(domain='banned.example'))
        _instance('trusted.example', trusted=True)
        _instance('silenced.example', silenced=True)
        client.get('/instances')
        full = render.call_args.kwargs
        assert (full['allowed'], full['blocked'], full['trusted'], full['silenced']) == \
            (True, True, True, True)


def test_the_instance_list_paginates(app, db_session):
    instance, alice, bob = _seed()
    for index in range(51):
        _instance(f'peer{index:03d}.example')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances')
        assert render.call_args.kwargs['next_url'] is not None
        assert render.call_args.kwargs['prev_url'] is None
        client.get('/instances?page=2')
        assert render.call_args.kwargs['next_url'] is None
        assert render.call_args.kwargs['prev_url'] is not None


def test_a_low_bandwidth_reader_is_told_so(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()
    client.set_cookie('low_bandwidth', '1', domain='test.piefed.local')

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instances')

    assert render.call_args.kwargs['low_bandwidth'] is True


def test_the_overview_finds_an_instance_by_domain(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instance/peer.example')

    assert response.status_code == 200
    assert render.call_args.kwargs['instance'].id == peer.id
    assert client.get('/instance/nosuch.example').status_code == 404


def _person(instance, name, **kwargs):
    user = make_user(instance, name, local=False)
    user.searchable = True
    user.bot = False
    user.bot_override = False
    for key, value in kwargs.items():
        setattr(user, key, value)
    db.session.commit()
    return user


def _names(render):
    return sorted(u.user_name for u in render.call_args.kwargs['people'].items)


def test_the_people_page_lists_an_instances_users(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    _person(peer, 'visible')
    _person(peer, 'deleted', deleted=True)
    _person(peer, 'banned', banned=True)
    _person(peer, 'robot', bot=True)
    _person(peer, 'private', searchable=False)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instance/peer.example/people')

    assert response.status_code == 200
    assert [u.user_name for u in render.call_args.kwargs['people'].items] == ['visible']
    assert render.call_args.kwargs['instance'].id == peer.id


def test_an_admin_sees_people_who_asked_not_to_be_listed(app, db_session):
    instance, alice, bob = _seed()
    _make_admin(alice)
    peer = _instance('peer.example')
    _person(peer, 'visible')
    _person(peer, 'private', searchable=False)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/people')

    assert len(render.call_args.kwargs['people'].items) == 2


def test_people_from_a_silenced_instance_are_left_out(app, db_session):
    """A user without any instance is kept."""
    instance, alice, bob = _seed()
    silenced = _instance('silenced.example', silenced=True)
    peer = _instance('peer.example')
    _person(silenced, 'quiet')
    _person(peer, 'loud')
    orphan = _person(peer, 'orphan')
    orphan.instance_id = None
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/all/people')

    names = [u.user_name for u in render.call_args.kwargs['people'].items]
    assert 'quiet' not in names
    assert 'loud' in names
    assert 'orphan' in names


def test_the_all_and_local_people_pages_choose_their_own_scope(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    _person(peer, 'remote')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/all/people')
        assert render.call_args.kwargs['instance'] is None
        # burnseat counts: it is an ordinary local user, not deleted or a bot
        assert len(render.call_args.kwargs['people'].items) == 4

        client.get('/instance/local/people')
        assert render.call_args.kwargs['instance'].id == 1
        assert sorted(u.user_name for u in render.call_args.kwargs['people'].items) == \
            ['alice', 'bob', 'burnseat']


def test_the_people_page_can_be_searched(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    _person(peer, 'gardener')
    _person(peer, 'mechanic')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/people?q=gardener')

    assert [u.user_name for u in render.call_args.kwargs['people'].items] == ['gardener']
    assert render.call_args.kwargs['q'] == 'gardener'


def test_the_people_page_paginates(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    for index in range(51):
        _person(peer, f'person{index:03d}')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/people')
        assert render.call_args.kwargs['people'].per_page == 50
        assert render.call_args.kwargs['next_url'] is not None
        client.get('/instance/peer.example/people?page=2')
        assert render.call_args.kwargs['prev_url'] is not None


def test_a_logged_in_reader_gets_a_hundred_people_a_page(app, db_session):
    """A test of its own, because logging in has no effect on a client that has already made an anonymous request in the
    same test.
    """
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    _person(peer, 'somebody')
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/people')

    assert render.call_args.kwargs['people'].per_page == 100


def test_the_interesting_people_page_wants_active_accounts_with_faces(app, db_session):
    """Every person but the first fails exactly one of the conditions."""
    from datetime import timedelta
    from app.models import File
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    avatar = File(file_path='avatar.png')
    db.session.add(avatar)
    db.session.commit()
    good = dict(post_count=5, post_reply_count=5, reputation=5,
                last_seen=utcnow(), avatar_id=avatar.id)
    _person(peer, 'interesting', **good)
    _person(peer, 'noposts', **{**good, 'post_count': 1})
    _person(peer, 'noreplies', **{**good, 'post_reply_count': 1})
    _person(peer, 'norep', **{**good, 'reputation': 1})
    _person(peer, 'stale', **{**good, 'last_seen': utcnow() - timedelta(days=5)})
    _person(peer, 'faceless', **{**good, 'avatar_id': None})
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instance/people/interesting')

    assert response.status_code == 200
    assert [u.user_name for u in render.call_args.kwargs['people'].items] == ['interesting']
    assert render.call_args.kwargs['instance'] is None


def test_the_interesting_people_page_can_be_searched_and_paginated(app, db_session):
    from app.models import File
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    silenced = _instance('silenced.example', silenced=True)
    avatar = File(file_path='avatar.png')
    db.session.add(avatar)
    db.session.commit()
    good = dict(post_count=5, post_reply_count=5, reputation=5,
                last_seen=utcnow(), avatar_id=avatar.id)
    _person(peer, 'gardener', **good)
    _person(peer, 'mechanic', **good)
    _person(silenced, 'quiet', **good)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/people/interesting?q=gardener')
        assert [u.user_name for u in render.call_args.kwargs['people'].items] == ['gardener']

        client.get('/instance/people/interesting')
        names = [u.user_name for u in render.call_args.kwargs['people'].items]
        assert 'quiet' not in names
        assert render.call_args.kwargs['next_url'] is None
        assert render.call_args.kwargs['prev_url'] is None


def _post_from(instance, community, author, title, **kwargs):
    post = make_post(community, author,
                     ap_id=f'https://test.piefed.local/post/{title.replace(" ", "")}',
                     title=title)
    post.instance_id = instance.id
    post.status = POST_STATUS_REVIEWING + 1
    for key, value in kwargs.items():
        setattr(post, key, value)
    db.session.commit()
    return post


def _post_titles(render):
    return sorted(p.title for p in render.call_args.kwargs['posts'].items)


def test_the_posts_page_shows_that_instances_posts(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    other = _instance('other.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'theirs')
    _post_from(other, community, alice, 'elsewhere')
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instance/peer.example/posts')

    assert response.status_code == 200
    assert _post_titles(render) == ['theirs']
    assert render.call_args.kwargs['instance'].id == peer.id
    assert client.get('/instance/nosuch.example/posts').status_code == 404


@pytest.mark.parametrize('signed_in', [False, True])
def test_the_posts_page_lists_microblogs_and_leaves_out_unlisted_posts(app, db_session, signed_in):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'public')
    _post_from(peer, community, alice, 'microblog', private=True, microblog=True)
    _post_from(peer, community, alice, 'unlisted', visibility='unlisted')
    client = app.test_client()
    if signed_in:
        login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    assert sorted(_post_titles(render)) == ['microblog', 'public']


def test_an_anonymous_reader_sees_no_bots_nsfw_nsfl_or_deleted_posts(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'plain')
    _post_from(peer, community, alice, 'bot', from_bot=True)
    _post_from(peer, community, alice, 'spicy', nsfw=True)
    _post_from(peer, community, alice, 'grim', nsfl=True)
    _post_from(peer, community, alice, 'gone', deleted=True)
    _post_from(peer, community, alice, 'pending', status=POST_STATUS_REVIEWING)
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    assert _post_titles(render) == ['plain']
    assert render.call_args.kwargs['content_filters'] == {}


def test_a_logged_in_readers_own_preferences_decide_what_they_see(app, db_session):
    from tests.factories import mark_post_read
    instance, alice, bob = _seed()
    alice.ignore_bots = 1
    alice.hide_nsfl = 1
    alice.hide_nsfw = 1
    alice.hide_read_posts = True
    db.session.commit()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'plain')
    _post_from(peer, community, alice, 'bot', from_bot=True)
    _post_from(peer, community, alice, 'spicy', nsfw=True)
    _post_from(peer, community, alice, 'grim', nsfl=True)
    seen = _post_from(peer, community, alice, 'already read')
    mark_post_read(alice, seen)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    assert _post_titles(render) == ['plain']


@pytest.mark.usefixtures('nsfw_shown')
def test_a_logged_in_reader_who_hides_nothing_sees_everything(app, db_session):
    instance, alice, bob = _seed()
    alice.ignore_bots = 0
    alice.hide_nsfl = 0
    alice.hide_nsfw = 0
    alice.hide_read_posts = False
    db.session.commit()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'plain')
    _post_from(peer, community, alice, 'bot', from_bot=True)
    _post_from(peer, community, alice, 'spicy', nsfw=True)
    _post_from(peer, community, alice, 'grim', nsfl=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    assert _post_titles(render) == ['bot', 'grim', 'plain', 'spicy']


def test_a_logged_in_readers_block_lists_apply(app, db_session):
    from tests.factories import (make_community_block, make_domain, make_domain_block,
                                 make_instance_block, make_user_block)
    instance, alice, bob = _seed()
    alice.ignore_bots = 0
    peer = _instance('peer.example')
    blocked_instance = _instance('blocked.example')
    community = make_community('microblogs')
    blocked_community = make_community('blockedcomm')
    domain = make_domain('blocked.test')
    _post_from(peer, community, alice, 'plain')
    _post_from(peer, community, alice, 'domain', domain_id=domain.id)
    _post_from(peer, blocked_community, alice, 'community')
    _post_from(peer, community, bob, 'author')
    make_domain_block(alice, domain)
    make_instance_block(alice, blocked_instance)
    make_community_block(alice, blocked_community)
    make_user_block(alice, bob)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    assert _post_titles(render) == ['plain']


def test_the_posts_page_carries_breadcrumbs_and_voting_history(app, db_session):
    from tests.factories import make_post_vote
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    post = _post_from(peer, community, alice, 'plain')
    make_post_vote(alice, post, 1)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')

    crumbs = render.call_args.kwargs['breadcrumbs']
    assert [c.url for c in crumbs] == ['/', '/instances', '/instance/peer.example']
    assert post.id in render.call_args.kwargs['recently_upvoted']
    assert render.call_args.kwargs['recently_downvoted'] == []


def test_the_posts_page_paginates_and_sorts_newest_first(app, db_session):
    from datetime import timedelta
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    community = make_community('microblogs')
    _post_from(peer, community, alice, 'older',
                       posted_at=utcnow() - timedelta(days=2))
    _post_from(peer, community, alice, 'newer')
    for index in range(50):
        _post_from(peer, community, alice, f'filler {index}',
                   posted_at=utcnow() - timedelta(days=5))
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/posts')
        assert [p.title for p in render.call_args.kwargs['posts'].items][:2] == \
            ['newer', 'older']
        assert render.call_args.kwargs['next_url'] is not None
        client.get('/instance/peer.example/posts?page=2')
        assert render.call_args.kwargs['prev_url'] is not None


def test_the_add_people_form_renders_with_the_referrer_filled_in(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        response = client.get('/instance/add_people',
                              headers={'Referer': 'https://test.piefed.local/instances'})

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].referrer.data == 'https://test.piefed.local/instances'


def test_a_banned_user_cannot_add_people(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    alice.banned = True
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered'):
        response = client.get('/instance/add_people')

    assert response.status_code == 302


def test_typed_handles_are_followed_and_anything_else_is_ignored(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow') as follower, \
         patch('app.instance.routes.flash') as flashed:
        response = client.post('/instance/add_people',
                               data={'csrf_token': token,
                                     'people': '@alice@example.test\nnot a handle\n\n'
                                               '  @bob@other.example  '})

    assert response.status_code == 302
    assert follower.delay.call_args.args[1] == ['@alice@example.test', '@bob@other.example']
    assert flashed.call_count == 1


def test_a_mastodon_csv_is_read_for_handles(app, db_session):
    """The handle is in the first column. The header row is skipped because it holds no handle."""
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)
    csv_text = ('Account address,Show boosts\n'
                '@alice@example.test,true\n'
                '@bob@other.example,false\n'
                '\n')

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow') as follower:
        client.post('/instance/add_people',
                    data={'csrf_token': token,
                          'mastodon_csv': (io.BytesIO(csv_text.encode('utf-8')), 'follows.csv')},
                    content_type='multipart/form-data')

    assert follower.delay.call_args.args[1] == ['@alice@example.test', '@bob@other.example']


def test_at_most_IMPORT_MAX_ENTRIES_people_are_followed(app, db_session):
    """Every handle makes the server look up an account elsewhere, so the number is limited. Typed handles count before
    those in the file.
    """
    from app.constants import IMPORT_MAX_ENTRIES

    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)
    typed = [f'@typed{n}@example.test' for n in range(IMPORT_MAX_ENTRIES - 10)]
    listed = [f'@listed{n}@example.test' for n in range(20)]

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow') as follower, \
         patch('app.instance.routes.flash') as flashed:
        client.post('/instance/add_people',
                    data={'csrf_token': token, 'people': '\n'.join(typed),
                          'mastodon_csv': (io.BytesIO('\n'.join(listed).encode('utf-8')), 'follows.csv')},
                    content_type='multipart/form-data')

    assert follower.delay.call_args.args[1] == typed + listed[:10]
    assert flashed.call_args.kwargs == {} and f'{IMPORT_MAX_ENTRIES} people' in str(flashed.call_args.args[0])


def test_a_debug_server_follows_in_process(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    app.debug = True
    try:
        with patch('app.instance.routes.render_template', return_value='rendered'), \
             patch('app.instance.routes.bulk_follow') as follower:
            client.post('/instance/add_people',
                        data={'csrf_token': token, 'people': '@alice@example.test'})
    finally:
        app.debug = False

    assert follower.call_count == 1
    assert follower.delay.call_count == 0


@pytest.mark.parametrize('raw', [
    '\ufeff@alice@example.test,true\n'.encode('utf-8'),   # UTF-8 with a byte-order mark
    '@alice@example.test,café\n'.encode('latin-1'),     # not UTF-8 at all
])
def test_a_csv_in_another_encoding_is_still_read(app, db_session, raw):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow') as follower:
        client.post('/instance/add_people',
                    data={'csrf_token': token, 'mastodon_csv': (io.BytesIO(raw), 'follows.csv')},
                    content_type='multipart/form-data')

    assert follower.delay.call_args.args[1] == ['@alice@example.test']


def test_a_csv_that_cannot_be_parsed_says_so_and_follows_nobody(app, db_session):
    """The file has a field longer than the csv module accepts."""
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)
    oversized = ('@alice@example.test,"' + 'x' * 200000 + '"\n').encode('utf-8')

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow') as follower, \
         patch('app.instance.routes.flash') as flashed:
        response = client.post('/instance/add_people',
                               data={'csrf_token': token,
                                     'mastodon_csv': (io.BytesIO(oversized), 'follows.csv')},
                               content_type='multipart/form-data')

    assert response.status_code == 200
    assert follower.delay.call_count == 0
    assert str(flashed.call_args.args[0]) == 'Could not read this file; export it again as a UTF-8 CSV'


def test_blocking_an_instance_records_it_and_redirects(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/instance/{peer.id}/block', data={'csrf_token': token})

    assert response.status_code == 302
    assert response.headers['Location'] == '/user/settings/filters'
    block = InstanceBlock.query.one()
    assert block.user_id == alice.id
    assert block.instance_id == peer.id


def test_blocking_the_local_instance_only_says_it_cannot(app, db_session):
    """The usual message, that its content will be hidden, must not be shown as well."""
    instance, alice, bob = _seed()
    assert instance.id == 1
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    client.post(f'/instance/{instance.id}/block', data={'csrf_token': token})

    with client.session_transaction() as sess:
        flashed = [message for _, message in sess.get('_flashes', [])]
    assert flashed == ['You cannot block the local instance.']
    assert InstanceBlock.query.count() == 0


def test_blocking_over_htmx_answers_with_a_redirect_header(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/instance/{peer.id}/block', data={'csrf_token': token},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == f'/instance/{peer.domain}'


def test_the_block_pair_honours_a_safe_redirect_target(app, db_session):
    """Another site must not be a redirect target."""
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    local = client.post(f'/instance/{peer.id}/block?redirect=/instances',
                        data={'csrf_token': token})
    assert local.headers['Location'] == '/instances'

    away = client.post(f'/instance/{peer.id}/unblock?redirect=https://evil.example/',
                       data={'csrf_token': token})
    assert away.headers['Location'] == '/user/settings/filters'


@pytest.mark.parametrize('path', ['block', 'unblock'])
def test_blocking_an_unknown_instance_is_a_404(app, db_session, path):
    instance, alice, bob = _seed()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    assert client.post(f'/instance/9999/{path}',
                       data={'csrf_token': token}).status_code == 404


def test_the_people_page_of_an_unknown_instance_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()

    assert client.get('/instance/nosuch.example/people').status_code == 404


def test_an_admin_also_loses_people_from_silenced_instances(app, db_session):
    """Admins have a query of their own, which needs the same filter."""
    instance, alice, bob = _seed()
    _make_admin(alice)
    silenced = _instance('silenced.example', silenced=True)
    peer = _instance('peer.example')
    _person(silenced, 'quiet')
    _person(peer, 'loud')
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/all/people')

    names = [u.user_name for u in render.call_args.kwargs['people'].items]
    assert 'quiet' not in names
    assert 'loud' in names


def test_an_admin_asking_for_everyone_gets_no_instance_filter(app, db_session):
    instance, alice, bob = _seed()
    _make_admin(alice)
    peer = _instance('peer.example')
    _person(peer, 'remote')
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/all/people')

    assert render.call_args.kwargs['instance'] is None
    names = [u.user_name for u in render.call_args.kwargs['people'].items]
    assert 'remote' in names and 'alice' in names


def test_the_warning_for_allowed_and_blocked_together_names_blocked(app, db_session):
    """Asking for both is an empty list, with one warning."""
    instance, alice, bob = _seed()
    db.session.add_all([AllowedInstances(domain='news.example'), BannedInstances(domain='sport.example')])
    db.session.commit()

    with patch('app.instance.routes.render_template', return_value='rendered') as render, \
         patch('app.instance.routes.flash') as flashed:
        app.test_client().get('/instances?filters=allowed&filters=blocked')

    assert _domains(render) == []
    assert [str(call.args[0]) for call in flashed.call_args_list] == \
        ['Limiting results to blocked instances disables filters other than search']


def test_a_logged_in_reader_who_is_not_an_admin_takes_the_ordinary_branch(app, db_session):
    instance, alice, bob = _seed()
    peer = _instance('peer.example')
    _person(peer, 'visible')
    _person(peer, 'private', searchable=False)
    client = app.test_client()
    login(client, alice)

    with patch('app.instance.routes.render_template', return_value='rendered') as render:
        client.get('/instance/peer.example/people')

    assert [u.user_name for u in render.call_args.kwargs['people'].items] == ['visible']


def test_adding_people_sends_the_reader_back_where_they_came_from(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.instance.routes.render_template', return_value='rendered'), \
         patch('app.instance.routes.bulk_follow'):
        response = client.post('/instance/add_people',
                               data={'csrf_token': token, 'people': '@alice@example.test'},
                               headers={'Referer': 'https://test.piefed.local/instances'})

    assert response.status_code == 302
    assert response.headers['Location'] == 'https://test.piefed.local/instances'


def test_the_state_filters_cannot_survive_alongside_allowed_or_blocked(app, db_session):
    """Follows the redirect as a browser does. A state filter left in place would be applied to a table without that
    column.
    """
    instance, alice, bob = _seed()
    db.session.add(AllowedInstances(domain='allowed.example'))
    db.session.commit()
    client = app.test_client()

    with patch('app.instance.routes.render_template', return_value='rendered') as render, \
         patch('app.instance.routes.flash'):
        first = client.get('/instances?filters=allowed&filters=trusted')
        assert first.status_code == 302
        assert 'trusted' not in first.headers['Location']

        client.get(first.headers['Location'])

    assert _domains(render) == ['allowed.example']


@pytest.mark.parametrize('ui', ['classic', 'modern'])
def test_the_interesting_people_pages_links_lead_somewhere(app, db_session, ui):
    """No server is named on this page, so its filters lead to people everywhere; a remote person's link names their
    server.
    """
    from bs4 import BeautifulSoup
    from app.models import File, default_config
    from app.storefront import clear_domain_cache
    instance, alice, bob = _seed()
    default_config().default_ui = ui
    avatar = File(file_path='avatar.png')
    db.session.add(avatar)
    db.session.commit()
    clear_domain_cache()
    _person(_instance('peer.example'), 'interesting', post_count=5, post_reply_count=5, reputation=5,
            last_seen=utcnow(), avatar_id=avatar.id)
    client = app.test_client()

    soup = BeautifulSoup(client.get('/instance/people/interesting').get_data(as_text=True), 'html.parser')
    empty = client.get('/instance/people/interesting?q=nobodyatall').get_data(as_text=True)
    empty_there = client.get('/instance/peer.example/people?q=nobodyatall').get_data(as_text=True)
    clear_domain_cache()

    links = [link['href'] for link in soup.find_all('a', href=True)]
    assert bool(soup.find(id='m-modern-css')) is (ui == 'modern')
    assert '/u/interesting@peer.example' in links and '/u/interesting' not in links
    assert '/instance/all/people' in links and '/instance/all/people?filter=galleries' in links
    assert not [link for link in links if link.startswith('/instance//')]
    assert 'No people to show' in empty and 'Perhaps' not in empty
    assert 'Perhaps peer.example does not know about them yet?' in empty_there
