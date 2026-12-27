"""The admin report queue's writes keep the hierarchy, and a deleted report is kept.

- Nobody resolves, ignores, reopens, takes on or deletes a report about themselves, nor one about an account they may
  not act on (app/permissions.py's may_act_on_user with 'administer all users'), in the web queue or the Mastodon,
  PeerTube and Pixelfed APIs.
- Deleting a report only marks it deleted (`report.deleted_at`, `deleted_by`): every list and count
  leaves it out, and an instance-wide 'administer all users' holder still finds it (the queue's Deleted filter).
  Only such a holder deletes one.
"""
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g, session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import inspect

from app import db
from app.constants import REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import Report, Role, RolePermission, SiteDomain
from app.oauth_server import admin_scopes, tokens
from app.shared import report as shared_report
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_admin, make_user
from tests.schema_history import load_revision

SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer holding only 'administer all users', an admin above them, a member and a reporter. `headers(person)`
    gives a bearer token with every admin scope."""
    staff = _role('Staff', 'administer all users')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], SCOPES, None)
    staffer = make_user(None, 'rsstaff', local=True)
    grant_role(staffer, staff)
    boss = make_admin(make_user(None, 'rsboss', local=True))
    member = make_user(None, 'rsmember', local=True)
    reporter = make_user(None, 'rsreporter', local=True)

    def headers(person):
        return {'Authorization': f'Bearer {tokens.issue_token(registered, person, SCOPES)[0]}'}

    return SimpleNamespace(staffer=staffer, boss=boss, member=member, reporter=reporter, headers=headers, app=app,
                           client=app.test_client())


def _report(world, about, status=REPORT_STATE_NEW):
    report = Report(reasons='Spam', description='evidence', type=REPORT_TYPE_USER, reporter_id=world.reporter.id,
                    suspect_user_id=about.id, status=status)
    db.session.add(report)
    db.session.commit()
    return report


def _status(report_id):
    """The report's row, reread, deleted ones included."""
    db.session.expire_all()
    row = db.session.execute(db.select(Report).execution_options(include_deleted_reports=True)
                             .where(Report.id == report_id)).scalar_one_or_none()
    return row


def test_the_rule_refuses_oneself_and_those_above(world):
    assert shared_report.admin_refusal(world.staffer, _report(world, world.staffer)) is not None
    assert shared_report.admin_refusal(world.staffer, _report(world, world.boss)) is not None
    assert shared_report.admin_refusal(world.staffer, _report(world, world.member)) is None
    community_report = Report(reasons='x', type=3, reporter_id=world.reporter.id, status=REPORT_STATE_NEW)
    db.session.add(community_report)
    db.session.commit()
    assert shared_report.admin_refusal(world.staffer, community_report) is None


@pytest.mark.parametrize('change', ['resolve', 'reopen', 'assign_to_self'])
def test_mastodon_refuses_a_report_about_oneself_or_above(world, change):
    status = REPORT_STATE_RESOLVED if change == 'reopen' else REPORT_STATE_NEW
    for about in (world.staffer, world.boss):
        report = _report(world, about, status)
        response = world.client.post(f'/api/v1/admin/reports/{report.id}/{change}',
                                     headers=world.headers(world.staffer))
        assert response.status_code == 403
        assert _status(report.id).status == status and _status(report.id).assigned_account_id is None


def test_peertube_refuses_deleting_a_report_about_oneself(world):
    report = _report(world, world.staffer)
    assert world.client.delete(f'/api/v1/abuses/{report.id}', headers=world.headers(world.staffer)).status_code == 403
    assert _status(report.id).deleted_at is None


def test_peertube_refuses_deleting_a_report_about_a_higher_role(world):
    report = _report(world, world.boss)
    assert world.client.delete(f'/api/v1/abuses/{report.id}', headers=world.headers(world.staffer)).status_code == 403


def test_peertube_refuses_resolving_a_report_about_oneself(world):
    report = _report(world, world.staffer)
    response = world.client.put(f'/api/v1/abuses/{report.id}', json={'state': 3},
                                headers=world.headers(world.staffer))
    assert response.status_code == 403 and _status(report.id).status == REPORT_STATE_NEW


def test_a_scoped_moderator_may_not_delete(world):
    x = SiteDomain(domain='x.rs.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    scoped = limit_role(_role('XOnly', 'administer all users'), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'rsxadmin', local=True)
    holder.site_domain_id = x.id
    homed = make_user(None, 'rsxhomed', local=True)
    homed.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, scoped)
    report = _report(world, homed)
    assert world.client.delete(f'/api/v1/abuses/{report.id}', headers=world.headers(holder)).status_code == 403
    assert _status(report.id).deleted_at is None


def test_the_instance_wide_admin_deletes_and_the_evidence_survives(world):
    report = _report(world, world.member)
    assert world.client.delete(f'/api/v1/abuses/{report.id}', headers=world.headers(world.staffer)).status_code == 204
    kept = _status(report.id)
    assert kept is not None and kept.description == 'evidence'
    assert kept.deleted_at is not None and kept.deleted_by == world.staffer.id
    db.session.expire_all()
    report_id = report.id
    db.session.expire_all()
    assert Report.query.filter(Report.id == report_id).populate_existing().first() is None   # every read leaves it out
    assert Report.query.filter(Report.id == report_id).count() == 0
    listed = world.client.get('/api/v1/abuses?count=100', headers=world.headers(world.staffer)).get_json()
    assert report_id not in {row['id'] for row in listed['data']}
    assert world.client.delete(f'/api/v1/abuses/{report_id}', headers=world.headers(world.staffer)).status_code == 404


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


@pytest.mark.parametrize('action', ['resolve', 'ignore', 'assign', 'delete'])
def test_the_web_queue_refuses_a_report_about_oneself(world, action):
    report = _report(world, world.staffer)
    client = _logged_in(world.app, world.staffer)
    client.post(f'/admin/report/{report.id}/{action}', data={'csrf_token': client.csrf})
    kept = _status(report.id)
    assert kept.status == REPORT_STATE_NEW and kept.assigned_account_id is None and kept.deleted_at is None


def test_the_web_queue_refuses_a_report_about_an_admin(world):
    report = _report(world, world.boss)
    client = _logged_in(world.app, world.staffer)
    client.post(f'/admin/report/{report.id}/resolve', data={'csrf_token': client.csrf})
    assert _status(report.id).status == REPORT_STATE_NEW


def test_the_web_queue_reopen_refuses_oneself(world):
    report = _report(world, world.staffer, REPORT_STATE_RESOLVED)
    client = _logged_in(world.app, world.staffer)
    client.post(f'/admin/report/{report.id}/reopen', data={'csrf_token': client.csrf})
    assert _status(report.id).status == REPORT_STATE_RESOLVED


def test_the_instance_wide_admin_finds_deleted_reports_in_the_queue(world):
    report = _report(world, world.member)
    shared_report.delete_report(report, world.boss)
    client = _logged_in(world.app, world.boss)
    assert b'evidence' not in client.get('/admin/reports').data
    assert b'evidence' in client.get('/admin/reports?status=deleted').data
    x = SiteDomain(domain='x2.rs.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    scoped = make_user(None, 'rsscopedweb', local=True)
    grant_role(scoped, limit_role(_role('XWeb', 'administer all users'), x))
    g.pop('_login_user', None)
    assert b'evidence' not in _logged_in(world.app, scoped).get('/admin/reports?status=deleted').data


def test_the_migration_adds_and_removes_the_deleted_state(world):
    migration = load_revision('*_report_soft_delete.py')
    db.session.commit()
    db.session.close()
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'deleted_at' not in {c['name'] for c in inspect(connection).get_columns('report')}
            migration.upgrade()
            assert {'deleted_at', 'deleted_by'} <= {c['name'] for c in inspect(connection).get_columns('report')}
        connection.commit()


def test_pixelfeds_ignore_refuses_a_report_about_oneself(world):
    report = _report(world, world.staffer)
    response = world.client.post('/api/admin/mod-reports/handle', json={'action': 'ignore', 'id': report.id},
                                 headers=world.headers(world.staffer))
    assert response.status_code == 403 and _status(report.id).status == REPORT_STATE_NEW


def test_an_action_does_not_close_a_report_about_oneself(world):
    report = _report(world, world.staffer)
    response = world.client.post(f'/api/v1/admin/accounts/{world.member.id}/action',
                                 json={'type': 'none', 'report_id': str(report.id)},
                                 headers=world.headers(world.staffer))
    assert response.status_code == 200 and _status(report.id).status == REPORT_STATE_NEW


def test_the_web_queue_refuses_deleting_to_a_scoped_holder(world):
    x = SiteDomain(domain='x3.rs.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    scoped = make_user(None, 'rsscopeddel', local=True)
    scoped.site_domain_id = x.id
    homed = make_user(None, 'rsscopedhomed', local=True)
    homed.site_domain_id = x.id
    db.session.commit()
    grant_role(scoped, limit_role(_role('XDel', 'administer all users'), x))
    report = _report(world, homed)
    client = _logged_in(world.app, scoped)
    assert client.post(f'/admin/report/{report.id}/delete', data={'csrf_token': client.csrf}).status_code == 403
    assert _status(report.id).deleted_at is None
