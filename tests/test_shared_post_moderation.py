"""What a moderator does to a post, in app/shared/post.py: lock, move, feature, remove and restore it. Hiding a post,
which anyone may do for themselves, is here too.

All but hiding ask `can_mod_post`: a moderator of the community, or someone a role gives the action's permission there.
Without it, a lock, move or feature raises for the API but returns quietly on the web, so the web's refusal tests check
the post. Removing and restoring raise for both, and take a Redis lock that the `redis_double` fixture cannot serve, so
the real test Redis is used.
"""

import pytest
from contextlib import contextmanager

from app import db
from app.constants import (NOTIF_MODERATION, NOTIF_POST, NOTIF_REPORT, NOTIF_REPORT_ESCALATION, POST_STATUS_PUBLISHED,
                           POST_STATUS_REVIEWING, SRC_API, SRC_WEB)
from app.models import ModLog, Notification, hidden_posts, utcnow
from app.shared.post import (
    hide_post,
    lock_post,
    mod_remove_post,
    mod_restore_post,
    move_post,
    sticky_post,
)
from tests.factories import bearer, grant_permission, make_community, make_community_member, \
    make_notification, make_post, make_user, seed_post_context, web_ctx


def about_the_post():
    return Notification.query.filter(Notification.notif_type != NOTIF_MODERATION).all()


def seed_moderator(s, user=None):
    """Make `user`, or else `s.voter`, a moderator of `s.community`."""
    return make_community_member(user or s.voter, s.community, is_moderator=True)


def make_site_admin(user):
    """Give `user` the built-in Admin role."""
    from app.models import Role, role_grant
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def make_instance_admin(user, instance):
    """Make `user` an admin of the server `instance`, which is not the same as an admin of this site."""
    from app.models import InstanceRole
    role = InstanceRole(instance_id=instance.id, user_id=user.id, role='admin')
    db.session.add(role)
    db.session.commit()
    return role


@contextmanager
def recording_task_selector():
    """Collect the name of every task that `app.shared.post` federates. The real function is still called."""
    import app.shared.post as post_module
    calls = []
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        yield calls
    finally:
        post_module.task_selector = original


def test_hiding_a_post_through_the_api_inserts_the_row(db_session):
    s = seed_post_context(community_name='moderation')

    user_id, post = hide_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    rows = db.session.execute(
        hidden_posts.select().where(hidden_posts.c.user_id == s.voter.id)).fetchall()
    assert {row.hidden_post_id for row in rows} == {s.post.id}


def test_unhiding_a_post_deletes_the_row(db_session):
    s = seed_post_context(community_name='moderation')
    hide_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    user_id, post = hide_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    rows = db.session.execute(
        hidden_posts.select().where(hidden_posts.c.user_id == s.voter.id)).fetchall()
    assert rows == []


def test_hiding_twice_does_not_duplicate_the_row(db_session):
    s = seed_post_context(community_name='moderation')
    hide_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    hide_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    rows = db.session.execute(
        hidden_posts.select().where(hidden_posts.c.user_id == s.voter.id)).fetchall()
    assert len(rows) == 1


def test_unhiding_a_post_that_was_never_hidden_is_a_no_op(db_session):
    s = seed_post_context(community_name='moderation')

    user_id, post = hide_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    rows = db.session.execute(
        hidden_posts.select().where(hidden_posts.c.user_id == s.voter.id)).fetchall()
    assert rows == []


def test_the_web_arm_reads_current_user(db_session, app):
    s = seed_post_context(community_name='moderation')

    with web_ctx(app, s.voter):
        user_id, post = hide_post(s.post.id, True, SRC_WEB)

    assert user_id == s.voter.id
    rows = db.session.execute(
        hidden_posts.select().where(hidden_posts.c.user_id == s.voter.id)).fetchall()
    assert {row.hidden_post_id for row in rows} == {s.post.id}


def test_a_moderator_locks_a_post_through_the_api(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.comments_enabled = True
    db.session.commit()

    user_id, post = lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.comments_enabled is False


def test_unlocking_sets_comments_enabled_back_to_true(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.comments_enabled = False
    db.session.commit()

    lock_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.comments_enabled is True


def test_locking_writes_a_modlog_entry_naming_the_action(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    actions = {row.action for row in db.session.query(ModLog).all()}
    assert actions == {'lock_post'}


def test_unlocking_writes_the_unlock_action(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    lock_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    actions = {row.action for row in db.session.query(ModLog).all()}
    assert actions == {'unlock_post'}


def test_a_site_admin_who_is_not_a_moderator_may_lock(db_session):
    s = seed_post_context(community_name='moderation')
    make_site_admin(s.voter)

    user_id, post = lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.comments_enabled is False


def test_an_unprivileged_user_changes_nothing(db_session):
    s = seed_post_context(community_name='moderation')
    s.post.comments_enabled = True
    db.session.commit()

    with pytest.raises(Exception, match='Does not have permission'):
        lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.comments_enabled is True
    assert db.session.query(ModLog).count() == 0


def test_a_banned_moderator_is_not_a_moderator(db_session):
    s = seed_post_context(community_name='moderation')
    member = seed_moderator(s)
    member.is_banned = True
    db.session.commit()
    s.post.comments_enabled = True
    db.session.commit()

    with pytest.raises(Exception, match='Does not have permission'):
        lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.comments_enabled is True


def test_the_web_arm_flashes_when_locking(db_session, app):
    from flask import get_flashed_messages

    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    with web_ctx(app, s.voter):
        result = lock_post(s.post.id, True, SRC_WEB)
        flashed = get_flashed_messages()

    assert result is None
    assert len(flashed) == 1
    assert 'locked' in flashed[0]


def test_the_web_arm_flashes_a_different_message_when_unlocking(db_session, app):
    from flask import get_flashed_messages

    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    with web_ctx(app, s.voter):
        lock_post(s.post.id, False, SRC_WEB)
        flashed = get_flashed_messages()

    assert len(flashed) == 1
    assert 'unlocked' in flashed[0]


def test_the_api_arm_does_not_flash_when_locking(db_session):
    """Called without a request, where `flash()` would raise."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    user_id, post = lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id


def test_the_api_arm_does_not_flash_when_unlocking(db_session):
    """Called without a request, where `flash()` would raise."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    user_id, post = lock_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id


def test_a_moderator_moves_a_post_to_another_community(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')

    user_id, post = move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.community_id == target.id


def test_the_api_refuses_a_move_into_a_community_with_no_standing(db_session):
    """The mover moderates only the community that the post leaves. The destination is private, and they are not a
    member of it.
    """
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')
    target.private = True
    db.session.commit()

    with pytest.raises(Exception, match='cannot post in that community'):
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.community_id == s.community.id


def test_the_api_refuses_a_move_into_a_community_deleted_on_its_home_server(db_session):
    """Such a community is read-only here."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')
    target.ap_deleted_at = utcnow()
    db.session.commit()

    with pytest.raises(Exception, match='cannot post in that community'):
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.community_id == s.community.id


def test_moving_records_the_target_community_in_the_modlog(db_session):
    """The entry belongs to the community the post went to, not to the one it left."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')

    move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    entries = db.session.query(ModLog).all()
    assert len(entries) == 1
    assert entries[0].action == 'move_post'
    assert entries[0].community_id == target.id


def test_an_instance_admin_is_refused_a_move(db_session):
    """Being an admin of a server gives no moderation rights here."""
    s = seed_post_context(community_name='moderation')
    target = make_community('target')
    make_instance_admin(s.voter, s.instance)

    with pytest.raises(Exception, match='Does not have permission'):
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.community_id != target.id


def test_a_site_admin_may_move_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    target = make_community('target')
    make_site_admin(s.voter)

    move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.community_id == target.id


def test_an_unprivileged_user_cannot_move_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    target = make_community('target')
    original = s.post.community_id

    with pytest.raises(Exception, match='Does not have permission'):
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.community_id == original
    assert db.session.query(ModLog).count() == 0


def test_the_web_arm_flashes_that_the_post_moved(db_session, app):
    from flask import get_flashed_messages

    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')

    with web_ctx(app, s.voter):
        result = move_post(s.post.id, target.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert result is None
    assert len(flashed) == 1
    assert 'moved' in flashed[0]


def test_a_moderator_stickies_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    user_id, post = sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.sticky is True


def test_unstickying_clears_the_flag_and_records_the_action(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.sticky = True
    db.session.commit()

    sticky_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.sticky is False
    actions = {row.action for row in db.session.query(ModLog).all()}
    assert actions == {'unfeatured_post'}


def test_stickying_backfills_the_communitys_featured_url(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.community.ap_featured_url = None
    db.session.commit()

    sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.community)
    assert s.community.ap_featured_url == s.community.ap_profile_id + '/featured'


def test_an_existing_featured_url_is_left_alone(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.community.ap_featured_url = 'https://elsewhere.example/c/x/featured'
    db.session.commit()

    sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.community)
    assert s.community.ap_featured_url == 'https://elsewhere.example/c/x/featured'


def test_an_unprivileged_user_cannot_sticky_a_post(db_session):
    s = seed_post_context(community_name='moderation')

    with pytest.raises(Exception, match='Does not have permission'):
        sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.sticky is not True
    assert db.session.query(ModLog).count() == 0


def test_an_instance_admin_is_refused_a_sticky(db_session):
    s = seed_post_context(community_name='moderation')
    make_instance_admin(s.voter, s.instance)

    with pytest.raises(Exception, match='Does not have permission'):
        sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.sticky is not True


def test_a_site_admin_may_sticky_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    make_site_admin(s.voter)

    sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.sticky is True


def test_an_unprivileged_user_does_not_federate_a_sticky(db_session):
    """The API raises, and it does so before anything is set or sent.
    test_an_unprivileged_web_sticky_does_not_federate covers the web, which returns quietly.
    """
    s = seed_post_context(community_name='moderation')

    with recording_task_selector() as calls:
        with pytest.raises(Exception, match='Does not have permission'):
            sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.sticky is not True
    assert calls == [], 'a refused sticky was federated anyway'


def test_a_permitted_sticky_still_federates(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    with recording_task_selector() as calls:
        sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert calls == ['sticky_post']


def test_a_permitted_unsticky_federates_the_undo(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.sticky = True
    db.session.commit()

    with recording_task_selector() as calls:
        sticky_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert calls == ['unsticky_post']


def test_a_moderator_removes_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    user_id, post = mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.deleted is True
    assert s.post.deleted_by == s.voter.id


@pytest.mark.parametrize('status, federated', [(POST_STATUS_PUBLISHED, ['delete_post']), (POST_STATUS_REVIEWING, [])])
def test_only_a_published_removal_is_federated(db_session, status, federated):
    """A post still held for review was never sent to other servers, so they have nothing to delete."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.status = status
    db.session.commit()

    with recording_task_selector() as calls:
        mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert calls == federated


def test_removal_decrements_both_counters(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.author.post_count = 5
    s.community.post_count = 7
    db.session.commit()

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 4
    assert s.community.post_count == 6


def test_a_site_admin_who_is_not_a_moderator_may_remove_a_post(db_session):
    """The voter is used because the author has id 1, and user 1 is an admin without any role."""
    s = seed_post_context(community_name='moderation')
    make_site_admin(s.voter)

    user_id, post = mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.deleted is True


def test_a_holder_of_remove_and_restore_content_may_remove_and_restore(db_session):
    """The voter is used because the author has id 1, and user 1 has every permission."""
    s = seed_post_context(community_name='moderation')
    grant_permission(s.voter, 'remove and restore content')

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))
    db.session.refresh(s.post)
    assert s.post.deleted is True

    mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))
    db.session.refresh(s.post)
    assert s.post.deleted is False


def test_an_unprivileged_user_is_refused_with_an_exception(db_session):
    s = seed_post_context(community_name='moderation')

    with pytest.raises(Exception, match='Does not have permission'):
        mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.deleted is not True


def test_removal_writes_the_reason_to_the_modlog(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    mod_remove_post(s.post.id, 'breaks rule 3', SRC_API, bearer(s.voter))

    entries = db.session.query(ModLog).all()
    assert len(entries) == 1
    assert entries[0].action == 'delete_post'
    assert entries[0].reason == 'breaks rule 3'


def test_removal_deletes_ordinary_notifications_about_the_post(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    make_notification(s.voter, s.post, notif_type=NOTIF_POST)

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert about_the_post() == []   # the author's own notice of the removal is not one of them


def test_removing_an_unpublished_post_deletes_its_notifications_too(db_session):
    """No Delete is federated for one, so the task that clears a published post's notifications never runs."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.status = POST_STATUS_REVIEWING
    make_notification(s.voter, s.post, notif_type=NOTIF_POST)

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert about_the_post() == []


def test_removal_keeps_report_notifications(db_session):
    """Whoever handles the report still needs it after the post is gone."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    make_notification(s.voter, s.post, notif_type=NOTIF_REPORT)

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    remaining = about_the_post()
    assert len(remaining) == 1
    assert remaining[0].notif_type == NOTIF_REPORT


def test_removal_keeps_escalated_report_notifications(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    make_notification(s.voter, s.post, notif_type=NOTIF_REPORT_ESCALATION)

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    remaining = about_the_post()
    assert len(remaining) == 1
    assert remaining[0].notif_type == NOTIF_REPORT_ESCALATION


def test_removal_with_no_notifications_takes_the_loops_zero_exit(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.deleted is True


def test_removing_a_post_with_a_url_recalculates_cross_posts(db_session):
    """Only the removed post leaves the lists: the two others with the same url stay linked to each other.
    test_removal_unlinks_the_post_from_its_cross_posts has just one other post.
    """
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    first = make_post(s.community, s.author, 'https://local.example/p/2')
    second = make_post(s.community, s.author, 'https://local.example/p/3')
    for post in (s.post, first, second):
        post.url = 'https://example.com/article'
    s.post.cross_posts = [first.id, second.id]
    first.cross_posts = [s.post.id, second.id]
    second.cross_posts = [s.post.id, first.id]
    db.session.commit()

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    for post in (s.post, first, second):
        db.session.refresh(post)
    assert s.post.deleted is True
    assert s.post.cross_posts == []
    assert first.cross_posts == [second.id]
    assert second.cross_posts == [first.id]


def test_the_web_arm_returns_none(db_session, app):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    with web_ctx(app, s.voter):
        result = mod_remove_post(s.post.id, 'spam', SRC_WEB, None)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.deleted is True


def test_a_moderator_restores_a_removed_post(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.deleted = True
    s.post.deleted_by = s.voter.id
    db.session.commit()

    user_id, post = mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.deleted is False
    assert s.post.deleted_by is None


def test_restoration_increments_both_counters(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.author.post_count = 4
    s.community.post_count = 6
    db.session.commit()

    mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 5
    assert s.community.post_count == 7


def test_a_site_admin_who_is_not_a_moderator_may_restore_a_post(db_session):
    """The voter is used because the author has id 1, and user 1 is an admin without any role."""
    s = seed_post_context(community_name='moderation')
    make_site_admin(s.voter)
    s.post.deleted = True
    s.post.deleted_by = s.voter.id
    db.session.commit()

    user_id, post = mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    assert user_id == s.voter.id
    db.session.refresh(s.post)
    assert s.post.deleted is False


def test_an_unprivileged_user_cannot_restore_a_post(db_session):
    s = seed_post_context(community_name='moderation')
    s.post.deleted = True
    db.session.commit()

    with pytest.raises(Exception, match='Does not have permission'):
        mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.deleted is True


def test_restoration_writes_the_reason_to_the_modlog(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    mod_restore_post(s.post.id, 'appealed on review', SRC_API, bearer(s.voter))

    entries = db.session.query(ModLog).all()
    assert len(entries) == 1
    assert entries[0].action == 'restore_post'
    assert entries[0].reason == 'appealed on review'


def test_restoring_a_post_with_a_url_recalculates_cross_posts(db_session):
    """The restored post joins the two others that stayed linked to each other, and a deleted post with the same url is
    left out. test_restoration_relinks_the_post_to_its_cross_posts has just one other post.
    """
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    first = make_post(s.community, s.author, 'https://local.example/p/2')
    second = make_post(s.community, s.author, 'https://local.example/p/3')
    gone = make_post(s.community, s.author, 'https://local.example/p/4')
    for post in (s.post, first, second, gone):
        post.url = 'https://example.com/article'
    first.cross_posts = [second.id]
    second.cross_posts = [first.id]
    gone.deleted = True
    s.post.deleted = True
    db.session.commit()

    mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    for post in (s.post, first, second, gone):
        db.session.refresh(post)
    assert s.post.deleted is False
    assert s.post.cross_posts == [second.id, first.id]
    assert first.cross_posts == [second.id, s.post.id]
    assert second.cross_posts == [first.id, s.post.id]
    assert not gone.cross_posts


def test_the_web_arm_returns_none_when_restoring(db_session, app):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.deleted = True
    db.session.commit()

    with web_ctx(app, s.voter):
        result = mod_restore_post(s.post.id, 'appealed', SRC_WEB, None)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.deleted is False


def test_an_unprivileged_api_lock_is_refused_rather_than_reported_as_done(db_session):
    """An API client must be told, not given a success with an unchanged post."""
    s = seed_post_context(community_name='moderation')

    with pytest.raises(Exception, match='Does not have permission'):
        lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))


def test_an_unprivileged_api_move_is_refused(db_session):
    s = seed_post_context(community_name='moderation')
    target = make_community('target')

    with pytest.raises(Exception, match='Does not have permission'):
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))


def test_an_unprivileged_api_sticky_is_refused(db_session):
    s = seed_post_context(community_name='moderation')

    with pytest.raises(Exception, match='Does not have permission'):
        sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))


def test_an_unprivileged_web_lock_still_returns_quietly(db_session, app):
    """The web route has no handler for an exception, so raising here would be a server error."""
    s = seed_post_context(community_name='moderation')
    s.post.comments_enabled = True
    db.session.commit()

    with web_ctx(app, s.voter):
        result = lock_post(s.post.id, True, SRC_WEB)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.comments_enabled is True


def test_an_unprivileged_web_move_still_returns_quietly(db_session, app):
    """The web route has no handler for an exception, so raising here would be a server error."""
    s = seed_post_context(community_name='moderation')
    target = make_community('target')
    original = s.post.community_id

    with web_ctx(app, s.voter):
        result = move_post(s.post.id, target.id, SRC_WEB)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.community_id == original
    assert db.session.query(ModLog).count() == 0


def test_an_unprivileged_web_sticky_still_returns_quietly(db_session, app):
    s = seed_post_context(community_name='moderation')

    with web_ctx(app, s.voter):
        sticky_post(s.post.id, True, SRC_WEB)

    db.session.refresh(s.post)
    assert s.post.sticky is not True


def test_locking_federates_the_lock(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.comments_enabled = True
    db.session.commit()

    with recording_task_selector() as calls:
        lock_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert calls == ['lock_post']


def test_unlocking_federates_the_unlock(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.comments_enabled = False
    db.session.commit()

    with recording_task_selector() as calls:
        lock_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert calls == ['unlock_post']


def test_stickying_writes_the_featured_action_to_the_modlog(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    sticky_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    actions = {row.action for row in db.session.query(ModLog).all()}
    assert actions == {'featured_post'}


def test_an_unprivileged_web_sticky_does_not_federate(db_session, app):
    """The web branch does not raise, so only here could a refused feature still be sent."""
    s = seed_post_context(community_name='moderation')

    with recording_task_selector() as calls:
        with web_ctx(app, s.voter):
            sticky_post(s.post.id, True, SRC_WEB)

    db.session.refresh(s.post)
    assert s.post.sticky is not True
    assert calls == [], 'a refused sticky was federated anyway'


def test_removal_federates_the_delete(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)

    with recording_task_selector() as calls:
        mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    assert calls == ['delete_post']


def test_restoration_federates_the_restore(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    s.post.deleted = True
    db.session.commit()

    with recording_task_selector() as calls:
        mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    assert calls == ['restore_post']


def test_removal_unlinks_the_post_from_its_cross_posts(db_session):
    """Each post lists the other, so the test can see both lists being cleared."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    sibling = make_post(s.community, s.author, 'https://local.example/p/2')
    s.post.url = 'https://example.com/article'
    sibling.url = 'https://example.com/article'
    s.post.cross_posts = [sibling.id]
    sibling.cross_posts = [s.post.id]
    db.session.commit()

    mod_remove_post(s.post.id, 'spam', SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    db.session.refresh(sibling)
    assert s.post.cross_posts == []
    assert sibling.cross_posts == []


def test_restoration_relinks_the_post_to_its_cross_posts(db_session):
    """The other post is published and has the same url, which is what the search looks for."""
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    sibling = make_post(s.community, s.author, 'https://local.example/p/2')
    sibling.url = 'https://example.com/article'
    s.post.url = 'https://example.com/article'
    s.post.deleted = True
    db.session.commit()

    mod_restore_post(s.post.id, 'appealed', SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    db.session.refresh(sibling)
    assert s.post.cross_posts == [sibling.id]
    assert sibling.cross_posts == [s.post.id]


def test_moving_federates_the_move(db_session):
    s = seed_post_context(community_name='moderation')
    seed_moderator(s)
    target = make_community('target')

    with recording_task_selector() as calls:
        move_post(s.post.id, target.id, SRC_API, auth=bearer(s.voter))

    assert calls == ['move_post']
