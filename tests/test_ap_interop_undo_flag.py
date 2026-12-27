"""An Undo of a Flag withdraws the report while it is still open.

Once moderators have acted on a report (escalated, appealed, resolved or discarded) it is kept and the Undo is only
logged. Only the reporter, the signed actor, may undo. The report is found by `Report.ap_id`, the Flag's id. A report
without one is found as the newest with the same reporter and suspect target.

Withdrawing takes one off the suspect's `reports` counter and removes the unread notifications the report sent, with
each recipient's unread count recounted. Those that another open report by the same reporter needs are kept.
"""
import uuid
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.util import process_report
from app.constants import (REPORT_STATE_APPEALED, REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED,
                           REPORT_STATE_RESOLVED)
from app.models import ActivityPubLog, Notification, Post, PostReply, Report, Site, User, utcnow
from tests.factories import (grant_permission, make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_user)
from tests.test_inbox_dispatch_preamble import dispatch

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.test'
HOST = 'test.piefed.local'


@pytest.fixture
def env(app, db_session, monkeypatch):
    """A local community with a moderator, a post and a reply, a local admin, and two remote reporters.

    tests/test_ap_federated_reports.py's `env` says why the admin needs a `user_role` row and the author an
    `ap_profile_id`. The relay of a report to the community's followers is stubbed out.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *args, **kwargs: None)
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()

    local = make_instance(HOST, software='piefed')
    admin = make_user(local, 'founder', local=True)
    grant_permission(admin, 'change instance settings')
    g.admin_ids = [admin.id]
    author = make_user(local, 'author', local=True)
    author.ap_profile_id = f'https://{HOST}/u/author'
    community = make_community('general')
    moderator = make_user(local, 'moderator', local=True)
    make_community_member(moderator, community, is_moderator=True)
    db.session.commit()
    post = make_post(community, author, f'https://{HOST}/c/general/p/1/a-post', title='A POST')
    reply = make_post_reply(post, author, body='a reply')
    reply.ap_id = f'https://{HOST}/comment/1'
    peer = make_instance(PEER)
    reporter = make_user(peer, 'reporter')
    reporter.ap_profile_id = f'https://{PEER}/u/reporter'
    reporter.ap_fetched_at = utcnow()
    other = make_user(peer, 'other')
    other.ap_profile_id = f'https://{PEER}/u/other'
    other.ap_fetched_at = utcnow()
    db.session.commit()
    return SimpleNamespace(community=community, post=post, reply=reply, author=author, admin=admin,
                           moderator=moderator, reporter=reporter, other=other)


def flag(reporter, target_ap_id):
    return {'id': f'https://{PEER}/activities/flag/{reporter.user_name}', 'type': 'Flag',
            'actor': reporter.ap_profile_id, 'object': target_ap_id, 'summary': 'spam'}


def undo(actor, inner):
    return {'id': f'https://{PEER}/activities/undo/{uuid.uuid4().hex}', 'type': 'Undo',
            'actor': actor.ap_profile_id, 'object': inner}


def last_log():
    return ActivityPubLog.query.order_by(ActivityPubLog.id.desc()).first()


def test_an_inbound_flag_stores_its_id_on_the_report(env):
    dispatch(flag(env.reporter, env.post.ap_id))

    assert Report.query.one().ap_id == f'https://{PEER}/activities/flag/reporter'


def test_a_flag_id_longer_than_the_column_is_not_stored(env):
    """The column is String(255). A truncated id would match no Undo, so the report is filed without one and the
    fallback lookup finds it.
    """
    process_report(env.reporter, env.post, {'id': f'https://{PEER}/' + 'x' * 300, 'summary': 'spam'},
                   db.session)

    assert Report.query.one().ap_id is None


def test_an_undo_withdraws_an_open_post_report_and_its_notification(env):
    dispatch(flag(env.reporter, env.post.ap_id))
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 1

    dispatch(undo(env.reporter, flag(env.reporter, env.post.ap_id)))

    db.session.expire_all()
    assert Report.query.count() == 0
    assert db.session.get(Post, env.post.id).reports == 0
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 0
    log = last_log()
    assert (log.activity_type, log.result) == ('Report', 'success')


def test_an_undo_of_a_user_report_recounts_the_admins_unread_notifications(env):
    dispatch(flag(env.reporter, env.author.ap_profile_id))
    db.session.expire_all()
    assert db.session.get(User, env.admin.id).unread_notifications == 1

    dispatch(undo(env.reporter, flag(env.reporter, env.author.ap_profile_id)))

    db.session.expire_all()
    assert Report.query.count() == 0
    assert db.session.get(User, env.author.id).reports == 0
    assert Notification.query.filter_by(user_id=env.admin.id).count() == 0
    assert db.session.get(User, env.admin.id).unread_notifications == 0


def test_an_undo_of_a_reply_report_never_takes_the_counter_below_zero(env):
    """A moderator resolving another report on the same reply resets its counter to 0 while this report is still open.
    """
    dispatch(flag(env.reporter, env.reply.ap_id))
    db.session.expire_all()
    reply = db.session.get(PostReply, env.reply.id)
    assert reply.reports == 1
    reply.reports = 0
    db.session.commit()

    dispatch(undo(env.reporter, flag(env.reporter, env.reply.ap_id)))

    db.session.expire_all()
    assert Report.query.count() == 0
    assert db.session.get(PostReply, env.reply.id).reports == 0
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 0


@pytest.mark.parametrize('status', [REPORT_STATE_ESCALATED, REPORT_STATE_APPEALED, REPORT_STATE_RESOLVED,
                                    REPORT_STATE_DISCARDED],
                         ids=['escalated', 'appealed', 'resolved', 'discarded'])
def test_an_undo_of_a_report_moderators_acted_on_keeps_it_and_logs(env, status):
    dispatch(flag(env.reporter, env.post.ap_id))
    report = Report.query.one()
    report.status = status
    db.session.commit()

    dispatch(undo(env.reporter, flag(env.reporter, env.post.ap_id)))

    db.session.expire_all()
    assert Report.query.one().status == status
    log = last_log()
    assert log.result == 'ignored'
    assert log.exception_message == f'Undo Flag: report {report.id} was already acted on and is kept'


def test_only_the_reporter_may_withdraw_a_report(env):
    """The signed actor is the only identity: an Undo naming someone else's Flag id finds
    no report of the signer's, whatever the inner Flag's own `actor` says."""
    dispatch(flag(env.reporter, env.post.ap_id))

    dispatch(undo(env.other, flag(env.reporter, env.post.ap_id)))

    assert Report.query.count() == 1
    log = last_log()
    assert log.result == 'failure'
    assert log.exception_message == 'Undo Flag: only the reporter may withdraw a report'


def test_a_colliding_flag_id_from_another_reporter_cannot_block_a_withdrawal(env):
    """Report.ap_id is chosen by the sender and is not unique. A second reporter filing a
    Flag under the victim's id must not stand in the way of the victim's Undo."""
    victim_flag = flag(env.reporter, env.post.ap_id)
    dispatch(dict(victim_flag, actor=env.other.ap_profile_id))
    dispatch(victim_flag)
    assert Report.query.count() == 2

    dispatch(undo(env.reporter, victim_flag))

    db.session.expire_all()
    assert [report.reporter_id for report in Report.query.all()] == [env.other.id]
    assert last_log().result == 'success'


def test_a_flag_id_off_the_senders_host_is_not_stored(env):
    """A Flag's id is trusted only on the host of the actor who signed it."""
    dispatch(dict(flag(env.reporter, env.post.ap_id), id='https://evil.test/activities/flag/1'))

    assert Report.query.one().ap_id is None


def test_an_undo_naming_another_id_leaves_a_report_with_a_real_id(env):
    """The reporter-and-target fallback is for reports filed without an id. A report that
    has one is withdrawn only by an Undo naming that id."""
    dispatch(flag(env.reporter, env.post.ap_id))

    dispatch(undo(env.reporter, dict(flag(env.reporter, env.post.ap_id),
                                     id=f'https://{PEER}/activities/flag/another')))

    assert Report.query.count() == 1
    log = last_log()
    assert log.result == 'ignored'
    assert log.exception_message == 'Undo Flag: no matching report'


def test_the_fallback_never_touches_another_reporters_report(env):
    process_report(env.other, env.post, {'summary': 'theirs'}, db.session)

    dispatch(undo(env.reporter, {'type': 'Flag', 'actor': env.reporter.ap_profile_id,
                                 'object': env.post.ap_id}))

    assert [report.reasons for report in Report.query.all()] == ['theirs']
    assert last_log().exception_message == 'Undo Flag: no matching report'


def test_an_undo_without_a_flag_id_withdraws_the_newest_matching_report(env):
    """Reports without an ap_id: the Undo takes the newest one by the same reporter about the same target, and only
    that one.
    """
    process_report(env.reporter, env.post, {'summary': 'older'}, db.session)
    process_report(env.reporter, env.post, {'summary': 'newer'}, db.session)

    dispatch(undo(env.reporter, {'type': 'Flag', 'actor': env.reporter.ap_profile_id,
                                 'object': env.post.ap_id}))

    assert [report.reasons for report in Report.query.all()] == ['older']


def test_another_reporters_report_and_notification_are_untouched(env):
    dispatch(flag(env.reporter, env.post.ap_id))
    dispatch(flag(env.other, env.post.ap_id))

    dispatch(undo(env.reporter, flag(env.reporter, env.post.ap_id)))

    db.session.expire_all()
    assert [report.reporter_id for report in Report.query.all()] == [env.other.id]
    assert db.session.get(Post, env.post.id).reports == 1
    remaining = Notification.query.filter_by(user_id=env.moderator.id).all()
    assert [notification.author_id for notification in remaining] == [env.other.id]


def test_an_undo_matching_no_report_is_ignored(env):
    dispatch(undo(env.reporter, {'id': f'https://{PEER}/activities/flag/never', 'type': 'Flag',
                                 'object': 'https://peer.test/nothing'}))

    log = last_log()
    assert log.result == 'ignored'
    assert log.exception_message == 'Undo Flag: no matching report'


def _two_reports_by_the_reporter(env):
    for name in ('first', 'second'):
        process_report(env.reporter, env.post, {'id': f'https://{PEER}/activities/flag/{name}', 'summary': name},
                       db.session)
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 2


def test_withdrawing_one_of_two_open_reports_keeps_the_notifications_the_other_needs(env):
    """Notifications do not name the report that raised them. So the unread ones stay while the same reporter has
    another open report on the same target. The counter drops by one each time.
    """
    _two_reports_by_the_reporter(env)

    dispatch(undo(env.reporter, dict(flag(env.reporter, env.post.ap_id), id=f'https://{PEER}/activities/flag/first')))

    db.session.expire_all()
    assert [report.reasons for report in Report.query.all()] == ['second']
    assert db.session.get(Post, env.post.id).reports == 1
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 2

    dispatch(undo(env.reporter, dict(flag(env.reporter, env.post.ap_id), id=f'https://{PEER}/activities/flag/second')))

    db.session.expire_all()
    assert Report.query.count() == 0
    assert db.session.get(Post, env.post.id).reports == 0
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 0
    assert db.session.get(User, env.moderator.id).unread_notifications == 0


def test_a_second_report_moderators_acted_on_does_not_keep_the_notifications(env):
    _two_reports_by_the_reporter(env)
    Report.query.filter_by(ap_id=f'https://{PEER}/activities/flag/second').one().status = REPORT_STATE_RESOLVED
    db.session.commit()

    dispatch(undo(env.reporter, dict(flag(env.reporter, env.post.ap_id), id=f'https://{PEER}/activities/flag/first')))

    db.session.expire_all()
    assert [report.reasons for report in Report.query.all()] == ['second']
    assert Notification.query.filter_by(user_id=env.moderator.id).count() == 0
