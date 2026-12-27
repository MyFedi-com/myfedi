"""Smaller rules in app/shared: the API refusing an unknown downvote mode for a new community, `delete_rss_feed_post`
(the retention sweep's way to delete the feed bot's own posts without a modlog entry), the sweep's choice of it, and the
archive sweep passing over an S3 failure.
"""
import contextlib
from datetime import timedelta
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from app import db
from app.constants import (DOWNVOTE_ACCEPT_MEMBERS, NOTIF_POST, NOTIF_REPORT, NOTIF_REPORT_ESCALATION,
                           POST_STATUS_REVIEWING, SRC_API)
from app.models import Community, ModLog, Notification, Post, User, utcnow
from app.shared.community import make_community
from app.shared.post import delete_rss_feed_post
from app.shared.tasks.maintenance import archive_old_posts, remove_old_community_content
from tests.factories import bearer, make_community as make_community_row, make_instance, make_notification, make_post, \
    make_user
from tests.test_shared_community_lifecycle import _api_input, _keyed_user, _seed as _community_seed, \
    _seed_und_language


class _LockOnlyRedis:
    """Stands in for `app.redis_client` in `.lock(...)`, since fakeredis raises on a lock's release (tests/README.md,
    "The fakeredis lock limitation"). Records each key it is asked to lock.
    """

    def __init__(self):
        self.keys = []

    def lock(self, key, *args, **kwargs):
        self.keys.append(key)
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def lock_redis(monkeypatch):
    double = _LockOnlyRedis()
    monkeypatch.setattr('app.redis_client', double)
    return double


def test_the_api_refuses_a_downvote_mode_the_form_would_not_offer(app, db_session):
    s = _community_seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'creator')
    with pytest.raises(Exception, match='downvote_accept_mode is not one of the allowed values'):
        make_community(_api_input(name='oddmode', downvote_accept_mode=99), SRC_API, bearer(user))
    assert Community.query.filter_by(name='oddmode').count() == 0


def test_the_api_stores_an_allowed_downvote_mode(app, db_session):
    s = _community_seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'creator')
    make_community(_api_input(name='membersonly', downvote_accept_mode=DOWNVOTE_ACCEPT_MEMBERS), SRC_API,
                   bearer(user))
    assert Community.query.filter_by(name='membersonly').one().downvote_accept_mode == DOWNVOTE_ACCEPT_MEMBERS


@pytest.fixture
def feed_bot_post(app, db_session, lock_redis):
    """The feed bot, its community and one post of its own."""
    instance = make_instance('test.piefed.local', software='piefed')
    assert make_user(instance, 'burnseat', local=True).id == 1
    bot = make_user(instance, 'feed_bot', local=True)
    bot.post_count = 3
    community = make_community_row('news')
    post = make_post(community, bot, None, title='an rss item')
    db.session.commit()
    return bot, community, post


def test_the_feed_bot_deletes_its_own_post_quietly(app, feed_bot_post, lock_redis):
    bot, community, post = feed_bot_post
    reader = make_user(bot.instance, 'reader', local=True)
    plain = make_notification(reader, post, NOTIF_POST)
    report = make_notification(reader, post, NOTIF_REPORT)
    escalation = make_notification(reader, post, NOTIF_REPORT_ESCALATION)
    plain_id, report_id, escalation_id = plain.id, report.id, escalation.id

    with patch('app.shared.post.task_selector') as task:
        delete_rss_feed_post(post.id, bot.id)

    gone = db.session.get(Post, post.id)
    assert gone.deleted and gone.deleted_by == bot.id
    assert db.session.get(User, bot.id).post_count == 2
    assert lock_redis.keys == [f'lock:post:{post.id}']
    task.assert_called_once_with('delete_post', user_id=bot.id, post_id=post.id)
    assert db.session.get(Notification, plain_id) is None
    assert db.session.get(Notification, report_id) is not None
    assert db.session.get(Notification, escalation_id) is not None
    assert ModLog.query.count() == 0


def test_an_unpublished_feed_post_is_deleted_without_federating(app, feed_bot_post):
    bot, community, post = feed_bot_post
    post.status = POST_STATUS_REVIEWING
    db.session.commit()
    with patch('app.shared.post.task_selector') as task:
        delete_rss_feed_post(post.id, bot.id)
    assert db.session.get(Post, post.id).deleted
    task.assert_not_called()


def test_a_linked_feed_post_drops_out_of_its_cross_posts(app, feed_bot_post):
    bot, community, post = feed_bot_post
    post.url = 'https://example.com/story'
    db.session.commit()
    with patch('app.shared.post.task_selector'), \
            patch.object(Post, 'calculate_cross_posts') as cross:
        delete_rss_feed_post(post.id, bot.id)
    cross.assert_called_once_with(delete_only=True)


@pytest.mark.parametrize('case', ['already deleted', 'gone'])
def test_a_post_that_went_since_the_sweep_chose_it_is_left_alone(app, feed_bot_post, case):
    bot, community, post = feed_bot_post
    post_id = post.id
    if case == 'already deleted':
        post.deleted = True
        post.deleted_by = 99
    else:
        db.session.delete(post)
        post_id = 9999
    db.session.commit()
    with patch('app.shared.post.task_selector') as task:
        assert delete_rss_feed_post(post_id, bot.id) is None
    task.assert_not_called()
    assert db.session.get(User, bot.id).post_count == 3
    if case == 'already deleted':
        assert db.session.get(Post, post.id).deleted_by == 99


def test_the_retention_sweep_deletes_the_feed_bots_posts_as_the_feed_bot(app, feed_bot_post):
    bot, community, post = feed_bot_post
    human = make_user(bot.instance, 'human', local=True)
    theirs = make_post(community, human, None, title='a human post')
    community.content_retention = 7
    community.post_count = 5
    for old in (post, theirs):
        old.posted_at = utcnow() - timedelta(days=8)
    db.session.commit()
    deleted_by_moderation = []

    with patch('app.shared.post.task_selector'), \
            patch('app.shared.tasks.maintenance.delete_post',
                  side_effect=lambda post_id, *args: deleted_by_moderation.append(post_id)):
        remove_old_community_content()

    db.session.expire_all()
    assert db.session.get(Post, post.id).deleted and db.session.get(Post, post.id).deleted_by == bot.id
    assert deleted_by_moderation == [theirs.id]  # everyone else's go through delete_post
    assert db.session.get(Community, community.id).post_count == 4  # only the feed bot's is counted here


def test_without_a_feed_bot_every_old_post_goes_through_delete_post(app, db_session, lock_redis):
    instance = make_instance('test.piefed.local', software='piefed')
    author = make_user(instance, 'someone', local=True)
    community = make_community_row('news')
    community.content_retention = 7
    post = make_post(community, author, None)
    post.posted_at = utcnow() - timedelta(days=8)
    db.session.commit()
    handed = []
    with patch('app.shared.tasks.maintenance.delete_post', side_effect=lambda post_id, *args: handed.append(post_id)), \
            patch('app.shared.tasks.maintenance.delete_rss_feed_post') as rss:
        remove_old_community_content()
    assert handed == [post.id]
    rss.assert_not_called()


def test_an_s3_failure_on_one_post_does_not_stop_the_archive(app, db_session, monkeypatch):
    instance = make_instance('peer.example')
    user = make_user(instance, 'reader', local=True)
    community = make_community_row()
    now = utcnow()
    fillers = [Post(community_id=community.id, user_id=user.id, instance_id=user.instance_id, title='filler',
                    ap_id=f'https://peer.example/fill/{i}', created_at=now - timedelta(days=i),
                    posted_at=now - timedelta(days=i), last_active=now - timedelta(days=i)) for i in range(100)]
    old = [Post(community_id=community.id, user_id=user.id, instance_id=user.instance_id, title=f'old {i}',
                ap_id=f'https://peer.example/old/{i}', created_at=now - timedelta(days=400 + i),
                posted_at=now - timedelta(days=400 + i), last_active=now - timedelta(days=400 + i)) for i in range(2)]
    db.session.add_all(fillers + old)
    db.session.commit()
    attempted = []

    def archive(post_id, s3):
        attempted.append(post_id)
        if len(attempted) == 1:
            raise ClientError({'Error': {'Code': 'SlowDown', 'Message': 'try later'}}, 'PutObject')

    monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', archive)
    monkeypatch.setitem(app.config, 'ARCHIVE_POSTS', 6)

    archive_old_posts()

    assert sorted(attempted) == sorted(post.id for post in old)
