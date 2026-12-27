"""Deleting, restoring and reporting a post, in app/shared/post.py.

`seed_post_context` gives most tests an author with user id 1, a voter with id 2, and a private community, so the
federation tasks return before they send anything. User 1 always counts as an admin, which is why the tests that
notify admins expect the author among them.

`delete_post` and `restore_post` take a Redis lock, which the `redis_double` fixture cannot serve, so these tests
use the real test Redis.
"""

import pytest
from sqlalchemy import text
from werkzeug.exceptions import HTTPException

from app import db
from app.constants import (
    NOTIF_REPORT,
    NOTIF_REPORT_ESCALATION,
    POST_STATUS_PUBLISHED,
    REPORT_TYPE_POST,
    SRC_API,
    SRC_WEB,
)
from app.models import Instance, Notification, Report, Role, User, role_grant
from app.shared.post import delete_post, report_post, restore_post
from tests.factories import (
    bearer,
    make_community,
    make_community_member,
    make_instance,
    make_post,
    make_site,
    make_user,
    seed_post_context,
    web_ctx,
)


def seed_local_moderator(s, name='localmod'):
    """A local moderator of `s.community`, who is told about a report by a notification."""
    mod = make_user(s.instance, name, local=True)
    make_community_member(mod, s.community, is_moderator=True)
    return mod


def seed_remote_moderator(s, domain='remote.example', name='remotemod'):
    """A moderator on another server, who is told about a report by a federated Flag. Returns the instance and the
    user.
    """
    instance = make_instance(domain, software='lemmy')
    mod = make_user(instance, name)
    make_community_member(mod, s.community, is_moderator=True)
    return instance, mod


def seed_site_admin(s, name='siteadmin'):
    """A user with the built-in Admin role, as well as user 1, who is an admin without any role."""
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    admin = make_user(s.instance, name, local=True)
    db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                 role_id=role.id))
    db.session.commit()
    return admin


def test_restoring_a_deleted_post_clears_the_flag(db_session):
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    db.session.commit()

    user_id, post = restore_post(s.post.id, SRC_API, bearer(s.author))

    assert user_id == s.author.id
    db.session.refresh(s.post)
    assert s.post.deleted is False
    assert s.post.deleted_by is None


def test_restoring_increments_both_counters(db_session):
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    s.post.author.post_count = 4
    s.community.post_count = 6
    db.session.commit()

    restore_post(s.post.id, SRC_API, bearer(s.author))

    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 5
    assert s.community.post_count == 7


def test_restoring_a_post_with_a_url_links_it_to_its_cross_posts(db_session):
    """Another post with the same url makes the call visible: the two must list each other again."""
    s = seed_post_context(community_name='lifecycle')
    sibling = make_post(s.community, s.voter, 'https://local.example/p/2')
    sibling.url = 'https://example.com/article'
    s.post.url = 'https://example.com/article'
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    db.session.commit()

    user_id, post = restore_post(s.post.id, SRC_API, bearer(s.author))

    assert user_id == s.author.id
    db.session.refresh(s.post)
    db.session.refresh(sibling)
    assert s.post.cross_posts == [sibling.id]
    assert sibling.cross_posts == [s.post.id]


def test_the_web_arm_reads_current_user_and_returns_none(db_session, app):
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    db.session.commit()

    with web_ctx(app, s.author):
        result = restore_post(s.post.id, SRC_WEB, None)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.deleted is False


def test_the_author_cannot_undo_a_moderators_removal(db_session, app):
    s = seed_post_context(community_name='lifecycle')
    moderator = make_user(s.instance, 'remover', local=True)
    s.post.deleted = True
    s.post.deleted_by = moderator.id
    db.session.commit()

    with pytest.raises(Exception, match='Does not have permission'):
        restore_post(s.post.id, SRC_API, bearer(s.author))
    with web_ctx(app, s.author):
        with pytest.raises(HTTPException) as exc:
            restore_post(s.post.id, SRC_WEB, None)

    assert exc.value.code == 403
    db.session.refresh(s.post)
    assert s.post.deleted is True
    assert s.post.deleted_by == moderator.id


def _restore_recording_tasks(s):
    calls = []
    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        restore_post(s.post.id, SRC_API, bearer(s.author))
    finally:
        post_module.task_selector = original
    return calls


def test_an_unpublished_post_does_not_federate_its_restore(db_session):
    """Other servers never had the post, so they must not be told it is back."""
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    s.post.status = 0
    db.session.commit()

    assert _restore_recording_tasks(s) == []


def test_a_published_post_federates_its_restore(db_session):
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    s.post.status = POST_STATUS_PUBLISHED
    db.session.commit()

    assert _restore_recording_tasks(s) == ['restore_post']


def test_restoring_touches_the_authors_last_seen(db_session):
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    s.post.author.last_seen = None
    db.session.commit()

    restore_post(s.post.id, SRC_API, bearer(s.author))

    db.session.refresh(s.post.author)
    assert s.post.author.last_seen is not None


def test_restoring_takes_the_post_lock_the_delete_takes(db_session, monkeypatch):
    """Both change the counters, so without the shared lock a restore could race a delete."""
    import app
    real = app.redis_client
    keys = []

    class _Recording:
        def lock(self, key, *args, **kwargs):
            keys.append(key)
            return real.lock(key, *args, **kwargs)

    monkeypatch.setattr(app, 'redis_client', _Recording())
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id  # only the author's own delete can be undone
    db.session.commit()

    restore_post(s.post.id, SRC_API, bearer(s.author))

    assert keys == [f'lock:post:{s.post.id}']


def test_restoring_through_the_api_requires_the_posts_own_author(db_session):
    """Every other API test here is the author's own call. Only a stranger's shows that the token is checked against
    the post's author, not just read.
    """
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    db.session.commit()

    with pytest.raises(Exception, match='incorrect_login'):
        restore_post(s.post.id, SRC_API, bearer(s.voter))

    db.session.refresh(s.post)
    assert s.post.deleted is True


def test_deleting_through_the_api_sets_the_flag_and_attributes_it(db_session):
    """The voter wrote this post, because the author of the seeded one has id 1, which is also the fallback when nobody
    is logged in.
    """
    s = seed_post_context(community_name='lifecycle')
    voter_post = make_post(s.community, s.voter, 'https://local.example/p/2')

    user_id, post = delete_post(voter_post.id, False, SRC_API, bearer(s.voter))

    assert user_id == s.voter.id
    assert s.voter.id != 1
    db.session.refresh(voter_post)
    assert voter_post.deleted is True
    assert voter_post.deleted_by == s.voter.id


def test_deleting_decrements_both_counters_and_touches_last_seen(db_session):
    s = seed_post_context(community_name='lifecycle')
    s.post.author.post_count = 5
    s.community.post_count = 7
    s.post.author.last_seen = None
    db.session.commit()

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 4
    assert s.community.post_count == 6
    assert s.post.author.last_seen is not None


def test_deleting_an_already_deleted_post_is_a_no_op(db_session, monkeypatch):
    """A second delete must not count twice or be federated twice."""
    s = seed_post_context(community_name='lifecycle')
    s.post.deleted = True
    s.post.deleted_by = s.author.id
    s.post.status = POST_STATUS_PUBLISHED
    s.post.author.post_count = 5
    s.community.post_count = 7
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.post.task_selector',
                        lambda task_key, **kwargs: calls.append(task_key))

    user_id, post = delete_post(s.post.id, True, SRC_API, bearer(s.author))

    assert (user_id, post.id) == (s.author.id, s.post.id)
    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 5
    assert s.community.post_count == 7
    assert calls == []


def test_restoring_a_post_that_is_not_deleted_is_a_no_op(db_session, monkeypatch):
    s = seed_post_context(community_name='lifecycle')
    s.post.status = POST_STATUS_PUBLISHED
    s.post.author.post_count = 5
    s.community.post_count = 7
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.post.task_selector',
                        lambda task_key, **kwargs: calls.append(task_key))

    user_id, post = restore_post(s.post.id, SRC_API, bearer(s.author))

    assert (user_id, post.id) == (s.author.id, s.post.id)
    db.session.refresh(s.post.author)
    db.session.refresh(s.community)
    assert s.post.author.post_count == 5
    assert s.community.post_count == 7
    assert calls == []


def test_the_celery_path_attributes_the_deletion_to_user_one(db_session):
    """The clean-up tasks call this from Celery, where there is no request and so no `current_user`. The voter wrote
    the post, so an id of 1 can only be the fallback.
    """
    s = seed_post_context(community_name='lifecycle')
    voter_post = make_post(s.community, s.voter, 'https://local.example/p/2')

    delete_post(voter_post.id, False, SRC_WEB, None)

    db.session.refresh(voter_post)
    assert voter_post.deleted is True
    assert voter_post.deleted_by == 1
    assert voter_post.user_id != 1


def test_the_web_path_with_a_logged_in_user_attributes_to_them(db_session, app):
    s = seed_post_context(community_name='lifecycle')

    with web_ctx(app, s.voter):
        result = delete_post(s.post.id, False, SRC_WEB, None)

    assert result is None
    db.session.refresh(s.post)
    assert s.post.deleted_by == s.voter.id


def test_deleting_a_post_with_a_url_tears_down_its_cross_post_links(db_session):
    s = seed_post_context(community_name='lifecycle')
    sibling = make_post(s.community, s.voter, 'https://local.example/p/2')
    sibling.url = 'https://example.com/article'
    s.post.url = 'https://example.com/article'
    s.post.cross_posts = [sibling.id]
    sibling.cross_posts = [s.post.id]
    db.session.commit()

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    db.session.refresh(s.post)
    db.session.refresh(sibling)
    assert s.post.cross_posts == []
    assert sibling.cross_posts == []


def test_a_published_post_federates_its_deletion(db_session):
    """The control for the two tests below, which expect no calls."""
    calls = []
    s = seed_post_context(community_name='lifecycle')
    s.post.status = POST_STATUS_PUBLISHED
    db.session.commit()

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        delete_post(s.post.id, True, SRC_API, bearer(s.author))
    finally:
        post_module.task_selector = original

    assert calls == ['delete_post']


def test_federate_deletion_false_suppresses_the_federation(db_session):
    calls = []
    s = seed_post_context(community_name='lifecycle')
    s.post.status = POST_STATUS_PUBLISHED
    db.session.commit()

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        delete_post(s.post.id, False, SRC_API, bearer(s.author))
    finally:
        post_module.task_selector = original

    assert calls == []


def test_an_unpublished_post_does_not_federate_its_deletion(db_session):
    """Other servers never had the post, so there is nothing for them to delete."""
    calls = []
    s = seed_post_context(community_name='lifecycle')
    s.post.status = 0
    db.session.commit()

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        delete_post(s.post.id, True, SRC_API, bearer(s.author))
    finally:
        post_module.task_selector = original

    assert calls == []


def test_deleting_removes_ordinary_notifications_about_the_post(db_session):
    from tests.factories import make_notification
    from app.constants import NOTIF_POST

    s = seed_post_context(community_name='lifecycle')
    make_notification(s.voter, s.post, notif_type=NOTIF_POST)

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    assert db.session.query(Notification).count() == 0


def test_deleting_keeps_report_notifications(db_session):
    """Whoever handles the report still needs it after the post is gone."""
    from tests.factories import make_notification

    s = seed_post_context(community_name='lifecycle')
    make_notification(s.voter, s.post, notif_type=NOTIF_REPORT)

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    remaining = db.session.query(Notification).all()
    assert len(remaining) == 1
    assert remaining[0].notif_type == NOTIF_REPORT


def test_deleting_keeps_escalated_report_notifications(db_session):
    from tests.factories import make_notification

    s = seed_post_context(community_name='lifecycle')
    make_notification(s.voter, s.post, notif_type=NOTIF_REPORT_ESCALATION)

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    remaining = db.session.query(Notification).all()
    assert len(remaining) == 1
    assert remaining[0].notif_type == NOTIF_REPORT_ESCALATION


def test_deleting_with_no_notifications_takes_the_loops_zero_exit(db_session):
    s = seed_post_context(community_name='lifecycle')

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    db.session.refresh(s.post)
    assert s.post.deleted is True
    assert db.session.query(Notification).count() == 0


def test_deleting_builds_no_new_cross_post_links(db_session):
    """Deleting only removes links. Without `delete_only=True` the search for posts with the same url would link the
    deleted post to them, so both posts start with no links.
    """
    s = seed_post_context(community_name='lifecycle')
    sibling = make_post(s.community, s.voter, 'https://local.example/p/2')
    sibling.url = 'https://example.com/article'
    s.post.url = 'https://example.com/article'
    db.session.commit()

    delete_post(s.post.id, False, SRC_API, bearer(s.author))

    db.session.refresh(s.post)
    db.session.refresh(sibling)
    assert not s.post.cross_posts
    assert not sibling.cross_posts


def test_an_api_report_records_the_reason_and_description(db_session):
    s = seed_post_context(community_name='lifecycle')

    reporter_id, report = report_post(
        s.post,
        {'reason': 'spam', 'description': 'unsolicited', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert reporter_id == s.voter.id
    rows = db.session.query(Report).all()
    assert len(rows) == 1
    assert rows[0].reasons == 'spam'
    assert rows[0].description == 'unsolicited'
    assert rows[0].type == REPORT_TYPE_POST
    assert rows[0].suspect_post_id == s.post.id


def test_a_doxing_report_notifies_admins_through_the_api(db_session):
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)

    report_post(
        s.post,
        {'reason': 'Sharing personal info - doxing',
         'description': 'unsolicited', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    admin_notifs = db.session.query(Notification).filter_by(
        title='Suspicious content').all()
    assert len(admin_notifs) == 2
    assert {n.user_id for n in admin_notifs} == {admin.id, s.author.id}  # user 1 is always an admin


def test_an_ordinary_api_report_does_not_notify_admins(db_session):
    s = seed_post_context(community_name='lifecycle')
    seed_site_admin(s)

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'unsolicited', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert db.session.query(Notification).filter_by(
        title='Suspicious content').count() == 0


def test_an_api_ai_flair_report_notifies_admins_on_a_non_piefed_instance(db_session):
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    s.instance.software = 'lemmy'
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'AI content that needs flair', 'description': 'x',
         'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_an_api_ai_flair_report_does_not_escalate_on_piefed(db_session):
    """PieFed can set the flair itself, so an admin here need not act."""
    s = seed_post_context(community_name='lifecycle')
    seed_site_admin(s)
    s.instance.software = 'piefed'
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'AI content that needs flair', 'description': 'x',
         'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert db.session.query(Notification).filter_by(
        title='Suspicious content').count() == 0


def test_an_api_report_notifies_a_local_moderator(db_session):
    s = seed_post_context(community_name='lifecycle')
    mod = seed_local_moderator(s)

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    notifs = db.session.query(Notification).filter_by(
        title='A post has been reported').all()
    assert {n.user_id for n in notifs} == {mod.id}


def test_an_api_report_bumps_the_local_moderators_unread_count(db_session):
    s = seed_post_context(community_name='lifecycle')
    mod = seed_local_moderator(s)
    mod.unread_notifications = 0
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    db.session.refresh(mod)
    assert mod.unread_notifications == 1


def test_an_api_report_gives_a_remote_moderator_no_local_notification(db_session):
    s = seed_post_context(community_name='lifecycle')
    seed_remote_moderator(s)

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert db.session.query(Notification).filter_by(
        title='A post has been reported').count() == 0


def test_api_report_remote_true_adds_a_moderator_the_filter_would_exclude(db_session):
    """The moderator is not local but is on the community's own server, which is the one case that
    `report_remote=False` would leave out. That works because `User.is_local()` reads `ap_id`, not `instance_id`.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')
    oddmod = make_user(s.instance, 'filtermod', local=False)
    make_community_member(oddmod, s.community, is_moderator=True)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append((task_key, kwargs.get('instance_ids')))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert len(calls) == 1
    assert calls[0][0] == 'report_post'
    assert set(calls[0][1]) == {s.instance.id}


def test_api_report_remote_false_excludes_the_suspects_own_instance(db_session):
    """Without `report_remote`, the reporter has not agreed to send the report to the server of the person they
    reported.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')
    remote_instance, mod = seed_remote_moderator(s)
    s.post.author.instance_id = remote_instance.id
    db.session.commit()

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'x', 'report_remote': False},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == []


def test_api_report_remote_false_excludes_a_moderator_sharing_the_communitys_instance(db_session):
    """`oddmod` is not local but is on the community's own server, and the suspect is on a third one, so only the
    community half of the rule can leave `oddmod` out. `realmod`, on a fourth, shows that a report is still sent.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')
    oddmod = make_user(s.instance, 'oddmod', local=False)
    make_community_member(oddmod, s.community, is_moderator=True)
    assert oddmod.instance_id == s.community.instance_id
    assert oddmod.is_local() is False

    remote_instance, _realmod = seed_remote_moderator(
        s, domain='genuine.example', name='realmod')

    other_instance = make_instance('elsewhere.example')
    s.post.author.instance_id = other_instance.id
    db.session.commit()

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append((task_key, kwargs.get('instance_ids')))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'x', 'report_remote': False},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert len(calls) == 1
    assert calls[0][0] == 'report_post'
    assert set(calls[0][1]) == {remote_instance.id}


def test_an_unmoderated_local_community_always_notifies_admins_through_the_api(db_session):
    """There is no moderator to handle the report, so any reason goes to the admins."""
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    s.community.un_moderated = True
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_an_unmoderated_remote_community_does_not_force_admin_notification(db_session):
    """The flag describes moderation on the community's own server, not on this one."""
    s = seed_post_context(community_name='lifecycle')
    seed_site_admin(s)
    s.community.un_moderated = True
    remote_instance = make_instance('remote.example', software='lemmy')
    s.community.ap_id = f'lifecycle@{remote_instance.domain}'
    s.community.ap_profile_id = f'https://{remote_instance.domain}/c/lifecycle'
    db.session.commit()
    assert s.community.is_local() is False

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert db.session.query(Notification).filter_by(
        title='Suspicious content').count() == 0


def test_an_admin_who_is_already_a_notified_moderator_is_not_notified_twice(db_session):
    """The community is marked as unmoderated so that a plain 'spam' report reaches the admins."""
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    make_community_member(admin, s.community, is_moderator=True)
    s.community.un_moderated = True
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    # User 1 is told as an admin; `admin` was already told as a moderator.
    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {s.author.id}
    mod_notifs = db.session.query(Notification).filter_by(
        title='A post has been reported').all()
    assert {n.user_id for n in mod_notifs} == {admin.id}


def test_notifying_an_admin_increments_their_unread_counter(db_session):
    """The community is marked as unmoderated so that a plain 'spam' report reaches the admins."""
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    admin.unread_notifications = 0
    s.community.un_moderated = True
    db.session.commit()

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'x', 'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    db.session.refresh(admin)
    assert admin.unread_notifications == 1


def test_a_report_with_no_remote_moderators_federates_nothing(db_session):
    calls = []
    s = seed_post_context(community_name='lifecycle')
    seed_local_moderator(s)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'x', 'report_remote': False},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == []


def test_the_federated_summary_joins_reason_and_description(db_session):
    calls = []
    s = seed_post_context(community_name='lifecycle')
    seed_remote_moderator(s)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(kwargs.get('summary'))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'unsolicited', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == ['spam - unsolicited']


def test_an_empty_description_leaves_the_summary_as_the_reason(db_session):
    calls = []
    s = seed_post_context(community_name='lifecycle')
    seed_remote_moderator(s)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(kwargs.get('summary'))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': '', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == ['spam']


def test_the_web_arm_returns_none_and_reads_the_form(db_session, app):
    from types import SimpleNamespace

    s = seed_post_context(community_name='lifecycle')
    form = SimpleNamespace(
        reasons=SimpleNamespace(data=['1']),
        description=SimpleNamespace(data='unsolicited'),
        report_remote=SimpleNamespace(data=False),
        reasons_to_string=lambda data: 'spam',
    )

    with web_ctx(app, s.voter):
        result = report_post(s.post, form, SRC_WEB)

    assert result is None
    rows = db.session.query(Report).all()
    assert len(rows) == 1
    assert rows[0].reasons == 'spam'


def test_the_web_arm_escalates_on_reason_five(db_session, app):
    """The web form sends the number of a reason, where the API sends its text. 5 is "Minor abuse or sexualization"."""
    from types import SimpleNamespace

    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    form = SimpleNamespace(
        reasons=SimpleNamespace(data=['5']),
        description=SimpleNamespace(data='x'),
        report_remote=SimpleNamespace(data=False),
        reasons_to_string=lambda data: 'Minor abuse or sexualization',
    )

    with web_ctx(app, s.voter):
        report_post(s.post, form, SRC_WEB)

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_the_web_arm_escalates_on_reason_six(db_session, app):
    """6 is "Sharing personal info - doxing"."""
    from types import SimpleNamespace

    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    form = SimpleNamespace(
        reasons=SimpleNamespace(data=['6']),
        description=SimpleNamespace(data='x'),
        report_remote=SimpleNamespace(data=False),
        reasons_to_string=lambda data: 'Sharing personal info - doxing',
    )

    with web_ctx(app, s.voter):
        report_post(s.post, form, SRC_WEB)

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_the_web_arm_does_not_escalate_on_reason_seventeen_on_piefed(db_session, app):
    """17 is "AI content that needs flair"."""
    from types import SimpleNamespace

    s = seed_post_context(community_name='lifecycle')
    seed_site_admin(s)
    s.instance.software = 'piefed'
    db.session.commit()
    form = SimpleNamespace(
        reasons=SimpleNamespace(data=['17']),
        description=SimpleNamespace(data='x'),
        report_remote=SimpleNamespace(data=False),
        reasons_to_string=lambda data: 'AI content that needs flair',
    )

    with web_ctx(app, s.voter):
        report_post(s.post, form, SRC_WEB)

    assert db.session.query(Notification).filter_by(
        title='Suspicious content').count() == 0


def test_the_web_arm_escalates_on_reason_seventeen_on_a_non_piefed_instance(db_session, app):
    from types import SimpleNamespace

    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)
    s.instance.software = 'lemmy'
    db.session.commit()
    form = SimpleNamespace(
        reasons=SimpleNamespace(data=['17']),
        description=SimpleNamespace(data='x'),
        report_remote=SimpleNamespace(data=False),
        reasons_to_string=lambda data: 'AI content that needs flair',
    )

    with web_ctx(app, s.voter):
        report_post(s.post, form, SRC_WEB)

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_a_report_on_a_remote_authors_post_flags_their_instance(db_session):
    calls = []
    s = seed_post_context(community_name='lifecycle')
    suspect_instance = make_instance('suspect.example', software='lemmy')
    suspect = make_user(suspect_instance, 'remoteauthor')
    remote_post = make_post(s.community, suspect, 'https://suspect.example/p/9')

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(set(kwargs.get('instance_ids') or []))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            remote_post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == [{suspect_instance.id}]


def _report_both_ways(s, app, api_post, web_post):
    """Report one post through the API and the other through the web form, and return each report's `targets`, the
    API's first.
    """
    from types import SimpleNamespace

    report_post(api_post, {'reason': 'spam', 'description': 'd', 'report_remote': False},
                SRC_API, auth=bearer(s.voter))
    form = SimpleNamespace(reasons=SimpleNamespace(data=['1']), description=SimpleNamespace(data='d'),
                           report_remote=SimpleNamespace(data=False),
                           reasons_to_string=lambda data: 'spam')
    with web_ctx(app, s.voter):
        report_post(web_post, form, SRC_WEB)
    rows = {r.suspect_post_id: r for r in db.session.query(Report).all()}
    return rows[api_post.id].targets, rows[web_post.id].targets


def test_both_arms_name_the_post_author_s_instance(db_session, app):
    """A moved post's `instance_id` is no longer its author's, and the Flag must name the author's server."""
    s = seed_post_context(community_name='lifecycle')
    author_instance = make_instance('suspect.example', software='lemmy')
    moved_to = make_instance('moved.example', software='lemmy')
    suspect = make_user(author_instance, 'remoteauthor')
    api_post = make_post(s.community, suspect, 'https://suspect.example/p/1')
    web_post = make_post(s.community, suspect, 'https://suspect.example/p/2')
    api_post.instance_id = moved_to.id
    web_post.instance_id = moved_to.id
    db.session.commit()

    for targets in _report_both_ways(s, app, api_post, web_post):
        assert targets['source_instance_id'] == author_instance.id
        assert targets['source_instance_domain'] == 'suspect.example'


def test_an_author_with_no_instance_is_reported_without_one(db_session, app):
    s = seed_post_context(community_name='lifecycle')
    api_post = make_post(s.community, s.author, 'https://local.example/p/2')
    web_post = make_post(s.community, s.author, 'https://local.example/p/3')
    s.author.instance_id = None
    db.session.commit()

    for targets in _report_both_ways(s, app, api_post, web_post):
        assert targets['source_instance_id'] is None
        assert targets['source_instance_domain'] is None


def test_a_remote_suspects_instance_is_not_added_twice(db_session):
    """Shows only that no error or duplicate comes of it: the ids are kept in a set, so adding one twice would change
    nothing.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')
    suspect_instance = make_instance('suspect.example', software='lemmy')
    suspect = make_user(suspect_instance, 'remoteauthor')
    remote_post = make_post(s.community, suspect, 'https://suspect.example/p/9')
    comod = make_user(suspect_instance, 'comod')
    make_community_member(comod, s.community, is_moderator=True)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(set(kwargs.get('instance_ids') or []))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            remote_post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == [{suspect_instance.id}]


def test_a_local_moderators_user_id_colliding_with_a_remote_suspects_instance_id_still_adds_it(db_session):
    """The ids of notified users and the ids of servers to tell are kept in two sets. Here a user and a server share
    the id 3, so looking in the wrong set would leave the suspect's server out. The assert below checks that the ids
    still collide.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')
    localmod = seed_local_moderator(s)
    make_instance('padding.example')  # takes instance id 2
    suspect_instance = make_instance('suspect.example', software='lemmy')
    assert localmod.id == suspect_instance.id == 3
    suspect = make_user(suspect_instance, 'remoteauthor')
    remote_post = make_post(s.community, suspect, 'https://suspect.example/p/9')

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append((task_key, set(kwargs.get('instance_ids') or [])))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            remote_post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == [('report_post', {suspect_instance.id})]


def test_a_minor_abuse_report_notifies_admins_through_the_api(db_session):
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)

    report_post(
        s.post,
        {'reason': 'Minor abuse or sexualization', 'description': 'x',
         'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_minor_abuse_in_the_description_also_notifies_admins(db_session):
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'this is minor abuse',
         'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_doxing_in_the_description_also_notifies_admins(db_session):
    s = seed_post_context(community_name='lifecycle')
    admin = seed_site_admin(s)

    report_post(
        s.post,
        {'reason': 'spam', 'description': 'this is doxing',
         'report_remote': False},
        SRC_API,
        auth=bearer(s.voter),
    )

    assert {n.user_id for n in db.session.query(Notification).filter_by(
        title='Suspicious content')} == {admin.id, s.author.id}  # user 1 is always an admin


def test_a_remote_communitys_instance_is_flagged_even_when_ids_collide(db_session):
    """The community and the remote moderator's server both have id 2, so comparing the community's id, rather than its
    instance's, with the servers already listed would leave the community's server out.

    The ids collide through the order in which the rows are made, so the seeding is written out here with an extra
    community. The community is made remote by setting both `ap_id` and `ap_profile_id`, because `is_local()` reads
    both.
    """
    calls = []

    instance = make_instance('local.example', software='piefed')
    make_site()
    author = make_user(instance, 'author', local=True)
    voter = make_user(instance, 'voter', local=True)
    make_community('padding')  # takes community id 1
    community = make_community('lifecycle')  # gets community id 2
    community.private = True
    db.session.commit()
    post = make_post(community, author, 'https://local.example/p/1')

    from types import SimpleNamespace
    remote_instance, _remotemod = seed_remote_moderator(
        SimpleNamespace(community=community))

    assert community.id == remote_instance.id == 2

    community.ap_id = f'lifecycle@{remote_instance.domain}'
    community.ap_profile_id = f'https://{remote_instance.domain}/c/lifecycle'
    db.session.commit()
    assert community.is_local() is False

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(set(kwargs.get('instance_ids') or []))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == [{instance.id, remote_instance.id}]


def test_the_communitys_instance_is_not_re_added_when_already_present(db_session):
    """Shows only that no error or duplicate comes of it: the ids are kept in a set, so adding one twice would change
    nothing. The moderator is not local but is on the community's own server, which is how that server gets into the
    set first.
    """
    calls = []
    s = seed_post_context(community_name='lifecycle')

    s.community.ap_id = 'lifecycle@remote.example'
    s.community.ap_profile_id = 'https://remote.example/c/lifecycle'
    db.session.commit()
    assert s.community.is_local() is False

    modmate = make_user(s.instance, 'modmate', local=False)
    make_community_member(modmate, s.community, is_moderator=True)

    import app.shared.post as post_module
    original = post_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append(set(kwargs.get('instance_ids') or []))
        return original(task_key, **kwargs)

    post_module.task_selector = recorder
    try:
        report_post(
            s.post,
            {'reason': 'spam', 'description': 'x', 'report_remote': True},
            SRC_API,
            auth=bearer(s.voter),
        )
    finally:
        post_module.task_selector = original

    assert calls == [{s.instance.id}]
