"""app/feed/routes.py: copying a feed, adding a remote feed by its address, and the feed lookup.

feed_copy builds its Feed itself instead of through make_feed, so rules that feed_new and make_feed enforce are tested
here again: who may make an instance feed, the site's NSFW switches, and a name that is taken.

The copy form is posted as multipart, as a browser sends it, with two file parts that may be empty. render_template is
patched where a page or a form would be shown.
"""
import io
import pytest
from unittest.mock import patch

from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import SUBSCRIPTION_MEMBER
from app.models import Community, CommunityMember, Feed, FeedItem, FeedMember, \
    Role, Site, User, role_grant
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    """Sign `client` in as `user`."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts."""
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def _seed():
    """The local instance with its first user, and an ordinary member to own the feeds."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    return instance, owner


def _make_admin(user):
    """Give `user` the built-in Admin role."""
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()


def _feed(user, name='sourcefeed', **kwargs):
    """A local feed of the user's."""
    kwargs.setdefault('public', True)
    feed = Feed(user_id=user.id, title=name, name=name, machine_name=name,
                ap_profile_id=f'https://test.piefed.local/f/{name}',
                ap_public_url=f'https://test.piefed.local/f/{name}',
                instance_id=1, subscriptions_count=1, **kwargs)
    db.session.add(feed)
    db.session.commit()
    return feed


def _copy_payload(app, client, **overrides):
    """The copy form's fields as a multipart body. `overrides` replace them, and None leaves one out."""
    data = {'csrf_token': csrf(app, client), 'title': 'Copied', 'url': 'copiedfeed',
            'description': '', 'communities': 'somecommunity@remote.example',
            'public': 'y'}
    data.update(overrides)
    data = {k: v for k, v in data.items() if v is not None}
    data.setdefault('icon_file', (io.BytesIO(b''), ''))
    data.setdefault('banner_file', (io.BytesIO(b''), ''))
    return data


def _capture_form():
    """A stand-in for render_template, and the dict it fills with the template's name and context."""
    captured = {}

    def fake_render(template, **kwargs):
        captured['template'] = template
        captured.update(kwargs)
        return 'rendered'

    return captured, fake_render


@pytest.mark.parametrize('is_admin', [False, True])
def test_copying_a_feed_lets_only_an_admin_mint_an_instance_feed(app, db_session, is_admin):
    """The browser's box is only disabled, so the server has to clear the flag. The admin is the control: a fix that
    cleared it for everybody would fail.
    """
    instance, owner = _seed()
    source = _feed(owner)
    if is_admin:
        _make_admin(owner)
    assert owner.is_admin() is is_admin

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.post(f'/feed/{source.id}/copy',
                                   data=_copy_payload(app, client, is_instance_feed='y'))

    assert response.status_code == 302
    assert Feed.query.filter_by(name='copiedfeed').one().is_instance_feed is is_admin


@pytest.mark.parametrize('site_nsfw, site_nsfl', [
    (False, False),
    (True, True),
    (True, False),
])
def test_copying_a_feed_honours_the_sites_nsfw_switches(app, db_session,
                                                        site_nsfw, site_nsfl):
    """The two switches are independent: with one off, only that flag is cleared."""
    instance, owner = _seed()
    source = _feed(owner)
    site = db.session.get(Site, 1)
    site.enable_nsfw = site_nsfw
    site.enable_nsfl = site_nsfl
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.post(f'/feed/{source.id}/copy',
                                   data=_copy_payload(app, client, nsfw='y', nsfl='y'))

    assert response.status_code == 302
    made = Feed.query.filter_by(name='copiedfeed').one()
    assert made.nsfw is site_nsfw
    assert made.nsfl is site_nsfl


@pytest.mark.parametrize('site_nsfl, expected_nsfl', [(True, True), (False, False)])
def test_the_copy_form_prefills_nsfl_from_the_nsfl_column(app, db_session, site_nsfl,
                                                          expected_nsfl):
    """The feed's two flags differ, so a mixed-up column shows. With the switch off the field keeps its default, so only
    the case with it on proves where the value came from.
    """
    instance, owner = _seed()
    source = _feed(owner, nsfw=False, nsfl=True)
    site = db.session.get(Site, 1)
    site.enable_nsfw = True
    site.enable_nsfl = site_nsfl
    db.session.commit()
    assert source.nsfw is not source.nsfl

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get(f'/feed/{source.id}/copy')

    assert response.status_code == 200
    assert captured['form'].nsfw.data is False
    assert captured['form'].nsfl.data is expected_nsfl


def test_a_copied_feed_carries_the_same_five_urls_as_a_new_one(app, db_session):
    """Exact strings, because the url is built part by part and one missing part is easy to overlook."""
    instance, owner = _seed()
    source = _feed(owner)
    server = app.config['SERVER_NAME']

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    made = Feed.query.filter_by(name='copiedfeed').one()
    assert made.ap_profile_id == f'https://{server}/f/copiedfeed'
    assert made.ap_public_url == f'https://{server}/f/copiedfeed'
    assert made.ap_followers_url == f'https://{server}/f/copiedfeed/followers'
    assert made.ap_following_url == f'https://{server}/f/copiedfeed/following'
    assert made.ap_outbox_url == f'https://{server}/f/copiedfeed/outbox'
    assert made.ap_domain == server


def test_a_banned_user_cannot_copy_a_feed(app, db_session):
    instance, owner = _seed()
    source = _feed(owner)
    owner.banned = True
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.show_ban_message', return_value='banned') as ban:
            response = client.get(f'/feed/{source.id}/copy')

    assert response.status_code == 200
    assert ban.call_count == 1


def test_copying_a_feed_that_is_not_there_is_a_404(app, db_session):
    instance, owner = _seed()
    with app.test_client() as client:
        login(client, owner)
        response = client.get('/feed/999/copy')
    assert response.status_code == 404


@pytest.mark.parametrize('is_admin, expect_disabled', [(False, True), (True, False)])
def test_the_copy_form_disables_the_instance_feed_box_for_non_admins(
        app, db_session, is_admin, expect_disabled):
    """This only helps the user: the check on the POST is what decides."""
    instance, owner = _seed()
    source = _feed(owner)
    if is_admin:
        _make_admin(owner)

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.feeds_for_form', return_value=[]) as choices:
            client.get(f'/feed/{source.id}/copy')

    assert (captured['form'].is_instance_feed.render_kw == {'disabled': True}) is expect_disabled
    assert choices.call_args.args == (0, owner.id, owner.home_domain())


@pytest.mark.parametrize('public, expected_name', [
    (True, 'privatecopy'),
    (False, 'privatecopy/feedowner'),
])
def test_copying_a_feed_privately_appends_the_owner_exactly_once(app, db_session, public,
                                                                 expected_name):
    """Form validation has already rewritten a private feed's url to '<slug>/<owner>', and the route adds the owner
    after slugifying. The name is also the feed's ActivityPub identity. The public feed is the control.
    """
    instance, owner = _seed()
    source = _feed(owner)
    assert 'feedowner' not in 'privatecopy'

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.post(f'/feed/{source.id}/copy',
                                   data=_copy_payload(app, client, url='privatecopy',
                                                      public='y' if public else None))

    assert response.status_code == 302
    assert Feed.query.filter_by(name=expected_name).count() == 1


@pytest.mark.parametrize('with_parent', [True, False, 'zero'])
def test_copying_a_feed_sets_its_parent_only_when_one_is_given(app, db_session, with_parent):
    """A parent of 0 is the form's "none", and must be stored as None."""
    instance, owner = _seed()
    source = _feed(owner)
    parent = _feed(owner, name='parentfeed')

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.feeds_for_form',
                   return_value=[(parent.id, parent.title), (0, 'none')]), \
                patch('app.feed.routes.render_template', return_value='rendered'):
            given = {True: str(parent.id), 'zero': '0', False: None}[with_parent]
            response = client.post(
                f'/feed/{source.id}/copy',
                data=_copy_payload(app, client, parent_feed_id=given))

    assert response.status_code == 302
    made = Feed.query.filter_by(name='copiedfeed').one()
    if with_parent is True:
        assert made.parent_feed_id == parent.id != made.id
    else:
        assert made.parent_feed_id is None


@pytest.mark.parametrize('saved', [True, False])
def test_copying_a_feed_attaches_an_uploaded_icon_only_when_it_saves(app, db_session, saved):
    """save_icon_file and save_banner_file return None for a file they do not accept."""
    from app.models import File
    instance, owner = _seed()
    source = _feed(owner)
    icon = File(source_url='https://example.test/icon.png')
    banner = File(source_url='https://example.test/banner.png')
    db.session.add_all([icon, banner])
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.save_icon_file',
                      return_value=icon if saved else None) as save_icon, \
                patch('app.feed.routes.save_banner_file',
                      return_value=banner if saved else None) as save_banner:
            response = client.post(f'/feed/{source.id}/copy', data=_copy_payload(
                app, client,
                icon_file=(io.BytesIO(b'icon-bytes'), 'icon.png'),
                banner_file=(io.BytesIO(b'banner-bytes'), 'banner.png')))

    assert response.status_code == 302
    made = Feed.query.filter_by(name='copiedfeed').one()
    assert save_icon.call_count == 1 and save_banner.call_count == 1
    assert save_icon.call_args.kwargs == {'directory': 'feeds'}
    assert (made.icon_id == icon.id) is saved
    assert (made.image_id == banner.id) is saved


def test_copying_a_feed_with_empty_file_parts_saves_nothing(app, db_session):
    """A browser sends both parts whether or not the user picked a file."""
    instance, owner = _seed()
    source = _feed(owner)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.save_icon_file') as save_icon, \
                patch('app.feed.routes.save_banner_file') as save_banner:
            client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    assert save_icon.call_count == 0
    assert save_banner.call_count == 0
    made = Feed.query.filter_by(name='copiedfeed').one()
    assert made.icon_id is None and made.image_id is None


def test_copying_a_feed_brings_its_communities_and_counts_them(app, db_session):
    """Another feed holds a community too, which must not come across."""
    instance, owner = _seed()
    source = _feed(owner)
    bystander = _feed(owner, name='bystanderfeed')
    first = make_community(name='alpha', host='remote.example')
    second = make_community(name='beta', host='remote.example')
    elsewhere = make_community(name='gamma', host='remote.example')
    db.session.add_all([FeedItem(feed_id=source.id, community_id=first.id),
                        FeedItem(feed_id=source.id, community_id=second.id),
                        FeedItem(feed_id=bystander.id, community_id=elsewhere.id)])
    owner.feed_auto_follow = False
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    made = Feed.query.filter_by(name='copiedfeed').one()
    copied = FeedItem.query.filter_by(feed_id=made.id).all()
    assert {item.community_id for item in copied} == {first.id, second.id}
    assert len(copied) == 2
    assert made.num_communities == 2
    assert FeedItem.query.filter_by(feed_id=bystander.id).count() == 1


@pytest.mark.parametrize('auto_follow, already_member, expect_subscribe', [
    (True, False, True),
    (True, True, False),
    (False, False, False),
])
def test_copying_a_feed_subscribes_to_communities_the_user_is_not_in(
        app, db_session, auto_follow, already_member, expect_subscribe):
    """do_subscribe is dispatched to a worker, not run in the request. The community's ap_id differs from its name, to
    show which one is sent.
    """
    instance, owner = _seed()
    source = _feed(owner)
    community = make_community(name='alpha', host='remote.example')
    community.ap_id = 'alpha@remote.example'
    db.session.add(FeedItem(feed_id=source.id, community_id=community.id))
    # Another user's membership of the same community, which must not count as the copier's.
    bystander = make_user(instance, 'someoneelse', local=True)
    db.session.add(CommunityMember(user_id=bystander.id, community_id=community.id))
    if already_member:
        db.session.add(CommunityMember(user_id=owner.id, community_id=community.id))
    owner.feed_auto_follow = auto_follow
    db.session.commit()

    subscribe_target = 'app.community.subscribe.do_subscribe'
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch(subscribe_target) as subscribe:
            client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    assert app.debug is False
    assert subscribe.call_count == 0
    assert subscribe.delay.call_count == (1 if expect_subscribe else 0)
    if expect_subscribe:
        assert subscribe.delay.call_args.args == ('alpha@remote.example', owner.id)
        assert subscribe.delay.call_args.kwargs == {'joined_via_feed': True}


def test_under_debug_copying_a_feed_joins_its_communities_at_once(app, db_session, monkeypatch):
    """A development instance runs no worker, so it joins inline."""
    instance, owner = _seed()
    source = _feed(owner)
    community = make_community(name='alpha', host='remote.example')
    community.ap_id = 'alpha@remote.example'
    db.session.add(FeedItem(feed_id=source.id, community_id=community.id))
    owner.feed_auto_follow = True
    db.session.commit()
    monkeypatch.setattr(app, 'debug', True)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.community.subscribe.do_subscribe') as subscribe:
            client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    assert subscribe.delay.call_count == 0
    subscribe.assert_called_once_with('alpha@remote.example', owner.id, joined_via_feed=True)


def test_copying_a_feed_makes_the_copier_its_owner_and_redirects(app, db_session):
    """is_owner is what stops an owner from unsubscribing. The redirect goes to the owner's list of feeds, as after
    making one.
    """
    instance, owner = _seed()
    source = _feed(owner)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    made = Feed.query.filter_by(name='copiedfeed').one()
    # The title and the url differ here, to show which one the title comes from.
    assert made.title == 'Copied' != made.name
    membership = FeedMember.query.filter_by(feed_id=made.id, user_id=owner.id).one()
    assert membership.is_owner is True
    assert flash_stub.call_count == 1
    with app.test_request_context():
        from flask import url_for
        assert response.headers['Location'] == url_for('user.user_myfeeds', actor=owner.link())


def test_the_copy_form_prefills_every_field_from_the_source_feed(app, db_session):
    """Every field has a value of its own, so an assignment from the wrong column shows."""
    instance, owner = _seed()
    source = _feed(owner, nsfw=True, nsfl=False, public=False)
    source.title = 'A distinctive title'
    source.description = 'A distinctive description'
    source.show_posts_in_children = True
    source.is_instance_feed = True
    site = db.session.get(Site, 1)
    site.enable_nsfw = site.enable_nsfl = True
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.feed_communities_for_edit',
                      return_value='!a@b') as communities:
            client.get(f'/feed/{source.id}/copy')

    form = captured['form']
    assert form.title.data == 'A distinctive title'
    assert form.url.data == 'sourcefeed'
    assert form.description.data == 'A distinctive description'
    assert form.communities.data == '!a@b'
    assert communities.call_args.args == (source.id,)
    assert form.show_child_posts.data is True
    assert form.public.data is False
    assert form.is_instance_feed.data is True
    assert form.nsfw.data is True and form.nsfl.data is False


@pytest.mark.parametrize('site_nsfw', [True, False])
def test_the_copy_form_disables_the_nsfw_box_the_site_forbids(app, db_session, site_nsfw):
    instance, owner = _seed()
    source = _feed(owner)
    site = db.session.get(Site, 1)
    site.enable_nsfw = site_nsfw
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            client.get(f'/feed/{source.id}/copy')

    assert (captured['form'].nsfw.render_kw == {'disabled': True}) is not site_nsfw


def _remote_feed(name='remotefeed', domain='remote.example', banned=False):
    """A feed of another server, with its instance."""
    remote_instance = make_instance(domain, software='piefed')
    feed = Feed(title=name, name=name, machine_name=name, instance_id=remote_instance.id,
                public=True, banned=banned, ap_id=f'{name}@{domain}',
                ap_profile_id=f'https://{domain}/f/{name}',
                ap_public_url=f'https://{domain}/f/{name}')
    db.session.add(feed)
    db.session.commit()
    return feed


@pytest.mark.parametrize('address, expected_lookup', [
    ('~remotefeed@remote.example', '~remotefeed@remote.example'),
    ('remotefeed@remote.example', '~remotefeed@remote.example'),
    ('https://remote.example/f/remotefeed', '~remotefeed@remote.example'),
    # Mixed case: the lookup is made in lower case.
    ('~RemoteFeed@Remote.Example', '~remotefeed@remote.example'),
])
def test_searching_for_a_remote_feed_normalises_every_address_shape(app, db_session,
                                                                    address,
                                                                    expected_lookup):
    """The shapes differ only in what search_for_feed is handed."""
    instance, owner = _seed()
    found = _remote_feed()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.search_for_feed', return_value=found) as search:
            response = client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': address})

    assert response.status_code == 200
    assert search.call_args.args == (expected_lookup,)
    assert captured['new_feed'] is found


def test_a_tilde_address_without_a_host_is_not_a_search(app, db_session):
    """Without an '@' it names no server."""
    instance, owner = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed') as search, \
                patch('app.feed.routes.flash') as flash_stub:
            client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': '~remotefeed'})

    assert search.call_count == 0
    assert flash_stub.call_count == 2


def test_searching_for_a_person_does_nothing_yet(app, db_session):
    """An @person@host address is recognised and ignored: there is no search for people here."""
    instance, owner = _seed()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.search_for_feed') as search, \
                patch('app.feed.routes.flash') as flash_stub:
            client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': '@someone@remote.example'})

    assert search.call_count == 0
    assert captured['new_feed'] is None
    assert flash_stub.call_count == 1


def test_an_unrecognised_address_gets_the_format_help(app, db_session):
    """Two messages: the format help, and that nothing was found."""
    instance, owner = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed') as search, \
                patch('app.feed.routes.flash') as flash_stub:
            client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': 'justsomewords'})

    assert search.call_count == 0
    assert flash_stub.call_count == 2


@pytest.mark.parametrize('message, expected', [
    ('remote.example is blocked.', 'Sorry, that instance is blocked'),
    ('the remote server exploded', "Couldn't reach that server, try again later."),
])
def test_a_failed_search_flashes_one_message_saying_why(app, db_session, message, expected):
    """A blocked server and one that could not be reached each get their own message, and neither also says that the
    feed was not found.
    """
    instance, owner = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed', side_effect=Exception(message)), \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': '~remotefeed@remote.example'})

    assert response.status_code == 200
    assert flash_stub.call_count == 1
    assert expected in str(flash_stub.call_args.args[0])


@pytest.mark.parametrize('enable_nsfw', [True, False])
def test_the_not_found_message_mentions_nsfw_only_when_the_site_blocks_it(app, db_session,
                                                                          enable_nsfw):
    """An NSFW feed is not shown to a site with NSFW off, so there the message says so."""
    instance, owner = _seed()
    site = db.session.get(Site, 1)
    site.enable_nsfw = enable_nsfw
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed', return_value=None), \
                patch('app.feed.routes.flash') as flash_stub:
            client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': '~remotefeed@remote.example'})

    message = str(flash_stub.call_args.args[0])
    assert ('nsfw' in message.lower()) is not enable_nsfw


def test_finding_a_feed_busts_its_membership_cache_and_reports_subscription(app, db_session):
    """The cache is checked by the call, because tests run with a cache that keeps nothing."""
    from app.utils import feed_membership as feed_membership_fn
    instance, owner = _seed()
    found = _remote_feed()
    db.session.add(FeedMember(feed_id=found.id, user_id=owner.id))
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.search_for_feed', return_value=found), \
                patch('app.feed.routes.cache.delete_memoized') as bust:
            client.post('/feed/add_remote', data={
                'csrf_token': csrf(app, client), 'address': '~remotefeed@remote.example'})

    # Not an exact list: something else in the request clears another entry.
    assert feed_membership_fn in [call.args[0] for call in bust.call_args_list]
    assert captured['subscribed'] is True


def test_the_add_remote_page_renders_for_a_get_with_nothing_found(app, db_session):
    """feed_membership answers False for no feed, and the page compares that with a number."""
    from app.utils import feed_membership as feed_membership_fn
    instance, owner = _seed()
    assert feed_membership_fn(owner, None) is False
    assert (feed_membership_fn(owner, None) >= SUBSCRIPTION_MEMBER) is False

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/feed/add_remote')

    assert response.status_code == 200
    assert captured['new_feed'] is None
    assert captured['subscribed'] is False


def test_a_banned_user_cannot_search_for_remote_feeds(app, db_session):
    instance, owner = _seed()
    owner.banned = True
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.show_ban_message', return_value='banned') as ban:
            response = client.get('/feed/add_remote')

    assert response.status_code == 200
    assert ban.call_count == 1


def test_looking_up_a_local_feed_redirects_to_it(app, db_session):
    instance, owner = _seed()
    server = app.config['SERVER_NAME']

    with app.test_client() as client:
        response = client.get(f'/feed/lookup/localfeed/{server}')

    assert response.status_code == 302
    assert response.headers['Location'] == '/f/localfeed'


def test_looking_up_a_known_remote_feed_redirects_to_it(app, db_session):
    """The request is in mixed case and the row in lower case. A miss would send a search."""
    instance, owner = _seed()
    _remote_feed()

    with app.test_client() as client:
        with patch('app.feed.routes.search_for_feed') as search:
            response = client.get('/feed/lookup/RemoteFeed/Remote.Example')

    assert search.call_count == 0
    assert response.status_code == 302
    assert response.headers['Location'] == '/f/remotefeed@remote.example'


def test_looking_up_an_unknown_feed_anonymously_asks_for_a_login(app, db_session):
    """A search costs a request to another server, so it is only for members."""
    _seed()

    with app.test_client() as client:
        with patch('app.feed.routes.search_for_feed') as search, \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.get('/feed/lookup/unknown/remote.example')

    assert search.call_count == 0
    assert flash_stub.call_count == 1
    assert response.status_code == 302


@pytest.mark.parametrize('enable_nsfw', [True, False])
def test_looking_up_an_unknown_feed_while_logged_in_searches_for_it(app, db_session,
                                                                    enable_nsfw):
    instance, owner = _seed()
    site = db.session.get(Site, 1)
    site.enable_nsfw = enable_nsfw
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.search_for_feed', return_value=None) as search, \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.get('/feed/lookup/unknown/remote.example')

    assert response.status_code == 200
    assert search.call_args.args == ('~unknown@remote.example',)
    assert captured['new_feed'] is None
    assert captured['subscribed'] is False
    message = str(flash_stub.call_args.args[0])
    assert ('nsfw' in message.lower()) is not enable_nsfw


@pytest.mark.parametrize('banned', [True, False])
def test_looking_up_a_feed_warns_when_it_is_banned_here(app, db_session, banned):
    """The page is still shown, with a warning."""
    instance, owner = _seed()
    # _remote_feed also makes its instance, whose domain is unique, so it can be called only once for a domain.
    fresh = _remote_feed(name='newlyfound', banned=banned)

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.search_for_feed', return_value=fresh), \
                patch('app.feed.routes.flash') as flash_stub:
            client.get('/feed/lookup/unknown/remote.example')

    assert captured['new_feed'] is fresh
    assert flash_stub.call_count == (1 if banned else 0)


def test_looking_up_a_blocked_instance_says_so(app, db_session):
    """The same single message as when adding a remote feed."""
    instance, owner = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed',
                      side_effect=Exception('remote.example is blocked.')), \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.get('/feed/lookup/unknown/remote.example')

    assert response.status_code == 200
    assert flash_stub.call_count == 1
    assert 'blocked' in str(flash_stub.call_args.args[0])


def test_a_lookup_search_that_fails_for_another_reason_says_the_server_was_unreachable(app, db_session):
    """The user is told the server could not be reached, not that the feed does not exist, and the failure is logged."""
    instance, owner = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.search_for_feed',
                      side_effect=Exception('the remote server exploded')), \
                patch('app.feed.routes.flash') as flash_stub, \
                patch.object(app.logger, 'warning') as logged:
            response = client.get('/feed/lookup/unknown/remote.example')

    assert response.status_code == 200
    assert flash_stub.call_count == 1
    assert str(flash_stub.call_args.args[0]) == "Couldn't reach that server, try again later."
    assert 'the remote server exploded' in logged.call_args.args[0]


def test_copying_a_feed_to_a_url_that_is_taken_is_refused_before_the_insert(app, db_session):
    """A feed's name is unique, so without a check in the route a taken one is an IntegrityError at the commit. The
    form's own check is bypassed here to reach the route's.
    """
    instance, owner = _seed()
    source = _feed(owner)
    _feed(owner, name='copiedfeed')

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.AddCopyFeedForm.validate',
                   new=lambda self, extra_validators=None: True), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client))

    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/feed/{source.id}/copy')
    assert 'A Feed with this url already exists.' in str(flash_stub.call_args)
    assert Feed.query.filter_by(name='copiedfeed').count() == 1


def _a_png():
    """A small PNG, as a file to upload."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 20, 30)).save(buffer, format='PNG')
    buffer.seek(0)
    return buffer


@pytest.mark.parametrize('uploads', ['icon and banner', 'banner'])
@pytest.mark.parametrize('storage', ['local', 's3'])
def test_an_icon_stored_before_its_banner_is_refused_is_removed(app, db_session, monkeypatch, request, storage,
                                                                uploads):
    """save_banner_file answers a banner it refuses with a 400, after the icon was stored. No feed will ever refer to
    that icon, so every size of it is deleted again.
    """
    import glob

    import boto3

    instance, owner = _seed()
    source = _feed(owner)
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        for key, value in (('S3_ACCESS_KEY', 'test-key'), ('S3_ACCESS_SECRET', 'test-secret'),
                           ('S3_ENDPOINT', 'https://s3.amazonaws.com'), ('S3_REGION', 'us-east-1'),
                           ('S3_BUCKET', bucket), ('S3_PUBLIC_URL', 'cdn.example.test')):
            monkeypatch.setitem(app.config, key, value)
    names = iter(['storediconfile', 'refusedbanner0'] if uploads == 'icon and banner' else ['refusedbanner0'])
    monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')
    files = {'banner_file': (io.BytesIO(b'not an image at all'), 'banner.png')}
    if uploads == 'icon and banner':
        files['icon_file'] = (_a_png(), 'icon.png')

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.post(f'/feed/{source.id}/copy', data=_copy_payload(app, client, **files))

    assert response.status_code == 400
    assert Feed.query.filter_by(name='copiedfeed').count() == 0
    for name in ('storediconfile0', 'refusedbanner00'):
        assert glob.glob(f'app/static/media/feeds/{name[0:2]}/{name[2:4]}/{name}*') == []
        assert glob.glob(f'app/static/tmp/{name}*') == []
    if storage == 's3':
        assert boto3.client('s3', region_name='us-east-1').list_objects_v2(Bucket=bucket).get('Contents', []) == []
