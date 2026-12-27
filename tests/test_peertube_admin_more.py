"""More of PeerTube's administration: adding and editing a user, deleting a decided registration or a report, reopening
a report, and the server's blocked accounts, which are PieFed's bans.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.constants import REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import ModLog, Report, Role, RolePermission, User, UserRegistration
from app.oauth_server import admin_scopes, tokens
from app.utils import set_setting
from tests.factories import grant_role, make_admin, make_instance, make_user, make_user_registration

SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer who may handle users, bans and registrations, an unverified member, and tokens with the admin scopes.
    """
    staff = _role('Staff', 'administer all users', 'ban users', 'approve registrations')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('PeerTube admin', ['https://app.example/cb'], SCOPES, None)
    staffer = make_user(None, 'pmstaff', local=True)
    grant_role(staffer, staff)
    member = make_user(None, 'pmmember', local=True)
    member.verified = False
    db.session.commit()

    def headers(person, scope=SCOPES):
        return {'Authorization': f'Bearer {tokens.issue_token(registered, person, scope)[0]}'}

    return SimpleNamespace(staffer=staffer, member=member, headers=headers, admin=headers(staffer),
                           client=app.test_client(), registered=registered)


def _call(world, method, path, headers=None, **kwargs):
    return getattr(world.client, method)(path, headers=headers or world.admin, **kwargs)


def _fresh(model, row_id):
    """Read the row as a new request would; None when it has been deleted."""
    db.session.expire_all()
    return model.query.filter(model.id == row_id).populate_existing().first()


def test_a_user_is_added_as_the_add_user_page_adds_one(world):
    response = _call(world, 'post', '/api/v1/users', json={'username': 'pmnew', 'password': 'a-long-password',
                                                           'email': 'pmnew@example.test', 'role': 2,
                                                           'videoQuota': -1})
    assert response.status_code == 200, response.get_data(as_text=True)
    made = User.query.filter_by(user_name='pmnew').one()
    assert response.get_json() == {'user': {'id': made.id, 'account': {'id': made.id}}}
    assert made.check_password('a-long-password') and made.email == 'pmnew@example.test' and made.private_key
    assert made.verified is True   # finalize_user_setup ran, as on the page


@pytest.mark.parametrize('body, status', [
    ({'username': 'pmmember', 'password': 'a-long-password', 'email': 'x@example.test'}, 409),
    ({'username': 'pmother', 'password': 'short', 'email': 'y@example.test'}, 400),
    ({'username': 'pmrole', 'password': 'a-long-password', 'role': 0}, 403),
    ({'username': 'pmquota', 'password': 'a-long-password', 'videoQuota': 1000}, 400),
    ({'username': 5, 'password': 5}, 400),
])
def test_adding_a_user_is_refused_as_the_page_refuses(world, body, status):
    assert _call(world, 'post', '/api/v1/users', json=body).status_code == status
    assert User.query.filter(User.user_name.in_(('pmother', 'pmrole', 'pmquota'))).count() == 0


def test_adding_a_user_needs_the_users_page(world):
    nobody = make_user(None, 'pmnobody', local=True)
    body = {'username': 'pmx', 'password': 'a-long-password'}
    assert _call(world, 'post', '/api/v1/users', world.headers(nobody), json=body).status_code == 403
    assert _call(world, 'post', '/api/v1/users', world.headers(world.staffer, 'read admin:read'), json=body
                 ).status_code == 403


def test_adding_a_user_needs_this_domain(world, monkeypatch):
    from app.peertube import admin
    monkeypatch.setattr(admin, 'creatable_domains', lambda actor: [])
    assert _call(world, 'post', '/api/v1/users', json={'username': 'pmy', 'password': 'a-long-password'}
                 ).status_code == 403


def test_editing_marks_the_address_checked(world):
    path = f'/api/v1/users/{world.member.id}'
    assert _call(world, 'put', path, json={'emailVerified': True, 'role': 2, 'videoQuota': -1,
                                           'email': world.member.email}).status_code == 204
    assert _fresh(User, world.member.id).verified is True
    assert _call(world, 'put', path, json={'emailVerified': False}).status_code == 204
    assert _fresh(User, world.member.id).verified is False
    assert _call(world, 'put', path, json={}).status_code == 204



def test_editing_does_not_check_the_address_of_an_application_still_waiting(world):
    """Checking the address would set the account up as approved and skip the queue. Pixelfed's verify_email and the
    edit page refuse it too.
    """
    world.member.verified = False
    db.session.commit()
    make_user_registration(world.member, status=0)
    response = _call(world, 'put', f'/api/v1/users/{world.member.id}', json={'emailVerified': True})
    assert response.status_code == 409
    assert 'still waiting' in response.get_json()['detail']
    assert _fresh(User, world.member.id).verified is False

@pytest.mark.parametrize('body, status', [({'email': 'new@example.test'}, 400), ({'role': 0}, 403),
                                          ({'videoQuotaDaily': 5}, 400)])
def test_editing_what_the_edit_page_does_not_change_is_refused(world, body, status):
    assert _call(world, 'put', f'/api/v1/users/{world.member.id}', json=body).status_code == status


def test_only_an_admin_edits_an_admin(world):
    boss = make_admin(make_user(None, 'pmboss', local=True))
    assert _call(world, 'put', f'/api/v1/users/{boss.id}', json={'emailVerified': False}).status_code == 403
    assert _call(world, 'put', '/api/v1/users/999999', json={}).status_code == 404


def test_a_decided_registration_is_deleted_and_a_waiting_one_is_not(world):
    waiting = make_user_registration(make_user(None, 'pmwaiting', local=True), status=0)
    accepted = make_user_registration(make_user(None, 'pmaccepted', local=True), status=1)
    assert _call(world, 'delete', f'/api/v1/users/registrations/{waiting.id}').status_code == 409
    assert _call(world, 'delete', f'/api/v1/users/registrations/{accepted.id}').status_code == 204
    assert _fresh(UserRegistration, accepted.id) is None and _fresh(UserRegistration, waiting.id) is not None
    assert _call(world, 'delete', '/api/v1/users/registrations/999999').status_code == 404
    narrow = _role('NoApprovals', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world.staffer, narrow)
    assert _call(world, 'delete', f'/api/v1/users/registrations/{waiting.id}').status_code == 403


def _report(world, status=REPORT_STATE_NEW):
    report = Report(reasons='x', type=REPORT_TYPE_USER, reporter_id=world.staffer.id,
                    suspect_user_id=world.member.id, status=status)
    db.session.add(report)
    db.session.commit()
    return report


def test_a_report_is_reopened_and_deleted(world):
    closed = _report(world, REPORT_STATE_RESOLVED)
    assert _call(world, 'put', f'/api/v1/abuses/{closed.id}', json={'state': 1}).status_code == 204
    assert _fresh(Report, closed.id).status == REPORT_STATE_NEW
    assert _call(world, 'delete', f'/api/v1/abuses/{closed.id}').status_code == 204
    assert _fresh(Report, closed.id) is None and ModLog.query.filter_by(action='delete_report').count() == 1
    assert _call(world, 'delete', f'/api/v1/abuses/{closed.id}').status_code == 404
    narrow = _role('BansOnly', 'ban users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world.staffer, narrow)
    assert _call(world, 'delete', f'/api/v1/abuses/{_report(world).id}').status_code == 403


def test_an_account_is_blocked_listed_and_unblocked(world):
    remote = make_user(make_instance('far.example.test'), 'pmfar')
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': 'pmmember'}
                 ).status_code == 204
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': 'pmfar@far.example.test'}
                 ).status_code == 204
    assert _fresh(User, world.member.id).banned and _fresh(User, remote.id).banned
    listed = _call(world, 'get', '/api/v1/server/blocklist/accounts?count=50').get_json()
    names = {row['blockedAccount']['name'] for row in listed['data']}
    assert {'pmmember', 'pmfar'} <= names
    assert _call(world, 'get', '/api/v1/server/blocklist/accounts?search=pmfar&sort=createdAt').get_json()['total'] == 1
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': 'pmmember'}
                 ).status_code == 409
    assert _call(world, 'delete', '/api/v1/server/blocklist/accounts/pmmember').status_code == 204
    assert not _fresh(User, world.member.id).banned
    assert _call(world, 'delete', '/api/v1/server/blocklist/accounts/pmmember').status_code == 404


@pytest.mark.parametrize('name', ['', 'nobody', 'nobody@far.example.test', 'x' * 300, '@'])
def test_an_account_named_by_nobody_is_not_found(world, name):
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': name}).status_code == 404


def test_blocking_follows_the_ban_rules(world):
    boss = make_admin(make_user(None, 'pmboss2', local=True))
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': 'pmboss2'}
                 ).status_code == 400
    boss.banned = True
    db.session.commit()
    assert _call(world, 'delete', '/api/v1/server/blocklist/accounts/pmboss2').status_code == 403
    narrow = _role('UsersOnly', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world.staffer, narrow)
    assert _call(world, 'get', '/api/v1/server/blocklist/accounts').status_code == 403
    assert _call(world, 'post', '/api/v1/server/blocklist/accounts', json={'accountName': 'pmmember'}
                 ).status_code == 403
    assert _call(world, 'delete', '/api/v1/server/blocklist/accounts/pmmember').status_code == 403


def test_the_web_queue_deletes_a_report(world, app):
    from flask import g, session
    from flask_wtf.csrf import generate_csrf
    admin = make_admin(make_user(None, 'pmweb', local=True))
    report = _report(world)
    client = app.test_client()
    with app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin.id)
        sess['_fresh'] = True
        sess['csrf_token'] = raw
    assert b'Take this report out of the queue' in client.get('/admin/reports').data
    assert client.post(f'/admin/report/{report.id}/delete', data={'csrf_token': token}).status_code == 302
    assert _fresh(Report, report.id) is None
