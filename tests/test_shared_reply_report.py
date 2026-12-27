"""Reporting a reply: the stored `Report`, who is notified here, and which other instances are sent a Flag.

The Flag goes out through `task_selector`, which the tests record. `report_remote` is the reporter's choice to tell the
remote instances involved; without it, only remote moderators on neither the author's nor the community's instance are
told.

`reporter` is user 1 and so an admin, who is notified of their own report when it is a serious one.
"""

import pytest
from contextlib import contextmanager
from types import SimpleNamespace

from sqlalchemy import text

from app import db
from app.constants import REPORT_TYPE_REPLY, SRC_API, SRC_WEB
from app.models import Instance, Notification, Report, User
import app.shared.reply as reply_module
from app.shared.reply import report_reply
from tests.factories import (
    bearer, make_community, make_community_member, make_instance, make_post,
    make_post_reply, make_site, make_user, web_ctx,
)


def _seed_for_report(*, private=True):
    """A reply in a community that has no moderators yet, with a local and a remote user for `add_moderator` to appoint.

    The reporter, the author and the two moderators are different users, and unused rows keep the community, post and
    reporter ids apart, so that a wrong user or id in the result shows.
    """
    local_instance = make_instance('local.example', software='piefed')
    remote_instance = make_instance('remote.example', software='lemmy')
    reporter = make_user(local_instance, 'reporter', local=True)
    author = make_user(local_instance, 'author', local=True)
    local_mod = make_user(local_instance, 'local-mod', local=True)
    remote_mod = make_user(remote_instance, 'remote-mod', local=False)
    make_community('report-burner-one')
    make_community('report-burner-two')
    community = make_community('reports')
    community.private = private
    db.session.commit()
    make_post(community, author, 'https://local.example/burner')
    post = make_post(community, author, 'https://local.example/p/1')
    reply = make_post_reply(post, author)
    db.session.commit()
    assert len({community.id, post.id, reporter.id}) == 3, (
        'D533: seeded ids collided -- wrong-object-right-id would be invisible'
    )
    return SimpleNamespace(local_instance=local_instance,
                           remote_instance=remote_instance,
                           reporter=reporter, author=author,
                           local_mod=local_mod, remote_mod=remote_mod,
                           community=community, post=post, reply=reply)


def add_moderator(s, user):
    """Make `user` a moderator of `s.community`."""
    return make_community_member(user, s.community, is_moderator=True)


def make_site_admin(s, name='site-admin'):
    """A user with the Admin role, who has 3 unread notifications."""
    from app.models import Role, role_grant
    make_site()
    admin = make_user(s.local_instance, name, local=True)
    db.session.commit()
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                 role_id=role.id))
    admin.unread_notifications = 3
    db.session.commit()
    return admin


def expected_targets(s):
    """The `targets` of a report on the seeded reply.

    Written out here, because comparing the report's with a notification's would not show a mistake made in both.
    """
    return {
        'gen': '0',
        'suspect_comment_id': s.reply.id,
        'suspect_user_id': s.author.id,
        'suspect_user_user_name': s.author.user_name,
        'source_instance_id': s.local_instance.id,
        'source_instance_domain': s.local_instance.domain,
        'reporter_id': s.reporter.id,
        'reporter_user_name': s.reporter.user_name,
        'orig_comment_body': s.reply.body,
        'report_id': Report.query.one().id,
    }


@contextmanager
def _recording_task_selector(capture_kwargs=False):
    """Yield a list of the tasks that `app.shared.reply` selects, without running them: the task keys, or (key,
    arguments) pairs with `capture_kwargs=True`.

    It replaces the name in that module, which imported `task_selector` directly.
    """
    calls = []
    original = reply_module.task_selector

    def fake_task_selector(task_key, **kwargs):
        if capture_kwargs:
            calls.append((task_key, kwargs))
        else:
            calls.append(task_key)

    reply_module.task_selector = fake_task_selector
    try:
        yield calls
    finally:
        reply_module.task_selector = original


class TestReportReply:
    """`report_reply` through the API and web arms."""

    def test_the_api_arm_creates_the_report_row(self, db_session):
        """Every field is compared. The asserts on the ids check that no two that could be confused are equal."""
        s = _seed_for_report()
        payload = {'reason': 'spam', 'description': 'clearly spam',
                   'report_remote': False}

        reporter_id, report = report_reply(s.reply, payload, SRC_API,
                                           auth=bearer(s.reporter))

        assert reporter_id == s.reporter.id
        db.session.refresh(s.reply)
        assert s.reply.reports == 1
        assert s.reply.id != s.post.id, 'D533: :334/:348/:351 swaps go blind'
        assert s.community.id != s.post.id, 'D533: :349/:352 swaps go blind'
        assert s.reporter.id != s.author.id, 'D533: :335/:339/:350 swaps go blind'
        assert s.local_instance.id != s.community.id, 'D533: :337 swap goes blind'
        rows = db.session.query(Report).all()
        assert len(rows) == 1
        row = rows[0]
        assert (row.reasons, row.description, row.type) == \
               ('spam', 'clearly spam', REPORT_TYPE_REPLY)
        assert (row.reporter_id, row.suspect_post_id, row.suspect_community_id,
                row.suspect_user_id, row.suspect_post_reply_id,
                row.in_community_id, row.source_instance_id) == \
               (s.reporter.id, s.post.id, s.community.id, s.author.id,
                s.reply.id, s.community.id, s.reporter.instance_id)
        assert row.targets == {
            'gen': '0',
            'suspect_comment_id': s.reply.id,
            'suspect_user_id': s.author.id,
            'suspect_user_user_name': s.author.user_name,
            'source_instance_id': s.local_instance.id,
            'source_instance_domain': s.local_instance.domain,
            'reporter_id': s.reporter.id,
            'reporter_user_name': s.reporter.user_name,
            'orig_comment_body': s.reply.body,
            'report_id': row.id,
        }

    def test_the_web_arm_reads_the_form_and_returns_none(self, db_session, app):
        """The form's reason and description differ, so that a mix-up of the two shows."""
        s = _seed_for_report()
        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['1']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )

        with web_ctx(app, s.reporter):
            result = report_reply(s.reply, form, SRC_WEB, auth=None)

        assert result is None
        rows = db.session.query(Report).all()
        assert {r.reporter_id for r in rows} == {s.reporter.id}
        assert len(rows) == 1
        assert rows[0].reasons == 'spam'
        assert rows[0].description == 'a web report'

    def test_a_local_moderator_is_notified(self, db_session):
        """The moderator is told and the reporter is named as the author; the row count would be the same with the two
        swapped.
        """
        from flask import current_app
        s = _seed_for_report()
        add_moderator(s, s.local_mod)
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        rows = db.session.query(Notification).all()
        assert {n.user_id for n in rows} == {s.local_mod.id}
        assert {n.author_id for n in rows} == {s.reporter.id}
        assert len(rows) == 1
        notification = rows[0]
        assert notification.title == 'A comment has been reported'
        assert notification.url == \
               f"{current_app.config['SERVER_URL']}/comment/{s.reply.id}"
        assert notification.subtype == 'comment_reported'
        assert notification.targets == expected_targets(s)

    def test_a_local_moderators_unread_count_is_bumped(self, db_session):
        s = _seed_for_report()
        add_moderator(s, s.local_mod)
        s.local_mod.unread_notifications = 0
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(s.local_mod)
        assert s.local_mod.unread_notifications == 1

    def test_the_notification_locale_is_the_recipients_not_the_reporters(self, db_session):
        """The language passed is recorded because the title shows nothing: with no translations loaded it is English
        for both.
        """
        s = _seed_for_report()
        add_moderator(s, s.local_mod)
        assert s.local_mod.id != s.reporter.id
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}
        seen = []
        original = reply_module.get_recipient_language

        def recorder(user_id):
            seen.append(user_id)
            return original(user_id)

        reply_module.get_recipient_language = recorder
        try:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))
        finally:
            reply_module.get_recipient_language = original

        assert seen == [s.local_mod.id]

    def test_a_remote_moderator_is_not_notified_locally(self, db_session):
        """The test above shows that this setup does notify a local moderator."""
        s = _seed_for_report()
        add_moderator(s, s.remote_mod)
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        assert db.session.query(Notification).count() == 0

    def test_report_remote_false_skips_a_mod_on_the_suspects_instance(self, db_session):
        """The moderator is on the author's own instance."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        db.session.commit()
        add_moderator(s, s.remote_mod)
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        with _recording_task_selector() as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        assert 'report_reply' not in calls

    def test_the_web_arm_honours_report_remote_false(self, db_session, app):
        """The same as the test above, for the web arm's own reading of the choice."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        add_moderator(s, s.remote_mod)
        db.session.commit()
        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['1']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )

        with _recording_task_selector() as calls:
            with web_ctx(app, s.reporter):
                report_reply(s.reply, form, SRC_WEB, auth=None)

        assert 'report_reply' not in calls

    def test_report_remote_false_still_collects_an_unrelated_remote_mod(self, db_session):
        """A moderator on an instance that is neither the author's nor the community's is told even so. The instance id
        also differs from the community's id, so a mix-up of the two shows.
        """
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        make_instance('third.example', software='lemmy')
        fourth_instance = make_instance('fourth.example', software='lemmy')
        assert fourth_instance.id not in (s.community.id, s.community.instance_id,
                                          s.remote_instance.id)
        unrelated_mod = make_user(fourth_instance, 'unrelated-mod', local=False)
        add_moderator(s, unrelated_mod)
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        assert set(report_calls[0][1]['instance_ids']) == {fourth_instance.id}

    def test_report_remote_false_skips_a_mod_on_the_communitys_instance(self, db_session):
        """The moderator is a remote account whose row names the community's instance, and the author is on another, so
        only the community can be what excludes them.
        """
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        house_mod = make_user(s.local_instance, 'house-mod', local=False)
        add_moderator(s, house_mod)
        db.session.commit()
        assert house_mod.instance_id == s.community.instance_id
        assert house_mod.instance_id != s.author.instance_id
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        with _recording_task_selector() as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        assert 'report_reply' not in calls

    def test_report_remote_false_skips_the_whole_remote_block(self, db_session):
        """The community is remote, so its instance would be told if the choice were ignored. `is_local()` reads `ap_id`
        and the profile URL, not the instance.
        """
        s = _seed_for_report()
        s.community.instance_id = s.remote_instance.id
        s.community.ap_id = 'reports@remote.example'
        s.community.ap_profile_id = 'https://remote.example/c/reports'
        db.session.commit()
        assert s.community.is_local() is False
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        with _recording_task_selector() as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        assert 'report_reply' not in calls

    def test_report_remote_true_collects_every_remote_moderator(self, db_session):
        """The same setup as the refusal for a moderator on the author's instance; only `report_remote` differs."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        db.session.commit()
        add_moderator(s, s.remote_mod)
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector() as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        assert 'report_reply' in calls

    def test_a_csam_reason_notifies_site_admins(self, db_session):
        """A report that needs an admin's attention. No moderator is appointed, so both notifications are from that
        rule.
        """
        s = _seed_for_report()
        make_site()
        admin = make_user(s.local_instance, 'site-admin', local=True)
        db.session.commit()
        from app.models import Role, role_grant
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                     role_id=role.id))
        admin.unread_notifications = 3
        db.session.commit()
        payload = {'reason': 'csam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(admin)
        assert admin.unread_notifications == 4
        rows = db.session.query(Notification).all()
        assert {n.user_id for n in rows} == {admin.id, s.reporter.id}  # the reporter is user 1, an admin
        assert len(rows) == 2
        notify = next(n for n in rows if n.user_id == admin.id)
        assert notify.title == 'Suspicious content'
        assert notify.url == '/admin/reports'
        assert notify.author_id == s.reporter.id
        assert notify.author_id != admin.id, (
            'the reporter and the admin must differ or the author_id swap is '
            'an equivalent mutant'
        )
        assert notify.targets == expected_targets(s)

    def test_an_uppercase_dox_reason_notifies_site_admins(self, db_session):
        """Upper case, because the reason is lower-cased before it is searched."""
        s = _seed_for_report()
        admin = make_site_admin(s)
        payload = {'reason': 'DOX', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(admin)
        assert admin.unread_notifications == 4
        assert {n.user_id for n in db.session.query(Notification).all()} == {admin.id, s.reporter.id}

    def test_an_uppercase_dox_description_notifies_site_admins(self, db_session):
        """The reason is an ordinary one, so only the description can be what alerts the admins."""
        s = _seed_for_report()
        admin = make_site_admin(s)
        payload = {'reason': 'spam', 'description': 'DOX', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(admin)
        assert admin.unread_notifications == 4
        assert {n.user_id for n in db.session.query(Notification).all()} == {admin.id, s.reporter.id}

    def test_the_web_arm_notifies_admins_on_reason_five(self, db_session, app):
        """The web arm goes by the reason's code in the form, not by its text."""
        s = _seed_for_report()
        admin = make_site_admin(s)
        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['5']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )

        with web_ctx(app, s.reporter):
            report_reply(s.reply, form, SRC_WEB, auth=None)

        db.session.refresh(admin)
        assert admin.unread_notifications == 4

    def test_the_web_arm_notifies_admins_on_reason_six(self, db_session, app):
        """The web arm goes by the reason's code in the form, not by its text."""
        s = _seed_for_report()
        admin = make_site_admin(s)
        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['6']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )

        with web_ctx(app, s.reporter):
            report_reply(s.reply, form, SRC_WEB, auth=None)

        db.session.refresh(admin)
        assert admin.unread_notifications == 4

    def test_an_ordinary_reason_does_not_notify_admins(self, db_session):
        """The control for the tests above: the admin exists and is not notified."""
        s = _seed_for_report()
        make_site()
        admin = make_user(s.local_instance, 'site-admin', local=True)
        db.session.commit()
        from app.models import Role, role_grant
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                     role_id=role.id))
        admin.unread_notifications = 3
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(admin)
        assert admin.unread_notifications == 3

    def test_a_remote_suspect_instance_is_added_when_reporting_remotely(self, db_session):
        """`is_local()` reads `ap_id`, so the author is given one as well as the remote instance."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        s.author.ap_id = 'author@remote.example'
        s.author.ap_profile_id = 'https://remote.example/u/author'
        s.author.ap_public_url = 'https://remote.example/u/author'
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        instance_ids = report_calls[0][1]['instance_ids']
        assert set(instance_ids) == {s.remote_instance.id}
        assert report_calls[0][1]['user_id'] == s.reporter.id
        assert report_calls[0][1]['reply_id'] == s.reply.id
        assert s.reporter.id != s.author.id, (
            'the reporter and the suspect must differ or :407\'s user_id '
            'swap is an equivalent mutant'
        )
        report_row = db.session.query(Report).one()
        assert report_row.source_instance_id == s.reporter.instance_id
        assert s.reporter.instance_id != s.author.instance_id, (
            ':353 passes the REPORTER\'s instance; with both users on one '
            'instance the operand swap is an equivalent mutant'
        )

    def test_a_remote_suspect_is_named_by_its_ap_id(self, db_session):
        """The reply's author is remote and didn't write the post, so that taking the post's author, or the reporter's
        instance, shows. The report's own `source_instance_id` is the reporter's, by design, and not the author's.
        """
        s = _seed_for_report()
        remote_author = make_user(s.remote_instance, 'remote-author', local=False)
        remote_reply = make_post_reply(s.post, remote_author)
        db.session.commit()
        assert remote_author.id != s.post.user_id
        assert remote_author.ap_id is not None
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        report_reply(remote_reply, payload, SRC_API, auth=bearer(s.reporter))

        row = db.session.query(Report).one()
        assert row.targets['suspect_user_user_name'] == remote_author.ap_id
        assert row.targets['suspect_user_id'] == remote_author.id
        assert row.targets['source_instance_id'] == s.remote_instance.id
        assert row.targets['source_instance_domain'] == s.remote_instance.domain
        assert row.source_instance_id == s.reporter.instance_id

    def test_the_web_arm_resolves_the_suspect_and_the_source_instance(self, db_session, app):
        """The web arm looks up the author and their instance separately from the API arm."""
        s = _seed_for_report()
        remote_author = make_user(s.remote_instance, 'remote-author', local=False)
        remote_reply = make_post_reply(s.post, remote_author)
        db.session.commit()
        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['1']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )

        with web_ctx(app, s.reporter):
            report_reply(remote_reply, form, SRC_WEB, auth=None)

        row = db.session.query(Report).one()
        assert row.targets['suspect_user_id'] == remote_author.id
        assert row.targets['suspect_user_user_name'] == remote_author.ap_id
        assert row.targets['source_instance_id'] == s.remote_instance.id

    def test_the_community_guard_compares_the_wrong_id_space(self, db_session):
        """The community's instance is told. Its id differs from the community's own, and `is_local()` needs a remote
        `ap_id` and profile URL.
        """
        s = _seed_for_report()
        s.community.instance_id = s.remote_instance.id
        s.community.ap_id = 'reports@remote.example'
        s.community.ap_profile_id = 'https://remote.example/c/reports'
        db.session.commit()
        assert s.community.id != s.community.instance_id, (
            'this test needs the community id and its instance id to differ, '
            'or :394\'s operand swap is invisible'
        )
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        assert set(report_calls[0][1]['instance_ids']) == \
               {s.community.instance_id}

    def test_a_description_is_appended_to_the_summary(self, db_session):
        """The author is remote so that a Flag, which carries the summary, is sent at all."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        s.author.ap_id = 'author@remote.example'
        s.author.ap_profile_id = 'https://remote.example/u/author'
        s.author.ap_public_url = 'https://remote.example/u/author'
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'with detail',
                   'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        summaries = [k.get('summary') for _, k in calls]
        assert 'spam - with detail' in summaries

    def test_an_empty_description_leaves_the_summary_bare(self, db_session):
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        s.author.ap_id = 'author@remote.example'
        s.author.ap_profile_id = 'https://remote.example/u/author'
        s.author.ap_public_url = 'https://remote.example/u/author'
        db.session.commit()
        payload = {'reason': 'spam', 'description': '', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        summaries = [k.get('summary') for _, k in calls]
        assert 'spam' in summaries

    def test_a_moderator_row_with_no_matching_user_is_skipped(self, db_session):
        """Deleting a user also deletes their memberships, so the row is made by hand with foreign keys off. The session
        is expired because it would otherwise still return the deleted user.
        """
        s = _seed_for_report()
        add_moderator(s, s.local_mod)
        ghost_id = s.local_mod.id
        db.session.execute(text(
            'SET LOCAL session_replication_role = replica'))
        db.session.execute(text('DELETE FROM "user" WHERE id = :id'),
                           {'id': ghost_id})
        db.session.commit()
        db.session.expire_all()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': False}

        reporter_id, report = report_reply(s.reply, payload, SRC_API,
                                           auth=bearer(s.reporter))

        assert reporter_id == s.reporter.id
        assert db.session.query(Notification).count() == 0

    def test_an_admin_already_notified_as_moderator_is_not_notified_twice(self, db_session):
        """The notification as moderator counts once, and the admin rule adds none."""
        s = _seed_for_report()
        make_site()
        admin = make_user(s.local_instance, 'site-admin', local=True)
        add_moderator(s, admin)
        db.session.commit()
        from app.models import Role, role_grant
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                     role_id=role.id))
        admin.unread_notifications = 3
        db.session.commit()
        payload = {'reason': 'csam', 'description': 'd', 'report_remote': False}

        report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        db.session.refresh(admin)
        assert admin.unread_notifications == 4
        rows = db.session.query(Notification).filter_by(user_id=admin.id).all()
        assert len(rows) == 1

    def test_a_colliding_community_id_no_longer_suppresses_the_community_instance(self, db_session):
        """The other instance's id equals the community's id, and it is collected first. Checking the community's id,
        where the instance's belongs, would then leave the community's own instance out.
        """
        s = _seed_for_report()
        third_instance = make_instance('third.example', software='lemmy')
        assert third_instance.id == s.community.id, (
            'this test needs the coincidence: an unrelated instance id equal '
            'to the community id, or :393 is never driven false'
        )
        third_mod = make_user(third_instance, 'third-mod', local=False)
        add_moderator(s, third_mod)
        s.community.ap_id = 'reports@remote.example'
        s.community.ap_profile_id = 'https://remote.example/c/reports'
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        instance_ids = report_calls[0][1]['instance_ids']
        assert set(instance_ids) == {third_instance.id, s.community.instance_id}

    def test_the_suspect_guard_skips_an_instance_already_collected(self, db_session):
        """The moderator's instance is the author's, and it is told once."""
        s = _seed_for_report()
        s.author.instance_id = s.remote_instance.id
        s.author.ap_id = 'author@remote.example'
        s.author.ap_profile_id = 'https://remote.example/u/author'
        s.author.ap_public_url = 'https://remote.example/u/author'
        add_moderator(s, s.remote_mod)
        db.session.commit()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        instance_ids = report_calls[0][1]['instance_ids']
        assert set(instance_ids) == {s.remote_instance.id}

    def _report_both_ways(self, s, app, api_reply, web_reply):
        report_reply(api_reply, {'reason': 'spam', 'description': 'd',
                                 'report_remote': False},
                     SRC_API, auth=bearer(s.reporter))

        form = SimpleNamespace(
            reasons=SimpleNamespace(data=['1']),
            description=SimpleNamespace(data='a web report'),
            report_remote=SimpleNamespace(data=False),
            reasons_to_string=lambda data: 'spam',
        )
        with web_ctx(app, s.reporter):
            report_reply(web_reply, form, SRC_WEB, auth=None)

        rows = {r.suspect_post_reply_id: r for r in db.session.query(Report).all()}
        assert set(rows) == {api_reply.id, web_reply.id}
        return rows[api_reply.id].targets, rows[web_reply.id].targets

    def test_both_arms_name_the_reply_author_s_instance(self, db_session, app):
        """Moving a post to another community gives its replies that community's instance, so a reply's `instance_id`
        can differ from its author's. Both arms must name the author's.
        """
        s = _seed_for_report()
        third = make_instance('moved.example', software='lemmy')
        remote_author = make_user(s.remote_instance, 'remote-author', local=False)
        api_reply = make_post_reply(s.post, remote_author)
        web_reply = make_post_reply(s.post, remote_author)
        api_reply.instance_id = third.id
        web_reply.instance_id = third.id
        db.session.commit()

        api_targets, web_targets = self._report_both_ways(s, app, api_reply, web_reply)

        for targets in (api_targets, web_targets):
            assert targets['source_instance_id'] == s.remote_instance.id
            assert targets['source_instance_domain'] == s.remote_instance.domain

    def test_an_author_with_no_instance_is_reported_without_one(self, db_session, app):
        s = _seed_for_report()
        author = make_user(s.remote_instance, 'instanceless', local=False)
        api_reply = make_post_reply(s.post, author)
        web_reply = make_post_reply(s.post, author)
        author.instance_id = None
        db.session.commit()

        api_targets, web_targets = self._report_both_ways(s, app, api_reply, web_reply)

        for targets in (api_targets, web_targets):
            assert targets['source_instance_id'] is None
            assert targets['source_instance_domain'] is None


class TestRemoteCommunityInstanceAlreadyCollected:
    def test_a_remote_mod_on_the_communitys_instance_is_not_added_twice(self, db_session):
        """The Flag goes out once."""
        s = _seed_for_report()
        s.community.instance_id = s.remote_instance.id
        s.community.ap_id = 'reports@remote.example'
        s.community.ap_profile_id = 'https://remote.example/c/reports'
        add_moderator(s, s.remote_mod)
        db.session.commit()
        assert not s.community.is_local()
        payload = {'reason': 'spam', 'description': 'd', 'report_remote': True}

        with _recording_task_selector(capture_kwargs=True) as calls:
            report_reply(s.reply, payload, SRC_API, auth=bearer(s.reporter))

        report_calls = [c for c in calls if c[0] == 'report_reply']
        assert len(report_calls) == 1
        assert list(report_calls[0][1]['instance_ids']) == [s.remote_instance.id]
