"""tests/test_ap_moderation.py

DEVIATION from the task brief: `delete_post_or_comment` takes
`redis_client.lock(...)` as a real `with` block (not merely acquiring it),
and this environment's fakeredis (requirements-test.txt, unpinned; observed
as 2.37.1, no `lupa` installed) implements no Lua scripting at all -- not
EVAL, not EVALSHA. `Lock.acquire()` needs none and succeeds against
`redis_double`'s fakeredis instance, but `Lock.release()` calls a Lua script
via EVALSHA and raises `redis.exceptions.ResponseError: unknown command
'evalsha'` on `__exit__`, every time. This is documented as a known caveat
on `redis_double` itself (tests/conftest.py, sub-project 5a) and already
worked around elsewhere in this codebase (`_RedisLockOnlyDouble` /
`redis_lock_only_double` in tests/test_inbox_dispatch_votes.py). Confirmed
empirically here too: all three tests below failed with exactly that
ResponseError on first run when driven through `redis_double`.

So this file defines its own narrow `redis_lock_only_double` fixture
(same pattern as test_inbox_dispatch_votes.py's) and uses it in place of
`redis_double` for every test that reaches `delete_post_or_comment`'s
success path. Of the six moderation functions this sub-project covers, only
delete_post_or_comment called `redis_client.lock(...)`; restore_post_or_comment
does too since D202, and its tests request the same double
(`site_ban_remove_data`, `community_ban_remove_data`, `ban_user` and
`unban_user` do not).
"""
import contextlib

import pytest

from app import db
from app.activitypub import util as ap_util
from app.constants import NOTIF_MODERATION, NOTIF_REPORT, NOTIF_USER, POST_STATUS_PUBLISHED
from app.models import (CommunityBan, CommunityMember, File, InstanceBan, InstanceRole, ModLog,
                        Notification, Post, PostReply, User)
from tests.factories import (make_community, make_community_ban, make_community_member,
                             make_instance, make_instance_ban, make_post, make_post_reply,
                             make_site, make_user, seed_community_owner)


class _RedisLockOnlyDouble:
    """A minimal `app.redis_client` double covering ONLY `.lock(...)` used as
    a context manager. See the module docstring's DEVIATION paragraph for
    why plain `redis_double` cannot be used for delete_post_or_comment's
    success path: this environment's fakeredis has no Lua scripting, which
    redis-py's real `Lock.release()` requires.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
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

    def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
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

    `seed_community_owner` creates BOTH the Instance (id 1) and a local User
    (id 1), which `make_community` hardcodes against as real foreign keys.
    The moderator is a distinct user from the author so the
    `to_delete.author.id != deletor.id` modlog branch is reachable -- when
    the deletor IS the author, no modlog entry is written at all.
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
    """Stop File.delete_from_disk from touching the filesystem or the CDN.

    Both ban-removal functions call it in a loop over every File attached to
    the banned user's posts. It is patched on the MODEL CLASS rather than on
    a module, because both call sites reach it as a bound method on a row
    they just queried, not through an imported name.

    The recorded `purge_cdn` value is the observable for a registered
    asymmetry: `site_ban_remove_data` passes `purge_cdn=True` explicitly and
    `community_ban_remove_data` takes the default. Recording the flag is what
    lets a test state that difference rather than assert it from the source.
    The recorded `purge` is the other: a ban's data removal is a moderation
    purge, which removes a file whatever else still names it (plan C3, task 6).
    """
    calls = []

    def fake_delete(self, purge_cdn=True, purge=False):
        calls.append((self.id, purge_cdn, purge))

    monkeypatch.setattr(File, 'delete_from_disk', fake_delete)
    return calls


def test_a_moderator_deleting_a_post_marks_it_deleted_and_decrements_counters(
        app, db_session, monkeypatch, redis_lock_only_double):
    """`delete_post_or_comment`'s Post branch, driven directly rather than
    through the inbox dispatcher.

    A patched `app.redis_client` is REQUIRED, not optional: this function
    takes `redis_client.lock(...)` on three keys in the Post branch and four
    more in the PostReply branch, and it does `from app
    import redis_client` inside its own body, so a patch of `app.redis_client`
    reaches it. Without one the test talks to the real, shared,
    never-truncated Redis in the compose stack. `redis_lock_only_double` is
    used here rather than `redis_double` -- see the module docstring's
    DEVIATION paragraph for why.

    Both counters are seeded to 5 before the call. They default to 0, and a
    decrement from 0 to -1 is indistinguishable from a decrement that did not
    happen if the assertion only checks "not 5" -- so the baseline is
    explicit and the assertion is an exact equality.
    """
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
    """`if to_delete.author.id != deletor.id:` -- the modlog entry is written
    only when someone deletes SOMEONE ELSE'S content. A self-delete is not
    moderation and is not logged, which its twin below asserts.

    `add_to_modlog` runs for real here. It raises on an unknown action
    (app/utils.py), so the action string `delete_post` is itself under test:
    a typo would raise rather than silently write nothing.
    """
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
    """The false side of `if to_delete.author.id != deletor.id:`. The post is
    still deleted -- both assertions are made, so this cannot pass by the
    deletion having been refused.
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
    """All four disjuncts false. This is the test every mutation below must
    leave passing -- if dropping a disjunct made an UNAUTHORISED delete
    succeed, this test is what catches it.

    The observable is that the post is NOT deleted. The failure branch calls
    `log_incoming_ap(..., APLOG_FAILURE, ..., 'Deletor did not have
    permisson')`, but that writes nothing unless LOG_ACTIVITYPUB_TO_DB is on,
    so the real effect is asserted instead.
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
    """Disjunct 1: `to_delete.user_id == deletor.id`. The author is given NO
    moderator row and is not an instance admin, so the other three disjuncts
    are false and dropping this one fails exactly this test.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(author, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_same_instance_admin_may_delete_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """Disjunct 2, which is itself a CONJUNCTION:
    `deletor.instance_id == to_delete.author.instance_id and
    deletor.is_instance_admin()`. Both halves must hold, and the two halves
    are mutation-tested separately in Step 4.

    DEVIATION from the brief: the brief's snippet grants admin via
    `admin.roles.append(Role.query.filter_by(name='Admin').first())`. Two
    problems with that, found by reading `app/models.py`: (1)
    `User.is_instance_admin()` (line 1277-1284) -- the method this guard
    actually calls -- never reads `roles`/`Role` at all; it queries
    `InstanceRole` for a row whose `instance_id` matches the user's OWN
    `instance_id`. `roles`/`Role` is what `is_admin()` (line 1259) reads,
    and `is_admin()` is not in this guard. (2) No 'Admin' `Role` row exists
    in the test database -- one is only created by `app/cli.py`'s init
    routine, which test setup does not run -- so
    `Role.query.filter_by(name='Admin').first()` returns `None` and
    `admin.roles.append(None)` raises. This test instead grants admin the
    way the rest of the suite already does for `is_instance_admin()`
    (e.g. tests/test_inbox_dispatch_new_content.py:330): an `InstanceRole`
    row keyed to the admin's own instance.

    The admin is NOT a community moderator, so disjunct 3 is false.

    A SECOND deviation, found only by running the disjunct-2-removal
    mutation below: `make_community` hardcodes `instance_id=1`, and
    `seed_community_owner`'s Instance (the one `admin` and `author` are
    both made on) is also id 1 -- the first row inserted after the
    per-test truncation. Left alone, `community` and `admin` sit on the
    SAME instance, so the very `InstanceRole` row that makes
    `admin.is_instance_admin()` true (disjunct 2's second half) also makes
    `community.is_instance_admin(admin)` true (disjunct 4) -- the two
    disjuncts were not actually isolated, and removing disjunct 2 entirely
    left this test passing on disjunct 4 alone. The community is moved to
    a separate, freshly-created home instance so only disjunct 2 is true.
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
    """Disjunct 3: `community.is_moderator(deletor)`. `seed_moderation_scene`
    gives the moderator a CommunityMember row with `is_moderator=True` and
    nothing else -- not the author, not an admin -- so this disjunct is the
    only true one.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    assert post.deleted is True


def test_a_communitys_home_instance_admin_may_delete_a_post(
        app, db_session, monkeypatch, redis_lock_only_double):
    """Disjunct 4: `community.is_instance_admin(deletor)`. Reachability
    analysis (see the report for the full writeup): `Community.
    is_instance_admin` (app/models.py:769-776) checks for an `InstanceRole`
    row matching `community.instance_id`, whereas disjunct 2's
    `deletor.is_instance_admin()` (app/models.py:1277-1284) checks a row
    matching `deletor.instance_id`. The two only coincide when
    `deletor.instance_id == community.instance_id` -- nothing in the guard
    or in `InstanceRole`'s schema forces that. This deletor lives on a
    freshly-created THIRD instance (so `deletor.instance_id !=
    to_delete.author.instance_id`, making disjunct 2's conjunction false
    regardless of its `is_instance_admin()` half), and holds an
    `InstanceRole` row keyed to the COMMUNITY's home instance rather than
    their own, which is exactly what `Community.is_instance_admin` reads.
    Not the author, not a moderator, so disjuncts 1 and 3 are false too.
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
    """Closes the instance-match half of disjunct 2's conjunction
    (`deletor.instance_id == to_delete.author.instance_id`) against the
    weakening mutation that drops it (Step 4's mutation table). This
    deletor genuinely IS an instance admin -- `deletor.is_instance_admin()`
    is True, backed by an `InstanceRole` row on their OWN home instance --
    but that instance is neither the author's nor the community's, so
    every disjunct is false as the guard is written: disjunct 2's
    instance-match half fails, and disjunct 4 fails too since the
    `InstanceRole` row is keyed to `other_instance`, not
    `community.instance_id`.

    If the instance-match half were dropped, disjunct 2 would collapse to
    `deletor.is_instance_admin()` alone, which is True for this deletor,
    and the delete would wrongly succeed -- this is the test that would
    catch that.
    """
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
    """`delete_post_or_comment`'s PostReply branch. It decrements FIVE
    counters where the Post branch decrements two:
    `post.reply_count` (only when the author is not a bot),
    `post.reply_count_cross_posted` (only when already non-zero),
    `author.post_reply_count`, and `community.post_reply_count`.

    All four are seeded to 5. They default to 0, and `reply_count_cross_posted`
    is additionally guarded by `if to_delete.post.reply_count_cross_posted:`
    -- at its default of 0 that guard is FALSE, so a test resting on the
    default would never reach the decrement and would pass against its
    removal.
    """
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
    """Fixed: the PostReply branch took `lock:post:<reply id>` for the post's
    counters, so it never serialised with anything else holding that post's
    lock. It is now keyed by the reply's post_id, as the restore is."""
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
    """`if not to_delete.author.bot:` guards `post.reply_count`,
    `post.reply_count_cross_posted` AND `community.post_reply_count`. A bot's
    reply is deleted and only its AUTHOR's counter falls.

    This asserted `community.post_reply_count == 4` -- the community counter
    falling for a bot's reply -- and that was D1361. `new_reply` only
    increments it `if not user.bot` (app/models.py), and
    `app/shared/reply.py`'s local delete keeps the decrement inside the same
    gate, so the federated path was taking one off a count the reply had never
    been added to. Measured before the repair: a community at 0 went to -1.
    Every bot reply deleted through federation drifted it down by one, for good.

    `bot` is set to True explicitly; `make_user` leaves it at the column
    default, so a test resting on that default would be asserting the wrong
    side of the branch.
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
    assert community.post_reply_count == 5  # D1361: unchanged, as on create


def test_deleting_a_nested_reply_decrements_its_ancestors_child_count(
        app, db_session, monkeypatch, redis_lock_only_double):
    """`if to_delete.path:` runs raw SQL decrementing `child_count` for every
    id in `path[:-1]` -- the reply's ancestors, excluding itself.

    `make_post_reply` leaves `path` as None, so this branch is unreachable
    unless a test sets it. `PostReply.path` is `ARRAY(db.Integer)`
    (app/models.py:2898), so a plain list of ids is the right shape. Both
    replies get an explicit `path`, and the PARENT's child_count is seeded
    to 5 so the decrement is an exact assertion rather than a "less than
    before".

    The raw SQL (`update post_reply set child_count = child_count - 1 where
    id in :parents`) bypasses the ORM's identity map, so the row changes
    without the mapped `parent` object being notified. The explicit
    `db.session.refresh(parent)` below is nevertheless NOT currently
    required to make the assertion pass -- verified by removing it and
    running this test, not reasoned about: `app/__init__.py:81` leaves
    `expire_on_commit` at its default of `True` (it overrides only
    `autoflush`), and `delete_post_or_comment` calls `db.session.commit()`
    immediately after the raw SQL, which expires `parent` along with every
    other object in the session -- the next read of `parent.child_count`
    re-fetches it from the database on its own. The refresh is kept anyway
    so this assertion stays correct if `session_options` ever changes to
    stop expiring on commit, not because the test fails without it today.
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
    """The Post branch deletes Notifications whose `targets->>'post_id'`
    matches, EXCEPT those of type NOTIF_REPORT or NOTIF_REPORT_ESCALATION --
    the `continue` inside the loop. This notification-cleanup code lives
    only in the `isinstance(to_delete, Post)` half of `delete_post_or_comment`
    (app/activitypub/util.py:2229-2236) -- the PostReply branch has no
    equivalent -- so this test, unlike the other three in this task, deletes
    a Post rather than a PostReply.

    Two notifications are seeded against the same post so the test
    discriminates: an ordinary one that must go and a report one that must
    stay. A single-notification fixture could not tell a working exemption
    from a loop that deleted nothing.

    DEVIATION from the brief: the brief's `ordinary` notification uses
    `notif_type=0`. Read literally that is not a magic number: 0 is
    `NOTIF_USER` (app/constants.py:52), a real, non-report constant, so the
    test's intent -- something the exemption must NOT protect -- still
    holds. Named explicitly here rather than left as a bare 0.
    """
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
    """`restore_post_or_comment`'s Post branch. It takes the same redis locks
    as `delete_post_or_comment` (D202), hence `redis_lock_only_double`.

    Counters are seeded to 4 and asserted at 5, the mirror of Task 1's
    deletion test.
    """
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
    """D202, fixed: the restore used to mutate these counters under no lock,
    where the delete serialises each one. It now takes the same post,
    community and user locks."""
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    post.deleted = True
    db.session.commit()

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, 'appeal')

    assert recording_lock_double.keys == [f'lock:post:{post.id}', f'lock:community:{community.id}',
                                          f'lock:user:{author.id}']


def test_restoring_a_reply_takes_the_locks_the_delete_takes(app, db_session, recording_lock_double):
    """D202, fixed, for the PostReply branch: reply, user, post and community
    locks, the post one keyed by the reply's post."""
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
    """PINS A FIXED DEFECT, AND THE PARAGRAPH THAT STOOD HERE IS RETRACTED.

    THIS TEST WAS CALLED `test_restoring_a_reply_restores_only_the_counters_
    it_knows_about` and it claimed, verbatim: "PINS A DEFECT.
    `restore_post_or_comment`'s PostReply branch increments `post.reply_count`
    (when not a bot) and `author.post_reply_count` -- and NOTHING ELSE...
    So `community.post_reply_count` and `post.reply_count_cross_posted` are
    asserted UNCHANGED here, which is the defect: a restore does not undo what
    the delete did." Its last two assertions carried the comment
    `# NOT restored -- the defect`. ALL OF THAT IS STALE. Sub-project 42
    task 7's fix round added `to_restore.post.reply_count_cross_posted += 1`
    and `community.post_reply_count += 1` to that branch, so it now restores
    every counter the delete moved and the four assertions below are level.

    WHY THE FIX REACHED THIS FUNCTION AT ALL. The same task had just repaired
    the local pair in `app/shared/reply.py`, and shipping that alone would have
    left the federated half broken -- a repair applied to one twin and not the
    other, which is the shape register entries D200 and D520 exist to name. The
    direction is settled by `app/shared/tasks/maintenance.py`, which recomputes
    `community.post_reply_count` as `COUNT(*) FROM post_reply WHERE deleted is
    false`: that count does not care which code path did the deleting, so both
    halves owe it the same arithmetic.

    CORRECTED AT SUB-PROJECT 42'S FINAL FIX WAVE: THE SENTENCE ABOVE IS RIGHT
    ABOUT THE DIRECTION AND WRONG ABOUT THE ARITHMETIC, AND THE PARAGRAPH
    BELOW IS WHY. The recompute settles that a restore must INCREMENT -- the
    column means "the number of non-deleted replies" and no code path can own
    a different meaning. It settles nothing about the bot guard, because
    `maintenance.py:314-316` has NO bot predicate at all (the statement at
    `:301` does carry `User.bot == False`, which is what makes the absence
    meaningful rather than unread). A bot's non-deleted reply is counted by
    the recompute, so on bot replies NEITHER half agrees with it: what both
    halves actually agree with is CREATION (`app/models.py:3090-3092`, which
    increments inside `if not user.bot:`), and that is the right thing to
    agree with, because it is what makes a round trip lossless. Register entry
    D552 states this in full; the design spec carries the same correction. The
    sentence is left standing rather than rewritten because a docstring that
    quietly changes its mind is indistinguishable from one that was always
    right -- which is the same reason the `# NOT restored -- the defect`
    comments below are quoted rather than deleted.

    THE TWO NEW STATEMENTS SIT WHERE THE DELETE'S DO, NOT WHERE THE LOCAL
    `restore_reply`'S DO, and the difference is deliberate.
    `delete_post_or_comment` decrements `post.reply_count` and
    `reply_count_cross_posted` INSIDE `if not to_delete.author.bot:` and
    `community.post_reply_count` OUTSIDE it -- a bot's reply still moves the
    community counter, which `test_deleting_a_bots_reply_leaves_the_posts_
    reply_count_alone` pins. So the restore's `reply_count_cross_posted`
    increment went inside the guard and its `community.post_reply_count`
    increment outside it. Putting the community increment inside the guard
    would have made every bot round trip lose one, which is the drift being
    repaired, reintroduced under a narrower condition.
    """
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
    # These two read `== 4` with the comment `# NOT restored -- the defect`
    # until the defect was fixed. The comment is quoted rather than deleted:
    # a retraction that leaves no trace of what it retracts is a silent rewrite.
    assert community.post_reply_count == 5
    assert post.reply_count_cross_posted == 5


def test_restoring_a_bots_reply_leaves_the_posts_counters_alone(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The false arm of `if not to_restore.author.bot:`, and the mirror of
    `test_deleting_a_bots_reply_leaves_the_posts_reply_count_alone`.

    WITHOUT THIS TEST THE STATEMENTS INSIDE THE GUARD HAVE NO PLACEMENT
    WITNESS. The guard holds `post.reply_count`,
    `post.reply_count_cross_posted` and `community.post_reply_count`, while
    `author.post_reply_count` sits outside it -- the exact arrangement
    `delete_post_or_comment` uses, so that a bot's round trip is lossless on
    all four columns. A mutant moving the community increment OUTSIDE the guard
    passes every other test in this file, because every other one that reaches
    this branch has a non-bot author and so runs both legs together. Here the
    legs disagree, which is the only condition that can tell them apart.

    This class of arrangement was itself wrong until D1361: the community
    counter sat outside the guard on BOTH sides, so a bot's round trip was
    lossless only because the two errors cancelled. A delete without a restore
    -- the normal case -- drifted the count down by one.

    `post.reply_count_cross_posted` IS SEEDED NON-ZERO ON PURPOSE, at a value
    distinct from the other three. The delete side guards its decrement with
    `if to_delete.post.reply_count_cross_posted:`, so a column left at its
    default of 0 is one the delete would not have touched either, and holding
    0 steady would witness nothing about the guard the restore was given.

    `bot` is set True explicitly; `make_user` leaves it at the column default,
    so a test resting on that default would assert the wrong side of the
    branch.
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
    assert community.post_reply_count == 6  # D1361: unchanged, as on create


def test_an_unrelated_user_cannot_restore_a_post(app, db_session, monkeypatch, redis_lock_only_double):
    """The same four-disjunct guard `delete_post_or_comment` carries, copied
    rather than shared -- verified textually identical, which is why this
    task tests the refusal and one success instead of repeating Task 2's
    four-way isolation.

    `community.post_count` is seeded and asserted for the same reason the
    delete-side twin (`test_an_unrelated_user_cannot_delete_a_post`) does it:
    `post.deleted` alone shows the flag was not flipped, but the permitted
    path also moves counters, and a refusal has to leave those alone too. The
    two halves of the pair are held to the same standard.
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
    """Action string `restore_post`, distinct from deletion's `delete_post`.
    `add_to_modlog` raises on an unknown action, so the string is under test.
    """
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
    """PINS A FIXED DEFECT, and it was this slice's most consequential.

    THIS TEST WAS CALLED `test_a_delete_then_restore_cycle_loses_two_counters`
    AND ASSERTED THE LOSS. What it claimed: "`delete_post_or_comment`
    decrements four counters for a reply; `restore_post_or_comment` increments
    two. So a delete followed by a restore -- the exact sequence a moderator
    produces by removing a comment and then reversing it on appeal -- leaves
    `community.post_reply_count` and `post.reply_count_cross_posted` one lower,
    and every subsequent cycle loses one more." Its two closing assertions read
    `== 4` under the comment "The two only the delete side maintains do NOT".
    THAT IS NOW STALE: sub-project 42 task 7's fix round added the two missing
    increments, and the cycle returns all four counters to level.

    THE STANDING ORDER IN THIS DOCSTRING WAS REVERSED, AND BY THE REASON IT
    GAVE. It read: "DO NOT FIX -- registered. Correcting a counter changes
    numbers users already see, and the same asymmetry exists in the local
    web-UI pair (`app/shared/reply.py`), so a fix here alone would leave the
    two paths disagreeing." The local pair was repaired first, in the same
    round; from that moment the sentence argued for fixing this half rather
    than against it, since it is now a fix THERE alone that would leave the two
    paths disagreeing. Both halves moved, which is what that clause asked for.

    WHAT SETTLED THE ARITHMETIC. `app/shared/tasks/maintenance.py` recomputes
    `community.post_reply_count` as `COUNT(*) FROM post_reply WHERE deleted is
    false`, so the column means the number of non-deleted replies on any path;
    `post.reply_count_cross_posted` is derived from `reply_count` by
    `app/models.py`. The paragraph below, which corrected an earlier draft's
    claim that the drift was permanent, still stands and is why those two
    recomputations are named: they bound the damage, they do not excuse it.
    `community.post_reply_count` is rebuilt from a COUNT by
    `update_community_stats`, so the drift was bounded by a maintenance cycle
    rather than forever, and `post.reply_count_cross_posted` is rebuilt for a
    whole cross-post set by the reply-creation path. The defect was that the
    undo did not undo what the do did -- not that the number could never
    recover. See D200, which carries that framing.

    A single-direction test could not have shown this, and still could not.
    Asserting that restore MOVES a counter is only meaningful against what the
    delete did to it, so the two calls happen in one test with the starting
    values recorded. That is unchanged by the fix; only the expected end state
    moved.
    """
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
    # The two counters both halves always maintained:
    assert post.reply_count == 5
    assert author.post_reply_count == 5
    # The two only the delete side used to maintain. These read `== 4` under
    # the comment "The two only the delete side maintains do NOT" until the
    # restore branch was repaired; the old expectation is quoted here rather
    # than dropped, because a retraction with no trace is a silent rewrite.
    assert community.post_reply_count == 5
    assert post.reply_count_cross_posted == 5


def test_a_post_delete_then_restore_cycle_is_lossless(
        app, db_session, monkeypatch, redis_lock_only_double):
    """The contrast that makes the reply finding sharp: the POST branches of
    both functions maintain the same two counters, so a post round trip
    returns to exactly where it started.

    Without this test the reply result reads as "these functions are sloppy
    about counters". With it, the finding is specific: the Post branches
    agree and the PostReply branches do not.

    THE MID-CYCLE ASSERTION IS LOAD-BEARING. The three end-state assertions
    are all satisfied by neither call having any effect: `deleted` defaults to
    False and both counters are read back at exactly the value they were
    seeded to. Checking `community.post_count == 4` between the two calls is
    what makes this a round trip rather than a pair of no-ops -- it proves the
    delete moved the counter that the restore then gives back.
    """
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    community.post_count = 5
    author.post_count = 5
    db.session.commit()

    ap_util.delete_post_or_comment(moderator, post, False,
                                   {'id': 'https://peer.example/activities/delete/1'}, '')

    # The delete really happened -- without this the three assertions below
    # would also pass if neither call did anything.
    assert community.post_count == 4

    ap_util.restore_post_or_comment(moderator, post, False,
                                    {'id': 'https://peer.example/activities/undo/1'}, '')

    assert post.deleted is False
    assert community.post_count == 5
    assert author.post_count == 5


def test_a_site_ban_deletes_every_post_and_reply_the_user_made(
        app, db_session, monkeypatch):
    """`site_ban_remove_data` filters on `user_id` alone -- no community
    filter, unlike `community_ban_remove_data`. So content in EVERY community
    goes, which is what a site ban means.

    Two communities are seeded precisely to prove the absence of that filter:
    a one-community fixture cannot tell "all the user's content" from "this
    community's content".
    """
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
    """GUARDS A FIX.

    `site_ban_remove_data` used to contain `blocked.reply_count = 0`. `User`
    has no `reply_count` column: it declares `post_count` and
    `post_reply_count` (app/models.py), and `reply_count` belongs to `Post`.
    SQLAlchemy accepted that assignment as an ordinary Python attribute on
    the instance, so it never reached the database and never raised.

    The effect was that a site-banned user's REAL reply counter kept its
    pre-ban value forever, while `blocked.post_count = 0` on the very next
    line worked because that column does exist. `community_ban_remove_data`
    decrements the real `post_reply_count` correctly, which is what fixed
    the site path: the target is now `post_reply_count`.

    Both counters are seeded to 5 and both are asserted at 0, which is what
    shows the fix retargeted the right column: post_count was always zeroed,
    so asserting post_reply_count alone would not distinguish a working line
    from a regression that zeroed some other attribute.
    """
    _double_file_deletion(monkeypatch)
    site, instance, community, author, moderator = seed_moderation_scene()
    post = make_post(community, author, None, title='a post')
    make_post_reply(post, author)
    author.post_count = 5
    author.post_reply_count = 5
    db.session.commit()

    ap_util.site_ban_remove_data(moderator.id, author)

    assert author.post_count == 0        # the line that always worked
    assert author.post_reply_count == 0  # the line that was broken -- now fixed


def test_a_site_ban_deletes_attached_files_and_purges_the_cdn(
        app, db_session, monkeypatch):
    """`site_ban_remove_data` calls `delete_from_disk(purge_cdn=True)`
    EXPLICITLY, where `community_ban_remove_data` takes the default. The
    recorded flag is asserted so the asymmetry is observable in the suite
    rather than read off the source.

    `source_url` is set to '' afterwards by the function; it is asserted too,
    because a File whose bytes are gone but whose source_url still points at
    them is a broken row rather than a deleted one.
    """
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
    """`if blocked.avatar_id:` and `if blocked.cover_id:` -- both guarded, and
    both are None on a factory-built user, so a test resting on the default
    would never reach either branch.

    `community_ban_remove_data` has NO equivalent: a community ban leaves the
    avatar alone. That asymmetry is defensible and the source says so; it is
    registered, not fixed.
    """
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

    assert (avatar.id, True, True) in calls and (cover.id, True, True) in calls   # purges
    assert avatar.source_url == ''
    assert cover.source_url == ''


def test_a_site_ban_skips_content_already_deleted(app, db_session, monkeypatch):
    """Both queries filter `deleted=False`. An already-deleted post must not
    have its counters decremented a second time, which is what that filter
    prevents.

    The community's counter is seeded and asserted to prove the row was
    skipped rather than merely left flagged: a post already deleted is
    already flagged, so `deleted is True` alone cannot discriminate.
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
    """The reply query's `deleted=False` filter, which NO other test can kill.

    `test_a_site_ban_skips_content_already_deleted` covers the POST query's copy
    of the same clause. The two are separate call sites in
    `site_ban_remove_data`, and dropping either one is a distinct regression --
    so each needs its own fixture, and until this test existed the reply copy
    was enforced by nothing.

    The reply is the ONLY content seeded, and it is already deleted, so a
    working filter leaves every counter alone. Without the filter the function
    would decrement `community.post_reply_count` for a row it had already
    accounted for -- the double-decrement that makes this worth pinning rather
    than registering.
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
    """D206, fixed: both ban-removal loops soft-delete replies and used to
    leave post.reply_count_cross_posted alone, where delete_post_or_comment
    decrements it for the same reply. They now decrement it too, under the
    same bot gate and the same never-below-zero guard."""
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
    """`community_ban_remove_data` filters on `user_id` AND `community_id`,
    where `site_ban_remove_data` filters on `user_id` alone. Content the same
    user made elsewhere must survive.

    Two communities are required. With one, the community filter is
    unkillable -- dropping it changes nothing observable, exactly the
    combinatorial gap sub-project 11 hit on `post_ap_context`'s post_id.
    """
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
    """This function does `blocked.post_reply_count -= 1` per reply, against
    the real column. It is what `site_ban_remove_data`'s once-broken line was
    corrected to target: that line wrote to a `reply_count` attribute `User`
    does not have, and this one had always been right. Both counters are
    asserted so the pair reads as one finding.

    Counters seeded to 5; one post and one reply are removed, so both fall
    to 4 -- a relative decrement, unlike the site path's absolute zeroing.
    """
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
    """PINS A NON-ASYMMETRY, which is why the assertion is `is True` and why
    the name says the CDN IS purged.

    An earlier name -- `..._deletes_files_without_purging_the_cdn` -- asserted
    the opposite of what the body checks. It came from the spec's original
    claim that the two ban-removal paths differ on `purge_cdn`, which reading
    the signature falsified.

    `community_ban_remove_data` calls `delete_from_disk()` with no argument
    and `site_ban_remove_data` passes `purge_cdn=True` explicitly -- but the
    parameter DEFAULTS to True (`app/models.py`), so both paths purge and the
    difference is in the spelling alone.

    Asserting the flag's real value is what makes that legible: reading the
    two call sites side by side invites the conclusion that a community ban
    leaves files on the CDN, and this test says otherwise in the suite rather
    than leaving the next reader to check the signature.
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
    assert calls[0][1] is True   # the default -- same as the site path passes
    assert calls[0][2] is True   # a moderation purge
    assert attached.source_url == ''


def test_a_community_ban_creates_the_ban_row_and_flags_the_membership(
        app, db_session, monkeypatch):
    """`ban_user`'s community branch. It creates a CommunityBan, flags any
    existing CommunityMember as banned, and writes a modlog entry.

    The membership row is created BEFORE the call so the
    `if community_membership_record:` branch is reached -- on a user with no
    membership that branch is skipped, and the ban still succeeds.
    """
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
    """PINS AN ASYMMETRY. In `ban_user`'s COMMUNITY branch the
    `if not existing:` guard wraps the ENTIRE body, including
    `add_to_modlog`. So re-banning an already-banned user is a total no-op.

    In the INSTANCE branch the equivalent guard wraps only the InstanceBan
    row creation, so a re-ban there still notifies and still writes a modlog
    entry. Same intent, two different scopes -- pinned by this test and its
    instance-side twin below.
    """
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
    """`ban_user`'s instance branch, reached by passing `community=None`. It
    resolves the instance from `core_activity['target']`'s host via
    `find_instance_id`, which CREATES AND COMMITS a sparse Instance row for
    an unknown domain -- so the target host is one this test seeded, or the
    ban would attach to a row that appeared as a side effect.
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
    """D205 and D94, fixed (owner ruling). `if not existing_ban:` guarded ONLY
    the InstanceBan creation, so a peer retransmitting a Block for a user
    already banned re-notified them, bumped their unread count and wrote a
    second modlog entry. The instance branch now matches the community branch
    above: the ban is recorded once and the repeat does nothing at all.

    `author` is local, so the notification block is reachable.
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
    """Both branches pass the summary through `shorten_string(reason, 255)`.
    `CommunityBan.reason` is a String(256) column, so an untruncated reason
    would raise on commit rather than silently truncate -- which is why this
    is worth a test rather than an assumption.

    Note shorten_string does not return exactly 255 characters: it cuts to
    252 and appends an ellipsis. The assertion is on the length bound, not
    on an exact figure, and the ellipsis is asserted separately.
    """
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
    """`unban_user`'s community branch. Note the activity shape: reason comes
    from `core_activity['object']['summary']`, one level deeper than
    `ban_user` reads it, because an Undo wraps the activity it reverses.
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
    """D204, fixed. `unban_user`'s INSTANCE branch called no `add_to_modlog`,
    while its community branch and both branches of `ban_user` do, so an
    instance-wide ban was logged and its reversal was not. It now writes the
    same entry the instance-wide ban does, as `unban_user`.
    """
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
    """`if community.has_poster(blocked):` -- a user who never posted in the
    community is unbanned silently. The source comment on the matching guard
    in `ban_user` explains why: mods can use bans to harass, so a ban
    notification to someone with no history there would itself be the
    harassment.

    Two users, one with a post and one without, in one test -- a single-user
    fixture could not tell the guard from an unconditional notify.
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
    """D1361's property, and the one assertion the two tests above cannot make
    between them: delete then restore, and nothing has moved.

    Before the repair this passed too -- `community.post_reply_count` sat outside
    the guard on both sides, so the two errors cancelled. It is here because it is
    what a reader expects to be true, and because it fails for any repair that
    fixes only one of the two functions.
    """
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
    """The consequence D1361 had in the wild: an instance running bridges or feed
    bots deletes their replies routinely, and each one took the community's count
    down. Two deletions of two different bot replies are enough to show it, and
    the inbox refuses a repeat of the SAME delete, which is why these are two
    replies rather than one twice.
    """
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
    """The true arm, so the repair is known to have narrowed the gate rather than
    removed the decrement."""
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
