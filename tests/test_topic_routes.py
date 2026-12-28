"""The topic page, its RSS feed, and the submit, notification and suggestion pages around it (app/topic/routes.py).

render_template is patched wherever the page's arguments are what matters. The `app` fixture's context outlives a
request, and Flask-Login keeps answering as the first request's user, so a test that needs a different user is a
separate test.
"""
import pytest
from unittest.mock import patch

from flask import render_template, session
from flask_login import login_user
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Community, Language, NotificationSubscription, Post, Site, Topic, User, utcnow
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
    """An open instance with two ordinary users, alice and bob. Id 1 goes to another user, because id 1 is always an
    admin.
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


def _topic(name='fediverse', parent=None, show_posts_in_children=False):
    topic = Topic(name=name.title(), machine_name=name, num_communities=0,
                  parent_id=parent.id if parent else None,
                  show_posts_in_children=show_posts_in_children)
    db.session.add(topic)
    db.session.commit()
    return topic


def _community_in(topic, name='microblogs', **kwargs):
    community = make_community(name)
    community.topic_id = topic.id
    community.total_subscriptions_count = 1
    for key, value in kwargs.items():
        setattr(community, key, value)
    db.session.commit()
    return community


def _posts(community, author, count, prefix='post'):
    made = []
    for index in range(count):
        made.append(make_post(community, author,
                              ap_id=f'https://test.piefed.local/post/{prefix}{index}',
                              title=f'{prefix} {index}'))
    return made


def _aged(user, days=30):
    """Make the account older than a week, as `trustworthy()` asks before it lets someone suggest a topic."""
    user.created = utcnow() - __import__('datetime').timedelta(days=days)
    db.session.commit()
    return user



@pytest.mark.parametrize('page, total, expects_next', [
    (0, 30, True),    # page 0 shows 20: there is a second page
    (1, 30, False),   # page 1 shows the last 10: there is no third
    (1, 45, True),    # page 1 shows 20 of 45: there is a third
])
def test_the_next_link_appears_only_when_a_next_page_exists(app, db_session, page,
                                                            total, expects_next,
                                                            monkeypatch):
    """Pages count from 0. The middle row catches the precedence slip `page + 1 * page_length`, which is right on page 0
    only.
    """
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, total)
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 20)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/topic/{topic.machine_name}?page={page}')

    assert response.status_code == 200
    assert (render.call_args.kwargs['next_url'] is not None) is expects_next


def test_the_previous_link_appears_on_every_page_but_the_first(app, db_session, monkeypatch):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 45)
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 20)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?page=0')
        assert render.call_args.kwargs['prev_url'] is None
        client.get(f'/topic/{topic.machine_name}?page=1')
        assert render.call_args.kwargs['prev_url'] is not None



def _submitter(user):
    """topic_create_post asks for a verified and approved account, so the user needs `verified` and a private key."""
    user.verified = True
    user.private_key = 'a-private-key'
    db.session.commit()
    return user


def test_a_community_id_that_is_not_a_number_does_not_crash(app, db_session):
    """The value reads as absent, and the page shows the chooser again."""
    instance, alice, bob = _seed()
    _submitter(alice)
    topic = _topic()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.post(f'/topic/{topic.machine_name}/submit',
                               data={'community_id': 'not-a-number', 'csrf_token': token})

    assert response.status_code == 200
    assert render.call_args.args[0] == 'topic/topic_create_post.html'


def test_a_real_community_id_still_redirects_to_the_join_page(app, db_session):
    """The control: a route that ignored every community_id would pass the test above."""
    instance, alice, bob = _seed()
    _submitter(alice)
    topic = _topic()
    community = _community_in(topic)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.topic.routes.render_template', return_value='rendered'):
        response = client.post(f'/topic/{topic.machine_name}/submit',
                               data={'community_id': str(community.id), 'csrf_token': token})

    # 307, not 302: join_then_add is POST-only, so the browser has to post this form again, CSRF token included
    assert response.status_code == 307
    assert response.headers['Location'] == f'/community/{community.link()}/join_then_add'



def test_a_nested_path_builds_a_breadcrumb_for_every_level(app, db_session):
    """The last crumb has an empty URL because it is the page you are on."""
    instance, alice, bob = _seed()
    parent = _topic('technology')
    child = _topic('fediverse', parent=parent)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/technology/fediverse')

    assert response.status_code == 200
    crumbs = render.call_args.kwargs['breadcrumbs']
    assert [crumb.text for crumb in crumbs] == ['Technology', 'Fediverse']
    assert crumbs[0].url == '/topic/technology'
    assert crumbs[1].url == ''
    assert render.call_args.kwargs['topic'].id == child.id


def test_a_path_naming_no_topic_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    _topic('fediverse')
    client = app.test_client()

    assert client.get('/topic/nosuchtopic').status_code == 404
    assert client.get('/topic/fediverse/nosuchtopic').status_code == 404


def test_a_topic_showing_its_children_gathers_their_communities(app, db_session):
    """The post is in a grandchild, which proves the recursion rather than one hop."""
    instance, alice, bob = _seed()
    parent = _topic('technology', show_posts_in_children=True)
    child = _topic('fediverse', parent=parent)
    grandchild = _topic('activitypub', parent=child)
    deep_community = _community_in(grandchild, 'deep')
    _posts(deep_community, alice, 1, prefix='deep')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/technology')

    assert response.status_code == 200
    assert [post.title for post in render.call_args.kwargs['posts']] == ['deep 0']


def test_a_topic_not_showing_children_ignores_their_posts(app, db_session):
    instance, alice, bob = _seed()
    parent = _topic('technology', show_posts_in_children=False)
    child = _topic('fediverse', parent=parent)
    child_community = _community_in(child, 'childcomm')
    _posts(child_community, alice, 1, prefix='child')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/technology')

    assert response.status_code == 200
    assert list(render.call_args.kwargs['posts']) == []


def test_the_sub_topic_list_is_the_immediate_children_in_name_order(app, db_session):
    """The topics are made out of name order, and one is a grandchild, which must not be listed."""
    instance, alice, bob = _seed()
    parent = _topic('technology')
    _topic('zulu', parent=parent)
    _topic('alpha', parent=parent)
    grandchild_parent = _topic('fediverse', parent=parent)
    _topic('activitypub', parent=grandchild_parent)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get('/topic/technology')

    assert [t.name for t in render.call_args.kwargs['sub_topics']] == \
        ['Alpha', 'Fediverse', 'Zulu']


def test_get_all_child_topic_ids_returns_the_whole_subtree(app, db_session):
    from app.topic.routes import get_all_child_topic_ids
    instance, alice, bob = _seed()
    parent = _topic('technology')
    child = _topic('fediverse', parent=parent)
    grandchild = _topic('activitypub', parent=child)
    sibling = _topic('linux', parent=parent)
    unrelated = _topic('cooking')

    ids = get_all_child_topic_ids(parent)

    assert sorted(ids) == sorted([parent.id, child.id, grandchild.id, sibling.id])
    assert unrelated.id not in ids



def test_a_banned_community_contributes_nothing(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    visible = _community_in(topic, 'visible')
    banned = _community_in(topic, 'bannedcomm', banned=True)
    _posts(visible, alice, 1, prefix='ok')
    _posts(banned, alice, 1, prefix='banned')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert [p.title for p in render.call_args.kwargs['posts']] == ['ok 0']
    assert [c.name for c in render.call_args.kwargs['topic_communities']] == ['visible']


def _private_community_fixture():
    """A private community holding one post, with alice a member of it."""
    from app.models import CommunityMember
    instance, alice, bob = _seed()
    topic = _topic()
    private = _community_in(topic, 'privatecomm', private=True)
    _posts(private, alice, 1, prefix='secret')
    # community_membership_private asks for `is_banned is false`, which does not match NULL
    db.session.add(CommunityMember(user_id=alice.id, community_id=private.id,
                                   is_banned=False))
    db.session.commit()
    return topic, alice


def test_a_private_community_is_hidden_from_a_stranger(app, db_session):
    """Separate from the member's test because one test can only have one user (see the file header)."""
    topic, alice = _private_community_fixture()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = app.test_client().get(f'/topic/{topic.machine_name}')

    assert response.status_code == 200
    assert list(render.call_args.kwargs['posts']) == []
    assert list(render.call_args.kwargs['topic_communities']) == []


def test_a_private_community_is_shown_to_one_of_its_members(app, db_session):
    topic, alice = _private_community_fixture()
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/topic/{topic.machine_name}')

    assert response.status_code == 200
    assert [p.title for p in render.call_args.kwargs['posts']] == ['secret 0']
    assert [c.name for c in render.call_args.kwargs['topic_communities']] == ['privatecomm']


def test_a_community_with_no_subscribers_is_left_out_of_the_sidebar(app, db_session):
    """Its posts are still listed."""
    instance, alice, bob = _seed()
    topic = _topic()
    quiet = _community_in(topic, 'quiet', total_subscriptions_count=0)
    _posts(quiet, alice, 1, prefix='quiet')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert list(render.call_args.kwargs['topic_communities']) == []
    assert [p.title for p in render.call_args.kwargs['posts']] == ['quiet 0']



def _reply(community, author, post, body='a comment', **kwargs):
    from app.models import PostReply
    reply = PostReply(user_id=author.id, post_id=post.id, community_id=community.id,
                      body=body, body_html=f'<p>{body}</p>', from_bot=False,
                      nsfw=False, deleted=False, posted_at=utcnow(),
                      ap_id=f'https://test.piefed.local/comment/{body.replace(" ", "")}')
    for key, value in kwargs.items():
        setattr(reply, key, value)
    db.session.add(reply)
    db.session.commit()
    return reply


def test_the_comments_tab_lists_the_topics_comments(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'hello there')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert response.status_code == 200
    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['hello there']
    assert render.call_args.kwargs['posts'] is None


@pytest.mark.usefixtures('nsfw_shown')
def test_an_anonymous_reader_never_sees_bot_or_deleted_comments(app, db_session):
    """One comment for each thing the filter leaves out, and one it keeps."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'good one')
    _reply(community, bob, post, 'bot one', from_bot=True)
    _reply(community, bob, post, 'deleted one', deleted=True)
    _reply(community, bob, post, 'nsfw one', nsfw=True)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['good one']


@pytest.mark.usefixtures('nsfw_shown')
def test_a_reader_who_wants_bots_and_nsfw_sees_them(app, db_session):
    instance, alice, bob = _seed()
    alice.ignore_bots = 0
    alice.hide_nsfw = 0
    db.session.commit()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'bot one', from_bot=True)
    _reply(community, bob, post, 'nsfw one', nsfw=True)
    _reply(community, bob, post, 'deleted one', deleted=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments')

    bodies = [c.body for c in render.call_args.kwargs['comments'].items]
    assert sorted(bodies) == ['bot one', 'nsfw one']


@pytest.mark.usefixtures('nsfw_shown')
def test_a_reader_who_hides_bots_and_nsfw_does_not_see_them(app, db_session):
    instance, alice, bob = _seed()
    alice.ignore_bots = 1
    alice.hide_nsfw = 1
    db.session.commit()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'good one')
    _reply(community, bob, post, 'bot one', from_bot=True)
    _reply(community, bob, post, 'nsfw one', nsfw=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['good one']


def test_a_blocked_author_and_a_blocked_instance_are_filtered_from_comments(app, db_session):
    from tests.factories import make_instance_block, make_user_block
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    remote_author = make_user(peer, 'remote', local=False)
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'blocked author')
    _reply(community, remote_author, post, 'blocked instance', instance_id=peer.id)
    _reply(community, alice, post, 'visible one')
    make_user_block(alice, bob)
    make_instance_block(alice, peer)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['visible one']


@pytest.mark.parametrize('sort', ['', 'hot', 'new', 'active', 'old', 'top', 'top_12h',
                                  'top_1w', 'top_1m', 'top_1y', 'top_all'])
def test_every_comment_sort_is_accepted(app, db_session, sort):
    """Only that the page renders: the order of each sort is not checked."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'recent one')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/topic/{topic.machine_name}?content_type=comments&sort={sort}')

    assert response.status_code == 200
    assert render.call_args.kwargs['sort'] == sort


def test_a_time_limited_sort_drops_older_comments(app, db_session):
    from datetime import timedelta
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'fresh one')
    _reply(community, bob, post, 'stale one', posted_at=utcnow() - timedelta(days=2))
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments&sort=top_12h')

    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['fresh one']


def test_an_unknown_content_type_is_a_400(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    assert client.get(f'/topic/{topic.machine_name}?content_type=nonsense').status_code == 400


@pytest.mark.parametrize('layout, expected_length', [
    ('masonry', 200),
    ('masonry_wide', 300),
])
def test_a_masonry_layout_asks_for_a_longer_page(app, db_session, layout, expected_length, monkeypatch):
    """Seen through the next link: 25 posts fit on the longer page, so there is none."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 25)
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 20)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?layout={layout}')

    assert render.call_args.kwargs['next_url'] is None
    assert render.call_args.kwargs['post_layout'] == layout


def test_a_low_bandwidth_reader_gets_a_short_page_and_no_layout(app, db_session, monkeypatch):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 25)
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 100)
    client = app.test_client()
    # the test client sends a cookie only to the host it was set for, which is SERVER_NAME and not localhost
    client.set_cookie('low_bandwidth', '1', domain='test.piefed.local')

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert render.call_args.kwargs['post_layout'] is None
    assert render.call_args.kwargs['next_url'] is not None   # 25 posts, 20 per page


def test_a_readers_own_page_length_wins_when_it_is_shorter(app, db_session, monkeypatch):
    """A longer preference is ignored."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 25)
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 20)
    alice.page_length = 10
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?page=2')
        assert render.call_args.kwargs['next_url'] is None       # 25 posts, 10 per page

        # page 0 is where a longer preference would show: 50 a page would take in all 25 posts, and the site's 20 does
        # not
        alice.page_length = 50
        db.session.commit()
        client.get(f'/topic/{topic.machine_name}?page=0')
        assert render.call_args.kwargs['next_url'] is not None


def test_the_scaled_sort_is_read_as_the_default(app, db_session):
    """The topic page has no scaled sort, so a reader whose default it is gets the default listing."""
    instance, alice, bob = _seed()
    alice.default_sort = 'scaled'
    db.session.commit()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 1)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert render.call_args.kwargs['sort'] == ''
    assert [p.title for p in render.call_args.kwargs['posts']] == ['post 0']


def test_a_logged_in_reader_gets_their_voting_history(app, db_session):
    from tests.factories import make_post_vote
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    make_post_vote(alice, post, 1)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert post.id in render.call_args.kwargs['recently_upvoted']
    assert render.call_args.kwargs['recently_downvoted'] == []
    assert render.call_args.kwargs['communities_banned_from_list'] == []


def test_an_anonymous_reader_gets_no_voting_history(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert render.call_args.kwargs['recently_upvoted'] == []
    assert render.call_args.kwargs['content_filters'] == {}



def test_the_feed_carries_the_topics_posts(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    _posts(community, alice, 2, prefix='news')
    client = app.test_client()

    response = client.get(f'/topic/{topic.machine_name}.rss')
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/rss+xml'
    assert 'ETag' in response.headers
    assert response.headers['Cache-Control'].startswith('public, max-age=')   # cached by post rate
    assert '<title>news 0</title>' in body
    assert '<title>news 1</title>' in body
    assert f'{topic.name} on ' in body


def test_a_feed_entry_links_to_the_posts_slug_or_its_id(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    with_slug, without = _posts(community, alice, 2, prefix='slugtest')
    with_slug.slug = '/post/slugged-one'
    without.slug = None
    db.session.commit()
    client = app.test_client()

    body = client.get(f'/topic/{topic.machine_name}.rss').get_data(as_text=True)

    assert 'https://test.piefed.local/post/slugged-one' in body
    assert f'https://test.piefed.local/post/{without.id}' in body


def test_a_feed_entry_carries_its_url_as_media_content_with_its_type(app, db_session):
    """RSS's own enclosure would need a length. The type comes from the URL's path."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    image_post, page_post, plain_post = _posts(community, alice, 3, prefix='enclosure')
    image_post.url = 'https://example.test/picture.jpg'
    page_post.url = 'https://example.test/article.html'
    plain_post.url = None
    db.session.commit()
    client = app.test_client()

    body = client.get(f'/topic/{topic.machine_name}.rss').get_data(as_text=True)

    assert '<media:content url="https://example.test/picture.jpg" type="image/jpeg"' in body
    assert '<media:content url="https://example.test/article.html" type="text/html"' in body
    assert '<enclosure' not in body


def test_the_feed_gathers_child_topics_when_the_topic_says_so(app, db_session):
    instance, alice, bob = _seed()
    parent = _topic('technology', show_posts_in_children=True)
    child = _topic('fediverse', parent=parent)
    _posts(_community_in(child, 'childcomm'), alice, 1, prefix='child')
    client = app.test_client()

    body = client.get('/topic/technology.rss').get_data(as_text=True)

    assert '<title>child 0</title>' in body


def test_the_feed_of_a_topic_that_keeps_to_itself_omits_child_posts(app, db_session):
    instance, alice, bob = _seed()
    parent = _topic('technology', show_posts_in_children=False)
    child = _topic('fediverse', parent=parent)
    _posts(_community_in(child, 'childcomm'), alice, 1, prefix='child')
    client = app.test_client()

    body = client.get('/topic/technology.rss').get_data(as_text=True)

    assert '<title>child 0</title>' not in body


def test_the_feed_never_carries_a_private_communitys_posts(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    private = _community_in(topic, 'privatecomm', private=True)
    _posts(private, alice, 1, prefix='secret')
    client = app.test_client()

    body = client.get(f'/topic/{topic.machine_name}.rss').get_data(as_text=True)

    assert 'secret 0' not in body


def test_a_feed_for_no_topic_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()

    assert client.get('/topic/nosuchtopic.rss').status_code == 404



def test_the_submit_page_lists_the_topics_communities_and_its_childrens(app, db_session):
    """The communities are made out of title order, because each list is ordered by title."""
    instance, alice, bob = _seed()
    _submitter(alice)
    parent = _topic('technology')
    child = _topic('fediverse', parent=parent)
    _community_in(parent, 'zebra')
    _community_in(parent, 'antelope')
    _community_in(child, 'childcomm')
    _community_in(parent, 'bannedcomm', banned=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/technology/submit')

    assert response.status_code == 200
    assert [c.name for c in render.call_args.kwargs['communities']] == ['antelope', 'zebra']
    assert [c.name for c in render.call_args.kwargs['sub_communities']] == ['childcomm']


def test_submitting_to_an_unknown_topic_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    client = app.test_client()
    login(client, alice)

    assert client.get('/topic/nosuchtopic/submit').status_code == 404


def test_submitting_to_an_unknown_community_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    _submitter(alice)
    topic = _topic()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/topic/{topic.machine_name}/submit',
                           data={'community_id': '9999', 'csrf_token': token})

    assert response.status_code == 404


def test_the_notification_toggle_subscribes_and_unsubscribes(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.post(f'/topic/{topic.id}/notification',
                               data={'csrf_token': token})
        assert response.status_code == 200
        assert render.call_args.args[0] == 'topic/_notification_toggle.html'
        subscription = NotificationSubscription.query.one()
        assert subscription.user_id == alice.id
        assert subscription.entity_id == topic.id
        assert subscription.name == topic.name

        client.post(f'/topic/{topic.id}/notification', data={'csrf_token': token})
        assert NotificationSubscription.query.count() == 0


def test_the_notification_toggle_by_get_or_without_a_token_is_refused(app, db_session):
    """A picture pointing at the toggle must not change a signed-in reader's subscription. The GET is a 404, not a 405:
    the topic page's own route takes any path under /topic/, and there is no topic of that name."""
    instance, alice, bob = _seed()
    topic = _topic()
    client = app.test_client()
    login(client, alice)

    assert client.get(f'/topic/{topic.id}/notification').status_code == 404
    assert client.post(f'/topic/{topic.id}/notification').status_code == 400
    assert NotificationSubscription.query.count() == 0


def test_the_notification_bell_is_a_form_carrying_the_token(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    with app.test_request_context('/'):
        login_user(alice)
        bell = render_template('topic/_notification_toggle.html', topic=topic)

    assert f'<form method="post" action="/topic/{topic.id}/notification"' in bell
    assert f'hx-post="/topic/{topic.id}/notification"' in bell
    assert 'name="csrf_token"' in bell
    assert 'href=' not in bell


def test_the_notification_bell_goes_back_to_the_page_without_scripts(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    client = app.test_client()
    login(client, alice)
    data = {'csrf_token': csrf(app, client), 'back': '1'}
    with app.test_request_context('/'):
        login_user(alice)
        assert 'name="back" value="1"' in render_template('topic/_notification_toggle.html', topic=topic)

    response = client.post(f'/topic/{topic.id}/notification', data=data)

    assert (response.status_code, response.headers['Location']) == (302, '/topics')
    assert NotificationSubscription.query.count() == 1


def test_a_notification_for_an_unknown_topic_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()
    login(client, alice)

    assert client.post('/topic/9999/notification', data={'csrf_token': csrf(app, client)}).status_code == 404


def test_a_suggestion_is_sent_to_the_site_contact(app, db_session):
    instance, alice, bob = _seed()
    _aged(alice)
    site = db.session.get(Site, 1)
    site.contact_email = 'admin@test.piefed.local'
    db.session.commit()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.topic.routes.send_topic_suggestion') as sender, \
         patch('app.topic.routes.render_template', return_value='rendered'):
        response = client.post('/topics/new',
                               data={'topic_name': 'Gardening',
                                     'communities_for_topic': 'a\nb',
                                     'csrf_token': token})

    assert response.status_code == 302
    assert response.headers['Location'] == '/topics'
    assert sender.call_count == 1
    assert sender.call_args.args[0] == 'a\nb'
    assert sender.call_args.args[2] == 'admin@test.piefed.local'
    assert sender.call_args.args[4] == 'Gardening'


def test_the_suggestion_form_renders_for_a_trustworthy_reader(app, db_session):
    instance, alice, bob = _seed()
    _aged(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topics/new')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'topic/suggest_topics.html'


def test_a_new_account_cannot_suggest_topics(app, db_session):
    """`trustworthy()` is false for an account less than a week old with a reputation under 100, as a new test user is.
    """
    instance, alice, bob = _seed()
    client = app.test_client()
    login(client, alice)

    response = client.get('/topics/new')

    assert response.status_code == 302
    assert response.headers['Location'] == '/topic/suggestion-denied'


def test_a_suggestion_that_fails_validation_sends_nothing(app, db_session):
    instance, alice, bob = _seed()
    _aged(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.topic.routes.send_topic_suggestion') as sender, \
         patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.post('/topics/new', data={'topic_name': '', 'csrf_token': token})

    assert response.status_code == 200
    assert render.call_args.args[0] == 'topic/suggest_topics.html'
    assert sender.call_count == 0


def test_the_denial_page_renders(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/suggestion-denied')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'topic/suggestion_denied.html'


def test_an_unrecognised_comment_sort_leaves_the_order_to_the_database(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'whatever')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/topic/{topic.machine_name}?content_type=comments&sort=nonsense')

    assert response.status_code == 200
    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['whatever']


@pytest.mark.usefixtures('nsfw_shown')
def test_a_content_warning_site_hides_only_bots_and_deletions_from_anonymous_readers(app, db_session):
    """A site that shows a content warning has already asked the reader about nsfw content."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1)[0]
    _reply(community, bob, post, 'nsfw one', nsfw=True)
    _reply(community, bob, post, 'bot one', from_bot=True)
    _reply(community, bob, post, 'plain one')
    client = app.test_client()

    # Only the route module's current_app is replaced: in the app's own config, CONTENT_WARNING would also make
    # login_required_if_private_instance redirect before the route runs.
    from unittest.mock import MagicMock
    module_app = MagicMock()
    module_app.config = dict(app.config, CONTENT_WARNING='this site contains adult content')
    with patch('app.topic.routes.render_template', return_value='rendered') as render, \
         patch('app.topic.routes.current_app', module_app):
        response = client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert response.status_code == 200
    bodies = sorted(c.body for c in render.call_args.kwargs['comments'].items)
    assert bodies == ['nsfw one', 'plain one']


def test_the_closing_abort_is_unreachable(app, db_session):
    """show_topic's last `else: abort(404)` cannot run. str.split never returns an empty list, so the loop over the path
    has either found a topic or already answered 404.
    """
    instance, alice, bob = _seed()
    client = app.test_client()

    assert ''.split('/') == ['']
    assert len(''.split('/')) == 1
    assert client.get('/topic/').status_code == 404



def test_a_path_in_capitals_with_padding_still_finds_its_topics(app, db_session):
    """People type these links, and a machine_name is stored in lower case."""
    instance, alice, bob = _seed()
    parent = _topic('technology')
    _topic('fediverse', parent=parent)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        response = client.get('/topic/Technology/%20FEDIVERSE%20')

    assert response.status_code == 200
    assert [crumb.text for crumb in render.call_args.kwargs['breadcrumbs']] == \
        ['Technology', 'Fediverse']


def test_a_three_level_breadcrumb_accumulates_the_path(app, db_session):
    """Three levels, because with two the trail has nothing to accumulate yet."""
    instance, alice, bob = _seed()
    parent = _topic('technology')
    child = _topic('fediverse', parent=parent)
    _topic('activitypub', parent=child)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get('/topic/technology/fediverse/activitypub')

    crumbs = render.call_args.kwargs['breadcrumbs']
    assert [crumb.url for crumb in crumbs] == \
        ['/topic/technology', '/topic/technology/fediverse', '']


def test_the_sidebar_lists_the_busiest_community_first(app, db_session):
    """The communities are made in the opposite order."""
    instance, alice, bob = _seed()
    topic = _topic()
    _community_in(topic, 'quiet', total_subscriptions_count=1)
    _community_in(topic, 'busy', total_subscriptions_count=50)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert [c.name for c in render.call_args.kwargs['topic_communities']] == ['busy', 'quiet']


def test_the_comments_tab_shows_only_this_topics_comments(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    other_topic = _topic('cooking')
    community = _community_in(topic)
    elsewhere = _community_in(other_topic, 'kitchen')
    post = _posts(community, alice, 1)[0]
    other_post = _posts(elsewhere, alice, 1, prefix='other')[0]
    _reply(community, bob, post, 'in this topic')
    _reply(elsewhere, bob, other_post, 'in another topic')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}?content_type=comments')

    assert [c.body for c in render.call_args.kwargs['comments'].items] == ['in this topic']


def test_a_url_with_no_recognisable_type_is_not_enclosed(app, db_session):
    """The URL's type cannot be guessed, and that must not fail the feed."""
    instance, alice, bob = _seed()
    topic = _topic()
    community = _community_in(topic)
    post = _posts(community, alice, 1, prefix='untyped')[0]
    post.url = 'https://example.test/thing.unknownextension'
    db.session.commit()
    client = app.test_client()

    response = client.get(f'/topic/{topic.machine_name}.rss')

    assert response.status_code == 200
    assert 'enclosure' not in response.get_data(as_text=True)


def test_the_private_community_placeholder_and_the_banned_filter_are_redundant(app, db_session):
    """Both show_topic and get_deduped_post_ids leave out banned and private communities. This checks the outcome, so it
    holds whichever of them does it.
    """
    instance, alice, bob = _seed()
    topic = _topic()
    banned = _community_in(topic, 'bannedcomm', banned=True)
    private = _community_in(topic, 'privatecomm', private=True)
    visible = _community_in(topic, 'visible')
    _posts(banned, alice, 1, prefix='banned')
    _posts(private, alice, 1, prefix='private')
    _posts(visible, alice, 1, prefix='visible')
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get(f'/topic/{topic.machine_name}')

    assert [p.title for p in render.call_args.kwargs['posts']] == ['visible 0']


def test_the_topic_feed_can_be_narrowed_to_one_language(app, db_session):
    """A post with no language counts as English."""
    instance, alice, bob = _seed()
    french = Language(code='fr', name='French')
    db.session.add(french)
    db.session.commit()
    community = _community_in(_topic())
    english, france = _posts(community, alice, 2)
    france.language_id = french.id
    db.session.commit()
    client = app.test_client()

    french_feed = client.get('/topic/fediverse.rss?lang=fr').data
    whole_feed = client.get('/topic/fediverse.rss').data

    assert b'post 1' in french_feed and b'post 0' not in french_feed
    assert b'post 1' in whole_feed and b'post 0' in whole_feed



def _canonical(render):
    from urllib.parse import urlsplit
    parts = urlsplit(render.call_args.kwargs['canonical'])
    assert parts.scheme in ('http', 'https') and parts.netloc
    return parts.path + (f'?{parts.query}' if parts.query else '')


@pytest.mark.parametrize('query', ['', '?sort=new', '?sort=hot&layout=masonry&content_type=posts&flair=x',
                                   '?page=0&layout=list', '?microblog_mode=1&sort=top'])
def test_every_option_of_a_topics_first_page_names_the_bare_topic_as_canonical(app, db_session, query):
    """Otherwise search engines file each sort and layout option as another copy of the page."""
    _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        assert client.get(f'/topic/fediverse{query}').status_code == 200

    assert _canonical(render) == '/topic/fediverse'


def test_a_sister_domain_names_the_default_domain_s_topic_page(app, db_session):
    from flask import current_app
    _seed()
    topic = _topic()
    _community_in(topic)
    canonical = _sister_request_canonical(app, '/topic/fediverse?layout=list', 'topic')
    assert canonical == f"https://{current_app.config['SERVER_NAME']}/topic/fediverse"


def _sister_request_canonical(app, path, module):
    """The canonical a listing names when a sister domain serves it. It should be the default domain's page, so that
    search engines index one copy instead of one per domain.
    """
    from app import cache
    from app.models import SiteDomain
    from app.storefront import clear_domain_cache
    db.session.add(SiteDomain(domain='sister.example', scheme='https', federates=True))
    db.session.commit()
    clear_domain_cache()
    cache.clear()
    with patch(f'app.{module}.routes.render_template', return_value='rendered') as render:
        assert app.test_client().get(path, base_url='https://sister.example').status_code == 200
    return render.call_args.kwargs['canonical']


def test_a_later_page_of_a_topic_keeps_its_page_in_the_canonical(app, db_session):
    """Topic pages count from 0, so ?page=1 is the second page."""
    _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get('/topic/fediverse?page=1&sort=new&layout=masonry')

    assert _canonical(render) == '/topic/fediverse?page=1'


def test_the_comments_listing_keeps_its_content_type_in_the_canonical(app, db_session):
    """The comments are a different page from the posts."""
    _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        client.get('/topic/fediverse?content_type=comments&sort=new')

    assert _canonical(render) == '/topic/fediverse?content_type=comments'


def test_a_sub_topics_canonical_is_its_normalised_path(app, db_session):
    """The path is rebuilt from the topics' machine names, so a differently written URL names the same page."""
    _seed()
    parent = _topic('tech')
    child = _topic('piracy', parent=parent)
    _community_in(child)
    client = app.test_client()

    with patch('app.topic.routes.render_template', return_value='rendered') as render:
        assert client.get('/topic/Tech/PIRACY?sort=new').status_code == 200

    assert _canonical(render) == '/topic/tech/piracy'


def test_the_topic_page_writes_the_canonical_link(app, db_session):
    """The template is not patched here: the page itself carries the link."""
    _seed()
    topic = _topic()
    _community_in(topic)
    client = app.test_client()

    page = client.get('/topic/fediverse?sort=new').data.decode()

    assert '<link rel="canonical" href="' in page
    assert '/topic/fediverse"' in page.split('<link rel="canonical" href="', 1)[1].split('>', 1)[0]
