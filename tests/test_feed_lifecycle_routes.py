"""app/feed/routes.py: making, editing and deleting a feed, its notifications, and leaving it. Where deleting,
joining and leaving send the user back to is tested in tests/test_redirect_back.py.

The test config turns CSRF off for forms, so the form pages, which use the form's token, cannot be rendered. A GET that
shows a form is tested with render_template patched, on the form it was handed. A real community address would make
form_communities_to_ids search for it over the network, so that is patched too.
"""
import pytest
from unittest.mock import patch

from flask import render_template, session
from flask_login import login_user
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Community, CommunityMember, Feed, FeedItem, FeedJoinRequest, \
    FeedMember, NotificationSubscription, Site, Topic, User
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    """Sign `client` in as `user`."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts.

    app.utils.login_required checks the token of every POST itself, whatever the config says about forms.
    """
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def _seed():
    """The instance, an owner and a stranger. The first user is an admin whatever their roles, so someone else takes id
    1.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    stranger = make_user(instance, 'stranger', local=True)
    return instance, owner, stranger


def _feed(user, name='lifecyclefeed', **kwargs):
    """A local feed of the user's."""
    kwargs.setdefault('public', True)
    kwargs.setdefault('subscriptions_count', 1)
    feed = Feed(user_id=user.id, title=name, name=name, machine_name=name,
                ap_profile_id=f'https://test.piefed.local/f/{name}',
                ap_public_url=f'https://test.piefed.local/f/{name}',
                instance_id=1, **kwargs)
    db.session.add(feed)
    db.session.commit()
    return feed


def _capture_form():
    """A render_template stand-in that keeps the form it was handed."""
    captured = {}

    def fake_render(template, **kwargs):
        captured['template'] = template
        captured['form'] = kwargs.get('form')
        return 'rendered'

    return captured, fake_render


@pytest.mark.parametrize('site_nsfl', [True, False])
def test_edit_form_prefills_nsfl_from_the_nsfl_column(app, db_session, site_nsfl):
    """The feed's two flags differ, so a mixed-up column shows. A mark already set is ticked whatever the site's switch
    says: an empty box would clear it on the next save.
    """
    instance, owner, stranger = _seed()
    feed = _feed(owner, nsfw=False, nsfl=True)
    assert feed.nsfw is not feed.nsfl
    site = db.session.get(Site, 1)
    site.enable_nsfw = True
    site.enable_nsfl = site_nsfl
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get(f'/feed/{feed.id}/edit')

    assert response.status_code == 200
    form = captured['form']
    assert form.nsfw.data is False
    assert form.nsfl.data is True


def _create_payload(app, client, **overrides):
    """The create form's fields, with `overrides`; None leaves one out."""
    data = {'csrf_token': csrf(app, client), 'title': 'A feed', 'url': 'afeed',
            'description': '', 'communities': 'somecommunity@remote.example',
            'public': 'y'}
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


@pytest.mark.parametrize('site_nsfw, site_nsfl', [
    (False, False),
    (True, True),
    (True, False),
])
def test_creating_a_feed_honours_the_sites_nsfw_switches(app, db_session,
                                                         site_nsfw, site_nsfl):
    """The browser's boxes are only disabled, so the server has to clear the flags. The switches are independent: with
    one off, only that flag is cleared.
    """
    instance, owner, stranger = _seed()
    site = db.session.get(Site, 1)
    site.enable_nsfw = site_nsfw
    site.enable_nsfl = site_nsfl
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            response = client.post('/feed/new', data=_create_payload(
                app, client, url='spicy', nsfw='y', nsfl='y'))

    assert response.status_code == 302
    made = Feed.query.filter_by(name='spicy').one()
    assert made.nsfw is site_nsfw
    assert made.nsfl is site_nsfl


def test_creating_a_feed_from_a_missing_topic_is_a_404(app, db_session):
    """A link with the topic's id may be opened after the topic was deleted."""
    instance, owner, stranger = _seed()
    assert db.session.get(Topic, 999) is None

    with app.test_client() as client:
        login(client, owner)
        response = client.get('/feed/new?topic_id=999')

    assert response.status_code == 404


def _subscribed_feed_with_community(owner, member, joined_via_feed=True,
                                    subscriptions_count=5, bystanders=True):
    """A feed the member subscribes to, with one remote community that the member joined through it. Remote, because
    leaving such a community has to tell its server.
    """
    feed = _feed(owner, name='subscribedfeed')
    # Feed and Community have separate id sequences. Without these the feed and the community would both get id 1, and a
    # mix-up of the two would not show.
    make_community(name='iddecoy1', host='remote.example')
    make_community(name='iddecoy2', host='remote.example')
    remote_instance = make_instance('remote.example', software='lemmy')
    community = Community(name='inthefeed', title='In the feed',
                          instance_id=remote_instance.id,
                          ap_profile_id='https://remote.example/c/inthefeed',
                          ap_public_url='https://remote.example/c/inthefeed',
                          ap_inbox_url='https://remote.example/c/inthefeed/inbox',
                          ap_id='inthefeed@remote.example',
                          subscriptions_count=subscriptions_count)
    db.session.add(community)
    db.session.commit()
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    db.session.add(FeedMember(feed_id=feed.id, user_id=member.id))
    db.session.add(CommunityMember(user_id=member.id, community_id=community.id,
                                   joined_via_feed=joined_via_feed))
    if bystanders:
        # Another feed the member subscribes to, which must be left alone, and a community in this feed that the member
        # never joined, for which there is no membership to read.
        other = _feed(owner, name='anotherfeed')
        db.session.add(FeedMember(feed_id=other.id, user_id=member.id))
        never_joined = make_community(name='neverjoined', host='remote.example')
        db.session.add(FeedItem(feed_id=feed.id, community_id=never_joined.id))
    feed.subscriptions_count = 2
    member.feed_auto_leave = True
    db.session.commit()
    assert community.id != feed.id  # the tests below tell the two apart by id
    return feed, community


def test_unsubscribing_by_get_is_refused(app, db_session):
    """login_required checks the token only on a POST, so a GET that changed anything could be triggered by any page."""
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)

    with app.test_client() as client:
        login(client, member)
        assert client.get(f'/feed/{feed.name}/unsubscribe').status_code == 405
        assert client.post(f'/feed/{feed.name}/unsubscribe').status_code == 400

    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 1


def test_subscribing_by_get_is_refused(app, db_session):
    """The same for joining a feed."""
    instance, owner, member = _seed()
    feed = _feed(owner, name='joinable')
    member.feed_auto_follow = False
    db.session.commit()

    with app.test_client() as client:
        login(client, member)
        assert client.get(f'/feed/{feed.name}/subscribe').status_code == 405
        assert client.post(f'/feed/{feed.name}/subscribe').status_code == 400

    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0


def test_every_feed_subscribe_control_is_a_form_carrying_the_token():
    """In the source of every template, as no one page shows them all: each address that joins or leaves a feed is the
    action of a POST form, and the token is the first thing in that form."""
    import pathlib
    import re
    templates = pathlib.Path(__file__).resolve().parent.parent / 'app' / 'templates'
    address = re.compile(r"/feed/\{\{[^}]*\}\}/(?:un)?subscribe|url_for\('feed\.(?:subscribe|feed_unsubscribe)'")
    form = re.compile(r'<form method="post" action="(?:\{\{ )?(?:' + address.pattern + r')[^>]*>\s*'
                      r'<input type="hidden" name="csrf_token" value="\{\{ csrf_token\(\) \}\}"')
    holders = set()
    for path in templates.rglob('*.html'):
        html = path.read_text()
        controls = len(address.findall(html))
        assert len(form.findall(html)) == controls, path
        if controls:
            holders.add(path.name)
    assert holders >= {'add_remote.html', 'lookup_remote.html', 'public_feeds.html', '_feed_table_row.html',
                       'show_feed.html', '_feed_nav.html'}


def test_every_feed_unsubscribe_control_is_a_form_carrying_the_token():
    import pathlib
    templates = pathlib.Path(__file__).resolve().parent.parent / 'app' / 'templates' / 'feed'
    for name in ('add_remote.html', 'lookup_remote.html', 'public_feeds.html',
                 '_feed_table_row.html', 'show_feed.html', '_feed_nav.html'):
        html = (templates / name).read_text()
        assert 'href="/feed/{{ new_feed.link() }}/unsubscribe"' not in html
        assert 'href="/feed/{{ feed.link() }}/unsubscribe"' not in html
        assert "href=\"{{ url_for('feed.feed_unsubscribe'" not in html
        assert 'unsubscribe' in html and 'name="csrf_token"' in html, name


def test_unsubscribing_leaves_each_community_through_the_shared_function(app, db_session):
    """leave_community tells the remote community and corrects its count, which deleting the membership here would not.
    It is dispatched, so the test checks the call.
    """
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community') as leave:
            response = client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert leave.call_count == 1
    assert leave.call_args.kwargs['community_id'] == community.id != feed.id
    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0
    # The member's other subscription survives.
    assert FeedMember.query.filter_by(user_id=member.id).count() == 1
    # The feed's own counter goes down, from the 2 the helper stored.
    assert db.session.get(Feed, feed.id).subscriptions_count == 1


def test_unsubscribing_never_drives_the_feeds_counter_negative(app, db_session):
    """The counter can have drifted from the real number of members."""
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)
    feed.subscriptions_count = 0
    db.session.commit()

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community'):
            client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0
    assert db.session.get(Feed, feed.id).subscriptions_count == 0


@pytest.mark.parametrize('banned', [True, None])
def test_a_member_can_unsubscribe_from_a_banned_feed(app, db_session, banned):
    """A banned feed is gone from every page, but its member can still leave it. The column is nullable, and NULL means
    not banned.
    """
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)
    feed.banned = banned
    db.session.commit()

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community'):
            response = client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0


def test_unsubscribing_leaves_alone_a_community_the_user_joined_themselves(app, db_session):
    """The control for the test above: joined_via_feed is what decides."""
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member,
                                                      joined_via_feed=False)

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community') as leave:
            client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert leave.call_count == 0
    assert CommunityMember.query.filter_by(user_id=member.id,
                                           community_id=community.id).count() == 1


def test_unsubscribing_with_auto_leave_off_keeps_every_community(app, db_session):
    """The member joined this community through the feed, so only the preference keeps them in it."""
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)
    member.feed_auto_leave = False
    db.session.commit()

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community') as leave:
            client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert leave.call_count == 0
    assert CommunityMember.query.filter_by(user_id=member.id,
                                           community_id=community.id).count() == 1


def test_unsubscribing_busts_the_three_memoized_entries(app, db_session):
    """Tests run with a cache that keeps nothing, so the calls are checked, by their first argument."""
    from app.utils import feed_membership, joined_communities, menu_subscribed_feeds
    instance, owner, member = _seed()
    feed, community = _subscribed_feed_with_community(owner, member)

    with app.test_client() as client:
        login(client, member)
        with patch('app.shared.community.leave_community'), \
                patch('app.feed.routes.cache.delete_memoized') as bust:
            client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    busted = [call.args[0] for call in bust.call_args_list]
    assert feed_membership in busted
    assert menu_subscribed_feeds in busted
    assert joined_communities in busted


def test_a_banned_user_cannot_reach_the_create_form(app, db_session):
    instance, owner, stranger = _seed()
    owner.banned = True
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.show_ban_message', return_value='banned') as ban, \
                patch('app.feed.routes.render_template') as render:
            response = client.get('/feed/new')

    assert response.status_code == 200
    assert ban.call_count == 1
    assert render.call_count == 0


def test_a_banned_user_cannot_reach_the_edit_form(app, db_session):
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    owner.banned = True
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.show_ban_message', return_value='banned') as ban:
            response = client.get(f'/feed/{feed.id}/edit')

    assert response.status_code == 200
    assert ban.call_count == 1


@pytest.mark.parametrize('is_admin, expect_disabled', [(False, True), (True, False)])
def test_the_create_form_disables_the_instance_feed_box_for_non_admins(
        app, db_session, is_admin, expect_disabled):
    """This only helps the user: the server's own check is in make_feed. The 0 given to feeds_for_form means a new feed;
    the edit form passes the feed's id.
    """
    instance, owner, stranger = _seed()
    if is_admin:
        from app.models import Role, role_grant
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=owner.id, role_id=role.id))
        db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.feeds_for_form', return_value=[]) as choices:
            client.get('/feed/new')

    form = captured['form']
    assert (form.is_instance_feed.render_kw == {'disabled': True}) is expect_disabled
    assert choices.call_args.args == (0, owner.id, owner.home_domain())


@pytest.mark.parametrize('site_nsfw, site_nsfl', [(False, False), (True, True)])
def test_the_create_form_disables_the_nsfw_boxes_the_site_forbids(app, db_session,
                                                                  site_nsfw, site_nsfl):
    """The browser's half of the rule tested on the POST above."""
    instance, owner, stranger = _seed()
    site = db.session.get(Site, 1)
    site.enable_nsfw = site_nsfw
    site.enable_nsfl = site_nsfl
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            client.get('/feed/new')

    form = captured['form']
    assert (form.nsfw.render_kw == {'disabled': True}) is not site_nsfw
    assert (form.nsfl.render_kw == {'disabled': True}) is not site_nsfl


def test_creating_a_private_feed_appends_the_owner_to_its_url(app, db_session):
    """The suffix keeps two users' private feeds from colliding on the unique name."""
    instance, owner, stranger = _seed()
    assert 'feedowner' not in 'secretfeed'

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()):
            response = client.post('/feed/new', data=_create_payload(
                app, client, url='secretfeed', public=None))

    assert response.status_code == 302
    assert Feed.query.filter_by(name='secretfeed/feedowner').count() == 1


def test_creating_a_feed_redirects_to_the_owners_feed_list(app, db_session):
    instance, owner, stranger = _seed()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.feed.routes.flash') as flash_stub:
            response = client.post('/feed/new', data=_create_payload(app, client))

    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/u/{owner.user_name}/myfeeds')
    assert flash_stub.call_count == 1


def test_creating_a_feed_from_a_topic_prefills_the_form(app, db_session):
    """Two communities, because one shows neither the separator nor that each '!' is removed."""
    instance, owner, stranger = _seed()
    topic = Topic(name='Gardening', machine_name='gardening', num_communities=2)
    db.session.add(topic)
    db.session.commit()
    first = make_community(name='seeds', host='remote.example')
    second = make_community(name='soil', host='remote.example')
    first.topic_id = topic.id
    second.topic_id = topic.id
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get(f'/feed/new?topic_id={topic.id}')

    assert response.status_code == 200
    form = captured['form']
    assert form.title.data == 'Gardening'
    assert form.url.data == 'gardening'
    assert set(form.communities.data.split('\n')) == {
        first.lemmy_link().replace('!', ''), second.lemmy_link().replace('!', '')}
    assert '!' not in form.communities.data


def test_editing_someone_elses_feed_is_a_404(app, db_session):
    instance, owner, stranger = _seed()
    feed = _feed(owner)

    with app.test_client() as client:
        login(client, stranger)
        response = client.get(f'/feed/{feed.id}/edit')

    assert response.status_code == 404


def _admin(user):
    """Give `user` the built-in Admin role."""
    from app.models import Role, role_grant
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    assert user.is_admin()


def test_an_admin_may_edit_someone_elses_public_feed_on_the_web(app, db_session):
    """Making the feed private gives it its owner's name as a suffix, not the editor's."""
    instance, owner, stranger = _seed()
    _admin(stranger)
    feed = _feed(owner, name='lifecyclefeed', public=True)

    with app.test_client() as client:
        login(client, stranger)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            assert client.get(f'/feed/{feed.id}/edit').status_code == 200
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client, title='Admin edit',
                                                      url='lifecyclefeed', public=None))

    assert response.status_code == 302
    edited = db.session.get(Feed, feed.id)
    assert edited.title == 'Admin edit'
    assert edited.name == 'lifecyclefeed/feedowner'


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_an_admin_may_not_edit_someone_elses_private_feed_on_the_web(app, db_session, method):
    """A private feed is its owner's alone, admins included, as in the API."""
    instance, owner, stranger = _seed()
    _admin(stranger)
    feed = _feed(owner, name='lifecyclefeed/feedowner', public=False)

    with app.test_client() as client:
        login(client, stranger)
        data = _edit_payload(app, client, title='Admin edit', url='lifecyclefeed/feedowner', public=None) \
            if method == 'POST' else None
        response = client.open(f'/feed/{feed.id}/edit', method=method, data=data)

    assert response.status_code == 404
    db.session.expire_all()
    assert db.session.get(Feed, feed.id).title == 'lifecyclefeed/feedowner'


def test_editing_a_feed_that_is_not_there_is_a_404(app, db_session):
    instance, owner, stranger = _seed()
    with app.test_client() as client:
        login(client, owner)
        response = client.get('/feed/999/edit')
    assert response.status_code == 404


@pytest.mark.parametrize('subscriptions_count, expect_disabled', [(2, True), (1, False)])
def test_the_edit_form_disables_the_url_box_once_a_feed_has_subscribers(
        app, db_session, subscriptions_count, expect_disabled):
    """The browser's half of the rule; test_a_crafted_post_cannot_rename_a_feed_with_subscribers has the server's."""
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    feed.subscriptions_count = subscriptions_count
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            client.get(f'/feed/{feed.id}/edit')

    form = captured['form']
    assert (form.url.render_kw == {'disabled': True}) is expect_disabled


def test_the_edit_form_prefills_every_field_from_the_feed(app, db_session):
    """Every field has a value of its own, so an assignment from the wrong column shows."""
    instance, owner, stranger = _seed()
    feed = _feed(owner, nsfw=True, nsfl=False)
    parent = _feed(owner, name='parentfeed')
    feed.title = 'A distinctive title'
    feed.description = 'A distinctive description'
    feed.show_posts_in_children = True
    feed.parent_feed_id = parent.id
    feed.public = False
    feed.is_instance_feed = True
    site = db.session.get(Site, 1)
    site.enable_nsfw = site.enable_nsfl = True
    db.session.commit()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.feed_communities_for_edit',
                      return_value='!a@b') as communities:
            client.get(f'/feed/{feed.id}/edit')

    form = captured['form']
    assert form.title.data == 'A distinctive title'
    assert form.url.data == 'lifecyclefeed'
    assert form.description.data == 'A distinctive description'
    assert form.communities.data == '!a@b'
    assert communities.call_args.args == (feed.id,)
    assert form.show_child_posts.data is True
    assert form.parent_feed_id.data == parent.id != feed.id
    assert form.public.data is False
    assert form.is_instance_feed.data is True
    assert form.nsfw.data is True and form.nsfl.data is False


def _edit_payload(app, client, **overrides):
    """The edit form's fields, with `overrides`; None leaves one out."""
    data = {'csrf_token': csrf(app, client), 'title': 'Edited', 'url': 'lifecyclefeed',
            'description': '', 'communities': 'somecommunity@remote.example',
            'public': 'y'}
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


@pytest.mark.parametrize('new_url, referer, expected_location', [
    ('renamedfeed', 'https://test.piefed.local/f/lifecyclefeed', '/f/renamedfeed'),
    ('renamedfeed', 'https://test.piefed.local/elsewhere',
     'https://test.piefed.local/elsewhere'),
    ('lifecyclefeed', 'https://test.piefed.local/elsewhere',
     'https://test.piefed.local/elsewhere'),
    ('lifecyclefeed', 'https://test.piefed.local/f/lifecyclefeed',
     'https://test.piefed.local/f/lifecyclefeed'),
])
def test_saving_an_edit_redirects_by_whether_the_url_changed(app, db_session, new_url,
                                                             referer, expected_location):
    """Only a rename whose referrer is the feed's old page cannot go back, because that page is gone. In the last case
    the referrer is the feed's page too, but nothing was renamed, which shows that the route tells the two apart.
    """
    instance, owner, stranger = _seed()
    feed = _feed(owner)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client, url=new_url),
                                   headers={'Referer': referer})

    assert response.status_code == 302
    assert response.headers['Location'] == expected_location
    assert db.session.get(Feed, feed.id).name == new_url


def test_renaming_a_feed_on_the_web_moves_its_activitypub_urls(app, db_session):
    """edit_feed rewrites the actor's urls only when it sees the rename itself, so the route must not change the name
    first.
    """
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    assert feed.is_local()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client, url='renamedfeed'),
                                   headers={'Referer': 'https://test.piefed.local/f/lifecyclefeed'})

    assert response.headers['Location'] == '/f/renamedfeed'
    edited = db.session.get(Feed, feed.id)
    assert (edited.name, edited.machine_name) == ('renamedfeed', 'renamedfeed')
    assert edited.ap_profile_id == 'https://test.piefed.local/f/renamedfeed'
    assert edited.ap_outbox_url == 'https://test.piefed.local/f/renamedfeed/outbox'


def test_a_crafted_post_cannot_rename_a_feed_with_subscribers(app, db_session):
    """The url box is disabled once a feed has subscribers, but that alone would not stop a POST made by hand."""
    instance, owner, stranger = _seed()
    feed = _feed(owner, subscriptions_count=2)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client, url='renamedfeed'))

    assert response.status_code == 400
    edited = db.session.get(Feed, feed.id)
    assert edited.name == 'lifecyclefeed'
    assert edited.ap_profile_id == 'https://test.piefed.local/f/lifecyclefeed'


@pytest.mark.parametrize('is_instance_feed', [True, False])
def test_deleting_an_instance_feed_busts_the_instance_menu(app, db_session,
                                                           is_instance_feed):
    """The route reads is_instance_feed after the feed has been deleted and committed. That works because the attribute
    was already loaded.
    """
    instance, owner, stranger = _seed()
    feed = _feed(owner, is_instance_feed=is_instance_feed)
    from app.utils import menu_instance_feeds

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.cache.delete_memoized') as bust:
            response = client.post(f'/feed/{feed.id}/delete',
                                   data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert db.session.get(Feed, feed.id) is None
    busted = [call.args[0] for call in bust.call_args_list]
    assert (menu_instance_feeds in busted) is is_instance_feed


def test_the_notification_toggle_creates_then_removes_a_subscription(app, db_session):
    """Both ways in one test, because the second starts from the result of the first. Another user's subscription to the
    same feed must survive.
    """
    from app.constants import NOTIF_FEED
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    db.session.add(NotificationSubscription(name=feed.name, user_id=stranger.id,
                                            entity_id=feed.id, type=NOTIF_FEED))
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        token = csrf(app, client)
        with patch('app.feed.routes.render_template', return_value='toggled'):
            first = client.post(f'/feed/{feed.id}/notification', data={'csrf_token': token})
            created = NotificationSubscription.query.filter_by(
                user_id=owner.id, entity_id=feed.id, type=NOTIF_FEED).one()
            assert created.name == feed.name
            second = client.post(f'/feed/{feed.id}/notification', data={'csrf_token': token})

    assert first.status_code == 200 and second.status_code == 200
    assert NotificationSubscription.query.filter_by(
        user_id=owner.id, entity_id=feed.id, type=NOTIF_FEED).count() == 0
    assert NotificationSubscription.query.filter_by(
        user_id=stranger.id, entity_id=feed.id, type=NOTIF_FEED).count() == 1


def test_the_notification_toggle_404s_on_a_feed_that_is_not_there(app, db_session):
    instance, owner, stranger = _seed()
    with app.test_client() as client:
        login(client, owner)
        response = client.post('/feed/999/notification', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 404


def test_the_notification_toggle_by_get_or_without_a_token_is_refused(app, db_session):
    """login_required checks the token only on a POST, so a GET that changed anything could be triggered by any page."""
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    with app.test_client() as client:
        login(client, owner)
        assert client.get(f'/feed/{feed.id}/notification').status_code == 405
        assert client.post(f'/feed/{feed.id}/notification').status_code == 400
    assert NotificationSubscription.query.filter_by(user_id=owner.id, entity_id=feed.id).count() == 0


def test_the_notification_bell_is_a_form_carrying_the_token(app, db_session):
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    with app.test_request_context('/'):
        login_user(owner)
        bell = render_template('feed/_notification_toggle.html', feed=feed)

    assert f'<form method="post" action="/feed/{feed.id}/notification"' in bell
    assert 'name="csrf_token"' in bell
    assert 'href=' not in bell


def test_saving_a_private_edit_appends_the_owner_to_the_url(app, db_session):
    """The feed already carries the suffix, which must not be added twice."""
    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed/feedowner', public=False)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client,
                                                      url='lifecyclefeed/feedowner',
                                                      public=None),
                                   headers={'Referer': 'https://test.piefed.local/x'})

    assert response.status_code == 302
    assert db.session.get(Feed, feed.id).name == 'lifecyclefeed/feedowner'


def _remote_feed_membership(member, domain='remote.example', name='remotefeed',
                            gone_forever=False):
    """A remote feed the member subscribes to, on an instance that may be gone for good."""
    remote_instance = make_instance(domain, software='piefed')
    remote_instance.gone_forever = gone_forever
    feed = Feed(user_id=None, title=name, name=name, machine_name=name,
                instance_id=remote_instance.id, public=True, subscriptions_count=3,
                ap_id=f'{name}@{domain}',
                ap_profile_id=f'https://{domain}/f/{name}',
                ap_public_url=f'https://{domain}/f/{name}',
                ap_inbox_url=f'https://{domain}/f/{name}/inbox')
    db.session.add(feed)
    db.session.commit()
    db.session.add(FeedMember(feed_id=feed.id, user_id=member.id))
    member.private_key = 'the-members-private-key'
    member.feed_auto_leave = False
    db.session.commit()
    return feed, remote_instance


def test_unsubscribing_from_a_remote_feed_sends_a_signed_undo(app, db_session):
    """The Undo goes to the feed's inbox, signed with the leaving user's key, and has an id of its own."""
    instance, owner, member = _seed()
    feed, remote_instance = _remote_feed_membership(member)
    # The stored join request: its uuid is the id of the original Follow, which the Undo names.
    stored = FeedJoinRequest(user_id=member.id, feed_id=feed.id)
    db.session.add(stored)
    db.session.commit()
    stored_uuid = stored.uuid

    with app.test_client() as client:
        login(client, member)
        with patch('app.feed.routes.send_post_request') as send:
            response = client.post(f'/feed/{feed.ap_id}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert send.call_count == 1
    assert send.call_args.args[1]['object']['id'].endswith(f'/activities/follow/{stored_uuid}')
    url, activity, private_key, key_id = send.call_args.args
    assert url == 'https://remote.example/f/remotefeed/inbox'
    assert private_key == 'the-members-private-key'
    assert key_id.endswith('#main-key')
    assert activity['type'] == 'Undo'
    assert activity['object']['type'] == 'Follow'
    assert '/activities/undo/' in activity['id']
    assert '/activities/follow/' in activity['object']['id']
    assert activity['id'] != activity['object']['id']
    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0


def test_unsubscribing_from_a_dead_remote_instance_sends_nothing(app, db_session):
    """The membership goes whether or not the other server can be told."""
    instance, owner, member = _seed()
    feed, remote_instance = _remote_feed_membership(member, gone_forever=True)

    with app.test_client() as client:
        login(client, member)
        with patch('app.feed.routes.send_post_request') as send:
            response = client.post(f'/feed/{feed.ap_id}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert send.call_count == 0
    assert FeedMember.query.filter_by(user_id=member.id, feed_id=feed.id).count() == 0


@pytest.mark.parametrize('with_join_request', [True, False])
def test_unsubscribing_reuses_the_stored_follow_id(app, db_session, with_join_request):
    """A peer may match an Undo to the Follow by the id we sent first, so that id is used while the join request is
    still stored. The uuid is read before the call, because the call deletes the row.
    """
    instance, owner, member = _seed()
    feed, remote_instance = _remote_feed_membership(member)
    stored_uuid = None
    if with_join_request:
        request_row = FeedJoinRequest(user_id=member.id, feed_id=feed.id)
        db.session.add(request_row)
        db.session.commit()
        stored_uuid = request_row.uuid

    with app.test_client() as client:
        login(client, member)
        with patch('app.feed.routes.send_post_request') as send:
            client.post(f'/feed/{feed.ap_id}/unsubscribe', data={'csrf_token': csrf(app, client)})

    follow_id = send.call_args.args[1]['object']['id']
    if with_join_request:
        assert follow_id.endswith(f'/activities/follow/{stored_uuid}')
    else:
        assert '/activities/follow/' in follow_id
        assert stored_uuid is None


def test_a_feed_owner_is_refused_and_keeps_their_membership(app, db_session):
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    db.session.add(FeedMember(feed_id=feed.id, user_id=owner.id, is_owner=True))
    feed.subscriptions_count = 7
    db.session.commit()

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.flash') as flash_stub:
            response = client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert flash_stub.call_count == 1
    assert FeedMember.query.filter_by(user_id=owner.id, feed_id=feed.id).count() == 1
    assert db.session.get(Feed, feed.id).subscriptions_count == 7


def test_unsubscribing_from_a_feed_that_is_not_there_is_a_404(app, db_session):
    instance, owner, stranger = _seed()
    with app.test_client() as client:
        login(client, stranger)
        response = client.post('/feed/nosuchfeed/unsubscribe', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 404


def test_an_admin_sees_the_instance_feed_box_enabled_on_the_edit_form(app, db_session):
    """The edit form is a different class from the create form, with a check of its own."""
    from app.models import Role, role_grant
    instance, owner, stranger = _seed()
    feed = _feed(owner)
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=owner.id, role_id=role.id))
    db.session.commit()
    assert owner.is_admin()

    captured, fake_render = _capture_form()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            client.get(f'/feed/{feed.id}/edit')

    assert captured['form'].is_instance_feed.render_kw is None


def test_saving_an_edit_with_no_url_leaves_the_name_alone(app, db_session):
    """A disabled input sends nothing, so the form's url is None. An empty string would be refused instead."""
    instance, owner, stranger = _seed()
    feed = _feed(owner, subscriptions_count=5)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]):
            response = client.post(f'/feed/{feed.id}/edit',
                                   data=_edit_payload(app, client, url=None),
                                   headers={'Referer': 'https://test.piefed.local/x'})

    assert response.status_code == 302
    assert response.headers['Location'] == 'https://test.piefed.local/x'
    assert db.session.get(Feed, feed.id).name == 'lifecyclefeed'


def test_unsubscribing_when_you_were_never_subscribed_does_nothing(app, db_session):
    """The count is checked too, because it could be lowered without an error."""
    instance, owner, stranger = _seed()
    feed = _feed(owner, subscriptions_count=4)

    with app.test_client() as client:
        login(client, stranger)
        response = client.post(f'/feed/{feed.name}/unsubscribe', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert db.session.get(Feed, feed.id).subscriptions_count == 4
    assert FeedMember.query.filter_by(feed_id=feed.id).count() == 0


@pytest.mark.parametrize('field', ['icon_file', 'banner_file'])
def test_an_image_that_is_not_accepted_is_flashed_not_a_500(app, db_session, monkeypatch, field):
    """process_upload raises for a file it will not store, after removing it. The user gets the form again with a
    message, and no feed is made.
    """
    import io
    import os

    instance, owner, stranger = _seed()
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: 'refusedupload00')
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.feed.routes.render_template', return_value='rendered') as render, \
                patch('app.feed.routes.flash') as flashed:
            response = client.post('/feed/new', data=_create_payload(
                app, client, url='withanicon', **{field: (io.BytesIO(b'not an image at all'), 'picture.png')}),
                content_type='multipart/form-data')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'feed/feed_new.html'
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [('The icon or banner is not an image of a type this site accepts.', 'error')]
    assert Feed.query.filter_by(name='withanicon').count() == 0
    assert not os.path.exists('app/static/media/feeds/re/fu/refusedupload00.png')


@pytest.mark.parametrize('route', ['create', 'edit'])
def test_an_icon_over_the_size_cap_is_named_too_large(app, db_session, route):
    import io

    from app.image_cap import MAX_IMAGE_UPLOAD_BYTES

    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed') if route == 'edit' else None
    files = {'icon_file': (io.BytesIO(b'x' * (MAX_IMAGE_UPLOAD_BYTES + 1)), 'icon.png')}
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flashed:
            if route == 'create':
                client.post('/feed/new', data=_create_payload(app, client, url='withanicon', **files),
                            content_type='multipart/form-data')
            else:
                client.post(f'/feed/{feed.id}/edit', data=_edit_payload(app, client, **files),
                            content_type='multipart/form-data')
    assert [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list] == \
        [('The icon or banner is too large.', 'error')]


def test_another_feed_failure_is_not_swallowed(app, db_session):
    instance, owner, stranger = _seed()
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.shared_feed.make_feed', side_effect=Exception('something else')):
            with pytest.raises(Exception, match='something else'):
                client.post('/feed/new', data=_create_payload(app, client, url='another'))


@pytest.mark.parametrize('field', ['icon_file', 'banner_file'])
def test_an_edit_with_an_image_that_is_not_accepted_is_flashed_not_a_500(app, db_session, monkeypatch, field):
    """The feed is unchanged."""
    import io
    import os

    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed')
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: 'refusedupload00')
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]), \
                patch('app.feed.routes.flash') as flashed:
            response = client.post(f'/feed/{feed.id}/edit', data=_edit_payload(
                app, client, title='Not saved', **{field: (io.BytesIO(b'not an image at all'), 'picture.png')}),
                content_type='multipart/form-data')

    assert response.status_code == 302
    assert response.location.endswith(f'/feed/{feed.id}/edit')
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [('The icon or banner is not an image of a type this site accepts.', 'error')]
    db.session.expire_all()
    assert db.session.get(Feed, feed.id).title != 'Not saved'
    assert not os.path.exists('app/static/media/feeds/re/fu/refusedupload00.png')


def test_another_feed_edit_failure_is_not_swallowed(app, db_session):
    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed')
    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.shared_feed.edit_feed', side_effect=Exception('something else')):
            with pytest.raises(Exception, match='something else'):
                client.post(f'/feed/{feed.id}/edit', data=_edit_payload(app, client))


def _a_png():
    """A small PNG, as a file to upload."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 20, 30)).save(buffer, format='PNG')
    buffer.seek(0)
    return buffer


@pytest.mark.parametrize('route', ['create', 'edit'])
def test_an_icon_stored_before_its_banner_is_refused_is_removed(app, db_session, monkeypatch, route):
    """The icon is stored before the banner is refused. Nothing will ever refer to it, so it must not stay in the media
    folder.
    """
    import io
    import os

    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed') if route == 'edit' else None
    names = iter(['storediconfile', 'refusedbanner0'])
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: next(names) + '0')
    files = {'icon_file': (_a_png(), 'icon.png'), 'banner_file': (io.BytesIO(b'not an image at all'), 'banner.png')}
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flashed:
            if route == 'create':
                response = client.post('/feed/new', data=_create_payload(app, client, url='withanicon', **files),
                                       content_type='multipart/form-data')
            else:
                response = client.post(f'/feed/{feed.id}/edit', data=_edit_payload(app, client, **files),
                                       content_type='multipart/form-data')

    assert response.status_code == (200 if route == 'create' else 302)
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [('The icon or banner is not an image of a type this site accepts.', 'error')]
    assert not os.path.exists('app/static/media/feeds/st/or/storediconfile0.png')
    assert not os.path.exists('app/static/media/feeds/re/fu/refusedbanner00.png')


def test_an_icon_stored_in_s3_before_its_banner_is_refused_is_removed(app, db_session, monkeypatch, s3_bucket):
    """The same with the icon in the bucket, and no copy left in app/static/tmp."""
    import glob
    import io

    import boto3
    import botocore.client

    instance, owner, stranger = _seed()
    for key, value in (('S3_ACCESS_KEY', 'test-key'), ('S3_ACCESS_SECRET', 'test-secret'),
                       ('S3_ENDPOINT', 'https://s3.amazonaws.com'), ('S3_REGION', 'us-east-1'),
                       ('S3_BUCKET', s3_bucket), ('S3_PUBLIC_URL', 'cdn.example.test')):
        monkeypatch.setitem(app.config, key, value)
    names = iter(['storediconfile', 'refusedbanner0'])
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: next(names) + '0')
    bucket = boto3.client('s3', region_name='us-east-1')
    put = []
    real_call = botocore.client.BaseClient._make_api_call

    def make_api_call(self, operation, params):
        if operation == 'PutObject':
            put.append(params['Key'])
        return real_call(self, operation, params)

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', make_api_call)
    files = {'icon_file': (_a_png(), 'icon.png'), 'banner_file': (io.BytesIO(b'not an image at all'), 'banner.png')}
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash'):
            client.post('/feed/new', data=_create_payload(app, client, url='withanicon', **files),
                        content_type='multipart/form-data')

    assert put == ['feeds/st/or/storediconfile0.png']
    assert bucket.list_objects_v2(Bucket=s3_bucket).get('Contents', []) == []
    assert glob.glob('app/static/tmp/storediconfile0*') == glob.glob('app/static/tmp/refusedbanner00*') == []


UNSANITIZABLE_SVG = (b'<!DOCTYPE svg [<!ENTITY xxe "pwned">]>'
                     b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>')


@pytest.mark.parametrize('route', ['create', 'edit'])
@pytest.mark.parametrize('field', ['icon_file', 'banner_file'])
def test_an_svg_that_cannot_be_sanitized_is_flashed_not_a_500(app, db_session, monkeypatch, route, field):
    """process_upload raises for an SVG that sanitize_svg refuses, after destroying it. The user gets the same message
    as for any other refused image.
    """
    import io
    import os

    instance, owner, stranger = _seed()
    feed = _feed(owner, name='lifecyclefeed') if route == 'edit' else None
    monkeypatch.setattr('app.shared.upload.gibberish', lambda length: 'refusedupload00')
    files = {field: (io.BytesIO(UNSANITIZABLE_SVG), 'drawing.svg')}
    with app.test_client() as client:
        login(client, owner)
        with patch('app.shared.feed.form_communities_to_ids', return_value=set()), \
                patch('app.shared.feed.existing_communities', return_value=[]), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flashed:
            if route == 'create':
                response = client.post('/feed/new', data=_create_payload(app, client, url='withansvg', **files),
                                       content_type='multipart/form-data')
            else:
                response = client.post(f'/feed/{feed.id}/edit', data=_edit_payload(app, client, title='Not saved',
                                                                                  **files),
                                       content_type='multipart/form-data')

    assert response.status_code == (200 if route == 'create' else 302)
    messages = [(str(call.args[0]), call.args[1]) for call in flashed.call_args_list]
    assert messages == [('The icon or banner is not an image of a type this site accepts.', 'error')]
    assert Feed.query.filter_by(name='withansvg').count() == 0
    if feed is not None:
        db.session.expire_all()
        assert db.session.get(Feed, feed.id).title != 'Not saved'
    assert not os.path.exists('app/static/media/feeds/re/fu/refusedupload00.svg')
