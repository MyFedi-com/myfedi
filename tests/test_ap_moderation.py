"""Deleting and restoring posts and replies, and banning users, as the inbox does it: the functions in
app/activitypub/util.py called directly, not through the dispatcher.

Tests that reach `delete_post_or_comment` or `restore_post_or_comment` need a double that grants locks, such as
`redis_lock_only_double`, not `redis_double`: both functions take redis locks, and releasing one runs a Lua script,
which this fakeredis cannot do.
"""
import contextlib

import pytest

from app import db
from app.activitypub import util as ap_util
from app.constants import NOTIF_MODERATION, NOTIF_REPORT, NOTIF_USER, POST_STATUS_PUBLISHED
from app.models import (CommunityBan, CommunityMember, File, Instance, InstanceBan, InstanceRole, ModLog,
                        Notification, Post, PostReply, User)
from tests.factories import (make_community, make_community_ban, make_community_member,
                             make_instance, make_instance_ban, make_post, make_post_reply,
                             make_site, make_user, seed_community_owner)


class _RedisLockOnlyDouble:
    """An `app.redis_client` whose `.lock(...)` always succeeds. See the module docstring for why `redis_double` won't
    do.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # mark_site_active: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


class _RecordingLockDouble(_RedisLockOnlyDouble):
    """_RedisLockOnlyDouble that also records each lock key taken."""

    def __init__(self):
        self.keys = []

    def lock(self, key, *args, **kwargs):
        self.keys.append(key)
        return super().lock(key, *args, **kwargs)

    def set(self, *args, **kwargs):
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def recording_lock_double(monkeypatch):
    double = _RecordingLockDouble()
    monkeypatch.setattr('app.redis_client', double)
    return double


def seed_moderation_scene(community_name='books'):
    """A community with an owner, a content author and a separate moderator.

    The moderator is not the author, so that a deletion reaches the modlog: a self-delete writes no entry.
    `seed_community_owner` also creates the user with id 1, which `make_community` hardcodes as the owner.
    """
    site = make_site()
    instance = seed_community_owner('peer.example')
    community = make_community(name=community_name, host='test.piefed.local')
    author = make_user(instance, 'contentauthor', local=True)
    moderator = make_user(instance, 'themoderator', local=True)
    make_community_member(moderator, community, is_moderator=True)
    db.session.commit()
    return site, instance, community, author, moderator


def _double_file_deletion(monkeypatch):
    """Record the calls to File.delete_from_disk as (file id, purge_cdn, purge), so nothing touches the disk or the
    CDN.

    `purge` is a moderation purge: it removes a file whatever else still names it.
    """
    calls = []

    def fake_delete(self, purge_cdn=True, purge=False):
        calls.append((self.id, purge_cdn, purge))

    monkeypatch.setattr(File, 'delete_from_disk', fake_delete)
    return calls


def test_a_moderator_deleting_a_post_marks_it_deleted_and_decrements_counters(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The counters start at 5 because they default to 0: an exact 4 shows one decrement."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    community.post_count = 5
    author.post_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'},
                                   'spam')

    assert post.deleted is True
    assert post.deleted_by == moderator.id
    assert community.post_count == 4
    assert author.post_count == 4


def test_deleting_another_users_post_writes_a_modlog_entry(
        app, db_session, monkeypatch, redis_lock_only_double):
    """`add_to_modlog` runs for real and raises on an unknown action, so the action string is under test too."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'},
                                   'spam')

    entries = db.session.query(ModLog).filter_by(target_user_id=author.id).all()
    assert len(entries) == 1
    assert entries[0].action == 'delete_post'
    assert entries[0].reason == 'spam'


def test_an_author_deleting_their_own_post_writes_no_modlog_entry(
        app, db_session, monkeypatch, redis_lock_only_double):
    """A self-delete is not moderation. The post is still deleted, so this cannot pass because the deletion was
    refused.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(author, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'},
                                   'changed my mind')

    assert post.deleted is True
    assert db.session.query(ModLog).count() == 0


def test_an_unrelated_user_cannot_delete_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """Neither the author, nor a moderator, nor an admin of either instance. This is the control for the tests of each
    kind of authority below.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    stranger = make_user(instance, 'stranger', local=True)
    post = make_post(community, author, None, title='a post')
    community.post_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(stranger, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'},
                                   'spam')

    assert post.deleted is False
    assert community.post_count == 5


def test_the_author_may_delete_their_own_post(app, db_session, monkeypatch, redis_lock_only_double):
    """The author is neither a moderator nor an instance admin, so authorship alone allows this."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(author, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_same_instance_admin_may_delete_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """An admin of the author's own instance. The community is moved to another instance: on the same one, the admin
    would also count as an admin of the community's instance.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    admin = make_user(instance, 'theadmin', local=True)
    db.session.add(InstanceRole(instance_id=admin.instance_id, user_id=admin.id, role='admin'))
    community_host = make_instance('communityhost.example')
    community.instance_id = community_host.id
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(admin, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_community_moderator_may_delete_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """The moderator is neither the author nor an admin, so the moderator row alone allows this."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_communitys_home_instance_admin_may_delete_a_post(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The deletor lives on a third instance and holds an admin role on the community's home instance, so only
    `Community.is_instance_admin` allows this.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    other_instance = make_instance('otherinstance.example')
    deletor = make_user(other_instance, 'foreignadmin', local=False)
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=deletor.id, role='admin'))
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(deletor, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_different_instances_admin_cannot_delete_an_unrelated_communitys_post(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The deletor is an admin, but of an instance that is neither the author's nor the community's."""
    site, instance, community, author, moderator = seed_moderation_scene()
    other_instance = make_instance('otherinstance.example')
    deletor = make_user(other_instance, 'foreignadmin', local=False)
    db.session.add(InstanceRole(instance_id=other_instance.id, user_id=deletor.id, role='admin'))
    post = make_post(community, author, None, title='a post')
    community.post_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(deletor, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is False
    assert community.post_count == 5


def test_deleting_a_reply_decrements_every_counter_it_maintains(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The counters start at 5 because `reply_count_cross_posted` is only decremented when it is not 0."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    post.reply_count = 5
    post.reply_count_cross_posted = 5
    author.post_reply_count = 5
    community.post_reply_count = 5
    author.bot = False
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert reply.deleted is True
    assert reply.deleted_by == moderator.id
    assert post.reply_count == 4
    assert post.reply_count_cross_posted == 4
    assert author.post_reply_count == 4
    assert community.post_reply_count == 4


def test_deleting_a_reply_keys_its_post_lock_by_the_replys_post(app, db_session, recording_lock_double):
    """The post's counters are guarded by the lock of the reply's post, not one keyed by the reply's id."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    make_post_reply(post, author)
    reply = make_post_reply(post, author)
    author.bot = False
    db.session.commit()
    assert reply.id != post.id

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert f'lock:post:{post.id}' in recording_lock_double.keys
    assert f'lock:post:{reply.id}' not in recording_lock_double.keys


def test_deleting_a_bots_reply_leaves_the_posts_reply_count_alone(
        app, db_session, monkeypatch, redis_lock_only_double):
    """A bot's reply is never added to the post's or the community's reply counts, so its deletion must not lower
    them. Only the author's own counter falls.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    post.reply_count = 5
    author.post_reply_count = 5
    community.post_reply_count = 5
    author.bot = True
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert reply.deleted is True
    assert post.reply_count == 5
    assert author.post_reply_count == 4
    assert community.post_reply_count == 5  # unchanged, as on create


def test_deleting_a_nested_reply_decrements_its_ancestors_child_count(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The reply's ancestors are `path[:-1]`. `make_post_reply` leaves `path` as None, so the test sets it.

    The counter moves by raw SQL, which the mapped `parent` does not see, hence the refresh.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    parent = make_post_reply(post, author, body='parent')
    child = make_post_reply(post, author, body='child')
    parent.path = [parent.id]
    child.path = [parent.id, child.id]
    parent.child_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, child, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    db.session.refresh(parent)
    assert child.deleted is True
    assert parent.child_count == 4


def test_deleting_a_post_removes_its_notifications_but_keeps_report_notifs(
        app, db_session, monkeypatch, redis_lock_only_double):
    """Two notifications are seeded, so that a working exemption can be told from a loop that deletes nothing."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    ordinary = Notification(title='reply to your post', user_id=author.id,
                            author_id=moderator.id, notif_type=NOTIF_USER,
                            targets={'post_id': post.id})
    report = Notification(title='post reported', user_id=moderator.id,
                          author_id=author.id, notif_type=NOTIF_REPORT,
                          targets={'post_id': post.id})
    db.session.add_all([ordinary, report])
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    # The author's notice of the removal is not about the post's activity: tests/test_moderation_notices.py
    surviving = Notification.query.filter(Notification.notif_type != NOTIF_MODERATION).all()
    assert len(surviving) == 1
    assert surviving[0].notif_type == NOTIF_REPORT


def test_restoring_a_post_clears_deleted_and_restores_counters(
        app, db_session, monkeypatch, redis_lock_only_double):
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    post.deleted_by = moderator.id
    community.post_count = 4
    author.post_count = 4
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, 'appeal')

    assert post.deleted is False
    assert post.deleted_by is None
    assert community.post_count == 5
    assert author.post_count == 5


def test_restoring_a_post_takes_the_locks_the_delete_takes(app, db_session, recording_lock_double):
    """The restore moves the same counters as the delete, so it takes the same locks."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, 'appeal')

    assert recording_lock_double.keys == [f'lock:post:{post.id}', f'lock:community:{community.id}',
                                          f'lock:user:{author.id}']


def test_restoring_a_reply_takes_the_locks_the_delete_takes(app, db_session, recording_lock_double):
    """As for a post. The post's lock is keyed by the reply's post."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    reply.deleted = True
    author.bot = False
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert recording_lock_double.keys == [f'lock:post_reply:{reply.id}', f'lock:user:{author.id}',
                                          f'lock:post:{post.id}', f'lock:community:{community.id}']


def test_restoring_a_reply_restores_every_counter_the_delete_moved(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The delete lowers four counters, and the restore must raise the same four."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    reply.deleted = True
    post.reply_count = 4
    post.reply_count_cross_posted = 4
    author.post_reply_count = 4
    community.post_reply_count = 4
    author.bot = False
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert reply.deleted is False
    assert post.reply_count == 5
    assert author.post_reply_count == 5
    assert community.post_reply_count == 5
    assert post.reply_count_cross_posted == 5


def test_restoring_a_bots_reply_leaves_the_posts_counters_alone(
        app, db_session, monkeypatch, redis_lock_only_double):
    """Only the author's own counter counts a bot's reply, as in the delete. The other counters start at different
    non-zero values, so moving any of them would show.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    reply.deleted = True
    post.reply_count = 4
    post.reply_count_cross_posted = 7
    author.post_reply_count = 3
    community.post_reply_count = 6
    author.bot = True
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert reply.deleted is False
    assert post.reply_count == 4
    assert post.reply_count_cross_posted == 7
    assert author.post_reply_count == 4
    assert community.post_reply_count == 6  # unchanged, as on create


def test_an_unrelated_user_cannot_restore_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """The restore has its own copy of the delete's authority check. The counter is asserted too: a refusal must leave
    it alone.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    stranger = make_user(instance, 'stranger', local=True)
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    community.post_count = 5
    db.session.commit()

    ap_util.restore_post_or_comment(stranger, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert post.deleted is True
    assert community.post_count == 5


def test_restoring_another_users_post_writes_a_restore_modlog_entry(
        app, db_session, monkeypatch, redis_lock_only_double):
    """`add_to_modlog` raises on an unknown action, so the action string is under test."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, 'appeal')

    entries = db.session.query(ModLog).all()
    assert len(entries) == 1
    assert entries[0].action == 'restore_post'


def test_a_delete_then_restore_cycle_is_lossless_for_a_reply(
        app, db_session, monkeypatch, redis_lock_only_double):
    """A moderator removes a comment and reverses it on appeal: every counter is back where it started."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    post.reply_count = 5
    post.reply_count_cross_posted = 5
    author.post_reply_count = 5
    community.post_reply_count = 5
    author.bot = False
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')
    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert reply.deleted is False
    assert post.reply_count == 5
    assert author.post_reply_count == 5
    assert community.post_reply_count == 5
    assert post.reply_count_cross_posted == 5


def test_a_post_delete_then_restore_cycle_is_lossless(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The count is checked between the two calls: without that, two calls that did nothing would pass."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    community.post_count = 5
    author.post_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert community.post_count == 4

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert post.deleted is False
    assert community.post_count == 5
    assert author.post_count == 5


def test_a_site_ban_deletes_every_post_and_reply_the_user_made(
        app, db_session, monkeypatch):
    """Two communities, because a site ban removes the user's content everywhere, not in one community."""
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    other = make_community(name='elsewhere', host='test.piefed.local')
    here = make_post(community, author, None, title='here')
    there = make_post(other, author, None, title='there')
    reply = make_post_reply(here, author)
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert here.deleted is True
    assert there.deleted is True
    assert reply.deleted is True
    assert here.deleted_by == moderator.id


def test_a_site_ban_zeroes_the_users_reply_count(app, db_session, monkeypatch):
    """The user's reply counter is `post_reply_count`. SQLAlchemy accepts an assignment to a column that does not
    exist, such as `reply_count`, without an error and never stores it.
    """
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    make_post_reply(post, author)
    author.post_count = 5
    author.post_reply_count = 5
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert author.post_count == 0
    assert author.post_reply_count == 0


def test_a_site_ban_deletes_attached_files_and_purges_the_cdn(
        app, db_session, monkeypatch):
    """`source_url` is cleared too: a File whose bytes are gone must not still point at them."""
    calls = _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    attached = File(source_url='https://peer.example/img.png')
    db.session.add(attached)
    db.session.commit()
    post.image_id = attached.id
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert (attached.id, True, True) in calls
    assert attached.source_url == ''


def test_a_site_ban_deletes_the_users_avatar_and_cover(app, db_session, monkeypatch):
    """Only a site ban does this. A community ban leaves the avatar and cover alone."""
    calls = _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    avatar = File(source_url='https://peer.example/avatar.png')
    cover = File(source_url='https://peer.example/cover.png')
    db.session.add_all([avatar, cover])
    db.session.commit()
    author.avatar_id = avatar.id
    author.cover_id = cover.id
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert (avatar.id, True, True) in calls and (cover.id, True, True) in calls  # purges
    assert avatar.source_url == ''
    assert cover.source_url == ''


def test_a_site_ban_skips_content_already_deleted(app, db_session, monkeypatch):
    """Its counters must not fall a second time. The post was already flagged as deleted, so only the counter shows
    that it was skipped.
    """
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    already = make_post(community, author, None, title='already gone')
    already.deleted = True
    community.post_count = 5
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert community.post_count == 5


def test_a_site_ban_skips_replies_already_deleted(app, db_session, monkeypatch):
    """The reply query has its own `deleted=False` filter. The deleted reply is the only one seeded, so any change to
    a counter means the filter is gone.
    """
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    already = make_post_reply(post, author)
    already.deleted = True
    post.reply_count = 5
    community.post_reply_count = 5
    author.bot = False
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert community.post_reply_count == 5
    assert post.reply_count == 5


@pytest.mark.parametrize('ban', ['site', 'community'])
def test_a_ban_decrements_the_posts_cross_posted_reply_count(app, db_session, monkeypatch, ban):
    """As when one reply is deleted: a non-bot's reply lowers it, and it never goes below zero."""
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    other_post = make_post(community, moderator, None, title='no count left')
    make_post_reply(post, author)
    make_post_reply(other_post, author)
    post.reply_count_cross_posted = 5
    other_post.reply_count_cross_posted = 0
    author.bot = False
    db.session.commit()

    if ban == 'site':
        ap_util.site_ban_remove_data(moderator.id, author)
    else:
        ap_util.community_ban_remove_data(moderator.id, community.id, author)

    assert post.reply_count_cross_posted == 4
    assert other_post.reply_count_cross_posted == 0


def test_a_community_ban_deletes_only_that_communitys_content(
        app, db_session, monkeypatch):
    """Two communities, so that a missing community filter would show."""
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    other = make_community(name='elsewhere', host='test.piefed.local')
    here = make_post(community, author, None, title='here')
    there = make_post(other, author, None, title='there')
    here_reply = make_post_reply(here, author)
    there_reply = make_post_reply(there, author)
    db.session.commit()

    ap_util.community_ban_remove_data(moderator.id, community.id, author)

    assert here.deleted is True
    assert here_reply.deleted is True
    assert there.deleted is False
    assert there_reply.deleted is False


def test_a_community_ban_decrements_the_users_real_reply_counter(
        app, db_session, monkeypatch):
    """A relative decrement, unlike a site ban, which sets both counters to 0."""
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    make_post_reply(post, author)
    author.post_count = 5
    author.post_reply_count = 5
    author.bot = False
    db.session.commit()

    ap_util.community_ban_remove_data(moderator.id, community.id, author)

    assert author.post_count == 4
    assert author.post_reply_count == 4


def test_a_community_ban_purges_the_cdn_despite_its_bare_call(
        app, db_session, monkeypatch):
    """`community_ban_remove_data` does not pass `purge_cdn`, whose default is True, so both kinds of ban purge the
    CDN.
    """
    calls = _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    attached = File(source_url='https://peer.example/img.png')
    db.session.add(attached)
    db.session.commit()
    post.image_id = attached.id
    db.session.commit()

    ap_util.community_ban_remove_data(moderator.id, community.id, author)

    assert len(calls) == 1
    assert calls[0][0] == attached.id
    assert calls[0][1] is True  # the default, the same as the site ban passes
    assert calls[0][2] is True   # a moderation purge
    assert attached.source_url == ''


def test_a_community_ban_creates_the_ban_row_and_flags_the_membership(
        app, db_session, monkeypatch):
    """The membership row exists before the call, so that there is one to flag."""
    site, instance, community, author, moderator = seed_moderation_scene()
    make_community_member(author, community)
    db.session.commit()

    ap_util.ban_user(moderator, author, community,
                     {'id': 'https://peer.example/activities/block/1', 'summary': 'spam'})

    ban = db.session.query(CommunityBan).filter_by(user_id=author.id,
                                                   community_id=community.id).first()
    assert ban is not None
    assert ban.reason == 'spam'
    assert ban.banned_by == moderator.id
    membership = db.session.query(CommunityMember).filter_by(
        user_id=author.id, community_id=community.id).first()
    assert membership.is_banned is True
    assert db.session.query(ModLog).filter_by(action='ban_user').count() == 1


def test_re_banning_in_a_community_writes_no_second_modlog_entry(
        app, db_session, monkeypatch):
    """A repeated Block does nothing, as in the instance branch."""
    site, instance, community, author, moderator = seed_moderation_scene()
    make_community_ban(author, community, banned_by=moderator, reason='first')

    ap_util.ban_user(moderator, author, community,
                     {'id': 'https://peer.example/activities/block/2', 'summary': 'second'})

    ban = db.session.query(CommunityBan).filter_by(user_id=author.id,
                                                   community_id=community.id).first()
    assert ban.reason == 'first'   # unchanged -- the whole body was skipped
    assert db.session.query(ModLog).count() == 0


def test_an_instance_ban_creates_an_instance_ban_row_and_a_modlog_entry(
        app, db_session, monkeypatch):
    """`community=None` means an instance-wide ban. The instance comes from the host of the activity's `target`, and
    an unknown host would create an Instance row, so the target is a seeded one.
    """
    site, instance, community, author, moderator = seed_moderation_scene()

    ap_util.ban_user(moderator, author, None,
                     {'id': 'https://peer.example/activities/block/1',
                      'target': 'https://peer.example/',
                      'summary': 'spam'})

    ban = db.session.query(InstanceBan).filter_by(user_id=author.id).first()
    assert ban is not None
    assert db.session.query(ModLog).filter_by(action='ban_user').count() == 1


def test_re_banning_instance_wide_is_a_no_op(
        app, db_session, monkeypatch):
    """A peer may retransmit a Block. It must not notify the user or write to the modlog again. The author is local,
    so the notification code is reached.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    activity = {'id': 'https://peer.example/activities/block/1',
                'target': 'https://peer.example/', 'summary': 'spam'}

    ap_util.ban_user(moderator, author, None, activity)
    unread = author.unread_notifications
    ap_util.ban_user(moderator, author, None, activity)

    assert db.session.query(InstanceBan).filter_by(user_id=author.id).count() == 1
    assert db.session.query(ModLog).filter_by(action='ban_user').count() == 1
    assert db.session.query(Notification).filter_by(
        user_id=author.id, subtype='user_banned_from_instance').count() == 1
    assert author.unread_notifications == unread


def test_a_ban_reason_longer_than_255_characters_is_shortened(
        app, db_session, monkeypatch):
    """`CommunityBan.reason` is a String(256) column, so a longer reason would raise on commit."""
    site, instance, community, author, moderator = seed_moderation_scene()

    ap_util.ban_user(moderator, author, community,
                     {'id': 'https://peer.example/activities/block/1',
                      'summary': 'x' * 400})

    ban = db.session.query(CommunityBan).filter_by(user_id=author.id,
                                                   community_id=community.id).first()
    assert len(ban.reason) <= 255
    assert ban.reason.endswith('…')


def test_a_community_unban_removes_the_ban_and_clears_the_membership_flag(
        app, db_session, monkeypatch):
    """One `unban_user` entry is logged as well. The `summary` sits in the undone activity, where unban_user reads the
    reason, but this test does not check the reason that is logged.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    make_community_ban(author, community, banned_by=moderator)
    membership = make_community_member(author, community)
    membership.is_banned = True
    db.session.commit()

    ap_util.unban_user(moderator, author, community,
                       {'id': 'https://peer.example/activities/undo/1',
                        'object': {'summary': 'appeal upheld'}})

    remaining = db.session.query(CommunityBan).filter_by(user_id=author.id,
                                                         community_id=community.id).first()
    assert remaining is None
    assert membership.is_banned is False
    assert db.session.query(ModLog).filter_by(action='unban_user').count() == 1


def test_an_instance_unban_writes_a_modlog_entry(app, db_session, monkeypatch):
    """The reversal is logged, as the ban is."""
    site, instance, community, author, moderator = seed_moderation_scene()
    make_instance_ban(author, instance)

    ap_util.unban_user(moderator, author, None,
                       {'id': 'https://peer.example/activities/undo/1',
                        'object': {'target': 'https://peer.example/',
                                   'summary': 'appeal upheld'}})

    assert db.session.query(InstanceBan).filter_by(user_id=author.id).count() == 0
    entries = db.session.query(ModLog).all()
    assert len(entries) == 1
    assert entries[0].action == 'unban_user'
    assert entries[0].target_user_id == author.id
    assert entries[0].reason == 'appeal upheld'
    assert entries[0].community_id is None


def test_a_community_unban_notifies_only_a_user_who_has_posted_there(
        app, db_session, monkeypatch):
    """A user who never posted there is unbanned silently, as they are banned silently: a notification from a
    community they have no part in could itself be harassment.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    lurker = make_user(instance, 'thelurker', local=True)
    make_post(community, author, None, title='a post')
    make_community_ban(author, community, banned_by=moderator)
    make_community_ban(lurker, community, banned_by=moderator)
    db.session.commit()

    activity = {'id': 'https://peer.example/activities/undo/1',
                'object': {'summary': ''}}
    ap_util.unban_user(moderator, author, community, activity)
    ap_util.unban_user(moderator, lurker, community, activity)

    notified = db.session.query(Notification).filter_by(user_id=author.id).count()
    not_notified = db.session.query(Notification).filter_by(user_id=lurker.id).count()
    assert notified == 1
    assert not_notified == 0


def test_a_bots_reply_round_trip_leaves_every_counter_where_it_started(
        app, db_session, monkeypatch, redis_lock_only_double):
    """This fails if only one of the two functions leaves a bot's reply out of the counts."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    post.reply_count = 5
    post.reply_count_cross_posted = 9
    author.post_reply_count = 5
    community.post_reply_count = 5
    author.bot = True
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/2'}, '')
    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/2'}, '')

    assert (post.reply_count, post.reply_count_cross_posted) == (5, 9)
    assert (author.post_reply_count, community.post_reply_count) == (5, 5)


def test_a_bots_reply_deleted_twice_over_cannot_drive_the_count_negative(
        app, db_session, monkeypatch, redis_lock_only_double):
    """Two different replies, because the inbox refuses a repeat of the same delete."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    first = make_post_reply(post, author)
    second = make_post_reply(post, author)
    community.post_reply_count = 0
    author.bot = True
    db.session.commit()

    for number, reply in enumerate((first, second), start=1):
        ap_util.delete_post_or_comment(
            moderator, reply, False,
            {'id': f'https://peer.example/activities/delete/neg{number}'}, '')

    assert community.post_reply_count == 0


def test_a_non_bots_reply_still_moves_the_community_counter(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The bot check must not stop an ordinary reply from being counted."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    reply = make_post_reply(post, author)
    post.reply_count = 5
    author.post_reply_count = 5
    community.post_reply_count = 5
    author.bot = False
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, reply, False,
                                   {'id': 'https://peer.example/activities/delete/3'}, '')

    assert community.post_reply_count == 4
    assert post.reply_count == 4

    ap_util.restore_post_or_comment(moderator, reply, False,
                                    {'id': 'https://peer.example/activities/undo/3'}, '')

    assert community.post_reply_count == 5
    assert post.reply_count == 5


def test_a_banned_author_may_not_restore_their_own_post(app, db_session, redis_lock_only_double):
    """A ban that removes content leaves what the author deleted already, so the author's Undo is refused."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    post.deleted_by = author.id
    make_community_ban(author, community, moderator)

    ap_util.restore_post_or_comment(author, post, False, {'id': 'https://peer.example/activities/undo/2'}, '')

    assert post.deleted is True


def _deleted_post(community, author, deleted_by):
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    post.deleted_by = deleted_by.id
    db.session.commit()
    return post


def _peer_admin(author):
    """An admin of the author's own instance, which is moved off the community's, so that the admin is not also an
    admin of the community's instance."""
    home = make_instance('authorhome.example')
    author.instance_id = home.id
    admin = make_user(home, 'peeradmin', local=False)
    instance = home
    db.session.add(InstanceRole(instance_id=instance.id, user_id=admin.id, role='admin'))
    db.session.commit()
    return admin


def _undo(restorer, post):
    ap_util.restore_post_or_comment(restorer, post, False, {'id': 'https://peer.example/activities/undo/3'}, '')
    return post.deleted


def test_an_author_may_not_undo_a_moderators_removal_over_federation(app, db_session, redis_lock_only_double):
    site, instance, community, author, moderator = seed_moderation_scene()
    assert _undo(author, _deleted_post(community, author, moderator)) is True


@pytest.mark.parametrize('deleted_by, restored', [('moderator', False), ('author', True), ('peer admin', True),
                                                   ('peer member', False)])
def test_the_authors_instance_admin_undoes_only_a_delete_from_that_instance(
        app, db_session, redis_lock_only_double, deleted_by, restored):
    site, instance, community, author, moderator = seed_moderation_scene()
    admin = _peer_admin(author)
    member = make_user(db.session.get(Instance, admin.instance_id), 'peermember', local=False)
    deleter = {'moderator': moderator, 'author': author, 'peer admin': admin, 'peer member': member}[deleted_by]
    assert _undo(admin, _deleted_post(community, author, deleter)) is (not restored)


def test_nothing_comes_back_over_federation_while_the_author_is_banned(app, db_session, redis_lock_only_double):
    site, instance, community, author, moderator = seed_moderation_scene()
    admin = _peer_admin(author)
    post = _deleted_post(community, author, author)
    make_community_ban(author, community, moderator)
    assert _undo(admin, post) is True
    assert _undo(moderator, post) is False


def test_the_authors_instance_admin_may_not_undo_a_removal_by_a_moderator_of_that_instance(
        app, db_session, redis_lock_only_double):
    site, instance, community, author, moderator = seed_moderation_scene()
    admin = _peer_admin(author)
    moderator.instance_id = admin.instance_id
    db.session.commit()
    assert _undo(admin, _deleted_post(community, author, moderator)) is True


def test_a_row_without_a_recorded_deleter_stays_deleted(app, db_session, redis_lock_only_double):
    """A site-wide purge records no deleter: neither the author, unbanned later, nor their instance admin brings it
    back."""
    site, instance, community, author, moderator = seed_moderation_scene()
    admin = _peer_admin(author)
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    db.session.commit()
    assert _undo(admin, post) is True
    assert _undo(author, post) is True


def test_nothing_comes_back_for_an_author_banned_site_wide(app, db_session, redis_lock_only_double):
    site, instance, community, author, moderator = seed_moderation_scene()
    post = _deleted_post(community, author, author)
    author.banned = True
    db.session.commit()
    assert _undo(author, post) is True
