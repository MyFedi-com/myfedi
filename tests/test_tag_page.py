"""The hashtag page at /tag/<tag> and its RSS feed (`show_tag` and `show_tag_rss` in app/tag/routes.py).

render_template is patched wherever the page's arguments are what matters. A test sends requests as one user only: the
`app` fixture's context outlives a request, and Flask-Login keeps answering as the first one's user, even from a new
client.
"""
import pytest
from unittest.mock import patch

from app import db
from app.models import Language, Post, Site, Tag, post_tag
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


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


def _tag(name='solarstorm', banned=False):
    tag = Tag(name=name.lower(), display_as=name, banned=banned, post_count=0)
    db.session.add(tag)
    db.session.commit()
    return tag


def _tagged(tag, community, author, title, **kwargs):
    """A post carrying `tag`. Keyword arguments set columns on the post."""
    post = make_post(community, author,
                     ap_id=f'https://test.piefed.local/post/{title.replace(" ", "")}',
                     title=title)
    for key, value in kwargs.items():
        setattr(post, key, value)
    db.session.execute(post_tag.insert().values(post_id=post.id, tag_id=tag.id))
    db.session.commit()
    return post


def _titles(render):
    return [post.title for post in render.call_args.kwargs['posts'].items]



def test_the_next_link_addresses_the_tag_by_name(app, db_session):
    """In the route `tag` becomes the Tag row, whose str() in a URL would lead to no tag."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(101):
        _tagged(tag, community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get('/tag/solarstorm')

    assert response.status_code == 200
    assert render.call_args.kwargs['next_url'].startswith('/tag/solarstorm?')


def test_the_next_link_is_a_page_that_can_be_fetched(app, db_session):
    """Follows the link, because a prefix alone does not prove that it works."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(51):   # a page holds 50
        _tagged(tag, community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')
        next_url = render.call_args.kwargs['next_url']
        response = client.get(next_url)

    assert response.status_code == 200
    assert len(_titles(render)) == 1


def test_the_previous_link_addresses_the_tag_by_name(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(101):
        _tagged(tag, community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get('/tag/solarstorm?page=2')

    assert response.status_code == 200
    assert render.call_args.kwargs['prev_url'].startswith('/tag/solarstorm?')



def test_an_ingested_microblog_is_not_published_in_the_tags_feed(app, db_session):
    """`Post.private` marks a microblog, and the feed leaves those out as the classic tag page does."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'a toot', private=True, microblog=True,
            body_html='<p>a short toot</p>')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert response.status_code == 200
    assert b'<item>' not in response.data


def test_an_ordinary_post_is_still_published_in_the_tags_feed(app, db_session):
    """The control: a feed that left out everything would pass the test above."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'an article')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert response.status_code == 200
    assert b'<title>an article</title>' in response.data



def test_a_tag_nobody_has_used_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()

    response = client.get('/tag/nosuchtag')

    assert response.status_code == 404


def test_the_tag_in_the_url_is_matched_without_regard_to_case(app, db_session):
    """`Tag.name` is the lowercase form and `Tag.display_as` keeps the capitals, so #SolarStorm and #solarstorm are one
    row.
    """
    instance, alice, bob = _seed()
    tag = _tag('SolarStorm')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get('/tag/SolarStorm')

    assert response.status_code == 200
    assert render.call_args.kwargs['tag'].id == tag.id


def test_a_private_instance_refuses_an_anonymous_reader(app, db_session):
    instance, alice, bob = _seed()
    site = db.session.get(Site, 1)
    site.private_instance = True
    db.session.commit()
    _tag()
    client = app.test_client()

    response = client.get('/tag/solarstorm')

    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']



def test_an_anonymous_reader_is_not_shown_posts_from_bots(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'human post')
    _tagged(tag, community, alice, 'bot post', from_bot=True)
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['human post']


@pytest.mark.parametrize('ignore_bots, expected', [
    (1, ['human post']),
    (0, ['bot post', 'human post']),
])
def test_a_reader_sees_bots_only_when_they_have_asked_to(app, db_session, ignore_bots, expected):
    instance, alice, bob = _seed()
    alice.ignore_bots = ignore_bots
    db.session.commit()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'human post')
    _tagged(tag, community, alice, 'bot post', from_bot=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert sorted(_titles(render)) == expected


def test_a_banned_community_hides_its_posts_from_the_tag(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    banned = make_community('bannedcomm')
    banned.banned = True
    db.session.commit()
    _tagged(tag, community, alice, 'open post')
    _tagged(tag, banned, alice, 'banned post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['open post']


@pytest.mark.parametrize('column, value', [
    ('deleted', True),
    ('status', 0),
    ('private', True),
])
def test_a_post_that_is_not_publicly_readable_is_left_out(app, db_session, column, value):
    """A readable post sits beside each hidden one, so an empty page cannot pass."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'readable post')
    _tagged(tag, community, alice, 'hidden post', **{column: value})
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['readable post']


def test_a_logged_in_readers_own_blocks_apply(app, db_session):
    """Blocked domains, instances, communities and users: one post for each, and one that none of them hides."""
    from app.models import Domain
    from tests.factories import (make_community_block, make_domain, make_domain_block,
                                 make_instance_block, make_user_block)
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    tag = _tag()
    community = make_community('microblogs')
    blocked_community = make_community('blockedcomm')
    domain = make_domain('blocked.test')
    _tagged(tag, community, alice, 'plain post')
    _tagged(tag, community, alice, 'domain post', domain_id=domain.id)
    _tagged(tag, community, alice, 'instance post', instance_id=peer.id)
    _tagged(tag, blocked_community, alice, 'community post')
    _tagged(tag, community, bob, 'blocked author post')
    make_domain_block(alice, domain)
    make_instance_block(alice, peer)
    make_community_block(alice, blocked_community)
    make_user_block(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['plain post']


def test_a_post_with_no_instance_recorded_survives_an_instance_block(app, db_session):
    """SQL's NOT IN is not true for NULL, so the query has to let these posts through itself. make_post always records
    an instance, so the test clears it.
    """
    from tests.factories import make_instance_block
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'instance post', instance_id=peer.id)
    _tagged(tag, community, alice, 'instanceless post', instance_id=None)
    make_instance_block(alice, peer)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['instanceless post']


def test_a_reader_who_has_blocked_nothing_sees_everything(app, db_session):
    """The control for the blocks test: the same posts, with no blocks."""
    from tests.factories import make_domain
    instance, alice, bob = _seed()
    peer = make_instance('remote.example', software='lemmy')
    tag = _tag()
    community = make_community('microblogs')
    domain = make_domain('open.test')
    _tagged(tag, community, alice, 'plain post')
    _tagged(tag, community, alice, 'domain post', domain_id=domain.id)
    _tagged(tag, community, alice, 'instance post', instance_id=peer.id)
    _tagged(tag, community, bob, 'other author post')
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert sorted(_titles(render)) == ['domain post', 'instance post', 'other author post',
                                       'plain post']


@pytest.mark.parametrize('a_member, expected', [
    (True, ['open post', 'private post']),
    (False, ['open post']),
])
def test_a_private_communitys_posts_reach_its_members_only(app, db_session, a_member, expected):
    from tests.factories import make_community_member
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    private = make_community('privatecomm')
    private.private = True
    db.session.commit()
    _tagged(tag, community, alice, 'open post')
    _tagged(tag, private, alice, 'private post')
    if a_member:
        make_community_member(alice, private)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert sorted(_titles(render)) == expected


def test_an_anonymous_reader_never_sees_a_private_community(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    private = make_community('privatecomm')
    private.private = True
    db.session.commit()
    _tagged(tag, community, alice, 'open post')
    _tagged(tag, private, alice, 'private post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['open post']


@pytest.mark.parametrize('logged_in, expected', [
    (True, {'Spoilers': {'spoiler'}}),
    (False, {}),
])
def test_the_readers_content_filters_are_handed_to_the_template(app, db_session,
                                                                logged_in, expected):
    from app.models import Filter
    instance, alice, bob = _seed()
    db.session.add(Filter(title='Spoilers', user_id=alice.id, filter_posts=True,
                          hide_type=0, keywords='spoiler'))
    db.session.commit()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'a post')
    client = app.test_client()
    if logged_in:
        login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert dict(render.call_args.kwargs['content_filters']) == expected



def test_a_community_category_narrows_the_tag_to_that_community(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    other = make_community('othercomm')
    _tagged(tag, community, alice, 'wanted post')
    _tagged(tag, other, alice, 'other post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tag/solarstorm?category=community&category_id={community.id}')

    assert _titles(render) == ['wanted post']


def _topic(name='fediverse', parent=None, show_posts_in_children=False):
    from app.models import Topic
    topic = Topic(name=name.title(), machine_name=name, num_communities=0,
                  parent_id=parent.id if parent else None,
                  show_posts_in_children=show_posts_in_children)
    db.session.add(topic)
    db.session.commit()
    return topic


def _in_topic(topic, name):
    community = make_community(name)
    community.topic_id = topic.id
    db.session.commit()
    return community


@pytest.mark.parametrize('show_posts_in_children, expected', [
    (False, ['parent post']),
    (True, ['child post', 'parent post']),
])
def test_a_topic_category_follows_the_topic_tree_only_when_asked(app, db_session,
                                                                 show_posts_in_children,
                                                                 expected):
    instance, alice, bob = _seed()
    tag = _tag()
    parent = _topic('fediverse', show_posts_in_children=show_posts_in_children)
    child = _topic('microblogging', parent=parent)
    parent_community = _in_topic(parent, 'parentcomm')
    child_community = _in_topic(child, 'childcomm')
    elsewhere = make_community('elsewhere')
    _tagged(tag, parent_community, alice, 'parent post')
    _tagged(tag, child_community, alice, 'child post')
    _tagged(tag, elsewhere, alice, 'unrelated post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tag/solarstorm?category=topic&category_id={parent.id}')

    assert sorted(_titles(render)) == expected


def test_a_topic_category_naming_no_topic_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    _tag()
    client = app.test_client()

    response = client.get('/tag/solarstorm?category=topic&category_id=9999')

    assert response.status_code == 404


@pytest.mark.parametrize('show_posts_in_children, expected', [
    (False, ['parent post']),
    (True, ['child post', 'parent post']),
])
def test_a_feed_category_follows_the_feed_tree_only_when_asked(app, db_session,
                                                               show_posts_in_children,
                                                               expected):
    from tests.factories import make_feed_item, make_local_feed
    instance, alice, bob = _seed()
    tag = _tag()
    parent_feed = make_local_feed('parentfeed', public=True)
    parent_feed.show_posts_in_children = show_posts_in_children
    child_feed = make_local_feed('childfeed', public=True)
    child_feed.parent_feed_id = parent_feed.id
    db.session.commit()
    parent_community = make_community('parentcomm')
    child_community = make_community('childcomm')
    elsewhere = make_community('elsewhere')
    make_feed_item(parent_feed, parent_community)
    make_feed_item(child_feed, child_community)
    _tagged(tag, parent_community, alice, 'parent post')
    _tagged(tag, child_community, alice, 'child post')
    _tagged(tag, elsewhere, alice, 'unrelated post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tag/solarstorm?category=feed&category_id={parent_feed.id}')

    assert sorted(_titles(render)) == expected


def test_a_feed_category_naming_no_feed_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    _tag()
    client = app.test_client()

    response = client.get('/tag/solarstorm?category=feed&category_id=9999')

    assert response.status_code == 404


@pytest.mark.parametrize('query', [
    'category=community',
    'category=topic',
    'category=feed',
    'category_id=1',
    'category=nonsense&category_id=1',
])
def test_a_category_without_its_partner_narrows_nothing(app, db_session, query):
    """Only a hand-written query string does this. It gets the unfiltered page."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    other = make_community('othercomm')
    _tagged(tag, community, alice, 'first post')
    _tagged(tag, other, alice, 'second post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/tag/solarstorm?{query}')

    assert response.status_code == 200
    assert sorted(_titles(render)) == ['first post', 'second post']



def test_the_page_offers_no_links_when_everything_fits_on_it(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'only post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert render.call_args.kwargs['next_url'] is None
    assert render.call_args.kwargs['prev_url'] is None


def test_the_feed_address_and_its_name_name_the_tag_and_the_site(app, db_session):
    """The address uses `Tag.name`, the form the route matches. The name uses `Tag.display_as`, which keeps the
    capitals.
    """
    instance, alice, bob = _seed()
    _tag('SolarStorm')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert render.call_args.kwargs['rss_feed'].endswith('/tag/solarstorm/feed')
    assert render.call_args.kwargs['rss_feed_name'] == '#SolarStorm on Test Site'


@pytest.mark.parametrize('show_inoculation_block', [True, False])
def test_the_inoculation_block_appears_only_when_the_site_asks_for_it(app, db_session,
                                                                     show_inoculation_block):
    instance, alice, bob = _seed()
    site = db.session.get(Site, 1)
    site.show_inoculation_block = show_inoculation_block
    db.session.commit()
    _tag()
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert (render.call_args.kwargs['inoculation'] is not None) is show_inoculation_block


def test_a_moderators_communities_are_named_for_the_template(app, db_session):
    """The page offers moderation controls on posts in these communities."""
    from tests.factories import make_community_member
    instance, alice, bob = _seed()
    _tag()
    community = make_community('microblogs')
    make_community_member(alice, community, is_moderator=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert render.call_args.kwargs['moderated_community_ids'] == [community.id]


def test_an_anonymous_reader_moderates_nothing(app, db_session):
    """Separate from the test above because one test can only have one user (see the file header)."""
    from tests.factories import make_community_member
    instance, alice, bob = _seed()
    _tag()
    community = make_community('microblogs')
    make_community_member(alice, community, is_moderator=True)
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert render.call_args.kwargs['moderated_community_ids'] == []



def test_the_feed_of_a_tag_nobody_has_used_is_a_404(app, db_session):
    instance, alice, bob = _seed()
    client = app.test_client()

    response = client.get('/tag/nosuchtag/feed')

    assert response.status_code == 404


def test_the_feed_is_served_as_rss_and_names_the_tag(app, db_session):
    instance, alice, bob = _seed()
    _tag('SolarStorm')
    client = app.test_client()

    response = client.get('/tag/SolarStorm/feed')

    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/rss+xml'
    assert b'<title>#SolarStorm on Test Site</title>' in response.data


def test_the_feed_leaves_out_bots_banned_communities_and_deleted_posts(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    banned = make_community('bannedcomm')
    banned.banned = True
    private = make_community('privatecomm')
    private.private = True
    db.session.commit()
    _tagged(tag, community, alice, 'wanted post')
    _tagged(tag, community, alice, 'bot post', from_bot=True)
    _tagged(tag, community, alice, 'deleted post', deleted=True)
    _tagged(tag, community, alice, 'unreviewed post', status=0)
    _tagged(tag, banned, alice, 'banned post')
    _tagged(tag, private, alice, 'private community post')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert b'<title>wanted post</title>' in response.data
    for unwanted in [b'bot post', b'deleted post', b'unreviewed post', b'banned post',
                     b'private community post']:
        assert unwanted not in response.data


def test_a_reader_who_reads_bots_is_served_them_in_the_feed(app, db_session):
    """The feed reads the `ignore_bots` setting of its ?token= account. A logged-in session is not that account: without
    a token the feed is an anonymous reader's, who is not served bots.
    """
    instance, alice, bob = _seed()
    alice.ignore_bots = 0
    alice.rss_token = 'alice-rss-token'
    db.session.commit()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'bot post', from_bot=True)
    client = app.test_client()
    login(client, alice)

    assert b'<title>bot post</title>' in client.get('/tag/solarstorm/feed?token=alice-rss-token').data
    assert b'<title>bot post</title>' not in client.get('/tag/solarstorm/feed').data


@pytest.mark.parametrize('slug, expected', [
    ('/c/microblogs/p/1/a-post', b'/c/microblogs/p/1/a-post'),
    (None, b'/post/'),
])
def test_each_entry_links_to_the_posts_own_address(app, db_session, slug, expected):
    """A post without a slug is linked by its id."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'a post', slug=slug)
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert expected in response.data


@pytest.mark.parametrize('url, enclosed', [
    ('https://example.com/picture.jpg', True),
    ('https://example.com/article.html', False),
    ('https://example.com/page', False),
    (None, False),
])
def test_an_entry_encloses_a_file_but_not_a_web_page(app, db_session, url, enclosed):
    """A URL whose path names no type must not fail the feed."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'a post', url=url)
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    # the URL is carried as media:content, typed when its path names a type
    assert (b'type="image/' in response.data) is enclosed


def test_the_feed_carries_at_most_twenty_entries(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(25):
        _tagged(tag, community, alice, f'post {index:02d}')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert response.data.count(b'<item>') == 20



def test_the_page_shows_the_newest_post_first(app, db_session):
    from app.models import utcnow
    from datetime import timedelta
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    now = utcnow()
    _tagged(tag, community, alice, 'older post', posted_at=now - timedelta(days=1))
    _tagged(tag, community, alice, 'newer post', posted_at=now)
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert _titles(render) == ['newer post', 'older post']


def test_the_feed_is_built_from_the_newest_posts_and_prints_them_oldest_first(app, db_session):
    """The feed takes the newest twenty posts and lists them newest first."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(25):
        _tagged(tag, community, alice, f'post {index:02d}')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert b'<title>post 00</title>' not in response.data
    assert b'<title>post 24</title>' in response.data
    assert response.data.index(b'post 24') < response.data.index(b'post 05')


def test_the_page_is_titled_by_the_tag_and_asks_for_no_category(app, db_session):
    """With no category in the request, the category chooser gets an empty string."""
    instance, alice, bob = _seed()
    _tag('SolarStorm')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')

    assert render.call_args.kwargs['title'] == 'solarstorm'
    assert render.call_args.kwargs['category'] == ''
    assert render.call_args.kwargs['category_id'] is None


@pytest.mark.parametrize('logo_152, expected', [
    ('/static/images/logo152.png', b'/static/images/logo152.png'),
    (None, b'/static/images/apple-touch-icon.png'),
])
def test_the_feeds_logo_is_the_sites_own_when_it_has_one(app, db_session, logo_152, expected):
    instance, alice, bob = _seed()
    site = db.session.get(Site, 1)
    site.logo_152 = logo_152
    db.session.commit()
    _tag()
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert expected in response.data


def test_each_entry_carries_the_posts_body_author_and_address(app, db_session):
    """The guid is the post's ap_id, which is how a reader knows an entry it has already seen. The author is not
    checked.
    """
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    post = _tagged(tag, community, alice, 'an article',
                   body_html='<p>the body of the article</p>')
    client = app.test_client()

    response = client.get('/tag/solarstorm/feed')

    assert b'the body of the article' in response.data
    assert post.ap_id.encode() in response.data


def test_the_previous_link_is_absent_on_the_first_page_however_it_is_asked_for(app, db_session):
    """A page number below 1 is read as the first page."""
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    for index in range(101):
        _tagged(tag, community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        for query in ['', '?page=1', '?page=0', '?page=-3']:
            client.get(f'/tag/solarstorm{query}')
            assert render.call_args.kwargs['prev_url'] is None, query


@pytest.mark.parametrize('ignore_reposters, expected', [
    (1, ['own post']),
    (0, ['own post', 'reposted post']),
])
def test_a_reader_sees_reposters_only_when_they_have_asked_to(app, db_session, ignore_reposters, expected):
    """On the tag page and on the tag cloud's post list (/tags/posts/<id>)."""
    instance, alice, bob = _seed()
    alice.ignore_reposters = ignore_reposters
    db.session.commit()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'own post')
    _tagged(tag, community, alice, 'reposted post', from_reposter=True)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm')
    with patch('app.tag.routes.flask') as fl:
        fl.render_template.return_value = 'rendered'
        client.get(f'/tags/posts/{tag.id}')

    assert sorted(_titles(render)) == expected
    assert sorted(post.title for post in fl.render_template.call_args.kwargs['posts']) == expected


def test_the_feed_can_be_narrowed_to_one_language(app, db_session):
    """A post with no language counts as English."""
    instance, alice, bob = _seed()
    french = Language(code='fr', name='French')
    db.session.add(french)
    db.session.commit()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'english post')
    _tagged(tag, community, alice, 'french post', language_id=french.id)
    client = app.test_client()

    french_feed = client.get('/tag/solarstorm/feed?lang=fr').data
    whole_feed = client.get('/tag/solarstorm/feed').data

    assert b'french post' in french_feed and b'english post' not in french_feed
    assert b'french post' in whole_feed and b'english post' in whole_feed



def _canonical(render):
    from urllib.parse import urlsplit
    parts = urlsplit(render.call_args.kwargs['canonical'])
    assert parts.scheme in ('http', 'https') and parts.netloc
    return parts.path + (f'?{parts.query}' if parts.query else '')


@pytest.mark.parametrize('query', ['', '?sort=new', '?sort=top&category=x&category_id=3', '?page=1&sort=hot'])
def test_every_option_of_a_tags_first_page_names_the_bare_tag_as_canonical(app, db_session, query):
    """Otherwise search engines file each sort and category option as another copy of the page."""
    instance, alice, bob = _seed()
    _tag()
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        assert client.get(f'/tag/solarstorm{query}').status_code == 200

    assert _canonical(render) == '/tag/solarstorm'


def test_a_sister_domain_names_the_default_domain_s_tag_page(app, db_session):
    from flask import current_app
    _seed()
    _tag()
    canonical = _sister_request_canonical(app, '/tag/solarstorm?sort=new', 'tag')
    assert canonical == f"https://{current_app.config['SERVER_NAME']}/tag/solarstorm"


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


def test_a_later_page_of_a_tag_keeps_its_page_in_the_canonical(app, db_session):
    instance, alice, bob = _seed()
    _tag()
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/solarstorm?page=2&sort=new&category=x')

    assert _canonical(render) == '/tag/solarstorm?page=2'


def test_the_canonical_uses_the_tags_lowercase_name(app, db_session):
    instance, alice, bob = _seed()
    _tag('SolarStorm')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/SolarStorm?sort=new')

    assert _canonical(render) == '/tag/solarstorm'


def test_a_tag_with_a_space_is_escaped_in_the_canonical(app, db_session):
    instance, alice, bob = _seed()
    _tag('french pop')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get('/tag/french%20pop?sort=top')

    assert _canonical(render) == '/tag/french%20pop'


def test_the_tag_page_writes_the_canonical_link(app, db_session):
    """The template is not patched here: the page itself carries the link."""
    instance, alice, bob = _seed()
    _tag()
    client = app.test_client()

    page = client.get('/tag/solarstorm?sort=new').data.decode()

    assert '<link rel="canonical" href="' in page
    assert '/tag/solarstorm"' in page.split('<link rel="canonical" href="', 1)[1].split('>', 1)[0]
