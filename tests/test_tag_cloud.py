"""The tag cloud of a community, topic or feed (`tag_cloud` in app/tag/routes.py): which tags are in it, their counts
and relationships, whose cloud a reader may see, paging, and what the template is given.

render_template is patched, so the assertions are on its arguments.
"""
import pytest
from unittest.mock import patch

from app import db
from app.models import Site, Tag, post_tag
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
    """A post carrying `tag`, which may be a list of tags. Keyword arguments set columns on the post."""
    post = make_post(community, author,
                     ap_id=f'https://test.piefed.local/post/{title.replace(" ", "")}',
                     title=title)
    for key, value in kwargs.items():
        setattr(post, key, value)
    for one in (tag if isinstance(tag, list) else [tag]):
        db.session.execute(post_tag.insert().values(post_id=post.id, tag_id=one.id))
    db.session.commit()
    return post


def _names(render):
    return sorted(entry['text'] for entry in render.call_args.kwargs['tags_data'])


def _counts(render):
    return {entry['text']: entry['numPosts'] for entry in render.call_args.kwargs['tags_data']}



@pytest.mark.parametrize('page', ['abc', '', '1.5'])
def test_a_page_that_is_not_a_number_reads_as_the_first_page(app, db_session, page):
    instance, alice, bob = _seed()
    tag = _tag()
    community = make_community('microblogs')
    _tagged(tag, community, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/tags/cloud/community/{community.id}?page={page}')

    assert response.status_code == 200
    assert _names(render) == ['solarstorm']



def test_a_category_that_is_not_a_category_is_a_404(app, db_session):
    """Otherwise it would look like a real, empty cloud."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    client = app.test_client()

    response = client.get(f'/tags/cloud/nonsense/{community.id}')

    assert response.status_code == 404


@pytest.mark.parametrize('category', ['community', 'topic', 'feed'])
def test_each_category_the_route_does_understand_still_renders(app, db_session, category):
    """The positive control: refusing every category would pass the test above."""
    from tests.factories import make_feed_item, make_local_feed
    from app.models import Topic
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    if category == 'community':
        category_id = community.id
    elif category == 'topic':
        topic = Topic(name='Fediverse', machine_name='fediverse', num_communities=0,
                      show_posts_in_children=False)
        db.session.add(topic)
        db.session.commit()
        community.topic_id = topic.id
        db.session.commit()
        category_id = topic.id
    else:
        feed = make_local_feed('localfeed', public=True)
        make_feed_item(feed, community)
        category_id = feed.id
    tag = _tag()
    _tagged(tag, community, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/tags/cloud/{category}/{category_id}')

    assert response.status_code == 200
    assert _names(render) == ['solarstorm']


@pytest.mark.parametrize('category', ['community', 'topic', 'feed'])
def test_a_category_id_naming_nothing_is_a_404(app, db_session, category):
    instance, alice, bob = _seed()
    client = app.test_client()

    response = client.get(f'/tags/cloud/{category}/9999')

    assert response.status_code == 404



@pytest.mark.parametrize('column, value', [
    ('status', 0),
    ('visibility', 'unlisted'),
    ('deleted', True),
])
def test_the_cloud_does_not_offer_a_tag_that_leads_nowhere(app, db_session, column, value):
    """The tag page hides these posts, so a tag with no others would open an empty page."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    shown = _tag('shown')
    hidden = _tag('hidden')
    _tagged(shown, community, alice, 'a readable post')
    _tagged(hidden, community, alice, 'a hidden post', **{column: value})
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert _names(render) == ['shown']


def test_the_count_beside_a_tag_counts_only_the_posts_it_can_reach(app, db_session):
    """numPosts is the size the word is drawn at."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    tag = _tag()
    _tagged(tag, community, alice, 'first readable')
    _tagged(tag, community, alice, 'second readable')
    _tagged(tag, community, alice, 'unreviewed', status=0)
    _tagged(tag, community, alice, 'a toot', private=True, microblog=True,
            body_html='<p>toot</p>')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert _counts(render) == {'solarstorm': 3}


def test_a_banned_tag_is_not_in_the_cloud(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    good = _tag('goodtag')
    bad = _tag('badtag', banned=True)
    _tagged(good, community, alice, 'one post')
    _tagged(bad, community, alice, 'two post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert _names(render) == ['goodtag']



def test_a_banned_communitys_tag_cloud_is_empty(app, db_session):
    instance, alice, bob = _seed()
    tag = _tag()
    banned = make_community('bannedcomm')
    banned.banned = True
    db.session.commit()
    _tagged(tag, banned, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{banned.id}')

    assert _names(render) == []


def test_an_anonymous_reader_gets_no_cloud_for_a_private_community(app, db_session):
    """The cloud would tell anyone with the id what the members are talking about."""
    instance, alice, bob = _seed()
    tag = _tag()
    private = make_community('privatecomm')
    private.private = True
    db.session.commit()
    _tagged(tag, private, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{private.id}')

    assert _names(render) == []


@pytest.mark.parametrize('a_member, expected', [
    (True, ['solarstorm']),
    (False, []),
])
def test_a_private_communitys_cloud_belongs_to_its_members(app, db_session, a_member,
                                                           expected):
    from tests.factories import make_community_member
    instance, alice, bob = _seed()
    tag = _tag()
    private = make_community('privatecomm')
    private.private = True
    db.session.commit()
    _tagged(tag, private, alice, 'a post')
    if a_member:
        make_community_member(alice, private)
    client = app.test_client()
    login(client, alice)

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{private.id}')

    assert _names(render) == expected



def test_two_tags_on_one_post_are_related_in_both_directions(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    alpha = _tag('alpha')
    beta = _tag('beta')
    _tagged([alpha, beta], community, alice, 'shared post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert render.call_args.kwargs['tag_relationships'] == {alpha.id: {beta.id: 1},
                                                            beta.id: {alpha.id: 1}}


def test_tags_that_never_share_a_post_are_not_related(app, db_session):
    """A tag with no neighbours is absent from the mapping, not present with an empty one."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    alpha = _tag('alpha')
    beta = _tag('beta')
    _tagged(alpha, community, alice, 'alpha post')
    _tagged(beta, community, alice, 'beta post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert render.call_args.kwargs['tag_relationships'] == {}


@pytest.mark.parametrize('column, value', [
    ('status', 0),
    ('visibility', 'unlisted'),
    ('deleted', True),
])
def test_a_post_the_cloud_does_not_count_does_not_relate_its_tags(app, db_session,
                                                                  column, value):
    """Both tags are in the cloud through posts of their own. Only the post that joins them is hidden."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    alpha = _tag('alpha')
    beta = _tag('beta')
    _tagged(alpha, community, alice, 'alpha post')
    _tagged(beta, community, alice, 'beta post')
    _tagged([alpha, beta], community, alice, 'hidden shared post', **{column: value})
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert _names(render) == ['alpha', 'beta']
    assert render.call_args.kwargs['tag_relationships'] == {}


def test_the_empty_cloud_has_no_relationships_to_compute(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/tags/cloud/community/{community.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['tags_data'] == []
    assert render.call_args.kwargs['tag_relationships'] == {}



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
    (False, ['parenttag']),
    (True, ['childtag', 'parenttag']),
])
def test_a_topics_cloud_follows_the_tree_only_when_asked(app, db_session,
                                                         show_posts_in_children, expected):
    instance, alice, bob = _seed()
    parent = _topic('fediverse', show_posts_in_children=show_posts_in_children)
    child = _topic('microblogging', parent=parent)
    parent_community = _in_topic(parent, 'parentcomm')
    child_community = _in_topic(child, 'childcomm')
    _tagged(_tag('parenttag'), parent_community, alice, 'parent post')
    _tagged(_tag('childtag'), child_community, alice, 'child post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/topic/{parent.id}')

    assert _names(render) == expected


def test_a_topics_cloud_leaves_out_a_banned_community(app, db_session):
    instance, alice, bob = _seed()
    topic = _topic()
    good = _in_topic(topic, 'goodcomm')
    banned = _in_topic(topic, 'bannedcomm')
    banned.banned = True
    db.session.commit()
    _tagged(_tag('goodtag'), good, alice, 'good post')
    _tagged(_tag('bannedtag'), banned, alice, 'banned post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/topic/{topic.id}')

    assert _names(render) == ['goodtag']


@pytest.mark.parametrize('show_posts_in_children, expected', [
    (False, ['parenttag']),
    (True, ['childtag', 'parenttag']),
])
def test_a_feeds_cloud_follows_the_tree_only_when_asked(app, db_session,
                                                        show_posts_in_children, expected):
    from tests.factories import make_feed_item, make_local_feed
    instance, alice, bob = _seed()
    parent_feed = make_local_feed('parentfeed', public=True)
    parent_feed.show_posts_in_children = show_posts_in_children
    child_feed = make_local_feed('childfeed', public=True)
    child_feed.parent_feed_id = parent_feed.id
    db.session.commit()
    parent_community = make_community('parentcomm')
    child_community = make_community('childcomm')
    make_feed_item(parent_feed, parent_community)
    make_feed_item(child_feed, child_community)
    _tagged(_tag('parenttag'), parent_community, alice, 'parent post')
    _tagged(_tag('childtag'), child_community, alice, 'child post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/feed/{parent_feed.id}')

    assert _names(render) == expected


def test_the_cloud_shows_the_most_used_tag_first(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    busy = _tag('busytag')
    quiet = _tag('quiettag')
    _tagged(quiet, community, alice, 'one quiet post')
    for index in range(3):
        _tagged(busy, community, alice, f'busy post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    order = [entry['text'] for entry in render.call_args.kwargs['tags_data']]
    assert order == ['busytag', 'quiettag']


def test_the_cloud_stops_at_fifty_tags(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    for index in range(51):
        _tagged(_tag(f'tag{index:03d}'), community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert len(render.call_args.kwargs['tags_data']) == 50


def test_the_list_view_is_paged_and_its_links_keep_the_category(app, db_session):
    """Only the list is paged, so the links carry view=list. They must still name the same cloud."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    for index in range(51):
        _tagged(_tag(f'tag{index:03d}'), community, alice, f'post {index}')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}?view=list')
        next_url = render.call_args.kwargs['next_url']
        assert next_url == f'/tags/cloud/community/{community.id}?view=list&page=2'
        assert render.call_args.kwargs['prev_url'] is None
        client.get(next_url)
        assert render.call_args.kwargs['prev_url'] == (
            f'/tags/cloud/community/{community.id}?view=list&page=1')
        assert render.call_args.kwargs['next_url'] is None
        assert len(render.call_args.kwargs['tag_list'].items) == 1


def test_a_cloud_that_fits_on_one_page_offers_no_links(app, db_session):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    _tagged(_tag(), community, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert render.call_args.kwargs['next_url'] is None
    assert render.call_args.kwargs['prev_url'] is None


@pytest.mark.parametrize('view', ['cloud', 'list', None])
def test_the_requested_view_is_handed_to_the_template(app, db_session, view):
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    _tagged(_tag(), community, alice, 'a post')
    client = app.test_client()
    query = f'?view={view}' if view else ''

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}{query}')

    assert render.call_args.kwargs['view'] == (view or 'cloud')


@pytest.mark.parametrize('category', ['community', 'topic', 'feed'])
def test_the_subject_of_the_cloud_is_named_for_the_template(app, db_session, category):
    """Exactly one of the community, topic and feed arguments is set. The template takes its heading from that one."""
    from tests.factories import make_feed_item, make_local_feed
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    subject_ids = {'community': lambda: community.id}
    if category == 'topic':
        topic = _topic()
        community.topic_id = topic.id
        db.session.commit()
        subject_ids['topic'] = lambda: topic.id
    elif category == 'feed':
        feed = make_local_feed('localfeed', public=True)
        make_feed_item(feed, community)
        subject_ids['feed'] = lambda: feed.id
    _tagged(_tag(), community, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/{category}/{subject_ids[category]()}')

    kwargs = render.call_args.kwargs
    assert kwargs[category] is not None
    assert [name for name in ('community', 'topic', 'feed') if kwargs[name] is not None] == [category]
    assert kwargs['category'] == category
    assert kwargs['title'] == f'{category.capitalize()} tags'


def test_a_private_instance_refuses_an_anonymous_reader_the_cloud(app, db_session):
    instance, alice, bob = _seed()
    site = db.session.get(Site, 1)
    site.private_instance = True
    db.session.commit()
    community = make_community('microblogs')
    client = app.test_client()

    response = client.get(f'/tags/cloud/community/{community.id}')

    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']



def test_the_cloud_draws_the_tags_lowercase_name(app, db_session):
    """`Tag.name` is the lowercase form and `Tag.display_as` keeps the capitals. This is the only test here whose tag
    has two different forms.
    """
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    tag = _tag('SolarStorm')
    _tagged(tag, community, alice, 'a post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert tag.display_as == 'SolarStorm'
    assert _names(render) == ['solarstorm']


def test_a_private_community_in_a_topic_does_not_relate_its_tags(app, db_session):
    """This needs a cloud of more than one community: with a single private one there are no tags, and nothing is
    related anyway. Both tags are in the cloud through the public community.
    """
    instance, alice, bob = _seed()
    topic = _topic()
    public = _in_topic(topic, 'publiccomm')
    private = _in_topic(topic, 'privatecomm')
    private.private = True
    db.session.commit()
    alpha = _tag('alpha')
    beta = _tag('beta')
    _tagged(alpha, public, alice, 'alpha post')
    _tagged(beta, public, alice, 'beta post')
    _tagged([alpha, beta], private, alice, 'private shared post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/topic/{topic.id}')

    assert _names(render) == ['alpha', 'beta']
    assert render.call_args.kwargs['tag_relationships'] == {}


def test_a_tag_that_is_not_in_the_cloud_is_not_related_to_one_that_is(app, db_session):
    """Otherwise the cloud would draw a link to a tag that is not there. A banned tag can share a post and still be left
    out.
    """
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    shown = _tag('shown')
    banned = _tag('bannedtag', banned=True)
    _tagged([shown, banned], community, alice, 'shared post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    assert _names(render) == ['shown']
    assert render.call_args.kwargs['tag_relationships'] == {}


def test_a_topics_cloud_draws_relationships_at_all(app, db_session):
    """The topic's community ids are read twice, for the counts and for the relationships, so they must be a list and
    not a query result that can be read once.
    """
    instance, alice, bob = _seed()
    topic = _topic()
    community = _in_topic(topic, 'publiccomm')
    alpha = _tag('alpha')
    beta = _tag('beta')
    _tagged([alpha, beta], community, alice, 'shared post')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/topic/{topic.id}')

    assert render.call_args.kwargs['tag_relationships'] == {alpha.id: {beta.id: 1},
                                                            beta.id: {alpha.id: 1}}


def test_the_cloud_and_its_list_have_one_order_with_ties_by_name(app, db_session):
    """Most used first, then by name, as in the list of all tags; the tags are made in another order."""
    instance, alice, bob = _seed()
    community = make_community('microblogs')
    tied = [_tag(name) for name in ('delta', 'alpha', 'charlie', 'bravo')]
    busy = _tag('zulu')
    _tagged(tied + [busy], community, alice, 'one')
    _tagged(busy, community, alice, 'two')
    client = app.test_client()

    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        client.get(f'/tags/cloud/community/{community.id}')

    expected = ['zulu', 'alpha', 'bravo', 'charlie', 'delta']
    assert [entry['text'] for entry in render.call_args.kwargs['tags_data']] == expected
    assert [tag.name for tag, _count in render.call_args.kwargs['tag_list'].items] == expected
