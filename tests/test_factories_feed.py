"""The feed's factories (blocks, read and hidden posts, flairs), each proved against the production code that reads its
rows: a factory that wrote rows nobody reads would let every test built on it pass without testing anything. Also the
result cache of get_deduped_post_ids.

A signed-in call of get_deduped_post_ids writes its result to Redis, so every test that makes one takes `redis_double`.
Without it the call would leave keys in the shared test Redis.
"""
import json
import uuid

import redis
from flask_login import login_user

from app import db
from app.storefront import primary_domain
from app.utils import (blocked_communities, blocked_domains, blocked_or_banned_instances,
                       blocked_users, get_deduped_post_ids, get_instance_stickies)
from tests.factories import (feed_ids as logged_in_ids, hide_post, make_community, make_community_block,
                             make_community_member, make_domain, make_domain_block, make_flair_block,
                             make_feed_viewer, make_instance, make_instance_block, make_post,
                             make_post_flair, make_user, make_user_block, mark_post_read)


def logged_in_stickies(app, viewer, community_ids, sort='new'):
    """The posts get_instance_stickies returns for `viewer`."""
    with app.test_request_context('/'):
        login_user(viewer)
        return get_instance_stickies(community_ids, sort)


def test_redis_double_covers_app_redis_client(app, db_session, redis_double):
    """If redis_double stopped patching `app.redis_client`, the write would go to the real server unnoticed."""
    make_instance('redispolicy.example')
    user = make_feed_viewer(None, 'redispolicyuser', local=True)
    community = make_community('rediscomm')
    make_community_member(user, community)
    make_post(community, user, 'https://redispolicy.example/posts/1')

    assert redis_double.dbsize() == 0
    logged_in_ids(app, user, [community.id])
    assert redis_double.dbsize() == 1, \
        'get_deduped_post_ids should have written its cached result through app.redis_client'


def test_authenticated_feed_calls_do_not_grow_the_real_test_redis(app, db_session, redis_double):
    """Asked of the real test Redis itself, past every patched name, so a write through some other binding is seen too.
    """
    real_redis = redis.Redis.from_url(app.config['CACHE_REDIS_URL'], decode_responses=True)
    before = real_redis.dbsize()

    make_instance('growthcheck.example')
    user = make_feed_viewer(None, 'growthcheckuser', local=True)
    community = make_community('growthcomm')
    make_community_member(user, community)
    make_post(community, user, 'https://growthcheck.example/posts/1')

    for _ in range(5):
        logged_in_ids(app, user, [community.id])

    after = real_redis.dbsize()
    assert after == before, \
        f'real test Redis grew from {before} to {after} keys across 5 authenticated calls'


def test_domain_block_is_visible_to_blocked_domains(app, db_session):
    make_instance('domainblock.example')
    user = make_user(None, 'domainblocker', local=True)
    domain = make_domain('blocked.example')
    make_domain_block(user, domain)

    assert domain.id in blocked_domains(user.id)


def test_instance_block_is_visible_to_blocked_or_banned_instances(app, db_session):
    make_instance('instanceblockerhome.example')
    user = make_user(None, 'instanceblocker', local=True)
    instance = make_instance('blocked-instance.example')
    make_instance_block(user, instance)

    assert instance.id in blocked_or_banned_instances(user.id)


def test_community_block_is_visible_to_blocked_communities(app, db_session):
    make_instance('communityblock.example')
    user = make_user(None, 'communityblocker', local=True)
    community = make_community('blockedcomm')
    make_community_block(user, community)

    assert community.id in blocked_communities(user.id)


def test_marked_read_post_is_excluded_from_the_feed_when_hide_read_posts_is_set(app, db_session, redis_double):
    """The control before marking it read rules out that the post is missing for another reason."""
    make_instance('readcheck.example')
    viewer = make_feed_viewer(None, 'readhider', local=True)
    viewer.hide_read_posts = True
    db.session.commit()
    community = make_community('readcomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://readcheck.example/posts/1')

    assert post.id in logged_in_ids(app, viewer, [community.id])
    mark_post_read(viewer, post)
    assert post.id not in logged_in_ids(app, viewer, [community.id])


def test_hidden_post_is_excluded_from_instance_stickies(app, db_session):
    make_instance('stickycheck.example')
    viewer = make_feed_viewer(None, 'stickyhider', local=True)
    community = make_community('stickycomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://stickycheck.example/posts/1')
    post.instance_sticky = True
    db.session.commit()

    assert post.id in [p.id for p in logged_in_stickies(app, viewer, [community.id])]
    hide_post(viewer, post)
    assert post.id not in [p.id for p in logged_in_stickies(app, viewer, [community.id])]


def test_flair_block_is_excluded_from_the_feed(app, db_session, redis_double):
    make_instance('flaircheck.example')
    viewer = make_feed_viewer(None, 'flairblocker', local=True)
    community = make_community('flaircomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://flaircheck.example/posts/1')
    flair = make_post_flair(post, name='spoiler')

    assert post.id in logged_in_ids(app, viewer, [community.id])
    make_flair_block(viewer, flair)
    assert post.id not in logged_in_ids(app, viewer, [community.id])


def test_blocked_users_is_not_cached_between_calls(app, db_session):
    """The row is made between the two calls: with a real cache behind it, the second would still answer the first's
    empty list. A stale answer here would look like a flaky test elsewhere.
    """
    make_instance('cachecheck.example')
    blocker = make_user(None, 'cachecheck', local=True)
    blocked = make_user(None, 'target', local=True)

    assert blocked_users(blocker.id) == []
    make_user_block(blocker, blocked)
    assert blocked.id in blocked_users(blocker.id)


def test_empty_community_ids_returns_an_empty_list_without_querying(app, db_session):
    """Without the guard the next branch reads `community_ids[0]` and raises IndexError."""
    make_instance('emptycommunities.example')
    viewer = make_feed_viewer(None, 'emptycommunitiesviewer', local=True)

    with app.test_request_context('/'):
        login_user(viewer)
        assert get_deduped_post_ids(uuid.uuid4().hex, [], 'new') == []


def test_a_cached_result_id_is_served_without_reaching_the_database(app, db_session, redis_double):
    """The cached value is not the id of any post, while the community holds a visible one. If the cached value were
    ignored, the query would return that post. The key names the user, because the client chooses the result_id (see
    tests/test_feed_cache.py).
    """
    make_instance('cachehit.example')
    viewer = make_feed_viewer(None, 'cachehitviewer', local=True)
    community = make_community('cachehitcomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://cachehit.example/posts/1')

    result_id = uuid.uuid4().hex
    stale_cached_ids = [-999999]  # not the id of a real post
    redis_double.set(f'feed:{primary_domain().domain}:{viewer.id}:{result_id}', json.dumps(stale_cached_ids), ex=86400)

    with app.test_request_context('/'):
        login_user(viewer)
        returned = get_deduped_post_ids(result_id, [community.id], 'new')

    assert returned == stale_cached_ids, (
        f'expected the primed cache value {stale_cached_ids} to be served as-is; '
        f'got {returned!r} instead -- the cache-hit branch was not taken. '
        f'A live query here would have returned [{post.id}]'
    )
    assert post.id not in returned


def test_an_authenticated_call_with_an_empty_result_id_writes_no_cache_entry(
        app, db_session, redis_double):
    """An empty result_id is how a caller, such as the RSS routes, says "do not cache". A write would go to a key that
    no read ever uses.
    """
    make_instance('emptyresultid.example')
    viewer = make_feed_viewer(None, 'emptyresultidviewer', local=True)
    community = make_community('emptyresultidcomm')
    make_community_member(viewer, community)
    post = make_post(community, viewer, 'https://emptyresultid.example/posts/1')

    assert redis_double.dbsize() == 0
    with app.test_request_context('/'):
        login_user(viewer)
        returned = get_deduped_post_ids('', [community.id], 'new')

    assert returned == [post.id]
    assert redis_double.keys('*') == [], (
        f"an empty result_id means 'do not cache', but the call wrote "
        f"{redis_double.keys('*')!r}"
    )
