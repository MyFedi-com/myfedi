"""The scheduled tasks that remove or archive content, lift community and instance bans that ran out, and mark
ignored bot challenges.

`delete_post` and `archive_post` have tests of their own. Here a recorder replaces them, and the tests check which ids
they are given.

The tasks have a database connection of their own, so rows must be committed before a task runs, and are read again
afterwards.
"""

from datetime import timedelta

import pytest
from flask import current_app
from sqlalchemy import event

from app import db
from app.constants import NOTIF_UNBAN
from app.models import (
    BotChallenge, CommunityBan, CommunityMember, File, InstanceBan,
    Notification, Post, PostBookmark, PostReply, User, utcnow,
)
from app.shared.tasks.maintenance import (
    archive_old_posts, archive_old_users, archive_user,
    delete_old_soft_deleted_content, process_expired_bans, pwn_bots,
    remove_old_bot_content, remove_old_community_content,
)
from tests.factories import (
    make_community, make_community_ban, make_community_member, make_file,
    make_instance, make_instance_ban, make_post, make_post_reply, make_user,
)


def _boom(*args, **kwargs):
    """Replacement for a function that a task calls inside its `try`."""
    raise RuntimeError('the task itself failed')


def _seed():
    """An instance, a local user, a community and one post, all committed.

    The instance gets id 1, our own, so a test that needs a remote user makes a second one.
    """
    instance = make_instance('peer.example')
    user = make_user(instance, 'reader', local=True)
    community = make_community()
    post = make_post(community, user, 'https://peer.example/p/1')
    return instance, user, community, post


class _Recorder:
    """Replacement for a function that remembers its positional arguments in `calls` and returns `result`."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        return self.result


class TestPwnBots:
    """Everyone who left a challenge unanswered for a day is taken for a reposter."""

    def test_a_challenge_ignored_past_the_cutoff_marks_the_user_a_reposter(self, db_session):
        """The user becomes a reposter, not a bot, although the challenge's own column is called `is_a_bot`."""
        instance, user, _, _ = _seed()
        challenge = BotChallenge(uuid='c1', user_id=user.id,
                                 sent_at=utcnow() - timedelta(days=2))
        db.session.add(challenge)
        db.session.commit()

        pwn_bots()

        db.session.expire_all()
        refreshed = db.session.get(User, user.id)
        assert (refreshed.reposter, refreshed.reposter_override) == (True, True)
        assert db.session.get(BotChallenge, challenge.id).is_a_bot is True

    def test_a_challenge_inside_the_cutoff_is_left_alone(self, db_session):
        instance, user, _, _ = _seed()
        challenge = BotChallenge(uuid='c2', user_id=user.id,
                                 sent_at=utcnow() - timedelta(hours=12))
        db.session.add(challenge)
        db.session.commit()

        pwn_bots()

        db.session.expire_all()
        assert db.session.get(User, user.id).bot is not True
        assert db.session.get(BotChallenge, challenge.id).is_a_bot is None

    def test_an_answered_challenge_is_left_alone(self, db_session):
        instance, user, _, _ = _seed()
        challenge = BotChallenge(uuid='c3', user_id=user.id,
                                 sent_at=utcnow() - timedelta(days=30),
                                 is_a_bot=False)
        db.session.add(challenge)
        db.session.commit()

        pwn_bots()

        db.session.expire_all()
        assert db.session.get(User, user.id).bot is not True
        assert db.session.get(BotChallenge, challenge.id).is_a_bot is False

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch):
        """`text` is replaced and not `utcnow`, because the task reads the clock before its `try`. It is called once per
        challenge, so there has to be one.
        """
        instance, user, _, _ = _seed()
        challenge = BotChallenge(uuid='c4', user_id=user.id,
                                 sent_at=utcnow() - timedelta(days=2))
        db.session.add(challenge)
        db.session.commit()
        monkeypatch.setattr('app.shared.tasks.maintenance.text', _boom)

        with pytest.raises(RuntimeError, match='the task itself failed'):
            pwn_bots()

    def test_the_read_and_the_writes_share_one_connection_once_wrapped(self, db_session):
        """The task reads through `BotChallenge.query`, which would use `db.session` if the task did not put its own
        session in its place. The test records which connection each statement ran on.
        """
        instance, user, _, _ = _seed()
        challenge = BotChallenge(uuid='c5', user_id=user.id,
                                 sent_at=utcnow() - timedelta(days=2))
        db.session.add(challenge)
        db.session.commit()

        seen = []

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            kind = statement.strip().split(None, 1)[0].upper()
            seen.append((id(conn.connection), kind))

        event.listen(db.engine, 'before_cursor_execute', before_cursor_execute)
        try:
            pwn_bots()
        finally:
            event.remove(db.engine, 'before_cursor_execute', before_cursor_execute)

        select_conns = {c for c, k in seen if k == 'SELECT'}
        update_conns = {c for c, k in seen if k == 'UPDATE'}
        assert select_conns and update_conns
        assert select_conns == update_conns


class TestProcessExpiredBans:
    """Community bans whose term has run out are lifted, with a notification to local users. Instance bans follow in a
    second loop.

    The caches the task clears are not checked.
    """

    def _expired_ban(self, user, community):
        return make_community_ban(user, community,
                                  ban_until=utcnow() - timedelta(days=1))

    def _ban_row(self, user, community):
        return db.session.query(CommunityBan).filter_by(
            user_id=user.id, community_id=community.id).first()

    def test_a_ban_still_running_survives(self, db_session):
        instance, user, community, _ = _seed()
        make_community_ban(user, community,
                           ban_until=utcnow() + timedelta(days=1))

        process_expired_bans()

        db.session.expire_all()
        assert self._ban_row(user, community) is not None

    def test_a_permanent_ban_has_no_ban_until_and_survives(self, db_session):
        instance, user, community, _ = _seed()
        make_community_ban(user, community, ban_until=None)

        process_expired_bans()

        db.session.expire_all()
        assert self._ban_row(user, community) is not None

    def test_the_membership_is_unbanned(self, db_session):
        instance, user, community, _ = _seed()
        membership = make_community_member(user, community)
        membership.is_banned = True
        db.session.commit()
        self._expired_ban(user, community)

        process_expired_bans()

        db.session.expire_all()
        assert db.session.query(CommunityMember).filter_by(
            user_id=user.id, community_id=community.id).first().is_banned is False

    def test_a_ban_with_no_membership_row_still_clears(self, db_session):
        """Someone can be banned from a community without having joined it."""
        instance, user, community, _ = _seed()
        self._expired_ban(user, community)
        assert self._ban_row(user, community) is not None

        process_expired_bans()

        db.session.expire_all()
        assert self._ban_row(user, community) is None
        assert db.session.query(CommunityMember).filter_by(
            user_id=user.id, community_id=community.id).count() == 0

    def test_a_local_user_is_notified(self, db_session):
        instance, user, community, _ = _seed()
        self._expired_ban(user, community)

        process_expired_bans()

        db.session.expire_all()
        notifications = db.session.query(Notification).filter_by(
            user_id=user.id, notif_type=NOTIF_UNBAN).all()
        assert len(notifications) == 1
        assert db.session.get(User, user.id).unread_notifications == 1

    def test_a_remote_user_is_not_notified(self, db_session):
        """The ban itself is still lifted."""
        make_instance('local.example')
        remote_instance = make_instance('remote.example')
        remote_user = make_user(remote_instance, 'visitor')
        community = make_community()
        make_community_ban(remote_user, community,
                           ban_until=utcnow() - timedelta(days=1))

        process_expired_bans()

        db.session.expire_all()
        assert db.session.query(Notification).filter_by(
            user_id=remote_user.id).count() == 0
        assert db.session.query(CommunityBan).filter_by(
            user_id=remote_user.id, community_id=community.id).first() is None

    def test_an_expired_instance_ban_is_deleted(self, db_session):
        instance, user, _, _ = _seed()
        ban = make_instance_ban(user, instance)
        ban.banned_until = utcnow() - timedelta(days=1)
        db.session.commit()

        process_expired_bans()

        db.session.expire_all()
        assert db.session.query(InstanceBan).filter_by(
            user_id=user.id, instance_id=instance.id).first() is None

    def test_a_permanent_instance_ban_survives(self, db_session):
        instance, user, _, _ = _seed()
        make_instance_ban(user, instance)

        process_expired_bans()

        db.session.expire_all()
        assert db.session.query(InstanceBan).filter_by(
            user_id=user.id, instance_id=instance.id).first() is not None

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch):
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)

        with pytest.raises(RuntimeError, match='the task itself failed'):
            process_expired_bans()


class TestRemoveOldCommunityContent:
    """Communities can limit how long their posts are kept."""

    def test_a_post_older_than_the_retention_window_is_handed_over(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        community.content_retention = 7
        post.posted_at = utcnow() - timedelta(days=8)
        db.session.commit()

        remove_old_community_content()

        assert [c[0] for c in recorder.calls] == [post.id]

    def test_a_post_inside_the_window_is_left_alone(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        community.content_retention = 7
        post.posted_at = utcnow() - timedelta(days=6)
        db.session.commit()

        remove_old_community_content()

        assert recorder.calls == []

    def test_a_community_with_no_retention_policy_is_skipped(self, db_session, monkeypatch):
        """The default of -1 keeps posts for good."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        post.posted_at = utcnow() - timedelta(days=400)
        db.session.commit()

        remove_old_community_content()

        assert recorder.calls == []

    def test_a_community_with_a_zero_retention_is_skipped(self, db_session, monkeypatch):
        """A retention of 0 must not mean "older than now", which would remove every post."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        community.content_retention = 0
        post.posted_at = utcnow() - timedelta(days=400)
        db.session.commit()

        remove_old_community_content()

        assert recorder.calls == []

    def test_a_sticky_or_already_deleted_post_is_skipped(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        community.content_retention = 7
        post.posted_at = utcnow() - timedelta(days=8)
        post.sticky = True
        gone = make_post(community, user, 'https://peer.example/p/2')
        gone.posted_at = utcnow() - timedelta(days=8)
        gone.deleted = True
        db.session.commit()

        remove_old_community_content()

        assert recorder.calls == []

    def test_the_deletion_is_federated_for_a_local_community_only(self, db_session, monkeypatch):
        """The second argument of `delete_post` is `federate_deletion`. Followers of our own community must drop the
        post too, while of a remote community only our copy goes.
        """
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        community.content_retention = 7
        post.posted_at = utcnow() - timedelta(days=8)
        db.session.commit()

        remove_old_community_content()

        assert recorder.calls[0][1] is community.is_local()

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch):
        """The clock is read once per community, so there has to be one with a retention."""
        instance, user, community, post = _seed()
        community.content_retention = 7
        db.session.commit()
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)

        with pytest.raises(RuntimeError, match='the task itself failed'):
            remove_old_community_content()


class TestRemoveOldBotContent:
    """Old bot posts without replies are removed. `BOT_CONTENT_RETENTION` counts units of 28 days and defaults to 6."""

    def _bot_post(self, community, user, ap_id, age_days):
        post = make_post(community, user, ap_id)
        post.from_bot = True
        post.reply_count = 0
        post.posted_at = utcnow() - timedelta(days=age_days)
        return post

    def test_an_old_replyless_bot_post_is_handed_over(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        bot_post = self._bot_post(community, user, 'https://peer.example/p/2',
                                  28 * 6 + 1)
        db.session.commit()

        remove_old_bot_content()

        assert [c[0] for c in recorder.calls] == [bot_post.id]

    def test_a_recent_bot_post_is_left_alone(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        self._bot_post(community, user, 'https://peer.example/p/2', 28 * 6 - 1)
        db.session.commit()

        remove_old_bot_content()

        assert recorder.calls == []

    def test_a_bot_post_with_replies_is_left_alone(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        bot_post = self._bot_post(community, user, 'https://peer.example/p/2',
                                  28 * 6 + 1)
        bot_post.reply_count = 3
        db.session.commit()

        remove_old_bot_content()

        assert recorder.calls == []

    def test_a_human_post_is_left_alone(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        post.posted_at = utcnow() - timedelta(days=28 * 6 + 1)
        post.reply_count = 0
        db.session.commit()

        remove_old_bot_content()

        assert recorder.calls == []

    def test_a_retention_of_minus_one_disables_the_task(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        self._bot_post(community, user, 'https://peer.example/p/2', 28 * 6 + 1)
        db.session.commit()
        original = app.config['BOT_CONTENT_RETENTION']
        app.config['BOT_CONTENT_RETENTION'] = -1

        try:
            remove_old_bot_content()
        finally:
            app.config['BOT_CONTENT_RETENTION'] = original

        assert recorder.calls == []

    def test_a_retention_of_zero_also_disables_the_task(self, db_session, monkeypatch, app):
        """A retention of 0 must not mean "older than now", which would remove every bot post without replies."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        self._bot_post(community, user, 'https://peer.example/p/2', 28 * 6 + 1)
        db.session.commit()
        original = app.config['BOT_CONTENT_RETENTION']
        app.config['BOT_CONTENT_RETENTION'] = 0

        try:
            remove_old_bot_content()
        finally:
            app.config['BOT_CONTENT_RETENTION'] = original

        assert recorder.calls == []

    def test_the_deletion_federates_for_a_local_author(self, db_session, monkeypatch):
        """The second argument of `delete_post` is `federate_deletion`."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        instance, user, community, post = _seed()
        self._bot_post(community, user, 'https://peer.example/p/2', 28 * 6 + 1)
        db.session.commit()

        remove_old_bot_content()

        assert recorder.calls[0][1] is True

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch):
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)

        with pytest.raises(RuntimeError, match='the task itself failed'):
            remove_old_bot_content()


class TestRemoveOldMicroblogContent:
    """The same task removes old microblog posts without replies. `MICROBLOG_CONTENT_RETENTION` counts units of 28 days
    and defaults to -1, for ever.
    """

    def _microblog(self, community, user, ap_id, age_days, **columns):
        post = make_post(community, user, ap_id)
        post.microblog = True
        post.reply_count = 0
        post.posted_at = utcnow() - timedelta(days=age_days)
        for column, value in columns.items():
            setattr(post, column, value)
        return post

    def test_only_old_replyless_unpinned_microblogs_are_handed_over(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        monkeypatch.setitem(current_app.config, 'BOT_CONTENT_RETENTION', -1)
        monkeypatch.setitem(current_app.config, 'MICROBLOG_CONTENT_RETENTION', 2)
        instance, user, community, post = _seed()
        old = self._microblog(community, user, 'https://peer.example/p/2', 28 * 2 + 1)
        self._microblog(community, user, 'https://peer.example/p/3', 28 * 2 - 1)
        self._microblog(community, user, 'https://peer.example/p/4', 28 * 2 + 1, reply_count=1)
        self._microblog(community, user, 'https://peer.example/p/5', 28 * 2 + 1, sticky=True)
        self._microblog(community, user, 'https://peer.example/p/6', 28 * 2 + 1, deleted=True)
        db.session.commit()

        remove_old_bot_content()

        assert [c[0] for c in recorder.calls] == [old.id]

    def test_the_default_keeps_microblogs_for_ever(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.delete_post', recorder)
        monkeypatch.setitem(current_app.config, 'BOT_CONTENT_RETENTION', -1)
        instance, user, community, post = _seed()
        self._microblog(community, user, 'https://peer.example/p/2', 28 * 100)
        db.session.commit()

        remove_old_bot_content()

        assert recorder.calls == []


class TestDeleteOldSoftDeletedContent:
    """Soft-deleted posts and replies are removed for good after seven days.

    The tests note a row's id before the task runs and then query by it. Reading the id from the object afterwards, or
    calling `db.session.get`, would raise `ObjectDeletedError` for a row that is gone.
    """

    def _soft_deleted_post(self, community, user, ap_id, age_days=8):
        post = make_post(community, user, ap_id)
        post.deleted = True
        post.deleted_by = 1
        post.reply_count = 0
        post.posted_at = utcnow() - timedelta(days=age_days)
        return post

    def test_an_old_soft_deleted_post_is_hard_deleted(self, db_session):
        instance, user, community, post = _seed()
        gone = self._soft_deleted_post(community, user, 'https://peer.example/p/2')
        db.session.commit()
        gone_id = gone.id

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.query(Post).filter_by(id=gone_id).first() is None

    def test_a_recently_deleted_post_survives(self, db_session):
        instance, user, community, post = _seed()
        recent = self._soft_deleted_post(community, user,
                                         'https://peer.example/p/2', age_days=6)
        db.session.commit()

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.get(Post, recent.id) is not None

    def test_a_post_whose_image_is_shared_survives(self, db_session):
        """Removing the post would also remove the file, which the database refuses while another post uses it."""
        instance, user, community, post = _seed()
        shared = make_file(file_path='/static/shared.png')
        first = self._soft_deleted_post(community, user, 'https://peer.example/p/2')
        first.image_id = shared.id
        second = make_post(community, user, 'https://peer.example/p/3')
        second.image_id = shared.id
        db.session.commit()

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.get(Post, first.id) is not None

    def test_a_post_with_its_own_image_is_deleted(self, db_session):
        instance, user, community, post = _seed()
        own = make_file(file_path='/static/own.png')
        gone = self._soft_deleted_post(community, user, 'https://peer.example/p/2')
        gone.image_id = own.id
        db.session.commit()
        gone_id = gone.id

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.query(Post).filter_by(id=gone_id).first() is None

    def test_a_bookmarked_post_survives(self, db_session):
        instance, user, community, post = _seed()
        kept = self._soft_deleted_post(community, user, 'https://peer.example/p/2')
        db.session.commit()
        db.session.add(PostBookmark(post_id=kept.id, user_id=user.id))
        db.session.commit()

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.get(Post, kept.id) is not None

    def test_an_old_soft_deleted_reply_is_hard_deleted(self, db_session):
        instance, user, community, post = _seed()
        reply = make_post_reply(post, user)
        reply.deleted = True
        reply.posted_at = utcnow() - timedelta(days=8)
        db.session.commit()
        reply_id = reply.id

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.query(PostReply).filter_by(id=reply_id).first() is None

    def test_a_reply_with_children_survives(self, db_session):
        """Removing the parent would orphan its replies."""
        instance, user, community, post = _seed()
        parent = make_post_reply(post, user)
        parent.deleted = True
        parent.posted_at = utcnow() - timedelta(days=8)
        child = make_post_reply(post, user)
        child.parent_id = parent.id
        db.session.commit()

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.get(PostReply, parent.id) is not None

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch):
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)

        with pytest.raises(RuntimeError, match='the task itself failed'):
            delete_old_soft_deleted_content()


class _GhostReplySession:
    """A task session that does not find one chosen reply, as if another session had deleted it in the meantime.
    Everything else goes to the real session.

    It covers both `session.get(PostReply, id)` and `session.query(PostReply).get(id)`.
    """

    def __init__(self, real_session, ghost_id):
        self._real = real_session
        self._ghost_id = ghost_id

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get(self, entity, ident, *args, **kwargs):
        if entity is PostReply and ident == self._ghost_id:
            return None
        return self._real.get(entity, ident, *args, **kwargs)

    def query(self, *entities, **kwargs):
        real_query = self._real.query(*entities, **kwargs)
        if entities and entities[0] is PostReply:
            return _GhostQuery(real_query, self._ghost_id)
        return real_query


class _GhostQuery:
    """A query whose `get` does not find the chosen id."""

    def __init__(self, real_query, ghost_id):
        self._real = real_query
        self._ghost_id = ghost_id

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get(self, ident):
        if ident == self._ghost_id:
            return None
        return self._real.get(ident)


class TestDeleteOldSoftDeletedContentReplyRace:
    """The task selects the ids of the replies first and then loads them one by one, so a reply can disappear in
    between.

    `_GhostReplySession` imitates that. The row is really still there, which shows that the task did not delete it
    anyway.
    """

    def test_a_reply_gone_before_the_get_is_left_alone(self, db_session, monkeypatch):
        instance, user, community, post = _seed()
        reply = make_post_reply(post, user)
        reply.deleted = True
        reply.posted_at = utcnow() - timedelta(days=8)
        db.session.commit()
        reply_id = reply.id

        from app.utils import get_task_session as _real_get_task_session

        def _ghost_get_task_session():
            return _GhostReplySession(_real_get_task_session(), reply_id)

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_task_session', _ghost_get_task_session)

        delete_old_soft_deleted_content()

        db.session.expire_all()
        assert db.session.query(PostReply).filter_by(id=reply_id).first() is not None


class TestArchiveUser:
    """`archive_user` removes a user's avatar and cover, whichever of them exist. The files need not exist on disk."""

    def test_both_images_are_removed(self, db_session):
        instance, user, _, _ = _seed()
        avatar = make_file(file_path='/static/avatar.png')
        cover = make_file(file_path='/static/cover.png')
        user.avatar_id = avatar.id
        user.cover_id = cover.id
        db.session.commit()

        archive_user(user.id, db.session)

        db.session.expire_all()
        refreshed = db.session.get(User, user.id)
        assert (refreshed.avatar_id, refreshed.cover_id) == (None, None)
        assert db.session.get(File, avatar.id) is None
        assert db.session.get(File, cover.id) is None

    def test_a_user_with_only_an_avatar_is_handled(self, db_session):
        instance, user, _, _ = _seed()
        avatar = make_file(file_path='/static/avatar.png')
        user.avatar_id = avatar.id
        db.session.commit()

        archive_user(user.id, db.session)

        db.session.expire_all()
        assert db.session.get(User, user.id).avatar_id is None

    def test_a_user_with_neither_image_flushes_nothing(self, db_session,
                                                      monkeypatch):
        """An empty list must not become a request to the CDN."""
        from flask import current_app

        instance, user, _, _ = _seed()
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'zone')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'token')
        flushed = []
        monkeypatch.setattr('app.shared.tasks.maintenance.flush_cdn_cache',
                            lambda urls: flushed.append(urls))

        archive_user(user.id, db.session)

        assert flushed == []

    def test_the_images_are_purged_from_the_cdn(self, db_session, monkeypatch):
        """Otherwise the images would be gone from disk but still served by the CDN. One request covers both."""
        from flask import current_app

        instance, user, _, _ = _seed()
        avatar = make_file(file_path='app/static/media/users/aa/bb/avatar.png')
        cover = make_file(file_path='app/static/media/users/aa/bb/cover.png')
        user.avatar_id = avatar.id
        user.cover_id = cover.id
        db.session.commit()
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'zone')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'token')
        flushed = []
        monkeypatch.setattr('app.shared.tasks.maintenance.flush_cdn_cache',
                            lambda urls: flushed.append(urls))
        server = current_app.config['SERVER_URL']

        archive_user(user.id, db.session)

        assert len(flushed) == 1
        assert sorted(flushed[0]) == sorted([
            f'{server}/static/media/users/aa/bb/avatar.png',
            f'{server}/static/media/users/aa/bb/cover.png'])

    def test_a_user_with_only_a_cover_is_handled(self, db_session):
        instance, user, _, _ = _seed()
        cover = make_file(file_path='/static/cover.png')
        user.cover_id = cover.id
        db.session.commit()

        archive_user(user.id, db.session)

        db.session.expire_all()
        assert db.session.get(User, user.id).cover_id is None


class TestArchiveOldUsers:
    """Remote users not seen for `ARCHIVE_POSTS` units of 28 days lose their images. The default of 0 turns this off."""

    def _idle_remote_user(self, name, *, avatar=True, cover=True, age_days=None):
        remote_instance = make_instance(f'{name}.example')
        user = make_user(remote_instance, name)
        if avatar:
            user.avatar_id = make_file(file_path=f'/static/{name}-a.png').id
        if cover:
            user.cover_id = make_file(file_path=f'/static/{name}-c.png').id
        user.last_seen = utcnow() - timedelta(days=age_days if age_days else 6 * 28 + 1)
        db.session.commit()
        return user

    def test_an_idle_remote_user_with_both_images_is_archived(self, db_session, app):
        make_instance('local.example')
        user = self._idle_remote_user('visitor')
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        refreshed = db.session.get(User, user.id)
        assert (refreshed.avatar_id, refreshed.cover_id) == (None, None)

    def test_two_idle_remote_users_are_both_archived(self, db_session, app):
        """`archive_user` commits after each user, while the task is still reading the list of ids."""
        make_instance('local.example')
        first = self._idle_remote_user('firstuser')
        second = self._idle_remote_user('seconduser')
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        refreshed_first = db.session.get(User, first.id)
        refreshed_second = db.session.get(User, second.id)
        assert (refreshed_first.avatar_id, refreshed_first.cover_id) == (None, None)
        assert (refreshed_second.avatar_id, refreshed_second.cover_id) == (None, None)

    def test_a_recently_seen_user_is_skipped(self, db_session, app):
        make_instance('local.example')
        user = self._idle_remote_user('recent', age_days=6 * 28 - 1)
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        assert db.session.get(User, user.id).avatar_id is not None

    def test_archiving_off_by_default_makes_the_task_a_no_op(self, db_session):
        make_instance('local.example')
        user = self._idle_remote_user('untouched')

        archive_old_users()

        db.session.expire_all()
        assert db.session.get(User, user.id).avatar_id is not None

    def test_a_local_user_is_skipped(self, db_session, app):
        instance, user, _, _ = _seed()
        user.avatar_id = make_file(file_path='/static/local-a.png').id
        user.cover_id = make_file(file_path='/static/local-c.png').id
        user.last_seen = utcnow() - timedelta(days=6 * 28 + 1)
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        assert db.session.get(User, user.id).avatar_id is not None

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch, app):
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            with pytest.raises(RuntimeError, match='the task itself failed'):
                archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original


class TestArchiveOldUsersReachesOneImageUsers:
    """One image is enough to be selected."""

    def test_an_idle_remote_user_with_only_an_avatar_is_archived(self, db_session, app):
        make_instance('local.example')
        remote_instance = make_instance('remote.example')
        user = make_user(remote_instance, 'oneimage')
        avatar = make_file(file_path='/static/one-a.png')
        user.avatar_id = avatar.id
        user.last_seen = utcnow() - timedelta(days=6 * 28 + 1)
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        assert db.session.get(User, user.id).avatar_id is None

    def test_an_idle_remote_user_with_only_a_cover_is_archived(self, db_session, app):
        make_instance('local.example')
        remote_instance = make_instance('remote.example')
        user = make_user(remote_instance, 'coveronly')
        cover = make_file(file_path='/static/one-c.png')
        user.cover_id = cover.id
        user.last_seen = utcnow() - timedelta(days=6 * 28 + 1)
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_users()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        db.session.expire_all()
        assert db.session.get(User, user.id).cover_id is None


class TestArchiveOldPosts:
    """Old posts are handed to `archive_post`, except for the hundred newest of each community. `ARCHIVE_POSTS` counts
    units of 28 days, and its default of 0 turns this off.
    """

    def _past_the_recency_window(self, community, user):
        """Add a hundred recent posts and an old one, and return the old one.

        The hundred newest posts of a community are never archived. Without the recent ones, the tests that expect a
        post to be skipped would pass whatever the task did. They are a day apart, so that their order has no ties.
        """
        now = utcnow()
        fillers = [
            Post(community_id=community.id, user_id=user.id,
                 instance_id=user.instance_id, title='filler',
                 ap_id=f'https://peer.example/fill/{i}',
                 created_at=now - timedelta(days=i),
                 posted_at=now - timedelta(days=i),
                 last_active=now - timedelta(days=i))
            for i in range(100)
        ]
        old = Post(community_id=community.id, user_id=user.id,
                   instance_id=user.instance_id, title='old',
                   ap_id='https://peer.example/old',
                   created_at=now - timedelta(days=6 * 28 + 1),
                   posted_at=now - timedelta(days=6 * 28 + 1),
                   last_active=now - timedelta(days=6 * 28 + 1))
        db.session.add_all(fillers + [old])
        db.session.commit()
        return old

    def test_a_post_beyond_the_recency_window_is_handed_over(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        old = self._past_the_recency_window(community, user)
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert [c[0] for c in recorder.calls] == [old.id]

    def test_a_community_inside_the_recency_window_archives_nothing(self, db_session, monkeypatch, app):
        """The same old post, but among the hundred newest of its community."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        old = make_post(community, user, 'https://peer.example/old')
        old.created_at = utcnow() - timedelta(days=6 * 28 + 1)
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert recorder.calls == []

    def test_archiving_off_by_default_makes_the_task_a_no_op(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)

        archive_old_posts()

        assert recorder.calls == []

    def test_a_sticky_post_is_skipped(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        old = self._past_the_recency_window(community, user)
        old.sticky = True
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert recorder.calls == []

    @pytest.mark.parametrize('local_only_on', ['post', 'reply'])
    def test_local_only_content_is_not_selected(self, db_session, monkeypatch, app, local_only_on):
        """`archive_post` leaves such a post unarchived, because an archive is a public file. If the task selected it,
        it would be handed over again on every run.
        """
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        old = self._past_the_recency_window(community, user)
        if local_only_on == 'post':
            old.local_only = True
        else:
            make_post_reply(old, user).local_only = True
        db.session.commit()
        monkeypatch.setitem(app.config, 'ARCHIVE_POSTS', 6)

        archive_old_posts()

        assert recorder.calls == []

    def test_a_post_in_an_unarchivable_community_is_skipped(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)
        community.can_be_archived = False
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert recorder.calls == []

    def test_a_post_in_a_private_community_is_skipped(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)
        community.private = True
        db.session.commit()
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert recorder.calls == []

    @pytest.mark.parametrize('visibility, handed_over', [('unlisted', True), ('followers', False), ('direct', False)])
    def test_only_a_post_anyone_may_read_is_handed_over(self, db_session, monkeypatch, app, visibility, handed_over):
        """`archive_post` leaves the others unarchived, so they would be handed over again on every run."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        old = self._past_the_recency_window(community, user)
        old.visibility = visibility
        db.session.commit()
        monkeypatch.setitem(app.config, 'ARCHIVE_POSTS', 6)

        archive_old_posts()

        assert (old.id in [c[0] for c in recorder.calls]) is handed_over

    def test_no_s3_client_is_built_when_object_storage_is_off(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original

        assert recorder.calls
        assert all(c[1] is None for c in recorder.calls)

    def test_an_s3_client_is_built_and_passed_when_configured(self, db_session, monkeypatch, app):
        """Creating a client makes no request."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', recorder)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)
        originals = {k: app.config[k] for k in
                     ('ARCHIVE_POSTS', 'S3_ACCESS_KEY', 'S3_ACCESS_SECRET',
                      'S3_ENDPOINT', 'S3_REGION')}
        app.config['ARCHIVE_POSTS'] = 6
        app.config['S3_ACCESS_KEY'] = 'key'
        app.config['S3_ACCESS_SECRET'] = 'secret'
        app.config['S3_ENDPOINT'] = 'https://s3.example'
        app.config['S3_REGION'] = 'us-east-1'

        try:
            archive_old_posts()
        finally:
            for k, v in originals.items():
                app.config[k] = v

        assert recorder.calls
        assert all(c[1] is not None for c in recorder.calls)

    def test_the_s3_client_is_closed_when_archiving_fails(self, db_session, monkeypatch, app):
        """Otherwise its connection pool would leak."""
        closed = []

        class _Client:
            def close(self):
                closed.append(True)

        class _Session:
            def client(self, **kwargs):
                return _Client()

        monkeypatch.setattr('app.shared.tasks.maintenance.boto3.session.Session', _Session)
        monkeypatch.setattr('app.shared.tasks.maintenance.store_files_in_s3', lambda: True)
        monkeypatch.setattr('app.shared.tasks.maintenance.archive_post', _boom)
        instance, user, community, post = _seed()
        self._past_the_recency_window(community, user)
        monkeypatch.setitem(app.config, 'ARCHIVE_POSTS', 6)

        with pytest.raises(RuntimeError):
            archive_old_posts()

        assert closed == [True]

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch, app):
        monkeypatch.setattr('app.shared.tasks.maintenance.utcnow', _boom)
        original = app.config['ARCHIVE_POSTS']
        app.config['ARCHIVE_POSTS'] = 6

        try:
            with pytest.raises(RuntimeError, match='the task itself failed'):
                archive_old_posts()
        finally:
            app.config['ARCHIVE_POSTS'] = original
