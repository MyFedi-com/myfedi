"""Bulk actions in the registration queue, the report queue, the users list and the communities list.

Each list has a box for each row that can be acted on, and actions for the rows ticked. The first POST shows one
confirmation with the count and the names, and changes nothing; the second, with `confirmed=1`, acts on each row
through the same function and permission test as the row's own button. Rows no longer waiting, or not the actor's to
act on, are skipped and counted. The confirmation names only rows the actor may act on, because the ids are the
poster's to choose.
"""
import re

import pytest

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED
from app.models import ModLog, Report, Site, User, UserRegistration
from tests.factories import make_user
from tests.test_admin_federation import csrf

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def admin(app, admin_client):
    client, local, _remote = admin_client
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    db.session.commit()
    client.token = csrf(app, client)
    return client, local


def _applicant(local, name, verified=False):
    user = make_user(local, name, local=True)
    user.verified = verified
    db.session.add(UserRegistration(user_id=user.id, answer='hello', status=0))
    db.session.commit()
    return user


def _post(client, path, ids, action, confirmed=False, **extra):
    data = {'action': action, 'ids': [str(row_id) for row_id in ids], 'csrf_token': client.token, **extra}
    if confirmed:
        data['confirmed'] = '1'
    return client.post(path, data=data)


def _flashes(client):
    with client.session_transaction() as session:
        return [message for _category, message in session.get('_flashes', [])]


def test_the_queue_has_a_box_per_application_and_the_bar(admin):
    client, local = admin
    first, second = _applicant(local, 'first'), _applicant(local, 'second')
    html = client.get('/admin/approve_registrations').get_data(as_text=True)
    assert 'id="bulk-registrations"' in html and 'action="/admin/approve_registrations/bulk"' in html
    for user in (first, second):
        assert re.search(rf'<input type="checkbox"[^>]*name="ids" value="{user.id}" form="bulk-registrations" '
                         rf'aria-label="Select {user.user_name}">', html)
    assert 'data-bulk-all="bulk-registrations"' in html and 'js/admin_bulk.js' in html


def test_the_first_post_asks_once_with_the_count_and_changes_nothing(admin):
    client, local = admin
    users = [_applicant(local, f'spam{n}') for n in range(3)]

    response = _post(client, '/admin/approve_registrations/bulk', [user.id for user in users], 'deny')

    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert '<h1 class="mt-3">Deny 3 applications and delete the accounts?</h1>' in html
    assert [f'<li>spam{n}</li>' in html for n in range(3)] == [True] * 3
    assert 'class="btn btn-danger">Deny and delete 3</button>' in html
    assert '<input type="hidden" name="confirmed" value="1">' in html
    assert 'href="/admin/approve_registrations" class="btn btn-outline-secondary">Cancel' in html
    assert UserRegistration.query.filter_by(status=0).count() == 3


def test_approving_several_approves_each_and_logs_each(admin):
    client, local = admin
    users = [_applicant(local, 'alpha', verified=True), _applicant(local, 'beta')]

    response = _post(client, '/admin/approve_registrations/bulk', [user.id for user in users], 'approve', True)

    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/approve_registrations')
    assert UserRegistration.query.filter_by(status=1).count() == 2
    assert ModLog.query.filter_by(action='approve_registration').count() == 2
    assert _flashes(client) == ['2 applications approved.']


def test_the_confirmation_for_approving_one(admin):
    client, local = admin
    user = _applicant(local, 'solo')
    html = _post(client, '/admin/approve_registrations/bulk', [user.id], 'approve').get_data(as_text=True)
    assert '<h1 class="mt-3">Approve 1 application?</h1>' in html and 'btn btn-primary">Approve 1</button>' in html


def test_denying_several_removes_each_account(admin):
    client, local = admin
    ids = [_applicant(local, f'wave{n}').id for n in range(3)]

    _post(client, '/admin/approve_registrations/bulk', ids, 'deny', True)

    assert User.query.filter(User.id.in_(ids)).count() == 0
    assert ModLog.query.filter_by(action='deny_registration').count() == 3
    assert _flashes(client) == ['3 applications denied.']


def test_a_row_no_longer_waiting_is_skipped_and_counted(admin):
    client, local = admin
    waiting = _applicant(local, 'waiting')
    done = _applicant(local, 'done')
    UserRegistration.query.filter_by(user_id=done.id).one().status = 1
    db.session.commit()

    _post(client, '/admin/approve_registrations/bulk', [waiting.id, done.id, 999999], 'approve', True)

    assert _flashes(client) == ['1 application approved. 2 were skipped: they were no longer waiting, or are not '
                                'yours to act on.']


def test_a_row_the_actor_may_not_act_on_is_skipped(admin, monkeypatch):
    client, local = admin
    user = _applicant(local, 'elsewhere')
    monkeypatch.setattr('app.admin.bulk_routes.user_access', lambda *args, **kwargs: False)

    _post(client, '/admin/approve_registrations/bulk', [user.id], 'approve', True)

    assert UserRegistration.query.filter_by(user_id=user.id).one().status == 0
    assert _flashes(client) == ['0 applications approved. 1 was skipped: it was no longer waiting, or is not yours to '
                                'act on.']


def test_nothing_ticked_goes_back_with_a_message(admin):
    client, _local = admin
    response = _post(client, '/admin/approve_registrations/bulk', [], 'approve')
    assert response.status_code == 302 and _flashes(client) == ['Nothing was selected.']


@pytest.mark.parametrize('path', ['/admin/approve_registrations/bulk', '/admin/reports/bulk', '/admin/users/bulk'])
def test_an_unknown_action_is_refused(admin, path):
    assert _post(admin[0], path, [1], 'explode').status_code == 400


def test_too_many_rows_are_refused_and_junk_ids_ignored(admin):
    client, local = admin
    assert _post(client, '/admin/approve_registrations/bulk', range(1, 502), 'approve').status_code == 400
    user = _applicant(local, 'real')
    html = client.post('/admin/approve_registrations/bulk',
                       data={'action': 'approve', 'ids': ['x', '-3', '²', str(user.id), str(user.id)],
                             'csrf_token': client.token}).get_data(
        as_text=True)
    assert 'Approve 1 application?' in html
    assert html.count(f'name="ids" value="{user.id}"') == 1


def test_a_long_list_names_fifty_and_counts_the_rest(admin):
    client, local = admin
    ids = [_applicant(local, f'bulk{n:02}').id for n in range(53)]
    html = _post(client, '/admin/approve_registrations/bulk', ids, 'approve').get_data(as_text=True)
    assert len(re.findall(r'<li>bulk\d\d</li>', html)) == 50
    assert '<p>and 3 more.</p>' in html


def _report(status=REPORT_STATE_NEW, reasons='spam'):
    report = Report(reasons=reasons, description='', status=status, type=1, source_instance_id=1, reporter_id=1)
    db.session.add(report)
    db.session.commit()
    return report


def test_the_report_queue_has_boxes_for_open_reports_only(admin):
    client, _local = admin
    new, escalated = _report(), _report(REPORT_STATE_ESCALATED)
    html = client.get('/admin/reports').get_data(as_text=True)
    assert 'id="bulk-reports"' in html
    for report in (new, escalated):
        assert f'name="ids" value="{report.id}" form="bulk-reports"' in html
    resolved = _report(REPORT_STATE_RESOLVED)
    html = client.get('/admin/reports?status=resolved').get_data(as_text=True)
    assert 'id="bulk-reports"' not in html and f'value="{resolved.id}" form="bulk-reports"' not in html


def test_no_bar_on_an_empty_queue(admin):
    assert 'id="bulk-reports"' not in admin[0].get('/admin/reports').get_data(as_text=True)


def test_resolving_several_reports(admin):
    client, _local = admin
    reports = [_report(reasons='first reason'), _report(REPORT_STATE_ESCALATED)]
    closed = _report(REPORT_STATE_RESOLVED)

    html = _post(client, '/admin/reports/bulk', [report.id for report in reports] + [closed.id], 'resolve',
                 back='/admin/reports?sort=oldest').get_data(as_text=True)
    assert 'Resolve 3 reports?' in html and f'<li>#{reports[0].id}: first reason</li>' in html
    assert f'<li>#{closed.id}' not in html
    assert 'value="/admin/reports?sort=oldest"' in html

    response = _post(client, '/admin/reports/bulk', [report.id for report in reports] + [closed.id], 'resolve', True,
                     back='/admin/reports?sort=oldest')

    assert response.headers['Location'].endswith('/admin/reports?sort=oldest')
    db.session.expire_all()
    assert [db.session.get(Report, report.id).status for report in reports] == [REPORT_STATE_RESOLVED] * 2
    assert _flashes(client) == ['2 reports resolved. 1 was skipped: it was no longer waiting, or is not yours to act '
                                'on.']


def test_ignoring_several_reports(admin):
    client, _local = admin
    reports = [_report(reasons=None), _report()]
    html = _post(client, '/admin/reports/bulk', [report.id for report in reports], 'ignore').get_data(as_text=True)
    assert 'Ignore 2 reports? New reports about the same things will be ignored too.' in html
    assert f'<li>#{reports[0].id}: (no reason given)</li>' in html and 'btn btn-danger">Ignore 2</button>' in html

    _post(client, '/admin/reports/bulk', [report.id for report in reports], 'ignore', True, back='https://evil.example/')

    db.session.expire_all()
    assert [db.session.get(Report, report.id).status for report in reports] == [REPORT_STATE_DISCARDED] * 2
    assert _flashes(client) == ['2 reports ignored.']


def test_a_resolve_confirmation_for_one(admin):
    client, _local = admin
    report = _report()
    html = _post(client, '/admin/reports/bulk', [report.id], 'resolve').get_data(as_text=True)
    assert 'Resolve 1 report?' in html and 'btn btn-primary">Resolve 1</button>' in html


def test_a_foreign_back_address_is_not_followed(admin):
    client, _local = admin
    response = _post(client, '/admin/reports/bulk', [_report().id], 'resolve', True, back='https://evil.example/')
    assert response.headers['Location'].endswith('/admin/reports')


def test_the_users_list_has_boxes_but_not_for_the_founder(admin):
    client, local = admin
    someone = make_user(local, 'someone', local=True)
    html = client.get('/admin/users').get_data(as_text=True)
    assert 'id="bulk-users"' in html
    assert f'name="ids" value="{someone.id}" form="bulk-users"' in html
    assert 'name="ids" value="1" form="bulk-users"' not in html


def test_deleting_several_accounts(admin):
    client, local = admin
    users = [make_user(local, f'spammer{n}', local=True) for n in range(2)]
    gone = make_user(local, 'gone', local=True)
    gone.deleted = True
    db.session.commit()
    ids = [user.id for user in users]

    html = _post(client, '/admin/users/bulk', ids + [gone.id, 1], 'delete').get_data(as_text=True)
    assert 'Delete 4 accounts?' in html and 'btn btn-danger">Delete 4 accounts</button>' in html

    _post(client, '/admin/users/bulk', ids + [gone.id, 1], 'delete', True, back='/admin/users?local_remote=local')

    db.session.expire_all()
    assert all(db.session.get(User, user_id).banned for user_id in ids)
    assert not db.session.get(User, 1).banned
    assert _flashes(client) == ['2 accounts hidden and being deleted in the background. 2 were skipped: they were no '
                                'longer waiting, or are not yours to act on.']


def test_one_account_and_one_the_actor_may_not_delete(admin, monkeypatch):
    client, local = admin
    user = make_user(local, 'protected', local=True)
    html = _post(client, '/admin/users/bulk', [user.id], 'delete').get_data(as_text=True)
    assert 'Delete 1 account?' in html and 'Delete 1 account</button>' in html
    monkeypatch.setattr('app.admin.bulk_routes.may_act_on_user', lambda *args: False)
    _post(client, '/admin/users/bulk', [user.id], 'delete', True)
    db.session.expire_all()
    assert not db.session.get(User, user.id).banned


def test_the_single_buttons_still_work(admin):
    """The rows' own buttons share approve_registration, deny_registration and delete_user_account with the bulk bar."""
    client, local = admin
    approved, denied = _applicant(local, 'one'), _applicant(local, 'two')
    deleted = make_user(local, 'three', local=True)
    denied_id = denied.id
    token = {'csrf_token': client.token}
    client.post(f'/admin/approve_registrations/{approved.id}/approve', data=token)
    client.post(f'/admin/approve_registrations/{denied_id}/deny', data=token)
    client.post(f'/admin/user/{deleted.id}/delete', data=token)
    client.post(f'/admin/approve_registrations/{approved.id}/approve', data=token)
    db.session.expire_all()
    assert UserRegistration.query.filter_by(user_id=approved.id).one().status == 1
    assert db.session.get(User, denied_id) is None
    assert db.session.get(User, deleted.id).banned


def test_the_confirmation_names_no_application_the_actor_may_not_decide(admin, monkeypatch):
    client, local = admin
    hidden = _applicant(local, 'outofscope')
    approved = _applicant(local, 'alreadyin')
    UserRegistration.query.filter_by(user_id=approved.id).one().status = 1
    stranger = make_user(local, 'noapplication', local=True)
    html = _post(client, '/admin/approve_registrations/bulk', [approved.id, stranger.id], 'approve').get_data(
        as_text=True)
    assert 'alreadyin' not in html and 'noapplication' not in html
    monkeypatch.setattr('app.admin.bulk_routes.user_access', lambda *args, **kwargs: False)
    assert 'outofscope' not in _post(client, '/admin/approve_registrations/bulk', [hidden.id], 'approve').get_data(
        as_text=True)


def test_the_confirmation_names_no_account_the_actor_may_not_delete(admin, monkeypatch):
    client, local = admin
    gone = make_user(local, 'alreadygone', local=True)
    gone.deleted = True
    db.session.commit()
    html = _post(client, '/admin/users/bulk', [1, gone.id], 'delete').get_data(as_text=True)
    assert 'alreadygone' not in html and '<li>theadmin</li>' not in html
    other = make_user(local, 'notmine', local=True)
    monkeypatch.setattr('app.admin.bulk_routes.may_act_on_user', lambda *args: False)
    assert '<li>notmine</li>' not in _post(client, '/admin/users/bulk', [other.id], 'delete').get_data(as_text=True)


def test_the_users_bar_offers_ban_and_verify(admin):
    client, _local = admin
    html = client.get('/admin/users').get_data(as_text=True)
    assert '<option value="ban">Ban</option>' in html and '<option value="verify">Mark email verified</option>' in html


def test_banning_several_asks_one_reason_and_logs_each(admin):
    client, local = admin
    users = [make_user(local, f'troll{n}', local=True) for n in range(2)]
    already = make_user(local, 'already', local=True)
    already.banned = True
    db.session.commit()
    ids = [user.id for user in users] + [already.id, 1]

    html = _post(client, '/admin/users/bulk', ids, 'ban').get_data(as_text=True)
    assert 'Ban 4 accounts?' in html and 'id="bulk-reason"' in html and 'required' in html
    assert re.findall(r'<li>(.*?)</li>', re.search(r'<ul id="bulk-names">(.*?)</ul>', html, re.S).group(1)) == \
        [user.link() for user in users]

    html = _post(client, '/admin/users/bulk', ids, 'ban', True, reason='  ').get_data(as_text=True)
    assert 'Give a reason: it goes to the modlog.' in html and 'aria-invalid="true"' in html
    db.session.expire_all()
    assert not any(db.session.get(User, user.id).banned for user in users), 'no reason, no ban'

    _post(client, '/admin/users/bulk', ids, 'ban', True, reason='spam wave')
    db.session.expire_all()
    assert all(db.session.get(User, user.id).banned for user in users)
    assert not db.session.get(User, 1).banned
    entries = ModLog.query.filter_by(action='ban_user').all()
    assert sorted(entry.target_user_id for entry in entries) == sorted(user.id for user in users)
    assert {entry.reason for entry in entries} == {'spam wave'}
    assert _flashes(client) == ['2 accounts banned. 2 were skipped: they were no longer waiting, or are not yours '
                                'to act on.']


def test_a_bulk_ban_purges_nothing(admin, monkeypatch):
    client, local = admin
    user = make_user(local, 'keepposts', local=True)
    purged = []
    monkeypatch.setattr('app.shared.user.purge_user_then_delete', lambda *a, **k: purged.append(a))
    _post(client, '/admin/users/bulk', [user.id], 'ban', True, reason='rude')
    db.session.expire_all()
    assert db.session.get(User, user.id).banned and not db.session.get(User, user.id).deleted
    assert purged == []


def test_a_bulk_ban_skips_the_actor_and_the_ban_exempt(admin, app, monkeypatch):
    """The actor is an admin other than user 1, whom the list never offers. An account beside them is banned."""
    from tests.conftest import forget_login
    from tests.factories import grant_permissions
    client, local = admin
    actor = make_user(local, 'actor', local=True)
    grant_permissions(actor, 'administer all users', 'ban users')
    exempt = make_user(local, 'exempt', local=True)
    ordinary = make_user(local, 'ordinary', local=True)
    monkeypatch.setattr(User, 'is_ban_exempt', lambda self: self.id == exempt.id)
    with client.session_transaction() as session:
        session['_user_id'] = str(actor.id)
    forget_login()

    _post(client, '/admin/users/bulk', [actor.id, exempt.id, ordinary.id], 'ban', True, reason='x')

    db.session.expire_all()
    assert [db.session.get(User, user.id).banned for user in (actor, exempt, ordinary)] == [False, False, True]


def test_marking_several_verified(admin, monkeypatch):
    client, local = admin
    pending = [make_user(local, f'new{n}', local=True) for n in range(2)]
    for user in pending:
        user.verified = False
    done = make_user(local, 'done', local=True)
    done.verified = True
    db.session.commit()
    finalized = []
    monkeypatch.setattr('app.shared.admin.finalize_user_setup', lambda user: finalized.append(user.id))

    html = _post(client, '/admin/users/bulk', [u.id for u in pending] + [done.id], 'verify').get_data(as_text=True)
    assert "Mark 3 accounts&#39; email addresses verified?" in html and 'btn btn-primary">Mark 3 verified' in html
    assert 'id="bulk-reason"' not in html

    _post(client, '/admin/users/bulk', [u.id for u in pending] + [done.id], 'verify', True)
    db.session.expire_all()
    assert all(db.session.get(User, user.id).verified for user in pending)
    assert sorted(finalized) == sorted(user.id for user in pending)
    assert _flashes(client) == ['2 accounts marked verified. 1 was skipped: it was no longer waiting, or is not '
                                'yours to act on.']


def test_marking_verified_skips_an_application_still_waiting(admin, monkeypatch):
    """Setting up an applicant whose application still waits would skip the registration queue."""
    from tests.factories import make_user_registration
    client, local = admin
    applicant = make_user(local, 'applicant', local=True)
    applicant.verified = False
    db.session.commit()
    make_user_registration(applicant, status=0)
    finalized = []
    monkeypatch.setattr('app.shared.admin.finalize_user_setup', lambda user: finalized.append(user.id))
    _post(client, '/admin/users/bulk', [applicant.id], 'verify', True)
    db.session.expire_all()
    assert db.session.get(User, applicant.id).verified is False and finalized == []


def test_the_communities_list_has_boxes_and_the_bar(admin):
    from tests.factories import make_community
    client, _local = admin
    community = make_community('boxland')
    db.session.commit()
    html = client.get('/admin/communities').get_data(as_text=True)
    assert 'id="bulk-communities"' in html and f'name="ids" value="{community.id}" form="bulk-communities"' in html


def test_deleting_several_communities_schedules_each(admin):
    from app.models import Community, CommunityDeletion
    from tests.factories import make_community
    client, _local = admin
    first, second = make_community('spamone'), make_community('spamtwo')
    db.session.commit()
    ids = [first.id, second.id, 999999]

    html = _post(client, '/admin/communities/bulk', ids, 'delete').get_data(as_text=True)
    assert 'Delete 3 communities? They are hidden now, and deleted for good after 7 days unless restored.' in html
    assert 'id="bulk-reason"' in html
    _post(client, '/admin/communities/bulk', ids, 'delete', True, reason='spam')
    db.session.expire_all()
    assert all(db.session.get(Community, cid).banned for cid in ids[:2])
    assert {row.community_id: row.reason for row in CommunityDeletion.query} == {first.id: 'spam', second.id: 'spam'}
    assert _flashes(client) == ['2 communities hidden, and to be deleted in 7 days. 1 was skipped: it was no longer '
                                'waiting, or is not yours to act on.']
    html = client.get('/admin/communities').get_data(as_text=True)
    assert f'name="ids" value="{first.id}" form="bulk-communities"' not in html, 'no box while it waits'
    _post(client, '/admin/communities/bulk', [first.id], 'delete', True, reason='again')
    assert db.session.get(CommunityDeletion, first.id).reason == 'spam', 'a waiting one is skipped'


def test_a_community_the_actor_may_not_administer_is_skipped(admin, monkeypatch):
    from app.models import CommunityDeletion
    from tests.factories import make_community
    client, _local = admin
    community = make_community('notmine')
    db.session.commit()
    monkeypatch.setattr('app.admin.bulk_routes.user_access', lambda *args, **kwargs: False)
    _post(client, '/admin/communities/bulk', [community.id], 'delete', True, reason='x')
    assert CommunityDeletion.query.count() == 0


@pytest.mark.parametrize('path', ['/admin/communities/bulk', '/admin/users/bulk'])
def test_an_unknown_bulk_action_is_refused(admin, path):
    client, _local = admin
    assert _post(client, path, [1], 'explode').status_code == 400
