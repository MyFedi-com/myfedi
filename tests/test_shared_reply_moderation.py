"""What a moderator may do to a reply: remove it, restore it, lock it, make it collapsible; and who may choose it as a
question's answer.

Act as `s.actor`. `s.author` is user 1, who is always an admin and so passes every permission check. No test here needs
a Site row, because none of these functions renders a template or asks `can_downvote`.

Each refusal test also checks that nothing was written, since a function that acted first and then refused would raise
all the same.
"""

import pytest
from contextlib import contextmanager
from types import SimpleNamespace

from werkzeug.exceptions import HTTPException

from app import db
from app.api.alpha.utils.reply import post_reply_mark_as_answer
from app.constants import NOTIF_ANSWER, SRC_API, SRC_WEB
from app.models import ModLog, Notification, PostReply
from app.shared.reply import (
    choose_answer, delete_reply, lock_post_reply, mod_remove_reply, mod_restore_reply, restore_reply,
    set_collapse_post_reply, unchoose_answer,
)
from tests.factories import (
    bearer, make_community, make_community_member, make_instance, make_post,
    make_post_reply, make_user, web_ctx,
)


def _seed_moderated_reply(*, private=True, community_name='moderation'):
    """`author`, who wrote the post and its one reply, and `actor`, who moderates: `deleted_by` depends on whether they
    are the same user.

    A private community keeps the eager federation tasks from sending anything. The post and the reply both get id 1, so
    a test that must tell those ids apart adds a second reply.
    """
    instance = make_instance('local.example', software='piefed')
    author = make_user(instance, 'author', local=True)
    actor = make_user(instance, 'actor', local=True)
    community = make_community(community_name)
    community.private = private
    db.session.commit()
    for member in (author, actor):   # a private community is its members' alone
        make_community_member(member, community)
    post = make_post(community, author, 'https://local.example/p/1')
    reply = make_post_reply(post, author)
    db.session.commit()
    return SimpleNamespace(instance=instance, author=author, actor=actor,
                           community=community, post=post, reply=reply)


def seed_moderator(s, user=None):
    """Make `user` (default `s.actor`) a moderator of `s.community`."""
    return make_community_member(user or s.actor, s.community, is_moderator=True)


def make_site_admin(user):
    """Give `user` a role named 'Admin', the name `User.is_admin()` looks for."""
    from app.models import Role, role_grant
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def make_instance_admin(user, instance):
    """Make `user` an instance admin of `instance`, which is not a site admin."""
    from app.models import InstanceRole
    role = InstanceRole(instance_id=instance.id, user_id=user.id, role='admin')
    db.session.add(role)
    db.session.commit()
    return role


@contextmanager
def recording_task_selector():
    """Yield a list of the task keys that `app.shared.reply` selects, while still running the tasks.

    It replaces the name in that module, which imported `task_selector` directly.
    """
    import app.shared.reply as reply_module
    calls = []
    original = reply_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    reply_module.task_selector = recorder
    try:
        yield calls
    finally:
        reply_module.task_selector = original


class TestModRemoveReply:
    """A moderator removing a reply."""

    def test_a_moderator_removes_a_reply_through_the_api(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        user_id, reply = mod_remove_reply(s.reply.id, 'spam', SRC_API,
                                          auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        assert s.reply.deleted is True
        assert s.reply.deleted_by == s.actor.id

    def test_removing_and_restoring_a_nested_reply_moves_every_counter(self, db_session):
        """The reply's parent, post, community and author each count it."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        nested = make_post_reply(s.post, s.author)
        nested.parent_id, nested.path = s.reply.id, [0, s.reply.id, nested.id]
        s.reply.path, s.reply.child_count = [0, s.reply.id], 3
        s.post.reply_count, s.post.reply_count_cross_posted = 5, 6
        s.community.post_reply_count, s.author.post_reply_count = 7, 8
        db.session.commit()

        def counters():
            db.session.expire_all()
            return (s.reply.child_count, s.post.reply_count, s.post.reply_count_cross_posted,
                    s.community.post_reply_count, s.author.post_reply_count)

        mod_remove_reply(nested.id, 'spam', SRC_API, auth=bearer(s.actor))
        assert counters() == (2, 4, 5, 6, 7)

        mod_restore_reply(nested.id, 'a mistake', SRC_API, auth=bearer(s.actor))
        assert counters() == (3, 5, 6, 7, 8)

    def test_an_unprivileged_user_is_refused_and_changes_nothing(self, db_session):
        s = _seed_moderated_reply()

        with pytest.raises(Exception, match='Does not have permission'):
            mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.deleted is False
        assert db.session.query(ModLog).count() == 0

    def test_an_instance_admin_is_refused(self, db_session):
        """Being an admin of the community's instance gives no right to moderate."""
        s = _seed_moderated_reply()
        make_instance_admin(s.actor, s.instance)

        with pytest.raises(Exception, match='Does not have permission'):
            mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.deleted is False

    def test_a_site_admin_who_is_neither_may_remove(self, db_session):
        s = _seed_moderated_reply()
        make_site_admin(s.actor)

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.deleted is True

    def test_a_moderator_removing_their_own_reply_records_minus_one(self, db_session):
        """-1 makes the page say the reply was removed, and not deleted by its author."""
        s = _seed_moderated_reply()
        seed_moderator(s, user=s.author)

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert s.reply.deleted_by == -1

    def test_a_bot_authors_reply_does_not_move_the_three_guarded_counters(self, db_session):
        """A bot's replies never counted towards the post or the community, so removing one must not lower those. The
        counters start at different values, so that moving the wrong one shows.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.author.bot = True
        s.post.reply_count = 7
        s.post.reply_count_cross_posted = 11
        s.community.post_reply_count = 5
        s.author.post_reply_count = 3
        db.session.commit()

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.author)
        assert s.post.reply_count == 7
        assert s.post.reply_count_cross_posted == 11
        assert s.community.post_reply_count == 5
        assert s.author.post_reply_count == 2

    def test_a_human_authors_reply_moves_all_four_counters(self, db_session):
        """The control for the test above."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.post.reply_count = 7
        s.post.reply_count_cross_posted = 11
        s.community.post_reply_count = 5
        s.author.post_reply_count = 3
        db.session.commit()

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.author)
        assert s.post.reply_count == 6
        assert s.post.reply_count_cross_posted == 10
        assert s.community.post_reply_count == 4
        assert s.author.post_reply_count == 2

    @pytest.mark.parametrize('cross_posted', [0, None])
    def test_a_zero_or_null_cross_posted_count_is_left_alone(self, db_session, cross_posted):
        """A zero must not go negative, and a NULL must not raise."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.post.reply_count_cross_posted = cross_posted
        db.session.commit()

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.post)
        assert s.post.reply_count_cross_posted == cross_posted

    def test_a_multi_element_path_decrements_the_ancestors_child_count(self, db_session):
        """Only the ancestors' counts drop: not the reply's own, though its id ends its `path`, and not one outside the
        thread.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        parent = make_post_reply(s.post, s.author)
        bystander = make_post_reply(s.post, s.author)
        db.session.commit()
        parent.child_count = 5
        bystander.child_count = 9
        s.reply.child_count = 3
        s.reply.path = [0, parent.id, s.reply.id]
        db.session.commit()

        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        db.session.refresh(parent)
        db.session.refresh(bystander)
        db.session.refresh(s.reply)
        assert parent.child_count == 4
        assert bystander.child_count == 9
        assert s.reply.child_count == 3

    def test_the_web_arm_flashes_and_returns_none(self, db_session, app):
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        seed_moderator(s)

        with web_ctx(app, s.actor):
            result = mod_remove_reply(s.reply.id, 'spam', SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert result is None
        assert 'Comment deleted.' in messages

    def test_the_modlog_row_names_the_delete_action(self, db_session):
        """Every field is checked, because a log that names the wrong person or loses the reason is worse than none. The
        target is a second reply, whose id differs from its post's, so a link with the two swapped shows.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        target = make_post_reply(s.post, s.author)
        db.session.commit()
        assert target.id != s.post.id

        mod_remove_reply(target.id, 'spam', SRC_API, auth=bearer(s.actor))

        rows = db.session.query(ModLog).all()
        assert {row.action for row in rows} == {'delete_post_reply'}
        row = next(r for r in rows if r.action == 'delete_post_reply')
        assert row.user_id == s.actor.id
        assert row.type == 'mod'
        assert row.target_user_id == s.author.id
        assert row.reason == 'spam'
        assert row.community_id == s.community.id
        assert row.post_id == s.post.id
        assert row.reply_id == target.id
        assert row.link == f'post/{s.post.id}#comment_{target.id}'
        assert row.link_text == 'comment on a post'

    def test_the_federation_task_is_selected(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        with recording_task_selector() as calls:
            mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))

        assert 'delete_reply' in calls


class TestModRestoreReply:
    """A moderator restoring a removed reply. It asks the same permission as removing it."""

    def _removed(self, *, bot=False):
        """A reply removed through `mod_remove_reply`, so that `deleted_by` names a real user."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        if bot:
            s.author.bot = True
        db.session.commit()
        mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))
        db.session.refresh(s.reply)
        return s

    def test_a_moderator_restores_a_removed_reply(self, db_session):
        s = self._removed()

        user_id, reply = mod_restore_reply(s.reply.id, 'ok', SRC_API,
                                           auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        assert s.reply.deleted is False
        assert s.reply.deleted_by is None

    def test_an_instance_admin_is_refused(self, db_session):
        """Being an admin of the community's instance gives no right to moderate."""
        s = self._removed()
        other = make_user(s.instance, 'admin-user', local=True)
        db.session.commit()
        make_instance_admin(other, s.instance)

        with pytest.raises(Exception, match='Does not have permission'):
            mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(other))

        db.session.refresh(s.reply)
        assert s.reply.deleted is True

    def test_a_site_admin_who_is_neither_may_restore(self, db_session):
        """Whoever may remove a reply may also undo the removal."""
        s = self._removed()
        other = make_user(s.instance, 'staffer', local=True)
        db.session.commit()
        make_site_admin(other)

        mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(other))

        db.session.refresh(s.reply)
        assert s.reply.deleted is False

    def test_a_bot_authors_reply_does_not_move_the_three_guarded_counters_on_restore(self, db_session):
        """The counters start at different values, so that moving the wrong one shows."""
        s = self._removed(bot=True)
        s.post.reply_count = 7
        s.post.reply_count_cross_posted = 11
        s.community.post_reply_count = 5
        s.author.post_reply_count = 3
        db.session.commit()

        mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.author)
        assert s.post.reply_count == 7
        assert s.post.reply_count_cross_posted == 11
        assert s.community.post_reply_count == 5
        assert s.author.post_reply_count == 4

    def test_a_human_authors_reply_moves_all_four_counters_on_restore(self, db_session):
        """The control for the test above."""
        s = self._removed()
        s.post.reply_count = 7
        s.post.reply_count_cross_posted = 11
        s.community.post_reply_count = 5
        s.author.post_reply_count = 3
        db.session.commit()

        mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.author)
        assert s.post.reply_count == 8
        assert s.post.reply_count_cross_posted == 12
        assert s.community.post_reply_count == 6
        assert s.author.post_reply_count == 4

    @pytest.mark.parametrize('by', ['moderator', 'author'])
    @pytest.mark.parametrize('before, after', [(None, None), (0, 1)])
    def test_the_cross_posted_count_may_be_null(self, db_session, by, before, after):
        """The column is nullable: a NULL stays one and must not raise."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        if by == 'moderator':
            mod_remove_reply(s.reply.id, 'spam', SRC_API, auth=bearer(s.actor))
        else:
            delete_reply(s.reply.id, SRC_API, auth=bearer(s.author))
        s.post.reply_count_cross_posted = before
        db.session.commit()

        if by == 'moderator':
            mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(s.actor))
        else:
            restore_reply(s.reply.id, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        db.session.refresh(s.post)
        assert s.reply.deleted is False
        assert s.post.reply_count_cross_posted == after

    def test_a_multi_element_path_increments_the_ancestors_child_count(self, db_session):
        """Only the ancestors' counts rise: not the reply's own, though its id ends its `path`, and not one outside the
        thread.
        """
        s = self._removed()
        parent = make_post_reply(s.post, s.author)
        bystander = make_post_reply(s.post, s.author)
        db.session.commit()
        parent.child_count = 5
        bystander.child_count = 9
        s.reply.child_count = 3
        s.reply.path = [0, parent.id, s.reply.id]
        db.session.commit()

        mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(s.actor))

        db.session.refresh(parent)
        db.session.refresh(bystander)
        db.session.refresh(s.reply)
        assert parent.child_count == 6
        assert bystander.child_count == 9
        assert s.reply.child_count == 3

    def test_the_web_arm_flashes_and_returns_none_on_restore(self, db_session, app):
        from flask import get_flashed_messages
        s = self._removed()

        with web_ctx(app, s.actor):
            result = mod_restore_reply(s.reply.id, 'ok', SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert result is None
        assert 'Comment restored.' in messages

    def test_the_modlog_row_names_the_restore_action(self, db_session):
        """The target is a second reply, whose id differs from its post's, so a link with the two swapped shows."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        target = make_post_reply(s.post, s.author)
        db.session.commit()
        assert target.id != s.post.id
        mod_remove_reply(target.id, 'spam', SRC_API, auth=bearer(s.actor))

        mod_restore_reply(target.id, 'ok', SRC_API, auth=bearer(s.actor))

        rows = db.session.query(ModLog).all()
        assert {row.action for row in rows} == {'delete_post_reply', 'restore_post_reply'}
        row = next(r for r in rows if r.action == 'restore_post_reply')
        assert row.user_id == s.actor.id
        assert row.type == 'mod'
        assert row.target_user_id == s.author.id
        assert row.reason == 'ok'
        assert row.community_id == s.community.id
        assert row.post_id == s.post.id
        assert row.reply_id == target.id
        assert row.link == f'post/{s.post.id}#comment_{target.id}'
        assert row.link_text == 'comment on a post'

    def test_the_federation_task_is_selected_for_restore(self, db_session):
        s = self._removed()

        with recording_task_selector() as calls:
            mod_restore_reply(s.reply.id, 'ok', SRC_API, auth=bearer(s.actor))

        assert 'restore_reply' in calls


class TestLockPostReply:
    """Locking a reply, which also locks every reply below it. The web route has no permission check of its own, so this
    function's is the only one.
    """

    def test_a_moderator_locks_a_reply_through_the_api(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.replies_enabled = True
        db.session.commit()

        user_id, reply = lock_post_reply(s.reply.id, True, SRC_API,
                                         auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is False

    def test_unlocking_sets_replies_enabled_back_to_true(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.replies_enabled = False
        db.session.commit()

        lock_post_reply(s.reply.id, False, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is True

    def test_locking_cascades_to_a_descendant(self, db_session):
        """The replies below are found by `path`, which `make_post_reply` doesn't set. The reply outside the thread must
        stay open.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        child = make_post_reply(s.post, s.author)
        bystander = make_post_reply(s.post, s.author)
        db.session.commit()
        child.path = [0, s.reply.id, child.id]
        bystander.path = [0, bystander.id]
        child.replies_enabled = True
        bystander.replies_enabled = True
        db.session.commit()

        lock_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(child)
        db.session.refresh(bystander)
        assert child.replies_enabled is False
        assert bystander.replies_enabled is True

    def test_the_cascade_keys_on_the_replys_own_id_not_the_posts(self, db_session):
        """Locks a second reply, whose id differs from its post's. The decoy's `path` holds the post's id, so it would
        be locked if that were used.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        target = make_post_reply(s.post, s.author)
        child = make_post_reply(s.post, s.author)
        decoy = make_post_reply(s.post, s.author)
        db.session.commit()
        assert target.id != target.post_id
        child.path = [0, target.id, child.id]
        decoy.path = [0, s.post.id, decoy.id]
        child.replies_enabled = True
        decoy.replies_enabled = True
        db.session.commit()

        lock_post_reply(target.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(child)
        db.session.refresh(decoy)
        assert child.replies_enabled is False
        assert decoy.replies_enabled is True

    def test_an_instance_admin_is_refused(self, db_session):
        """Being an admin of the community's instance gives no right to moderate."""
        s = _seed_moderated_reply()
        make_instance_admin(s.actor, s.instance)
        s.reply.replies_enabled = True
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            lock_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is True

    def test_a_site_admin_who_is_neither_may_lock(self, db_session):
        s = _seed_moderated_reply()
        make_site_admin(s.actor)
        s.reply.replies_enabled = True
        db.session.commit()

        lock_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is False

    def test_an_unprivileged_api_caller_is_refused(self, db_session):
        s = _seed_moderated_reply()
        s.reply.replies_enabled = True
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            lock_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is True
        assert db.session.query(ModLog).count() == 0

    def test_an_unprivileged_web_caller_is_refused_with_403(self, db_session, app):
        s = _seed_moderated_reply()
        s.reply.replies_enabled = True
        db.session.commit()

        with web_ctx(app, s.actor):
            with pytest.raises(HTTPException) as exc:
                lock_post_reply(s.reply.id, True, SRC_WEB, auth=None)

        assert exc.value.code == 403
        db.session.refresh(s.reply)
        assert s.reply.replies_enabled is True
        assert db.session.query(ModLog).count() == 0

    def test_locking_writes_the_lock_action(self, db_session):
        """Every field is checked. Unlike a removal, a lock logs no post and an empty reason, and its link text is the
        reply's own body.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        target = make_post_reply(s.post, s.author)
        db.session.commit()
        assert target.id != s.post.id

        lock_post_reply(target.id, True, SRC_API, auth=bearer(s.actor))

        rows = db.session.query(ModLog).all()
        assert {row.action for row in rows} == {'lock_post_reply'}
        row = next(r for r in rows if r.action == 'lock_post_reply')
        assert row.user_id == s.actor.id
        assert row.type == 'mod'
        assert row.target_user_id == s.author.id
        assert row.reason == ''
        assert row.community_id == s.community.id
        assert row.post_id is None
        assert row.reply_id == target.id
        assert row.link == f'post/{s.post.id}#comment_{target.id}'
        assert row.link_text == 'a reply'

    def test_unlocking_writes_the_unlock_action(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        lock_post_reply(s.reply.id, False, SRC_API, auth=bearer(s.actor))

        actions = {row.action for row in db.session.query(ModLog).all()}
        assert actions == {'unlock_post_reply'}

    def test_the_web_arm_flashes_when_locking(self, db_session, app):
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        seed_moderator(s)

        with web_ctx(app, s.actor):
            lock_post_reply(s.reply.id, True, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert 'Comment has been locked.' in messages

    def test_the_web_arm_flashes_a_different_message_when_unlocking(self, db_session, app):
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        seed_moderator(s)

        with web_ctx(app, s.actor):
            lock_post_reply(s.reply.id, False, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert 'Comment has been unlocked.' in messages

    def test_the_api_arm_selects_the_lock_task_without_flashing(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        with recording_task_selector() as calls:
            lock_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        assert 'lock_post_reply' in calls

    def test_the_api_arm_selects_the_unlock_task(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        with recording_task_selector() as calls:
            lock_post_reply(s.reply.id, False, SRC_API, auth=bearer(s.actor))

        assert 'unlock_post_reply' in calls


class TestSetCollapsePostReply:
    """Whether a reply may be collapsed when its post loads. The web route has no permission check of its own, so this
    function's is the only one.

    The column defaults to True, so each test first stores the opposite of what it sets.
    """

    def test_a_moderator_makes_a_reply_collapsible(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.collapsible = False
        db.session.commit()

        user_id, reply = set_collapse_post_reply(s.reply.id, True, SRC_API,
                                                 auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        assert s.reply.collapsible is True

    def test_clearing_collapsible_sets_it_back_to_false(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.collapsible = True
        db.session.commit()

        set_collapse_post_reply(s.reply.id, False, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.collapsible is False

    def test_an_instance_admin_is_refused(self, db_session):
        """Being an admin of the community's instance gives no right to moderate."""
        s = _seed_moderated_reply()
        make_instance_admin(s.actor, s.instance)
        s.reply.collapsible = False
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            set_collapse_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.collapsible is False

    def test_a_site_admin_who_is_neither_may_collapse(self, db_session):
        s = _seed_moderated_reply()
        make_site_admin(s.actor)
        s.reply.collapsible = False
        db.session.commit()

        set_collapse_post_reply(s.reply.id, True, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.collapsible is True

    def test_an_unprivileged_api_caller_is_refused_either(self, db_session):
        s = _seed_moderated_reply()
        s.reply.collapsible = False
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            set_collapse_post_reply(s.reply.id, True, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.collapsible is False

    def test_an_unprivileged_web_caller_is_refused_here_too(self, db_session, app):
        s = _seed_moderated_reply()
        s.reply.collapsible = False
        db.session.commit()

        with web_ctx(app, s.actor):
            with pytest.raises(HTTPException) as exc:
                set_collapse_post_reply(s.reply.id, True, SRC_WEB, auth=None)

        assert exc.value.code == 403
        db.session.refresh(s.reply)
        assert s.reply.collapsible is False

    def test_the_web_arm_flashes_the_collapsible_message(self, db_session, app):
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.collapsible = False
        db.session.commit()

        with web_ctx(app, s.actor):
            set_collapse_post_reply(s.reply.id, True, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert 'Comment is collapsible.' in messages

    def test_the_web_arm_binds_the_user_it_then_tests_for_admin(self, db_session, app):
        """With a moderator, a lost user would go unnoticed, because `is_moderator(None)` falls back to `current_user`.
        A site admin is found through their role, which needs the user.
        """
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        make_site_admin(s.actor)
        s.reply.collapsible = False
        db.session.commit()

        with web_ctx(app, s.actor):
            set_collapse_post_reply(s.reply.id, True, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        db.session.refresh(s.reply)
        assert s.reply.collapsible is True
        assert 'Comment is collapsible.' in messages

    def test_the_web_arm_flashes_the_other_message_when_clearing(self, db_session, app):
        from flask import get_flashed_messages
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.collapsible = True
        db.session.commit()

        with web_ctx(app, s.actor):
            set_collapse_post_reply(s.reply.id, False, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert 'Comment will not be collapsed when loading the post.' in messages


class TestChooseAnswer:
    """Choosing a reply as a question's answer, and taking that back. Only the post's author or a moderator may; the
    reply's own author may not.
    """

    def test_choosing_an_answer_sets_the_flag_and_notifies_the_author(self, db_session):
        """The author of the reply is notified, and not the moderator who chose it."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.author.unread_notifications = 4
        db.session.commit()

        user_id, reply = choose_answer(s.reply.id, SRC_API, auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        db.session.refresh(s.author)
        assert s.reply.answer is True
        assert s.author.unread_notifications == 5
        notifications = db.session.query(Notification).all()
        assert {n.user_id for n in notifications} == {s.author.id}
        assert {n.author_id for n in notifications} == {s.actor.id}

    def test_the_notification_carries_the_title_url_subtype_and_targets(self, db_session):
        """The title is longer than the limit, so the shortening shows; the expected text is spelled out so that it
        doesn't rely on `shorten_string`. The answer is a second reply, whose id differs from its post's.
        """
        s = _seed_moderated_reply()
        seed_moderator(s)
        answer = make_post_reply(s.post, s.author)
        title = 'an unusually long question title that must be shortened ' + 'q' * 78
        assert len(title) == 134
        s.post.title = title
        s.post.slug = '/c/moderation@local.example/p/1/an-unusually-long'
        db.session.commit()
        assert answer.id != answer.post_id

        choose_answer(answer.id, SRC_API, auth=bearer(s.actor))

        notify = db.session.query(Notification).one()
        assert notify.title == 'Your answer was chosen as an answer to ' + title[:97] + '…'
        assert notify.url == '/c/moderation@local.example/p/1/an-unusually-long'
        assert notify.notif_type == NOTIF_ANSWER
        assert notify.subtype == 'answer_chosen'
        assert notify.targets == {
            'gen': '0',
            'post_id': s.post.id,
            'requestor_id': s.actor.id,
            'author_user_name': s.author.display_name(),
            'post_title': title[:97] + '…',
        }

    def test_unchoosing_clears_the_flag_and_notifies_nobody(self, db_session):
        """The tests above show that a notification would be written here."""
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.answer = True
        db.session.commit()

        user_id, reply = unchoose_answer(s.reply.id, SRC_API, auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(s.reply)
        assert s.reply.answer is False
        assert db.session.query(Notification).count() == 0

    def test_an_unrelated_api_user_may_not_mark_a_comment_as_the_answer(self, db_session):
        s = _seed_moderated_reply()
        stranger = make_user(s.instance, 'stranger', local=True)
        make_community_member(stranger, s.community)
        s.reply.answer = False
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            post_reply_mark_as_answer(bearer(stranger),
                                      {'comment_reply_id': s.reply.id,
                                       'answer': True})

        db.session.refresh(s.reply)
        assert s.reply.answer is False

    def test_a_moderator_may_mark_a_comment_as_the_answer(self, db_session):
        """The control for the test above. `g.admin_ids` is set because the response's view reads it, and a direct call
        skips the hook that sets it on a real request.
        """
        from flask import g
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.answer = False
        db.session.commit()
        g.admin_ids = []

        post_reply_mark_as_answer(bearer(s.actor),
                                  {'comment_reply_id': s.reply.id,
                                   'answer': True})

        db.session.refresh(s.reply)
        assert s.reply.answer is True

    def test_the_replys_own_author_may_not_mark_it_as_the_answer(self, db_session):
        """Otherwise anyone could mark their own comment as the answer to someone else's question."""
        s = _seed_moderated_reply()
        own_reply = make_post_reply(s.post, s.actor)
        own_reply.answer = False
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            post_reply_mark_as_answer(bearer(s.actor),
                                      {'comment_reply_id': own_reply.id,
                                       'answer': True})

        db.session.refresh(own_reply)
        assert own_reply.answer is False

    def test_the_posts_author_may_mark_a_comment_as_the_answer(self, db_session):
        """The actor asked the question and holds no role, so only that allows it. `g.admin_ids` is set because the
        response's view reads it.
        """
        from flask import g
        s = _seed_moderated_reply()
        question = make_post(s.community, s.actor, 'https://local.example/p/2')
        answer = make_post_reply(question, s.author)
        answer.answer = False
        db.session.commit()
        g.admin_ids = []

        post_reply_mark_as_answer(bearer(s.actor),
                                  {'comment_reply_id': answer.id,
                                   'answer': True})

        db.session.refresh(answer)
        assert answer.answer is True

    def test_the_web_arm_reads_current_user(self, db_session, app):
        s = _seed_moderated_reply()
        seed_moderator(s)

        with web_ctx(app, s.actor):
            result = choose_answer(s.reply.id, SRC_WEB, auth=None)

        assert result is None
        db.session.refresh(s.reply)
        assert s.reply.answer is True

    def test_the_web_arm_of_unchoose_reads_current_user(self, db_session, app):
        s = _seed_moderated_reply()
        seed_moderator(s)
        s.reply.answer = True
        db.session.commit()

        with web_ctx(app, s.actor):
            result = unchoose_answer(s.reply.id, SRC_WEB, auth=None)

        assert result is None
        db.session.refresh(s.reply)
        assert s.reply.answer is False

    def test_both_verbs_select_their_federation_task(self, db_session):
        s = _seed_moderated_reply()
        seed_moderator(s)

        with recording_task_selector() as calls:
            choose_answer(s.reply.id, SRC_API, auth=bearer(s.actor))
            unchoose_answer(s.reply.id, SRC_API, auth=bearer(s.actor))

        assert 'choose_answer' in calls
        assert 'unchoose_answer' in calls
