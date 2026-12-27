"""Reopening a report and taking one on (app.shared.report's reopen_report and assign_report): the admin reports queue's
buttons and Mastodon's admin `reopen`, `assign_to_self` and `unassign`.
"""
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g, session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import inspect

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import ModLog, Report, Role, RolePermission, SiteDomain, User
from app.oauth_server import admin_scopes, tokens
from app.shared.report import assign_report, reopen_report
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_admin, make_user
from tests.schema_history import load_revision

ADMIN_SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer holding 'administer all users' with an admin-scoped token, a reporter and a suspect."""
    staff = _role('Staff', 'administer all users')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'rastaff', local=True)
    grant_role(staffer, staff)
    reporter = make_user(None, 'rareporter', local=True)
    suspect = make_user(None, 'rasuspect', local=True)
    return SimpleNamespace(staff=staff, staffer=staffer, reporter=reporter, suspect=suspect, app=app,
                           token=tokens.issue_token(registered, staffer, ADMIN_SCOPES)[0], registered=registered,
                           client=app.test_client())


def _report(world, status=REPORT_STATE_NEW, suspect=None):
    report = Report(reasons='Spam', description='x', type=REPORT_TYPE_USER, reporter_id=world.reporter.id,
                    suspect_user_id=(suspect or world.suspect).id, status=status)
    db.session.add(report)
    db.session.commit()
    return report


def _post(world, path, token=None):
    return world.client.post(path, headers={'Authorization': f'Bearer {token or world.token}'})


def _fresh(report):
    db.session.expire_all()
    return db.session.get(Report, report.id)


def test_a_closed_report_is_reopened_and_an_open_one_is_not(world):
    resolved = _report(world, REPORT_STATE_RESOLVED)
    assert reopen_report(resolved, world.staffer) is True
    assert _fresh(resolved).status == REPORT_STATE_NEW
    assert reopen_report(_fresh(resolved), world.staffer) is False
    assert [row.action for row in ModLog.query] == ['reopen_report']


def test_reopening_an_ignored_report_lifts_the_ignore_on_its_suspect(world):
    world.suspect.reports = -1
    db.session.commit()
    reopen_report(_report(world, REPORT_STATE_DISCARDED), world.staffer)
    assert db.session.get(User, world.suspect.id).reports == 0
    world.suspect.reports = 3   # a count, not an ignore, is left alone
    db.session.commit()
    reopen_report(_report(world, REPORT_STATE_DISCARDED), world.staffer)
    assert db.session.get(User, world.suspect.id).reports == 3


def test_a_report_with_no_suspect_reopens_too(world):
    report = Report(reasons='Spam', type=4, reporter_id=world.reporter.id, status=REPORT_STATE_DISCARDED)
    db.session.add(report)
    db.session.commit()
    assert reopen_report(report, world.staffer) is True


def test_a_report_is_taken_on_and_given_up(world):
    report = _report(world)
    assign_report(report, world.staffer, world.staffer)
    assign_report(report, world.staffer, world.staffer)   # twice is once
    assert _fresh(report).assigned_account_id == world.staffer.id
    assign_report(_fresh(report), world.staffer, None)
    assert _fresh(report).assigned_account_id is None
    assert [row.action for row in ModLog.query.order_by(ModLog.id)] == ['assign_report', 'unassign_report']


def test_mastodon_reopens_a_closed_report(world):
    report = _report(world, REPORT_STATE_RESOLVED)
    response = _post(world, f'/api/v1/admin/reports/{report.id}/reopen')
    assert response.status_code == 200 and response.get_json()['action_taken'] is False
    assert _fresh(report).status == REPORT_STATE_NEW
    refused = _post(world, f'/api/v1/admin/reports/{report.id}/reopen')
    assert refused.status_code == 422 and 'open' in refused.get_json()['error']


def test_mastodon_assigns_to_the_person_asking_and_to_nobody(world):
    report = _report(world)
    entity = _post(world, f'/api/v1/admin/reports/{report.id}/assign_to_self').get_json()
    assert entity['assigned_account']['username'] == 'rastaff'
    assert _fresh(report).assigned_account_id == world.staffer.id
    entity = _post(world, f'/api/v1/admin/reports/{report.id}/unassign').get_json()
    assert entity['assigned_account'] is None and _fresh(report).assigned_account_id is None


def test_a_closed_report_is_assigned_too(world):
    report = _report(world, REPORT_STATE_RESOLVED)
    assert _post(world, f'/api/v1/admin/reports/{report.id}/assign_to_self').status_code == 200


def test_an_assignee_who_is_gone_is_named_as_nobody(world):
    report = _report(world)
    other = make_user(None, 'ragone', local=True)
    assign_report(report, world.staffer, other)
    other.deleted = True
    db.session.commit()
    entity = world.client.get(f'/api/v1/admin/reports/{report.id}',
                              headers={'Authorization': f'Bearer {world.token}'}).get_json()
    assert entity['assigned_account'] is None


def test_a_read_token_does_not_reopen_or_assign(world):
    report = _report(world, REPORT_STATE_RESOLVED)
    reader = tokens.issue_token(world.registered, world.staffer, 'read admin:read')[0]
    for change in ('reopen', 'assign_to_self', 'unassign'):
        assert _post(world, f'/api/v1/admin/reports/{report.id}/{change}', reader).status_code == 403
    assert _fresh(report).status == REPORT_STATE_RESOLVED


def test_another_domains_report_is_not_found(world):
    x = SiteDomain(domain='x.ra.example.test', scheme='https', federates=True)
    y = SiteDomain(domain='y.ra.example.test', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    yhomed = make_user(None, 'rayhomed', local=True)
    yhomed.site_domain_id = y.id
    db.session.commit()
    report = _report(world, REPORT_STATE_RESOLVED, suspect=yhomed)
    scoped = limit_role(_role('XOnly', 'administer all users'), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'raxadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, scoped)
    token = tokens.issue_token(world.registered, holder, ADMIN_SCOPES)[0]
    for change in ('reopen', 'assign_to_self'):
        assert _post(world, f'/api/v1/admin/reports/{report.id}/{change}', token).status_code == 404
    assert _fresh(report).status == REPORT_STATE_RESOLVED and _fresh(report).assigned_account_id is None


def _logged_in(app, user):
    """A client signed in as `user`, with a valid form token in `client.csrf`."""
    client = app.test_client()
    with app.test_request_context():
        g.pop('csrf_token', None)
        client.csrf = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['csrf_token'] = raw
    return client


def test_the_queue_takes_on_gives_up_and_reopens(world):
    admin = make_admin(make_user(None, 'raweb', local=True))
    admin.title = 'Webby'
    db.session.commit()
    client = _logged_in(world.app, admin)
    report = _report(world)
    page = client.get('/admin/reports')
    assert b'Take on' in page.data and b'Reopen' not in page.data
    client.post(f'/admin/report/{report.id}/assign', data={'csrf_token': client.csrf})
    assert _fresh(report).assigned_account_id == admin.id
    page = client.get('/admin/reports')
    assert b'Taken on by Webby' in page.data and b'Give up' in page.data
    client.post(f'/admin/report/{report.id}/unassign', data={'csrf_token': client.csrf})
    assert _fresh(report).assigned_account_id is None
    closed = _report(world, REPORT_STATE_RESOLVED)
    assert b'Reopen' in client.get('/admin/reports?status=resolved').data
    response = client.post(f'/admin/report/{closed.id}/reopen', data={'csrf_token': client.csrf})
    assert response.status_code == 302 and _fresh(closed).status == REPORT_STATE_NEW
    assert client.post(f'/admin/report/{closed.id}/reopen', data={'csrf_token': client.csrf}).status_code == 404
    assert client.post('/admin/report/999999/assign', data={'csrf_token': client.csrf}).status_code == 404


def test_the_queue_names_another_admin_who_took_it_on(world):
    admin = make_admin(make_user(None, 'raweb2', local=True))
    report = _report(world)
    assign_report(report, world.staffer, world.staffer)
    page = _logged_in(world.app, admin).get('/admin/reports')
    assert b'Taken on by rastaff' in page.data and b'Take on' in page.data


def test_the_migration_adds_and_removes_the_column(world):
    migration = load_revision('5b8e1c3a9d27_*.py')
    assert migration.down_revision == '402d1d231e40'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'assigned_account_id' not in {c['name'] for c in inspect(connection).get_columns('report')}
            migration.upgrade()
            assert 'assigned_account_id' in {c['name'] for c in inspect(connection).get_columns('report')}
        connection.commit()
    gone = _report(world)   # the assignment goes with the account; the report stays
    other = make_user(None, 'ramig', local=True)
    assign_report(gone, world.staffer, other)
    db.session.delete(db.session.get(User, other.id))
    db.session.commit()
    assert _fresh(gone).assigned_account_id is None
