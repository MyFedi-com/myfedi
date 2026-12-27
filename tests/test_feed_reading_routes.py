"""The reading routes of app/feed/routes.py: the feed dropdown, the feed page, the submit page and the feed's RSS.

render_template is patched where only its arguments matter. POST routes need a real CSRF token (`csrf`).
"""
import pytest
from werkzeug.exceptions import NotFound
from unittest.mock import patch

from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Community, Feed, FeedItem, Site, User
from tests.factories import make_community, make_instance, make_user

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


def _verified(user):
    """Meets validation_required and approval_required, which decorate feed_create_post: without a verified account and
    a private key the route may redirect before it runs.
    """
    user.verified = True
    user.private_key = 'a-private-key'
    db.session.commit()
    return user


def _seed(private_instance=False):
    """An instance, a feed owner and another member. User id 1, an admin whatever its roles, is used up first. The site
    is open by default, as a private one sends an anonymous reader to the login page before show_feed runs.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    snooper = make_user(instance, 'snooper', local=True)
    site = db.session.get(Site, 1)
    site.private_instance = private_instance
    db.session.commit()
    return instance, owner, snooper


def _feed(user, name, title=None, **kwargs):
    kwargs.setdefault('public', True)
    feed = Feed(user_id=user.id, title=title or name, name=name, machine_name=name,
                instance_id=1,
                ap_profile_id=f'https://test.piefed.local/f/{name}',
                ap_public_url=f'https://test.piefed.local/f/{name}', **kwargs)
    db.session.add(feed)
    db.session.commit()
    return feed


def test_the_feed_dropdown_lists_only_the_callers_own_feeds(app, db_session):
    """A `user_id` in the query is ignored: private feeds' titles are listed too. The snooper's own feed must appear, so
    an empty answer does not pass.
    """
    instance, owner, snooper = _seed()
    _feed(owner, 'secretfeed', title='Owner secret feed', public=False)
    _feed(snooper, 'snoopersfeed', title='Snoopers own feed')

    with app.test_client() as client:
        login(client, snooper)
        response = client.get(
            f'/feed/list?user_id={owner.id}&community_id=1&current_feed_id=0')

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Owner secret feed' not in body
    assert 'Snoopers own feed' in body


def test_the_feed_dropdown_survives_a_request_without_arguments(app, db_session):
    """Missing ids are read as 0."""
    instance, owner, snooper = _seed()
    _feed(snooper, 'snoopersfeed', title='Snoopers own feed')

    with app.test_client() as client:
        login(client, snooper)
        response = client.get('/feed/list')

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Snoopers own feed' in body
    assert 'name="current_feed_id" value="0"' in body and 'name="community_id" value="0"' in body


def test_the_feed_dropdown_escapes_the_title(app, db_session):
    """The route builds its HTML by hand. The surrounding form must stay real markup, so escaping the whole line fails
    too.
    """
    instance, owner, snooper = _seed()
    _feed(owner, 'xssfeed', title='<img src=x onerror=alert(1)>')

    with app.test_client() as client:
        login(client, owner)
        response = client.get(
            f'/feed/list?user_id={owner.id}&community_id=1&current_feed_id=0')

    body = response.get_data(as_text=True)
    assert '<img src=x onerror=alert(1)>' not in body
    assert '&lt;img src=x onerror=alert(1)&gt;' in body
    assert body.startswith('<li><form method="post" action="/feed/add_community">')


def test_the_feed_dropdown_skips_the_current_feed_and_offers_no_dead_none_entry(app, db_session):
    """The form fields are compared as one whole string: they carry three ids side by side, and a swapped pair would
    pass a check of fragments.
    """
    instance, owner, snooper = _seed()
    # The extra feeds and communities keep the feed, community and user ids apart, so a swapped id cannot pass.
    for n in range(3):
        _feed(owner, f'feediddecoy{n}')
    current = _feed(owner, 'currentfeed', title='Current feed')
    other = _feed(owner, 'otherfeed', title='Other feed')
    third = _feed(owner, 'thirdfeed', title='Third feed')
    for n in range(6):
        make_community(name=f'iddecoy{n}', host='remote.example')
    community = make_community(name='somecommunity', host='remote.example')
    assert len({current.id, other.id, third.id, community.id, owner.id}) == 5

    with app.test_client() as client:
        login(client, owner)
        response = client.get(f'/feed/list?user_id={owner.id}'
                              f'&community_id={community.id}&current_feed_id={current.id}')

    body = response.get_data(as_text=True)
    # /feed/remove_community does not exist, so an entry that links to it would be dead.
    assert 'remove_community' not in body
    assert '>None<' not in body
    assert '<form method="post" action="/feed/add_community">' in body
    assert 'name="csrf_token" value="' in body
    assert (f'<input type="hidden" name="new_feed_id" value="{other.id}">'
            f'<input type="hidden" name="current_feed_id" value="{current.id}">'
            f'<input type="hidden" name="community_id" value="{community.id}">'
            f'<button type="submit" class="dropdown-item">Other feed</button>') in body
    assert 'Third feed' in body
    assert 'Current feed' not in body


def test_the_feed_dropdown_omits_the_none_entry_when_the_community_has_no_feed(app, db_session):
    """current_feed_id 0 is what the caller passes for a community that is in none of their feeds."""
    instance, owner, snooper = _seed()
    _feed(owner, 'otherfeed', title='Other feed')

    with app.test_client() as client:
        login(client, owner)
        response = client.get(f'/feed/list?user_id={owner.id}&community_id=7&current_feed_id=0')

    body = response.get_data(as_text=True)
    assert 'None</li>' not in body
    assert 'Other feed' in body


def _capture_render():
    """A stand-in for render_template, and the dict it records the template's name and arguments in."""
    captured = {}

    def fake_render(template, **kwargs):
        captured['template'] = template
        captured.update(kwargs)
        return 'rendered'

    return captured, fake_render


def test_showing_a_public_feed_renders_it(app, db_session):
    """A signed-out reader's page may be cached publicly, and a signed-in one's may not (next test)."""
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'publicfeed')

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/publicfeed')

    assert response.status_code == 200
    assert captured['feed'].id == feed.id
    assert response.headers['Cache-Control'] == 'public, max-age=30'


def test_showing_a_public_feed_to_a_member_uses_a_private_cache(app, db_session):
    instance, owner, snooper = _seed()
    _feed(owner, 'publicfeed')

    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get('/f/publicfeed')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, max-age=15, must-revalidate'


def test_a_private_feed_is_hidden_from_a_stranger(app, db_session):
    """The answer is a missing feed's 404, with no flash, which would tell that the feed exists."""
    instance, owner, snooper = _seed()
    _feed(owner, 'privatefeed', public=False)

    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.flash') as flash_stub:
            response = client.get('/f/privatefeed')

    assert response.status_code == 404
    assert flash_stub.call_count == 0


def test_a_private_feed_is_visible_to_its_owner(app, db_session):
    instance, owner, snooper = _seed()
    _feed(owner, 'privatefeed', public=False)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get('/f/privatefeed')

    assert response.status_code == 200


def test_a_private_feed_is_visible_to_a_subscriber(app, db_session):
    from app.models import FeedMember
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'privatefeed', public=False)
    db.session.add(FeedMember(feed_id=feed.id, user_id=snooper.id))
    db.session.commit()

    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get('/f/privatefeed')

    assert response.status_code == 200


@pytest.mark.parametrize('content_warning, nsfw, nsfl, expect_redirect', [
    (True, False, True, True),
    (True, True, False, False),
    (False, True, False, True),
    (False, False, True, True),
    (False, False, False, False),
])
def test_an_anonymous_reader_is_sent_to_log_in_for_adult_feeds(app, db_session,
                                                               content_warning, nsfw,
                                                               nsfl, expect_redirect):
    """With CONTENT_WARNING on, only NSFL hides a feed; with it off, either flag does.

    The setting is patched at the route's own `current_app`. login_required_if_private_instance reads the same setting
    from app.config and would redirect to /content_warning before the route runs.
    """
    from types import SimpleNamespace
    instance, owner, snooper = _seed()
    _feed(owner, 'adultfeed', nsfw=nsfw, nsfl=nsfl)
    stub_config = dict(app.config)
    stub_config['CONTENT_WARNING'] = content_warning
    stub_app = SimpleNamespace(config=stub_config, debug=False)

    with app.test_client() as client:
        with patch('app.feed.routes.current_app', stub_app), \
                patch('app.feed.routes.render_template', return_value='rendered'), \
                patch('app.feed.routes.flash') as flash_stub:
            result = client.get('/f/adultfeed')

    if expect_redirect:
        assert result.status_code == 302
        assert '/auth/login' in result.headers['Location']
        assert 'next=/f/adultfeed' in result.headers['Location']
        assert flash_stub.call_count == 1
    else:
        assert flash_stub.call_count == 0
        assert result.status_code == 200


def test_a_scaled_sort_collapses_to_the_default(app, db_session):
    """The feed page has no 'scaled' sort, so it takes it as the default."""
    instance, owner, snooper = _seed()
    _feed(owner, 'publicfeed')

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/publicfeed?sort=scaled')

    assert response.status_code == 200
    assert captured['sort'] == ''


@pytest.mark.parametrize('layout, user_page_length, expected', [
    (None, None, 100),
    (None, 5, 5),
    # a preference larger than the site's page length is ignored
    (None, 500, 100),
    ('masonry', None, 200),
    ('masonry_wide', None, 300),
])
def test_the_page_length_ladder(app, db_session, layout, user_page_length, expected):
    """The site's PAGE_LENGTH (100), a member's shorter preference, and the two masonry layouts. All expected values
    differ, so a swapped pair shows.
    """
    instance, owner, snooper = _seed()
    _feed(owner, 'publicfeed')
    if user_page_length:
        snooper.page_length = user_page_length
        db.session.commit()

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.render_template', side_effect=fake_render), \
                patch('app.feed.routes.paginate_post_ids',
                      side_effect=lambda ids, page, page_length: ids) as paginate:
            url = '/f/publicfeed' + (f'?layout={layout}' if layout else '')
            response = client.get(url)

    assert response.status_code == 200
    assert paginate.call_args.kwargs['page_length'] == expected


def test_a_nested_feed_gets_a_breadcrumb_for_every_ancestor(app, db_session):
    """Three generations, the fewest that show the order: with two, a trail in the wrong order would still end with the
    feed.
    """
    instance, owner, snooper = _seed()
    grandparent = _feed(owner, 'grandparentfeed', title='Grandparent')
    parent = _feed(owner, 'parentfeed', title='Parent', parent_feed_id=grandparent.id)
    _feed(owner, 'childfeed', title='Child', parent_feed_id=parent.id)

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/childfeed')

    assert response.status_code == 200
    assert [crumb.text for crumb in captured['breadcrumbs']] == [
        'Grandparent', 'Parent', 'Child']
    assert captured['breadcrumbs'][-1].url == ''


@pytest.mark.parametrize('show_posts_in_children', [True, False])
def test_a_feed_includes_its_childrens_posts_only_when_asked(app, db_session,
                                                             show_posts_in_children):
    """The child has a child of its own, so the walk must go down more than one level."""
    instance, owner, snooper = _seed()
    parent = _feed(owner, 'parentfeed', show_posts_in_children=show_posts_in_children)
    child = _feed(owner, 'childfeed', parent_feed_id=parent.id)
    grandchild = _feed(owner, 'grandchildfeed', parent_feed_id=child.id)
    own = make_community(name='ownpostcommunity', host='remote.example')
    childs = make_community(name='childcommunity', host='remote.example')
    grandchilds = make_community(name='grandchildcommunity', host='remote.example')
    # the page lists only communities with subscribers, and the factory makes them with none
    for community in (own, childs, grandchilds):
        community.total_subscriptions_count = 1
    db.session.commit()
    db.session.add_all([FeedItem(feed_id=parent.id, community_id=own.id),
                        FeedItem(feed_id=child.id, community_id=childs.id),
                        FeedItem(feed_id=grandchild.id, community_id=grandchilds.id)])
    db.session.commit()

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/parentfeed')

    assert response.status_code == 200
    names = {community.name for community in captured['feed_communities']}
    if show_posts_in_children:
        assert names == {'ownpostcommunity', 'childcommunity', 'grandchildcommunity'}
    else:
        assert names == {'ownpostcommunity'}


def test_show_feeds_final_abort_is_unreachable(app, db_session):
    """show_feed is called with whatever the lookup found, so None must be a 404 and not an AttributeError."""
    from app.feed.routes import show_feed
    instance, owner, snooper = _seed()

    with app.test_request_context('/f/nothing'):
        from flask import g
        g.site = db.session.get(Site, 1)
        with pytest.raises(NotFound):
            show_feed(None)


def test_the_submit_page_offers_the_feeds_communities_and_its_childrens(app, db_session):
    """The child feeds' communities are kept apart, so the template can show them in a group of their own."""
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'submitfeed')
    child = _feed(owner, 'childfeed', parent_feed_id=feed.id)
    own = make_community(name='ownsubmit', host='remote.example')
    childs = make_community(name='childsubmit', host='remote.example')
    db.session.add_all([FeedItem(feed_id=feed.id, community_id=own.id),
                        FeedItem(feed_id=child.id, community_id=childs.id)])
    db.session.commit()

    captured, fake_render = _capture_render()
    _verified(snooper)
    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/submitfeed/submit')

    assert response.status_code == 200
    assert {c.name for c in captured['communities']} == {'ownsubmit'}
    assert {c.name for c in captured['sub_communities']} == {'childsubmit'}
    assert captured['feed'].id == feed.id


def test_the_submit_page_finds_a_feed_whatever_case_the_url_uses(app, db_session):
    instance, owner, snooper = _seed()
    _verified(snooper)
    feed = _feed(owner, 'submitfeed')

    captured, fake_render = _capture_render()
    with app.test_client() as client:
        login(client, snooper)
        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get('/f/SubmitFeed/submit')

    assert response.status_code == 200
    assert captured['feed'].id == feed.id


def test_the_rss_url_names_the_feed_in_its_last_path_segment(app, db_session):
    """The route accepts a nested path, /f/<parent>/<child>.rss, and serves the last feed in it."""
    from tests.factories import make_post
    instance, owner, snooper = _seed()
    parent = _feed(owner, 'parentrss')
    child = _feed(owner, 'childrss', parent_feed_id=parent.id)
    parent_community = make_community(name='parentcommunity', host='remote.example')
    child_community = make_community(name='childcommunity', host='remote.example')
    db.session.add_all([FeedItem(feed_id=parent.id, community_id=parent_community.id),
                        FeedItem(feed_id=child.id, community_id=child_community.id)])
    db.session.commit()
    make_post(parent_community, owner, 'https://remote.example/p/10', title='Parent post')
    make_post(child_community, owner, 'https://remote.example/p/11', title='Child post')
    db.session.commit()

    with app.test_client() as client:
        response = client.get('/f/parentrss/childrss.rss')

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Child post' in body
    assert 'Parent post' not in body


def test_the_submit_page_404s_for_a_feed_that_is_not_there(app, db_session):
    instance, owner, snooper = _seed()
    _verified(snooper)
    with app.test_client() as client:
        login(client, snooper)
        response = client.get('/f/nosuchfeed/submit')
    assert response.status_code == 404


def test_choosing_a_community_on_the_submit_page_redirects_to_it(app, db_session):
    """community.join_then_add does the posting; this route only sends the reader on to it."""
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'submitfeed')
    community = make_community(name='chosen', host='remote.example')
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    db.session.commit()

    _verified(snooper)
    with app.test_client() as client:
        login(client, snooper)
        response = client.post('/f/submitfeed/submit', data={
            'csrf_token': csrf(app, client), 'community_id': str(community.id)})

    assert response.status_code == 307  # 307 re-posts the CSRF token to join_then_add
    assert community.link() in response.headers['Location']


@pytest.mark.parametrize('show_posts_in_children', [True, False])
def test_the_rss_feed_lists_the_feeds_posts(app, db_session, show_posts_in_children):
    """One post's URL is an image, which gets an enclosure, and the other post has no URL."""
    from tests.factories import make_post
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'rssfeed', show_posts_in_children=show_posts_in_children)
    child = _feed(owner, 'rsschild', parent_feed_id=feed.id)
    own = make_community(name='rsscommunity', host='remote.example')
    childs = make_community(name='rsschildcommunity', host='remote.example')
    db.session.add_all([FeedItem(feed_id=feed.id, community_id=own.id),
                        FeedItem(feed_id=child.id, community_id=childs.id)])
    db.session.commit()
    with_url = make_post(own, owner, 'https://remote.example/p/1',
                         title='Post with an image')
    with_url.url = 'https://example.test/picture.png'
    # an entry links by slug when the post has one and by id when not, so one post has a slug and the other none
    with_url.slug = '/post/slugged-post'
    without_url = make_post(own, owner, 'https://remote.example/p/2',
                            title='Post without a url')
    without_url.url = None
    make_post(childs, owner, 'https://remote.example/p/3', title='Child feed post')
    db.session.commit()

    with app.test_client() as client:
        with patch('app.rss_extras.mimetype_from_url', return_value='image/png') as mime:
            response = client.get('/f/rssfeed.rss')

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Post with an image' in body
    assert 'Post without a url' in body
    assert ('Child feed post' in body) is show_posts_in_children
    assert mime.call_count >= 1
    assert 'https://example.test/picture.png' in body
    assert '/post/slugged-post' in body


@pytest.mark.parametrize('mimetype', ['text/html', None])
def test_the_rss_feed_encloses_only_non_text_urls(app, db_session, mimetype):
    """Neither a text page nor a URL of unknown type is an enclosure; the two rows fail different halves of the check.
    """
    from tests.factories import make_post
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'rssfeed')
    community = make_community(name='rsscommunity', host='remote.example')
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    db.session.commit()
    post = make_post(community, owner, 'https://remote.example/p/9', title='A link post')
    post.url = 'https://example.test/article'
    db.session.commit()

    with app.test_client() as client:
        with patch('app.rss_extras.mimetype_from_url', return_value=mimetype):
            response = client.get('/f/rssfeed.rss')

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'A link post' in body
    assert 'enclosure' not in body


def test_the_rss_feed_404s_for_a_feed_that_is_not_there(app, db_session):
    _seed()
    with app.test_client() as client:
        response = client.get('/f/nosuchfeed.rss')
    assert response.status_code == 404


def test_the_feeds_next_link_appears_only_when_a_next_page_exists(app, db_session, monkeypatch):
    """Guards the precedence in `(page + 1) * page_length`: without the brackets, page 1 offers a next page that is
    empty.
    """
    from tests.factories import make_post
    instance, owner, snooper = _seed()
    feed = _feed(owner, 'newsfeed', public=True)
    community = make_community('microblogs')
    community.total_subscriptions_count = 1
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    db.session.commit()
    for index in range(30):
        make_post(community, owner, ap_id=f'https://test.piefed.local/post/feedpage{index}',
                  title=f'feedpage {index}')
    # `app` lasts the whole session, so a plain assignment would leak into the tests that run after this one.
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 20)

    with app.test_client() as client:
        login(client, owner)
        with patch('app.feed.routes.render_template', return_value='rendered') as render:
            client.get(f'/f/{feed.name}?page=0')
            assert render.call_args.kwargs['next_url'] is not None
            client.get(f'/f/{feed.name}?page=1')
            assert render.call_args.kwargs['next_url'] is None
