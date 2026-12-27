"""PeerTube's administration where PieFed's admin pages do the same (app.peertube.admin): users, registration requests,
reports and the server blocklist. Each needs its web page's permission on the row acted on, and a token holding the
admin scopes.
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import BannedInstances, ModLog, Report, Role, RolePermission, RolePermissionDomain, SiteDomain, User, \
    UserRegistration
from app.oauth_server import admin_scopes, tokens
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, make_user, make_user_registration
from tests.peertube_world import token_for

EVERYTHING = ('administer all users', 'ban users', 'approve registrations', 'change instance settings')
SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer whose role holds EVERYTHING, a member with no role, and tokens for them with the admin scopes."""
    staff = _role('Staff', *EVERYTHING)
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('PeerTube admin', ['https://app.example/cb'], SCOPES, None)
    staffer = make_user(None, 'ptstaffer', local=True)
    grant_role(staffer, staff)
    member = make_user(None, 'ptmember', local=True)
    member.email = 'ptmember@example.test'
    db.session.commit()

    def headers(person, scope=SCOPES):
        return {'Authorization': f'Bearer {tokens.issue_token(registered, person, scope)[0]}'}

    return {'staff': staff, 'staffer': staffer, 'member': member, 'headers': headers,
            'admin': headers(staffer), 'client': app.test_client()}


def _call(world, method, path, headers=None, **kwargs):
    return getattr(world['client'], method)(path, headers=headers or world['admin'], **kwargs)


def _narrow(world, *permissions):
    """Replace the staffer's admin role with one holding only these permissions."""
    role = _role('Narrow', *permissions)
    set_setting(admin_scopes.SETTING, role.id)
    grant_role(world['staffer'], role)


@pytest.mark.parametrize('path', ['/api/v1/users', '/api/v1/users/registrations', '/api/v1/abuses',
                                  '/api/v1/server/blocklist/servers'])
def test_the_local_clients_token_never_reaches_administration(world, path):
    """PeerTube's own password grant asks for no scope, so its token holds no admin scope."""
    response = _call(world, 'get', path, token_for(world['staffer']))
    assert response.status_code == 403 and response.mimetype == 'application/problem+json'


@pytest.mark.parametrize('path', ['/api/v1/users', '/api/v1/users/registrations', '/api/v1/abuses',
                                  '/api/v1/server/blocklist/servers'])
def test_someone_outside_the_role_is_refused(world, path):
    assert _call(world, 'get', path, world['headers'](world['member'])).status_code == 403


def test_what_the_role_does_not_hold_is_refused(world):
    """The role holds 'change instance settings' but not 'remove and restore content', which the blacklist needs."""
    assert _call(world, 'get', '/api/v1/server/blocklist/subscriptions').get_json() == {'total': 0, 'data': []}
    assert _call(world, 'get', '/api/v1/videos/blacklist').status_code == 403


def test_the_users_are_the_users_pages(world):
    body = _call(world, 'get', '/api/v1/users?count=100').get_json()
    names = [user['username'] for user in body['data']]
    assert 'ptmember' in names and 'ptstaffer' in names and body['total'] >= 2
    member = next(user for user in body['data'] if user['username'] == 'ptmember')
    assert member['email'] == 'ptmember@example.test' and member['blocked'] is False
    assert [user['username'] for user in _call(world, 'get', '/api/v1/users?search=ptmem').get_json()['data']] == \
        ['ptmember']
    world['member'].banned = True
    db.session.commit()
    blocked = _call(world, 'get', '/api/v1/users?blocked=true').get_json()['data']
    assert 'ptmember' in [user['username'] for user in blocked] and all(user['blocked'] for user in blocked)
    assert 'ptmember' not in [user['username'] for user in
                              _call(world, 'get', '/api/v1/users?blocked=false&count=100').get_json()['data']]
    by_name = [user['username'] for user in _call(world, 'get', '/api/v1/users?sort=username&count=100'
                                                   ).get_json()['data']]
    assert by_name == sorted(by_name)
    assert _call(world, 'get', '/api/v1/users?count=101').status_code == 400


def test_one_user(world):
    body = _call(world, 'get', f"/api/v1/users/{world['member'].id}").get_json()
    assert body['id'] == world['member'].id and body['email'] == 'ptmember@example.test'
    assert _call(world, 'get', '/api/v1/users/2147483000').status_code == 404


def test_blocking_is_the_profiles_ban_and_unblocking_its_unban(world):
    assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/block", json={'reason': 'spam'}
                 ).status_code == 204
    db.session.expire_all()
    assert db.session.get(User, world['member'].id).banned is True
    assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/unblock").status_code == 204
    db.session.expire_all()
    assert db.session.get(User, world['member'].id).banned is False
    assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/unblock").status_code == 204   # already


def test_blocking_follows_the_ban_pages_refusals(world):
    assert _call(world, 'post', f"/api/v1/users/{world['staffer'].id}/block").status_code == 400
    with patch('app.peertube.admin.ban_refusal', return_value='forbidden'):
        assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/block").status_code == 403
    with patch('app.peertube.admin.shared_user.ban_user', side_effect=Exception('No')):
        assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/block").status_code == 400
    with patch('app.peertube.admin.unban_refusal', return_value='forbidden'):
        assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/unblock").status_code == 403
    with patch('app.peertube.admin.unban_refusal', return_value='cannot_unban_self'):
        assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/unblock").status_code == 400


def test_blocking_needs_ban_users(world):
    _narrow(world, 'administer all users')
    assert _call(world, 'post', f"/api/v1/users/{world['member'].id}/block").status_code == 403
    assert _call(world, 'get', f"/api/v1/users/{world['member'].id}").status_code == 200


def test_deleting_is_the_users_pages_delete(world):
    with patch('app.peertube.admin.delete_user_account') as deleted:
        assert _call(world, 'delete', f"/api/v1/users/{world['member'].id}").status_code == 204
        assert deleted.call_args.args[0].id == world['member'].id
        assert _call(world, 'delete', '/api/v1/users/1').status_code in (403, 404)
        assert deleted.call_count == 1


def test_a_domain_scoped_admin_sees_their_domain_alone(world):
    x = SiteDomain(domain='x.pt.example.test', scheme='https', federates=True)
    y = SiteDomain(domain='y.pt.example.test', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    homed = {}
    for tag, domain in (('x', x), ('y', y)):
        person = make_user(None, f'pt{tag}homed', local=True)
        person.site_domain_id = domain.id
        db.session.commit()
        make_user_registration(person, status=0)
        db.session.add(Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=world['member'].id,
                              suspect_user_id=person.id, status=REPORT_STATE_NEW))
        homed[tag] = person
    role = _role('XScoped', *EVERYTHING)
    for row in RolePermission.query.filter_by(role_id=role.id):
        row.all_domains = False
        row.domains = [RolePermissionDomain(role_id=role.id, permission=row.permission, site_domain_id=x.id)]
    db.session.commit()
    set_setting(admin_scopes.SETTING, role.id)
    holder = make_user(None, 'ptxadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, role)
    headers = world['headers'](holder)
    names = [user['username'] for user in _call(world, 'get', '/api/v1/users?count=100', headers).get_json()['data']]
    assert 'ptxhomed' in names and 'ptyhomed' not in names
    assert _call(world, 'get', f"/api/v1/users/{homed['y'].id}", headers).status_code == 404
    applied = [row['username'] for row in _call(world, 'get', '/api/v1/users/registrations', headers
                                                ).get_json()['data']]
    assert applied == ['ptxhomed']
    y_application = UserRegistration.query.filter_by(user_id=homed['y'].id).one()
    assert _call(world, 'post', f'/api/v1/users/registrations/{y_application.id}/reject', headers).status_code == 404
    flagged = [row['flaggedAccount']['name'] for row in _call(world, 'get', '/api/v1/abuses', headers
                                                               ).get_json()['data']]
    assert flagged == ['ptxhomed']
    assert _call(world, 'get', '/api/v1/server/blocklist/servers', headers).status_code == 403   # instance-wide


def test_registrations_are_the_queues(world):
    waiting = make_user(None, 'ptwaiting', local=True)
    unwanted = make_user(None, 'ptunwanted', local=True)
    first = make_user_registration(waiting, answer='I make videos', status=0)
    second = make_user_registration(unwanted, status=0)
    unwanted_id = unwanted.id
    body = _call(world, 'get', '/api/v1/users/registrations').get_json()
    assert body['total'] == 2
    entry = next(row for row in body['data'] if row['username'] == 'ptwaiting')
    assert entry['registrationReason'] == 'I make videos' and entry['state'] == {'id': 1, 'label': 'Pending'}
    assert entry['user'] is None
    assert [row['username'] for row in _call(world, 'get', '/api/v1/users/registrations?search=unwan'
                                             ).get_json()['data']] == ['ptunwanted']
    oldest = _call(world, 'get', '/api/v1/users/registrations?sort=createdAt').get_json()['data']
    assert oldest[0]['id'] == first.id
    with patch('app.shared.registration.finalize_user_setup'), \
            patch('app.shared.registration.send_registration_approved_email'):
        assert _call(world, 'post', f'/api/v1/users/registrations/{first.id}/accept',
                     json={'moderationResponse': 'welcome'}).status_code == 204
    assert db.session.get(UserRegistration, first.id).status == 1
    assert ModLog.query.filter_by(action='approve_registration').count() == 1
    accepted = _call(world, 'get', '/api/v1/users/registrations').get_json()['data']
    assert next(row for row in accepted if row['id'] == first.id)['state']['id'] == 3
    assert _call(world, 'post', f'/api/v1/users/registrations/{first.id}/accept').status_code == 400
    assert _call(world, 'post', f'/api/v1/users/registrations/{second.id}/reject').status_code == 204
    db.session.expire_all()
    assert db.session.get(User, unwanted_id) is None
    assert _call(world, 'post', '/api/v1/users/registrations/2147483000/accept').status_code == 404
    assert _call(world, 'delete', f'/api/v1/users/registrations/{first.id}').status_code == 204   # decided: forgotten


def test_registrations_need_approve_registrations(world):
    _narrow(world, 'administer all users')
    applicant = make_user(None, 'ptstill', local=True)
    application = make_user_registration(applicant, status=0)
    assert _call(world, 'get', '/api/v1/users/registrations').status_code == 403
    assert _call(world, 'post', f'/api/v1/users/registrations/{application.id}/accept').status_code == 403


def _report(world, status=REPORT_STATE_NEW):
    report = Report(reasons='Spam', description='selling', type=REPORT_TYPE_USER, reporter_id=world['staffer'].id,
                    suspect_user_id=world['member'].id, status=status)
    db.session.add(report)
    db.session.commit()
    return report


def test_the_abuses_are_the_queues(world):
    open_one, resolved, ignored = _report(world), _report(world, REPORT_STATE_RESOLVED), \
        _report(world, REPORT_STATE_DISCARDED)
    every = _call(world, 'get', '/api/v1/abuses').get_json()
    assert {row['id'] for row in every['data']} == {open_one.id, resolved.id, ignored.id}
    pending = _call(world, 'get', '/api/v1/abuses?state=1').get_json()['data']
    assert [row['id'] for row in pending] == [open_one.id]
    assert pending[0]['reason'] == 'selling' and pending[0]['flaggedAccount']['name'] == 'ptmember'
    assert pending[0]['reporterAccount']['name'] == 'ptstaffer' and pending[0]['state']['id'] == 1
    assert [row['id'] for row in _call(world, 'get', '/api/v1/abuses?state=2').get_json()['data']] == [ignored.id]
    assert [row['id'] for row in _call(world, 'get', '/api/v1/abuses?state=3').get_json()['data']] == [resolved.id]
    assert [row['id'] for row in _call(world, 'get', f'/api/v1/abuses?id={resolved.id}').get_json()['data']] == \
        [resolved.id]
    nobody = Report(reasons='x', type=REPORT_TYPE_USER, status=REPORT_STATE_NEW)
    db.session.add(nobody)
    db.session.commit()
    row = next(row for row in _call(world, 'get', f'/api/v1/abuses?id={nobody.id}').get_json()['data'])
    assert row['reporterAccount'] is None and row['flaggedAccount'] is None


def test_accepting_resolves_and_rejecting_ignores(world):
    accepted, rejected = _report(world), _report(world)
    assert _call(world, 'put', f'/api/v1/abuses/{accepted.id}', json={'state': 3, 'moderationComment': 'done'}
                 ).status_code == 204
    assert _call(world, 'put', f'/api/v1/abuses/{rejected.id}', json={'state': 2}).status_code == 204
    db.session.expire_all()
    assert db.session.get(Report, accepted.id).status == REPORT_STATE_RESOLVED
    assert db.session.get(Report, rejected.id).status == REPORT_STATE_DISCARDED
    assert _call(world, 'put', f'/api/v1/abuses/{accepted.id}', json={'state': 2}).status_code == 400   # closed
    still_open = _report(world)
    assert _call(world, 'put', f'/api/v1/abuses/{still_open.id}', json={'state': 1}).status_code == 400
    assert _call(world, 'put', '/api/v1/abuses/999999', json={'state': 3}).status_code == 404


def test_abuses_need_administer_all_users(world):
    report = _report(world)
    _narrow(world, 'change instance settings')
    assert _call(world, 'get', '/api/v1/abuses').status_code == 403
    assert _call(world, 'put', f'/api/v1/abuses/{report.id}', json={'state': 3}).status_code == 403
    assert _call(world, 'get', '/api/v1/users').status_code == 403
    assert _call(world, 'get', f"/api/v1/users/{world['member'].id}").status_code == 403


def test_the_server_blocklist_is_the_federation_pages(world):
    assert _call(world, 'post', '/api/v1/server/blocklist/servers', json={'host': 'Bad.Example.Test'}
                 ).status_code == 204
    row = BannedInstances.query.one()
    assert row.domain == 'bad.example.test' and ModLog.query.filter_by(action='defederate').count() == 1
    assert _call(world, 'post', '/api/v1/server/blocklist/servers', json={'host': 'bad.example.test'}
                 ).status_code == 409
    assert _call(world, 'post', '/api/v1/server/blocklist/servers', json={'host': ''}).status_code == 400
    assert _call(world, 'post', '/api/v1/server/blocklist/servers', json={'host': 'test.piefed.local'}
                 ).status_code == 400
    db.session.add(BannedInstances(domain='older.example.test', initiator='nobody-here'))
    db.session.commit()
    body = _call(world, 'get', '/api/v1/server/blocklist/servers').get_json()
    assert [entry['blockedServer']['host'] for entry in body['data']] == ['older.example.test', 'bad.example.test']
    assert body['data'][1]['byAccount']['name'] == 'ptstaffer' and body['data'][0]['byAccount']['id'] == 1
    assert [entry['blockedServer']['host'] for entry in _call(
        world, 'get', '/api/v1/server/blocklist/servers?sort=createdAt&search=bad').get_json()['data']] == \
        ['bad.example.test']
    assert _call(world, 'delete', '/api/v1/server/blocklist/servers/bad.example.test').status_code == 204
    assert ModLog.query.filter_by(action='undo_defederate').count() == 1
    assert _call(world, 'delete', '/api/v1/server/blocklist/servers/bad.example.test').status_code == 404


def test_the_server_blocklist_needs_change_instance_settings(world):
    _narrow(world, 'administer all users')
    assert _call(world, 'get', '/api/v1/server/blocklist/servers').status_code == 403
    assert _call(world, 'post', '/api/v1/server/blocklist/servers', json={'host': 'a.example.test'}).status_code == 403
    assert _call(world, 'delete', '/api/v1/server/blocklist/servers/a.example.test').status_code == 403


def test_unknown_users_are_not_found_for_every_write(world):
    assert _call(world, 'delete', '/api/v1/users/2147483000').status_code == 404
    assert _call(world, 'post', '/api/v1/users/2147483000/unblock').status_code == 404
    assert _call(world, 'post', '/api/v1/users/2147483000/block').status_code == 404


def _hidden_reporter(world):
    """A report filed by an account homed on a domain that does not federate. The reporter is hidden here, as on the
    web, though the report itself stays in the queue.
    """
    closed = SiteDomain(domain='closed.pt.example.test', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    reporter = make_user(None, 'pthiddenreporter', local=True)
    reporter.site_domain_id = closed.id
    db.session.commit()
    report = Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=reporter.id,
                    suspect_user_id=world['member'].id, status=REPORT_STATE_NEW)
    db.session.add(report)
    db.session.commit()
    return report


def test_a_hidden_reporter_is_not_named_but_the_report_is_listed(world):
    report = _hidden_reporter(world)
    [row] = _call(world, 'get', '/api/v1/abuses').get_json()['data']
    assert row['id'] == report.id and row['reporterAccount'] is None
    assert row['flaggedAccount']['name'] == 'ptmember'
    assert _call(world, 'put', f'/api/v1/abuses/{report.id}', json={'state': 3}).status_code == 204
