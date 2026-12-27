"""get_deduped_post_ids's Redis cache: who may read an entry, and when one is written.

The client chooses `result_id`: the web routes take it from the query string and echo it into their pagination links.
The cached value is a list of post ids filtered for one viewer (hidden posts, blocks, private communities, NSFW and
language preferences), and nothing filters it again afterwards. So the key is an access control: it names the user, or
two sessions that share a page-2 link would share one viewer's feed.

Every test here takes `redis_double`, or each signed-in call would leave a key in the shared test Redis.
"""
import json
import uuid

from flask_login import login_user

from app import db
from app.models import Feed, FeedItem, Topic
from app.storefront import primary_domain
from app.utils import get_deduped_post_ids
from tests.factories import (hide_post, make_community, make_community_member, make_instance,
                             make_post, make_user)


def ids_for(app, viewer, result_id, community_ids, sort='new'):
    """get_deduped_post_ids as `viewer`, with an explicit result_id."""
    with app.test_request_context('/'):
        login_user(viewer)
        return get_deduped_post_ids(result_id, community_ids, sort)


def anonymous_ids(app, result_id, community_ids, sort='new'):
    """get_deduped_post_ids with no logged-in user."""
    with app.test_request_context('/'):
        return get_deduped_post_ids(result_id, community_ids, sort)


def test_two_users_sharing_a_result_id_each_get_their_own_authorised_posts(
        app, db_session, redis_double):
    """Each has hidden the other's post. The hidden_posts filter applies to every signed-in viewer, whatever their
    settings, so only a shared entry can give Bob the post he hid.
    """
    make_instance('cacheleak.example')
    alice = make_user(None, 'cacheleakalice', local=True)
    bob = make_user(None, 'cacheleakbob', local=True)
    community = make_community('cacheleakcomm')
    make_community_member(alice, community)
    make_community_member(bob, community)

    alice_only = make_post(community, alice, 'https://cacheleak.example/posts/1')
    bob_only = make_post(community, bob, 'https://cacheleak.example/posts/2')
    hide_post(alice, bob_only)
    hide_post(bob, alice_only)

    shared_result_id = 'shared-result-id'
    alice_ids = ids_for(app, alice, shared_result_id, [community.id])
    bob_ids = ids_for(app, bob, shared_result_id, [community.id])

    assert alice_ids == [alice_only.id], (
        f'Alice should see only the post she has not hidden; got {alice_ids!r}'
    )
    assert bob_ids == [bob_only.id], (
        f'Bob shared a result_id with Alice and received {bob_ids!r}. Expected '
        f'[{bob_only.id}] -- his own authorised result. Getting '
        f'[{alice_only.id}] means he was served Alice\'s cached feed, including a '
        f'post he had hidden, from a cache key with no user component.'
    )
    assert alice_only.id not in bob_ids
    assert bob_only.id not in alice_ids


def test_each_user_gets_a_separate_cache_key_for_the_same_result_id(
        app, db_session, redis_double):
    """The same on the keys: one entry per user."""
    make_instance('cachekeys.example')
    alice = make_user(None, 'cachekeysalice', local=True)
    bob = make_user(None, 'cachekeysbob', local=True)
    community = make_community('cachekeyscomm')
    make_community_member(alice, community)
    make_community_member(bob, community)
    make_post(community, alice, 'https://cachekeys.example/posts/1')

    shared_result_id = 'shared-result-id'
    ids_for(app, alice, shared_result_id, [community.id])
    ids_for(app, bob, shared_result_id, [community.id])

    assert sorted(feed_keyspace(redis_double)) == sorted([
        f'feed:{primary_domain().domain}:{alice.id}:{shared_result_id}',
        f'feed:{primary_domain().domain}:{bob.id}:{shared_result_id}',
    ]), (
        f'expected one cache key per user; got {sorted(feed_keyspace(redis_double))!r}. '
        f'A single key named {shared_result_id!r} means the cache is not scoped '
        f'to a user and both sessions share one entry.'
    )


def test_an_anonymous_call_is_not_served_a_cache_entry_named_by_the_client(
        app, db_session, redis_double):
    """An anonymous request carries a result_id too. The entry is primed under the bare name with a value that no query
    returns, so a read of it would show.
    """
    make_instance('anoncache.example')
    author = make_user(None, 'anoncacheauthor', local=True)
    community = make_community('anoncachecomm')
    make_community_member(author, community)
    post = make_post(community, author, 'https://anoncache.example/posts/1')

    result_id = 'attacker-chosen-result-id'
    stale = [-424242]  # not a real post id, and not reachable by any query
    redis_double.set(result_id, json.dumps(stale), ex=86400)

    returned = anonymous_ids(app, result_id, [community.id])

    assert returned == [post.id], (
        f'an anonymous caller was served {returned!r} from the client-named key '
        f'{result_id!r}; expected the live result [{post.id}]'
    )
    assert redis_double.get(result_id) == json.dumps(stale), \
        'the anonymous call should neither read nor overwrite the client-named key'


def test_an_authenticated_call_with_an_empty_result_id_writes_no_cache_entry(
        app, db_session, redis_double):
    """An empty result_id is how a caller, such as the RSS routes, says "do not cache". All the keys are checked, so an
    entry written under another name is seen too.
    """
    make_instance('emptyresultid.example')
    viewer = make_user(None, 'emptyresultidviewer', local=True)
    community = make_community('emptyresultidcomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://emptyresultid.example/posts/1')

    assert redis_double.dbsize() == 0
    returned = ids_for(app, viewer, '', [community.id])

    assert returned == [post.id]
    assert feed_keyspace(redis_double) == [], (
        f'an empty result_id means "do not cache", but the call wrote '
        f'{feed_keyspace(redis_double)!r}'
    )


def test_an_anonymous_call_with_a_result_id_writes_no_cache_entry(
        app, db_session, redis_double):
    """An anonymous caller has no user to name in a key."""
    make_instance('anonwrite.example')
    author = make_user(None, 'anonwriteauthor', local=True)
    community = make_community('anonwritecomm')
    make_community_member(author, community)
    post = make_post(community, author, 'https://anonwrite.example/posts/1')

    assert redis_double.dbsize() == 0
    returned = anonymous_ids(app, uuid.uuid4().hex, [community.id])

    assert returned == [post.id]
    assert feed_keyspace(redis_double) == []


def test_a_users_own_cached_result_is_served_without_re_querying(
        app, db_session, redis_double):
    """The primed value is not what the query returns: the community holds a visible post. Getting it back proves a
    cache hit.
    """
    make_instance('ownhit.example')
    viewer = make_user(None, 'ownhitviewer', local=True)
    community = make_community('ownhitcomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://ownhit.example/posts/1')

    result_id = uuid.uuid4().hex
    stale_cached_ids = [-999999]
    redis_double.set(f'feed:{primary_domain().domain}:{viewer.id}:{result_id}', json.dumps(stale_cached_ids), ex=86400)

    returned = ids_for(app, viewer, result_id, [community.id])

    assert returned == stale_cached_ids, (
        f'expected the primed cache value {stale_cached_ids} to be served as-is; got '
        f'{returned!r}. A live query here would have returned [{post.id}]'
    )
    assert post.id not in returned


def test_a_second_call_by_the_same_user_reuses_the_first_calls_entry(
        app, db_session, redis_double):
    """A post is made between the calls. A second query would find it, so only a read of the first call's entry gives
    the first list again: the read and the write agree on the key.
    """
    make_instance('roundtrip.example')
    viewer = make_user(None, 'roundtripviewer', local=True)
    community = make_community('roundtripcomm')
    make_community_member(viewer, community)
    first_post = make_post(community, viewer, 'https://roundtrip.example/posts/1')

    result_id = uuid.uuid4().hex
    first = ids_for(app, viewer, result_id, [community.id])
    assert first == [first_post.id]

    later_post = make_post(community, viewer, 'https://roundtrip.example/posts/2')
    second = ids_for(app, viewer, result_id, [community.id])

    assert second == [first_post.id], (
        f'expected the cached list {[first_post.id]} again; got {second!r}. '
        f'Seeing {later_post.id} means the second call re-queried, i.e. the read '
        f'and the write disagree about the cache key.'
    )
    assert later_post.id not in second


def login(client, user):
    """Sign `client` in as `user`, through Flask-Login's session cookie."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def make_feed(owner, community, name='cacheroutefeed'):
    """A public local feed with one community, which /f/<name> and /f/<name>.rss show without a login."""
    feed = Feed(
        user_id=owner.id, title=name, name=name, machine_name=name,
        instance_id=1, public=True, num_communities=1, subscriptions_count=0,
        ap_profile_id=f'https://test.piefed.local/f/{name}',
        ap_public_url=f'https://test.piefed.local/f/{name}',
        ap_followers_url=f'https://test.piefed.local/f/{name}/followers',
        ap_domain='test.piefed.local',
    )
    db.session.add(feed)
    db.session.commit()
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    db.session.commit()
    return feed


def make_topic(community, name='cacheroutetopic'):
    """A Topic with one community attached, for /topic/<name> and its .rss."""
    topic = Topic(machine_name=name, name=name, num_communities=1)
    db.session.add(topic)
    db.session.commit()
    community.topic_id = topic.id
    db.session.commit()
    return topic


def feed_keyspace(redis):
    """Every key in Redis but the admin home's usage counts, which every request records (app/usage_stats.py)."""
    return [key for key in redis.keys('*') if not key.startswith('usage:')]


class TestEveryCallSiteStillRenders:
    """Three web routes and two RSS routes that call get_deduped_post_ids, end to end: what they answer, and which keys
    they leave in Redis. The RSS routes pass an empty result_id and must write nothing.
    """

    def test_the_home_route_scopes_its_cache_entry_to_the_logged_in_user(
            self, app, db_session, site, redis_double):
        make_instance('homeroute.example')
        viewer = make_user(None, 'homerouteviewer', local=True)
        community = make_community('homeroutecomm')
        make_community_member(viewer, community)
        make_post(community, viewer, 'https://homeroute.example/posts/1')

        client = app.test_client()
        login(client, viewer)
        response = client.get('/?result_id=shared-result-id')

        assert response.status_code == 200
        assert feed_keyspace(redis_double) == [f'feed:{primary_domain().domain}:{viewer.id}:shared-result-id']

    def test_the_feed_route_scopes_its_cache_entry_to_the_logged_in_user(
            self, app, db_session, site, redis_double):
        make_instance('feedroute.example')
        viewer = make_user(None, 'feedrouteviewer', local=True)
        community = make_community('feedroutecomm')
        make_community_member(viewer, community)
        make_post(community, viewer, 'https://feedroute.example/posts/1')
        feed = make_feed(viewer, community)

        client = app.test_client()
        login(client, viewer)
        response = client.get(f'/f/{feed.name}?result_id=shared-result-id')

        assert response.status_code == 200
        assert feed_keyspace(redis_double) == [f'feed:{primary_domain().domain}:{viewer.id}:shared-result-id']

    def test_the_topic_route_scopes_its_cache_entry_to_the_logged_in_user(
            self, app, db_session, site, redis_double):
        make_instance('topicroute.example')
        viewer = make_user(None, 'topicrouteviewer', local=True)
        community = make_community('topicroutecomm')
        make_community_member(viewer, community)
        make_post(community, viewer, 'https://topicroute.example/posts/1')
        topic = make_topic(community)

        client = app.test_client()
        login(client, viewer)
        response = client.get(f'/topic/{topic.machine_name}?result_id=shared-result-id')

        assert response.status_code == 200
        assert feed_keyspace(redis_double) == [f'feed:{primary_domain().domain}:{viewer.id}:shared-result-id']

    def test_the_feed_rss_route_caches_nothing_for_a_logged_in_reader(
            self, app, db_session, site, redis_double):
        # A site is private by default, and the RSS routes refuse on a private one.
        site.private_instance = False
        db.session.commit()

        make_instance('feedrss.example')
        viewer = make_user(None, 'feedrssviewer', local=True)
        community = make_community('feedrsscomm')
        make_community_member(viewer, community)
        make_post(community, viewer, 'https://feedrss.example/posts/1')
        feed = make_feed(viewer, community, name='cacheroutersssfeed')

        client = app.test_client()
        login(client, viewer)
        response = client.get(f'/f/{feed.machine_name}.rss')

        assert response.status_code == 200
        assert feed_keyspace(redis_double) == []

    def test_the_topic_rss_route_caches_nothing_for_a_logged_in_reader(
            self, app, db_session, site, redis_double):
        # A site is private by default, and the RSS routes refuse on a private one.
        site.private_instance = False
        db.session.commit()

        make_instance('topicrss.example')
        viewer = make_user(None, 'topicrssviewer', local=True)
        community = make_community('topicrsscomm')
        make_community_member(viewer, community)
        make_post(community, viewer, 'https://topicrss.example/posts/1')
        topic = make_topic(community, name='cacheroutersstopic')

        client = app.test_client()
        login(client, viewer)
        response = client.get(f'/topic/{topic.machine_name}.rss')

        assert response.status_code == 200
        assert feed_keyspace(redis_double) == []
