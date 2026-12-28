"""The ActivityPub collections of communities, users and feeds: outbox, featured, moderators, followers and
following.

Covers who is listed, which actors have no collection (404), outbox paging, and the Cache-Control and Vary
headers. Post serialisers are doubled where a test needs only the order or count of the items.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import Post, UserBlock
from tests.factories import make_community, make_post, make_user
from tests.test_actor_profiles import seed_actors


def collection_get(app, path):
    """GET a collection as a peer does. Without the ActivityPub Accept header it redirects to the owner's HTML
    page.
    """
    with app.test_client() as client:
        return client.get(path, headers={'Accept': 'application/activity+json'})


@pytest.mark.parametrize('path, page', [
    ('/c/books/outbox', '/c/books'), ('/c/books/featured', '/c/books'),
    ('/c/books/moderators', '/c/books'), ('/c/books/followers', '/c/books'),
    ('/u/alice/outbox', '/u/alice'), ('/u/alice/followers', '/u/alice'),
    ('/f/news/outbox', '/f/news'), ('/f/news/following', '/f/news'),
    ('/f/news/moderators', '/f/news'), ('/f/news/followers', '/f/news'),
])
def test_a_browser_asking_for_a_collection_is_sent_to_its_page(app, db_session, path, page):
    seed_actors()
    with app.test_client() as client:
        response = client.get(path, headers={'Accept': 'text/html'})

    assert response.status_code == 302
    assert response.headers['Location'] == page


@pytest.mark.parametrize('path', ['/c/books/outbox', '/c/books/featured', '/c/books/moderators',
                                  '/c/books/followers', '/f/news/outbox', '/f/news/following',
                                  '/f/news/moderators', '/f/news/followers'])
def test_a_collection_varies_on_accept(app, db_session, path):
    """The answer depends on Accept, so a shared cache must not hand this JSON to a browser. Flask-Compress adds
    Accept-Encoding to every Vary.
    """
    site, instance = seed_actors()
    seed_local_community('books')
    feed = _seed_local_feed('news', public=True)
    feed.user_id = make_user(instance, 'feedowner', local=True).id
    db.session.commit()

    response = collection_get(app, path)

    assert response.status_code == 200
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def seed_local_community(name='books'):
    """A local community that the collection lookups resolve."""
    community = make_community(name=name, host='test.piefed.local')
    db.session.commit()
    return community


def test_a_local_community_outbox_is_served(app, db_session):
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['id'] == 'https://test.piefed.local/c/books/outbox'


def test_an_unknown_community_outbox_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/c/nosuch/outbox')

    assert response.status_code == 404


def test_a_banned_community_outbox_is_404(app, db_session):
    seed_actors()
    community = seed_local_community('books')
    community.banned = True
    db.session.commit()

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 404


def test_a_remote_community_outbox_is_404(app, db_session):
    """`ap_id` marks a community as remote; `make_community` leaves it unset."""
    seed_actors()
    community = seed_local_community('books')
    community.ap_id = 'books@peer.example'
    db.session.commit()

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 404


def test_the_community_outbox_sets_its_cache_control(app, db_session):
    """Every collection has the same max-age, from the Cache-Control table in app/activitypub/routes.py."""
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


def test_sticky_posts_come_before_the_rest(app, db_session, monkeypatch):
    """`post_to_activity` returns a marker, so the order can be seen."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    plain = make_post(community, user, 'https://test.piefed.local/post/1')
    sticky = make_post(community, user, 'https://test.piefed.local/post/2')
    sticky.sticky = True
    plain.sticky = False
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: f'AP:{post.ap_id}')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    items = response.json['orderedItems']
    assert items == ['AP:https://test.piefed.local/post/2',
                     'AP:https://test.piefed.local/post/1']


def test_a_deleted_post_is_excluded(app, db_session, monkeypatch):
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.deleted = True
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []
    assert response.json['totalItems'] == 0


def test_a_post_under_review_is_excluded(app, db_session, monkeypatch):
    """`status` defaults to published, so it is set to 0 (reviewing)."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.status = 0
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_a_post_in_another_community_is_excluded(app, db_session, monkeypatch):
    """Every other test here seeds one community, so only this one exercises the community filter."""
    seed_actors()
    seed_local_community('books')
    other = make_community(name='films', host='test.piefed.local')
    user = make_user(None, 'author', local=True)
    make_post(other, user, 'https://test.piefed.local/post/1')
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_a_deleted_sticky_post_is_excluded(app, db_session, monkeypatch):
    """As above, for a pinned post, which the outbox lists first."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.sticky = True
    post.deleted = True
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_a_sticky_post_under_review_is_excluded(app, db_session, monkeypatch):
    """As above, for a pinned post, which the outbox lists first."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.sticky = True
    post.status = 0
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_a_sticky_post_in_another_community_is_excluded(app, db_session, monkeypatch):
    """As above, for a pinned post, which the outbox lists first."""
    seed_actors()
    seed_local_community('books')
    other = make_community(name='films', host='test.piefed.local')
    user = make_user(None, 'author', local=True)
    post = make_post(other, user, 'https://test.piefed.local/post/1')
    post.sticky = True
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_the_outbox_counts_every_eligible_post_but_inlines_fifty(app, db_session, monkeypatch):
    """`totalItems` counts every post the outbox would list; `orderedItems` holds the first page. The deleted,
    under-review and foreign posts must not be counted.
    """
    seed_actors()
    community = seed_local_community('books')
    other = make_community(name='films', host='test.piefed.local')
    user = make_user(None, 'author', local=True)
    for n in range(51):
        make_post(community, user, f'https://test.piefed.local/post/{n}')
    make_post(community, user, 'https://test.piefed.local/post/deleted').deleted = True
    make_post(community, user, 'https://test.piefed.local/post/review').status = 0
    make_post(other, user, 'https://test.piefed.local/post/foreign')
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity',
                        lambda post, community: 'AP')

    response = collection_get(app, '/c/books/outbox')

    assert response.status_code == 200
    assert response.json['totalItems'] == 51
    assert len(response.json['orderedItems']) == 50


def test_the_featured_collection_lists_sticky_posts(app, db_session, monkeypatch):
    """Items are rendered with `post_to_page`, not the outbox's `post_to_activity`."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.sticky = True
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_page',
                        lambda post: f'PAGE:{post.ap_id}')

    response = collection_get(app, '/c/books/featured')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['orderedItems'] == ['PAGE:https://test.piefed.local/post/1']


def test_a_non_sticky_post_is_not_featured(app, db_session, monkeypatch):
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.sticky = False
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_page', lambda post: 'PAGE')

    response = collection_get(app, '/c/books/featured')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_a_featured_post_under_review_is_withheld(app, db_session, monkeypatch):
    """A pinned post still under review is hidden from the outbox, so it must not appear here."""
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    post = make_post(community, user, 'https://test.piefed.local/post/1')
    post.sticky = True
    post.status = 0
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_page', lambda post: 'PAGE')

    response = collection_get(app, '/c/books/featured')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_the_featured_collection_sets_the_collection_cache_control(app, db_session, monkeypatch):
    seed_actors()
    seed_local_community('books')
    monkeypatch.setattr(activitypub_routes, 'post_to_page', lambda post: 'PAGE')

    response = collection_get(app, '/c/books/featured')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


def test_an_unknown_community_featured_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/c/nosuch/featured')

    assert response.status_code == 404


def test_the_moderators_collection_lists_moderator_urls(app, db_session):
    site, instance = seed_actors()
    community = seed_local_community('books')
    from tests.factories import make_community_member
    mod = make_user(instance, 'mod', local=True)
    make_community_member(mod, community, is_moderator=True)
    community.user_id = mod.id
    db.session.commit()

    response = collection_get(app, '/c/books/moderators')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 1
    assert response.json['orderedItems'] == [mod.public_url()]


def test_a_community_with_no_moderator_rows_publishes_an_empty_collection(app, db_session):
    """The community's `user_id` alone does not make a moderator: only real CommunityMember rows are published."""
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/moderators')

    assert response.status_code == 200
    assert response.json['totalItems'] == 0
    assert response.json['orderedItems'] == []


def test_a_non_moderator_member_is_not_listed(app, db_session):
    site, instance = seed_actors()
    community = seed_local_community('books')
    from tests.factories import make_community_member
    member = make_user(instance, 'member', local=True)
    make_community_member(member, community, is_moderator=False)
    db.session.commit()

    response = collection_get(app, '/c/books/moderators')

    assert response.status_code == 200
    assert member.public_url() not in response.json['orderedItems']


def test_the_moderators_collection_sets_the_collection_cache(app, db_session):
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/moderators')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


def test_an_unknown_community_moderators_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/c/nosuch/moderators')

    assert response.status_code == 404


def test_the_community_followers_collection_counts_its_members(app, db_session):
    """Members are counted from the community_member rows, leaving out banned and deleted accounts."""
    site, instance = seed_actors()
    community = seed_local_community('books')
    from tests.factories import make_community_member
    member = make_user(instance, 'member', local=True)
    member.deleted = False
    make_community_member(member, community, is_moderator=False)
    db.session.commit()

    response = collection_get(app, '/c/books/followers')

    assert response.status_code == 200
    assert response.json['type'] == 'Collection'
    assert response.json['totalItems'] == 1


def test_the_community_followers_items_list_is_always_empty(app, db_session):
    """Count-only by design, as Lemmy's GroupFollowers is, so who follows stays private. AS2 Core allows a
    `totalItems` that differs from the items serialised.
    """
    site, instance = seed_actors()
    community = seed_local_community('books')
    from tests.factories import make_community_member
    member = make_user(instance, 'member', local=True)
    member.deleted = False
    make_community_member(member, community, is_moderator=False)
    db.session.commit()

    response = collection_get(app, '/c/books/followers')

    assert response.status_code == 200
    assert response.json['totalItems'] == 1
    assert response.json['items'] == []


def test_an_unknown_community_followers_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/c/nosuch/followers')

    assert response.status_code == 404


def test_the_community_followers_collection_sets_the_collection_cache(app, db_session):
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/followers')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


def _follow(local_user, follower, accepted=True):
    """Record that `follower` follows `local_user`. `is_accepted` has no default (None means pending), so it is
    always set.
    """
    from app.models import UserFollower
    row = UserFollower(local_user_id=local_user.id, remote_user_id=follower.id,
                       is_accepted=accepted)
    db.session.add(row)
    db.session.commit()
    return row


def test_a_users_followers_are_counted_not_listed(app, db_session):
    """Count-only, as the community and feed followers are."""
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    bob = make_user(instance, 'bob')
    db.session.commit()
    _follow(alice, bob)

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['id'] == 'https://test.piefed.local/u/alice/followers'
    assert response.json['totalItems'] == 1
    assert response.json['orderedItems'] == []


def test_a_user_without_a_followers_url_is_served(app, db_session):
    """`ap_followers_url` is set only when a remote Follow is first accepted. Until then the `id` is computed."""
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = None
    db.session.commit()

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.json['id'] == 'https://test.piefed.local/u/alice/followers'
    assert response.json['totalItems'] == 0


def test_a_banned_user_has_no_followers_collection(app, db_session):
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    alice.banned = True
    db.session.commit()

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 404


def test_an_unaccepted_follow_is_not_listed(app, db_session):
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    bob = make_user(instance, 'bob')
    db.session.commit()
    _follow(alice, bob, accepted=False)

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.json['totalItems'] == 0


def test_a_follower_the_owner_blocked_is_not_listed(app, db_session):
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    bob = make_user(instance, 'bob')
    db.session.commit()
    _follow(alice, bob)
    db.session.add(UserBlock(blocker_id=alice.id, blocked_id=bob.id))
    db.session.commit()

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.json['totalItems'] == 0


def test_a_follower_who_blocked_the_owner_is_still_listed(app, db_session):
    """The control for the test above: only a block made by the owner hides a follower."""
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    bob = make_user(instance, 'bob')
    db.session.commit()
    _follow(alice, bob)
    db.session.add(UserBlock(blocker_id=bob.id, blocked_id=alice.id))
    db.session.commit()

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.json['totalItems'] == 1


def test_the_followers_collection_sets_cache_and_vary(app, db_session):
    """Flask-Compress adds Accept-Encoding to the route's Vary."""
    site, instance = seed_actors()
    alice = make_user(instance, 'alice', local=True)
    alice.ap_followers_url = 'https://test.piefed.local/u/alice/followers'
    db.session.commit()

    response = collection_get(app, '/u/alice/followers')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def test_an_unknown_user_followers_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/u/nosuch/followers')

    assert response.status_code == 404


def _seed_local_feed(name='news', public=True):
    """A local feed the collection lookups resolve. `feed_outbox` and `feed_following` use the ap_* columns as
    the response `id`, and `make_local_feed` does not set them.
    """
    from tests.factories import make_local_feed
    feed = make_local_feed(name, public=public)
    base = f'https://test.piefed.local/f/{name}'
    feed.ap_followers_url = f'{base}/followers'
    feed.ap_following_url = f'{base}/following'
    feed.ap_outbox_url = f'{base}/outbox'
    db.session.commit()
    return feed


def _feed_member(feed, user):
    from app.models import FeedMember
    row = FeedMember(feed_id=feed.id, user_id=user.id)
    db.session.add(row)
    db.session.commit()
    return row


def test_a_feed_followers_collection_counts_its_members(app, db_session):
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=True)
    member = make_user(instance, 'member', local=True)
    _feed_member(feed, member)

    response = collection_get(app, '/f/news/followers')

    assert response.status_code == 200
    assert response.json['type'] == 'Collection'
    assert response.json['totalItems'] == 1


def test_the_feed_followers_items_list_is_always_empty(app, db_session):
    """Count-only by design; see test_the_community_followers_items_list_is_always_empty."""
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=True)
    member = make_user(instance, 'member', local=True)
    _feed_member(feed, member)

    response = collection_get(app, '/f/news/followers')

    assert response.status_code == 200
    assert response.json['totalItems'] == 1
    assert response.json['items'] == []


def test_a_remote_feed_followers_request_is_400(app, db_session):
    """Remote feeds are refused with a 400, for feed collections only."""
    seed_actors()

    response = collection_get(app, '/f/news@peer.example/followers')

    assert response.status_code == 400


def test_an_unknown_feed_followers_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/f/nosuch/followers')

    assert response.status_code == 404


def test_the_feed_followers_collection_sets_its_cache_control(app, db_session):
    seed_actors()
    _seed_local_feed('news', public=True)

    response = collection_get(app, '/f/news/followers')

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


@pytest.mark.parametrize('path', ['/f/news/outbox', '/f/news/following', '/f/news/moderators'])
def test_the_other_feed_collections_set_the_collection_cache(app, db_session, path):
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=True)
    feed.user_id = make_user(instance, 'feedowner', local=True).id
    db.session.commit()

    response = collection_get(app, path)

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=60'


@pytest.mark.parametrize('path', ['/c/nosuch/outbox', '/c/nosuch/featured', '/c/nosuch/moderators',
                                  '/c/nosuch/followers', '/u/nosuch/followers', '/f/nosuch/outbox',
                                  '/f/nosuch/following', '/f/nosuch/moderators', '/f/nosuch/followers'])
def test_a_collection_miss_is_not_cached(app, db_session, path):
    """A peer asking before the actor exists must not keep the miss."""
    seed_actors()

    response = collection_get(app, path)

    assert response.status_code == 404
    assert response.headers['Cache-Control'] == 'no-store'


def test_a_non_public_feed_has_no_followers_collection(app, db_session):
    """The count would tell a visitor about a feed they may not open. It answers as a feed that does not exist
    does.
    """
    seed_actors()
    _seed_local_feed('news', public=False)

    response = collection_get(app, '/f/news/followers')

    assert response.status_code == 404


def test_a_non_public_feed_moderators_is_404(app, db_session):
    """The collection would name who made a private feed. The owner is set so that the 404 comes from the guard,
    not from an empty feed.
    """
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=False)
    owner = make_user(instance, 'feedowner', local=True)
    owner.ap_profile_id = 'https://test.piefed.local/u/feedowner'
    feed.user_id = owner.id
    db.session.commit()

    response = collection_get(app, '/f/news/moderators')

    assert response.status_code == 404
    assert owner.ap_profile_id not in response.get_data(as_text=True)


@pytest.mark.parametrize('collection', ['outbox', 'following', 'moderators', 'followers'])
def test_a_banned_feed_has_no_collections(app, db_session, collection):
    """`banned` is set on an otherwise public feed."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    feed.banned = True
    db.session.commit()

    response = collection_get(app, f'/f/news/{collection}')

    assert response.status_code == 404


def test_a_feed_moderators_collection_lists_its_owner(app, db_session):
    """A feed has one owner, rendered as `public_url()`. `ap_profile_id` and `ap_public_url` differ here, so the
    assertion can tell which was used.

    `make_local_feed` sets no `user_id`, so the test does.
    """
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=True)
    owner = make_user(instance, 'feedowner', local=True)
    owner.ap_profile_id = 'https://test.piefed.local/u/feedowner'
    owner.ap_public_url = 'https://test.piefed.local/users/feedowner'
    feed.user_id = owner.id
    db.session.commit()

    response = collection_get(app, '/f/news/moderators')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 1
    assert response.json['orderedItems'] == ['https://test.piefed.local/users/feedowner']
    assert response.json['orderedItems'] != [owner.ap_profile_id]


def test_a_feed_with_no_owner_publishes_an_empty_moderators_collection(app, db_session):
    """`Feed.user_id` has no default, and the owner's row may be gone."""
    site, instance = seed_actors()
    _seed_local_feed('news', public=True)

    response = collection_get(app, '/f/news/moderators')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 0
    assert response.json['orderedItems'] == []


@pytest.mark.parametrize('collection', ['moderators', 'followers'])
def test_a_feed_collection_id_is_the_canonical_lowercase_url(app, db_session, collection):
    """The feed lookup is case-insensitive, but the `id` must be the collection's one url, not the caller's
    casing.
    """
    site, instance = seed_actors()
    feed = _seed_local_feed('news', public=True)
    feed.user_id = make_user(instance, 'feedowner', local=True).id
    db.session.commit()

    response = collection_get(app, f'/f/NEWS/{collection}')

    assert response.status_code == 200
    assert response.json['id'] == f'https://test.piefed.local/f/news/{collection}'


def test_an_unknown_feed_moderators_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/f/nosuch/moderators')

    assert response.status_code == 404


def test_a_remote_feed_moderators_request_is_400(app, db_session):
    """The '@' is checked before the lookup, so this is not the unknown-feed 404."""
    seed_actors()

    response = collection_get(app, '/f/news@peer.example/moderators')

    assert response.status_code == 400


def _feed_item(feed, community):
    from app.models import FeedItem
    row = FeedItem(feed_id=feed.id, community_id=community.id)
    db.session.add(row)
    db.session.commit()
    return row


def test_a_feed_outbox_lists_its_communities(app, db_session):
    """An `OrderedCollection`, as the community outbox is. Its `id` is `feed.ap_outbox_url`."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/outbox')

    assert response.status_code == 200
    assert response.json['id'] == 'https://test.piefed.local/f/news/outbox'
    assert response.json['type'] == 'OrderedCollection'


def test_an_unknown_feed_outbox_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/f/nosuch/outbox')

    assert response.status_code == 404


def test_a_non_public_feed_outbox_is_404(app, db_session):
    seed_actors()
    _seed_local_feed('news', public=False)

    response = collection_get(app, '/f/news/outbox')

    assert response.status_code == 404


def test_the_feed_outbox_withholds_local_only_communities(app, db_session):
    """The feed outbox lists the same communities as /following, which withholds these."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    community.local_only = True
    db.session.commit()
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/outbox')

    assert response.status_code == 200
    assert response.json['orderedItems'] == []


def test_the_feed_outbox_lists_a_community_by_its_public_url(app, db_session):
    """`public_url()` falls back to the local url, so a null `ap_public_url` does not put a null in the list."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    community.ap_public_url = None
    db.session.commit()
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/outbox')

    assert response.json['orderedItems'] == [community.public_url()]
    assert response.json['orderedItems'] != [None]


def test_the_feed_outbox_lists_an_item_once_whatever_other_feeds_there_are(app, db_session):
    """With two feeds on the instance, an item must be listed once, not once per feed."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    _seed_local_feed('sports', public=True)
    community = seed_local_community('books')
    _feed_item(feed, community)
    from app.models import Feed
    feeds = Feed.query.all()

    response = collection_get(app, '/f/news/outbox')

    assert response.status_code == 200
    assert len(feeds) == 2
    assert response.json['totalItems'] == 1
    assert response.json['totalItems'] != len(feeds)
    assert response.json['orderedItems'] == [community.ap_public_url]


def test_a_feed_following_lists_its_communities(app, db_session):
    """Items are `public_url()`. The `id` is `feed.ap_following_url`."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/following')

    assert response.status_code == 200
    assert response.json['id'] == 'https://test.piefed.local/f/news/following'
    assert community.public_url() in response.json['items']


def test_an_unknown_feed_following_is_404(app, db_session):
    seed_actors()

    response = collection_get(app, '/f/nosuch/following')

    assert response.status_code == 404


def test_a_non_public_feed_following_is_404(app, db_session):
    seed_actors()
    _seed_local_feed('news', public=False)

    response = collection_get(app, '/f/news/following')

    assert response.status_code == 404


def test_feed_following_skips_local_only_communities(app, db_session):
    """`private` is set to False, so only `local_only` can hide the community."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    community.local_only = True
    community.private = False
    db.session.commit()
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/following')

    assert response.status_code == 200
    assert response.json['items'] == []


def test_feed_following_skips_private_communities(app, db_session):
    """`local_only` is set to False, so only `private` can hide the community."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    community = seed_local_community('books')
    community.local_only = False
    community.private = True
    db.session.commit()
    _feed_item(feed, community)

    response = collection_get(app, '/f/news/following')

    assert response.status_code == 200
    assert response.json['items'] == []


def test_the_feed_following_lists_an_item_once_whatever_other_feeds_there_are(app, db_session):
    """As for the outbox: an item must be listed once, not once per feed."""
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    _seed_local_feed('sports', public=True)
    community = seed_local_community('books')
    _feed_item(feed, community)
    from app.models import Feed
    feeds = Feed.query.all()

    response = collection_get(app, '/f/news/following')

    assert response.status_code == 200
    assert len(feeds) == 2
    assert response.json['totalItems'] == 1
    assert response.json['totalItems'] != len(feeds)
    assert response.json['items'] == [community.public_url()]


OUTBOX = 'https://test.piefed.local/c/books/outbox'


def _a_community_with_51_posts(monkeypatch):
    """51 posts, one of them sticky, so the second page holds exactly one. Each post serialises to its own
    ap_id, so the pages can be compared.
    """
    seed_actors()
    community = seed_local_community('books')
    user = make_user(None, 'author', local=True)
    posts = [make_post(community, user, f'https://test.piefed.local/post/{n}') for n in range(51)]
    posts[0].sticky = True
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'post_to_activity', lambda post, community: post.ap_id)
    return posts


def test_the_outbox_root_names_its_first_and_last_pages(app, db_session, monkeypatch):
    _a_community_with_51_posts(monkeypatch)

    response = collection_get(app, '/c/books/outbox')

    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 51
    assert response.json['first'] == f'{OUTBOX}?page=1'
    assert response.json['last'] == f'{OUTBOX}?page=2'


def test_an_outbox_page_is_an_ordered_collection_page_of_fifty(app, db_session, monkeypatch):
    posts = _a_community_with_51_posts(monkeypatch)

    first = collection_get(app, '/c/books/outbox?page=1')
    second = collection_get(app, '/c/books/outbox?page=2')

    assert first.status_code == second.status_code == 200
    assert first.json['type'] == second.json['type'] == 'OrderedCollectionPage'
    assert first.json['id'] == f'{OUTBOX}?page=1'
    assert first.json['partOf'] == second.json['partOf'] == OUTBOX
    assert len(first.json['orderedItems']) == 50 and len(second.json['orderedItems']) == 1
    assert first.json['orderedItems'][0] == posts[0].ap_id  # the sticky post leads, as in the root
    assert sorted(first.json['orderedItems'] + second.json['orderedItems']) == sorted(p.ap_id for p in posts)
    assert first.json['next'] == f'{OUTBOX}?page=2' and 'prev' not in first.json
    assert second.json['prev'] == f'{OUTBOX}?page=1' and 'next' not in second.json


def test_an_outbox_page_keeps_the_collection_cache_policy(app, db_session, monkeypatch):
    _a_community_with_51_posts(monkeypatch)

    response = collection_get(app, '/c/books/outbox?page=2')

    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == activitypub_routes.AP_CACHE_COLLECTION
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


# '²' is a digit to str.isdigit but not to int(). Pages past 15 digits are refused before int(), so they can
# neither overflow OFFSET nor reach int()'s digit limit.
@pytest.mark.parametrize('page', ['0', '00', '-1', 'two', '', '²', '1²', '1' + '0' * 15, '9' * 30, '9' * 5000])
def test_a_page_that_is_not_a_positive_number_is_a_400(app, db_session, page):
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, f'/c/books/outbox?page={page}')

    assert response.status_code == 400


@pytest.mark.parametrize('page', ['3', '9' * 15])
def test_a_page_past_the_end_is_an_empty_page_pointing_back_at_the_last(app, db_session, page):
    """A peer that walks one page too far, or polls a page that has since emptied, gets an empty page rather than
    an error. The last page of an empty outbox is page 1."""
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, f'/c/books/outbox?page={page}')

    assert response.status_code == 200
    assert response.json['type'] == 'OrderedCollectionPage'
    assert (response.json['id'], response.json['partOf']) == (f'{OUTBOX}?page={page}', OUTBOX)
    assert (response.json['totalItems'], response.json['orderedItems']) == (0, [])
    assert response.json['prev'] == f'{OUTBOX}?page=1'
    assert 'next' not in response.json


def test_a_zero_padded_page_is_that_page(app, db_session):
    seed_actors()
    seed_local_community('books')

    response = collection_get(app, '/c/books/outbox?page=01')

    assert response.status_code == 200
    assert response.json['id'] == f'{OUTBOX}?page=1'
    assert 'prev' not in response.json


def test_a_browser_asking_for_an_outbox_page_is_still_sent_to_the_community(app, db_session):
    seed_actors()
    seed_local_community('books')
    with app.test_client() as client:
        response = client.get('/c/books/outbox?page=2', headers={'Accept': 'text/html'})

    assert (response.status_code, response.headers['Location']) == (302, '/c/books')


def test_a_user_outbox_pages_its_empty_collection(app, db_session):
    seed_actors()
    make_user(None, 'alice', local=True)
    outbox = 'https://test.piefed.local/u/alice/outbox'

    root = collection_get(app, '/u/alice/outbox')
    page = collection_get(app, '/u/alice/outbox?page=1')

    assert (root.json['totalItems'], root.json['first'], root.json['last']) == \
        (0, f'{outbox}?page=1', f'{outbox}?page=1')
    assert page.json['type'] == 'OrderedCollectionPage'
    assert (page.json['partOf'], page.json['orderedItems']) == (outbox, [])
    assert 'next' not in page.json and 'prev' not in page.json


def test_a_feed_outbox_is_paged_too(app, db_session, monkeypatch):
    """The page size is shrunk to two so three communities make two pages."""
    monkeypatch.setattr(activitypub_routes, 'OUTBOX_PAGE_SIZE', 2)
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    hidden = seed_local_community('hidden')
    hidden.local_only = True
    db.session.commit()
    _feed_item(feed, hidden)
    communities = [seed_local_community(name) for name in ('books', 'films', 'games')]
    for community in communities:
        _feed_item(feed, community)
    outbox = 'https://test.piefed.local/f/news/outbox'

    root = collection_get(app, '/f/news/outbox')
    second = collection_get(app, '/f/news/outbox?page=2')

    assert (root.json['totalItems'], root.json['last']) == (3, f'{outbox}?page=2')
    assert second.json['type'] == 'OrderedCollectionPage'
    assert second.json['orderedItems'] == [communities[0].public_url()]  # newest item first
    assert second.json['prev'] == f'{outbox}?page=1'


@pytest.mark.parametrize('page', ['3', '4', '9' * 15])
def test_a_page_past_the_end_of_a_non_empty_outbox_points_back_at_its_real_last_page(app, db_session, monkeypatch,
                                                                                     page):
    """AS2 `prev` is the page before. For a page past the end that is the last page with items: page 2 here, not
    page N-1 or page 1.
    """
    monkeypatch.setattr(activitypub_routes, 'OUTBOX_PAGE_SIZE', 2)
    seed_actors()
    feed = _seed_local_feed('news', public=True)
    for name in ('books', 'films', 'games'):
        _feed_item(feed, seed_local_community(name))
    outbox = 'https://test.piefed.local/f/news/outbox'

    response = collection_get(app, f'/f/news/outbox?page={page}')

    assert response.status_code == 200
    assert (response.json['totalItems'], response.json['orderedItems']) == (3, [])
    assert response.json['prev'] == f'{outbox}?page=2'
    assert 'next' not in response.json


SERVED_COLLECTIONS = ['/c/books/outbox', '/c/books/outbox?page=1', '/c/books/outbox?page=9', '/c/books/featured',
                      '/c/books/moderators', '/c/books/followers', '/c/books/following',
                      '/u/alice/outbox', '/u/alice/outbox?page=1', '/u/alice/featured', '/u/alice/followers',
                      '/u/alice/following', '/u/alice/liked', '/u/alice/endorsements',
                      '/f/news/outbox', '/f/news/outbox?page=1', '/f/news/following', '/f/news/moderators',
                      '/f/news/followers']


@pytest.mark.parametrize('path', SERVED_COLLECTIONS)
def test_every_served_collection_names_its_context(app, db_session, path):
    """AS2 Core says producers should include @context, and Mastodon drops a fetched document without the
    ActivityStreams one (tests/mastodon_inbox.py, supported_context).
    """
    site, instance = seed_actors()
    seed_local_community('books')
    make_user(instance, 'alice', local=True)
    feed = _seed_local_feed('news', public=True)
    feed.user_id = make_user(instance, 'feedowner', local=True).id
    db.session.commit()

    response = collection_get(app, path)

    assert response.status_code == 200, path
    context = response.json['@context']
    assert 'https://www.w3.org/ns/activitystreams' in (context if isinstance(context, list) else [context])
