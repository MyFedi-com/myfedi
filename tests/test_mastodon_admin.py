"""Mastodon's admin API (app.mastodon.admin): each endpoint is mapped onto the admin page that does the same, with that
page's permission on the row acted on. Only a token holding Mastodon's admin scopes reaches it, and no further than the
role they map to (app.oauth_server.admin_scopes).
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_POST, \
    REPORT_TYPE_REPLY, REPORT_TYPE_USER
from app.mastodon import ids
from app.models import AllowedInstances, BannedInstances, DefederationSubscription, ModLog, Report, Role, RolePermission, RolePermissionDomain, \
    SiteDomain, User, UserRegistration
from app.oauth_server import admin_scopes, tokens
from app.shared import admin as shared_admin
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_admin, make_community, make_instance, make_post, make_post_reply, \
    make_user, make_user_registration

ADMIN_SCOPES = 'read write admin:read admin:write'
EVERYTHING = ('administer all users', 'ban users', 'approve registrations', 'change instance settings',
              'view user details')
ADMIN_ACCOUNT_FIELDS = {'account', 'approved', 'confirmed', 'created_at', 'disabled', 'email', 'id', 'ips', 'locale',
                        'role', 'sensitized', 'silenced', 'suspended', 'username'}
ADMIN_REPORT_FIELDS = {'account', 'action_taken', 'category', 'comment', 'created_at', 'forwarded', 'id', 'rules',
                       'statuses', 'target_account', 'updated_at'}
DOMAIN_BLOCK_FIELDS = {'created_at', 'digest', 'domain', 'id', 'obfuscate', 'reject_media', 'reject_reports',
                       'severity'}


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staff member holding the role the admin scopes map to, with an admin token; a plain person; and a member to act
    on. `token(person, scope)` issues another token.
    """
    staff = _role('Staff', *EVERYTHING)
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'staffer', local=True)
    grant_role(staffer, staff)
    nobody = make_user(None, 'plainperson', local=True)
    member = make_user(None, 'member', local=True)
    member.email = 'member@example.test'
    member.ip_address = '192.0.2.7'
    db.session.commit()

    def token(person, scope=ADMIN_SCOPES):
        return tokens.issue_token(registered, person, scope)[0]

    return {'staff': staff, 'staffer': staffer, 'nobody': nobody, 'member': member, 'token': token,
            'admin_token': token(staffer), 'client': app.test_client()}


def _call(world, method, path, token=None, **kwargs):
    headers = {'Authorization': f"Bearer {token or world['admin_token']}"}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _get(world, path, token=None):
    return _call(world, 'get', path, token)


def _post(world, path, body=None, token=None):
    return _call(world, 'post', path, token, json=body or {})


@pytest.mark.parametrize('path', ['/api/v1/admin/accounts', '/api/v2/admin/accounts', '/api/v1/admin/reports',
                                  '/api/v1/admin/domain_blocks', '/api/v1/admin/domain_allows',
                                  '/api/v1/admin/ip_blocks'])
def test_a_token_without_the_admin_scopes_is_refused(world, path):
    response = _get(world, path, world['token'](world['staffer'], 'read write'))
    assert response.status_code == 403


@pytest.mark.parametrize('path', ['/api/v1/admin/accounts', '/api/v1/admin/reports', '/api/v1/admin/domain_blocks',
                                  '/api/v1/admin/ip_blocks'])
def test_a_person_outside_the_role_is_refused_whatever_the_token_says(world, path):
    assert _get(world, path, world['token'](world['nobody'])).status_code == 403


def test_the_role_reaches_only_its_own_permissions(world):
    """The role decides: one without 'change instance settings' reaches no domain block, even for a person who holds
    it elsewhere."""
    narrow = _role('Narrow', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    assert _get(world, '/api/v1/admin/accounts').status_code == 200
    assert _get(world, '/api/v1/admin/domain_blocks').status_code == 403
    assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action", {'type': 'suspend'}).status_code == 403


def test_a_read_token_does_not_write(world):
    read_only = world['token'](world['staffer'], 'read admin:read')
    assert _post(world, '/api/v1/admin/domain_blocks', {'domain': 'bad.example.test'}, read_only).status_code == 403
    assert BannedInstances.query.count() == 0


def test_the_accounts_are_the_users_pages(world):
    response = _get(world, '/api/v1/admin/accounts')
    assert response.status_code == 200
    body = response.get_json()
    names = [entry['username'] for entry in body]
    assert 'member' in names and 'staffer' in names
    assert names == sorted(names, key=lambda name: -User.query.filter_by(user_name=name).one().id)
    assert all(ADMIN_ACCOUNT_FIELDS <= set(entry) for entry in body)
    assert 'rel="next"' in response.headers['Link']


def test_the_accounts_filter_and_page(world):
    world['member'].banned = True
    db.session.commit()
    suspended = _get(world, '/api/v1/admin/accounts?suspended=true').get_json()
    assert 'member' in [entry['username'] for entry in suspended] and all(entry['suspended'] for entry in suspended)
    assert 'staffer' not in [entry['username'] for entry in suspended]
    assert [entry['id'] for entry in _get(world, '/api/v2/admin/accounts?status=suspended').get_json()] == \
        [entry['id'] for entry in suspended]
    assert _get(world, '/api/v2/admin/accounts?status=silenced').get_json() == []
    assert _get(world, '/api/v1/admin/accounts?disabled=true').get_json() == []
    assert [entry['username'] for entry in _get(world, '/api/v1/admin/accounts?username=membe').get_json()] == \
        ['member']
    assert [entry['username'] for entry in _get(world, '/api/v1/admin/accounts?email=member@').get_json()] == \
        ['member']
    staff = [entry['username'] for entry in _get(world, '/api/v2/admin/accounts?permissions=staff').get_json()]
    assert 'staffer' in staff and 'member' not in staff
    one = _get(world, '/api/v1/admin/accounts?limit=1').get_json()
    assert len(one) == 1
    older = _get(world, f"/api/v1/admin/accounts?limit=1&max_id={one[0]['id']}").get_json()
    assert int(older[0]['id']) < int(one[0]['id'])
    newer = _get(world, f"/api/v1/admin/accounts?limit=1&min_id={older[0]['id']}").get_json()
    assert newer[0]['id'] == one[0]['id']
    assert len(_get(world, '/api/v1/admin/accounts?limit=9999').get_json()) <= 200
    assert _get(world, '/api/v1/admin/accounts?remote=true').get_json() == [] or all(
        entry['domain'] for entry in _get(world, '/api/v1/admin/accounts?remote=true').get_json())


def test_pending_accounts_are_those_whose_application_waits(world):
    applicant = make_user(None, 'applicant', local=True)
    make_user_registration(applicant, answer='let me in', status=0)
    pending = _get(world, '/api/v2/admin/accounts?status=pending').get_json()
    assert [entry['username'] for entry in pending] == ['applicant']
    assert pending[0]['approved'] is False and pending[0]['invite_request'] == 'let me in'
    active = [entry['username'] for entry in _get(world, '/api/v1/admin/accounts?active=true').get_json()]
    assert 'applicant' not in active and 'member' in active


def test_one_account_and_who_sees_its_address(world):
    body = _get(world, f"/api/v1/admin/accounts/{world['member'].id}").get_json()
    assert body['username'] == 'member' and body['email'] == 'member@example.test'
    assert body['ip'] == '192.0.2.7' and body['ips'][0]['ip'] == '192.0.2.7'
    assert body['account']['id'] == str(world['member'].id) and body['role']['id'] == '-99'
    assert body['suspended'] is False and body['domain'] is None
    narrow = _role('NoDetails', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    hidden_ip = _get(world, f"/api/v1/admin/accounts/{world['member'].id}").get_json()
    assert hidden_ip['ip'] is None and hidden_ip['ips'] == []
    assert _get(world, '/api/v1/admin/accounts?ip=192.0.2.7').get_json() == []


def test_a_staff_account_shows_its_role(world):
    body = _get(world, f"/api/v1/admin/accounts/{world['staffer'].id}").get_json()
    assert body['role'] == {'id': str(world['staff'].id), 'name': 'Staff', 'color': '', 'permissions': '0',
                            'highlighted': True}


def test_an_unknown_account_is_not_found(world):
    assert _get(world, '/api/v1/admin/accounts/2147483000').status_code == 404


def test_suspending_is_the_profiles_ban(world):
    response = _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action",
                     {'type': 'suspend', 'text': 'spam'})
    assert response.status_code == 200 and response.get_json() == {}
    db.session.expire_all()
    assert db.session.get(User, world['member'].id).banned is True
    assert ModLog.query.filter_by(action='ban_user', target_user_id=world['member'].id).count() == 1


@pytest.mark.parametrize('target', ['self', 'first'])
def test_suspending_follows_the_ban_pages_refusals(world, target):
    person = world['staffer'] if target == 'self' else db.session.get(User, 1)
    response = _post(world, f'/api/v1/admin/accounts/{person.id}/action', {'type': 'suspend'})
    assert response.status_code in (404, 422)
    db.session.expire_all()
    assert db.session.get(User, person.id).banned is not True


def test_an_unknown_action_is_refused(world):
    assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action", {'type': 'nonsense'}).status_code == 422


def test_an_action_closes_the_report_it_names(world):
    report = Report(reasons='Spam', description='bad', type=REPORT_TYPE_USER, reporter_id=world['nobody'].id,
                    suspect_user_id=world['member'].id, status=REPORT_STATE_NEW)
    db.session.add(report)
    db.session.commit()
    response = _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action",
                     {'type': 'none', 'report_id': str(report.id), 'text': 'dealt with'})
    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED


@pytest.mark.parametrize('change', ['enable', 'unsilence', 'unsensitive'])
def test_lifting_a_state_not_held_answers_the_account(world, change):
    response = _post(world, f"/api/v1/admin/accounts/{world['member'].id}/{change}")
    assert response.status_code == 200 and response.get_json()['username'] == 'member'


def test_unsuspending_is_the_profiles_unban(world):
    world['member'].banned = True
    db.session.commit()
    response = _post(world, f"/api/v1/admin/accounts/{world['member'].id}/unsuspend")
    assert response.status_code == 200 and response.get_json()['suspended'] is False
    assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/unsuspend").status_code == 422


def test_unsuspending_needs_ban_users_as_the_web_does(world):
    narrow = _role('Managers', 'administer all users', 'manage users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    world['member'].banned = True
    db.session.commit()
    assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/unsuspend").status_code == 403
    db.session.expire_all()
    assert db.session.get(User, world['member'].id).banned is True


def test_approving_and_rejecting_are_the_queues(world):
    applicant = make_user(None, 'waiting', local=True)
    rejected = make_user(None, 'unwanted', local=True)
    make_user_registration(applicant, status=0)
    make_user_registration(rejected, status=0)
    rejected_id = rejected.id
    with patch('app.shared.registration.finalize_user_setup'), \
            patch('app.shared.registration.send_registration_approved_email'):
        approved = _post(world, f'/api/v1/admin/accounts/{applicant.id}/approve')
    assert approved.status_code == 200 and approved.get_json()['approved'] is True
    assert ModLog.query.filter_by(action='approve_registration').count() == 1
    assert _post(world, f'/api/v1/admin/accounts/{applicant.id}/approve').status_code == 403
    gone = _post(world, f'/api/v1/admin/accounts/{rejected_id}/reject')
    assert gone.status_code == 200 and gone.get_json()['username'] == 'unwanted'
    db.session.expire_all()
    assert db.session.get(User, rejected_id) is None
    assert ModLog.query.filter_by(action='deny_registration').count() == 1


def test_deciding_an_application_needs_approve_registrations(world):
    narrow = _role('UsersOnly', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    applicant = make_user(None, 'stillwaiting', local=True)
    make_user_registration(applicant, status=0)
    assert _post(world, f'/api/v1/admin/accounts/{applicant.id}/approve').status_code == 403
    assert UserRegistration.query.filter_by(user_id=applicant.id).one().status == 0


def test_deleting_is_the_users_pages_delete_of_a_suspended_account(world):
    with patch('app.mastodon.admin.delete_user_account') as deleted:
        assert _call(world, 'delete', f"/api/v1/admin/accounts/{world['member'].id}").status_code == 403
        world['member'].banned = True
        db.session.commit()
        response = _call(world, 'delete', f"/api/v1/admin/accounts/{world['member'].id}")
        assert response.status_code == 200 and response.get_json()['username'] == 'member'
        deleted.assert_called_once()
        assert deleted.call_args.args[0].id == world['member'].id
        first = db.session.get(User, 1)
        first.banned = True
        db.session.commit()
        assert _call(world, 'delete', '/api/v1/admin/accounts/1').status_code in (403, 404)
        assert deleted.call_count == 1


def _report(world, status=REPORT_STATE_NEW, **kwargs):
    kwargs.setdefault('type', REPORT_TYPE_USER)
    report = Report(reasons='Spam', description='selling', reporter_id=world['nobody'].id,
                    suspect_user_id=world['member'].id, status=status, **kwargs)
    db.session.add(report)
    db.session.commit()
    return report


def test_the_reports_are_the_queues(world):
    open_one = _report(world)
    closed = _report(world, status=REPORT_STATE_DISCARDED)
    community = make_community('reportedcommunity')
    db.session.add(Report(reasons='Other', type=3, reporter_id=world['nobody'].id, suspect_community_id=community.id,
                          in_community_id=community.id, status=REPORT_STATE_NEW))
    db.session.commit()
    body = _get(world, '/api/v1/admin/reports').get_json()
    assert [entry['id'] for entry in body] == [str(open_one.id)]
    entry = body[0]
    assert ADMIN_REPORT_FIELDS <= set(entry)
    assert entry['category'] == 'spam' and entry['comment'] == 'selling' and entry['action_taken'] is False
    assert entry['account']['username'] == 'plainperson' and entry['target_account']['username'] == 'member'
    assert [entry['id'] for entry in _get(world, '/api/v1/admin/reports?resolved=true').get_json()] == [str(closed.id)]
    assert _get(world, f"/api/v1/admin/reports?account_id={world['staffer'].id}").get_json() == []
    assert len(_get(world, f"/api/v1/admin/reports?target_account_id={world['member'].id}").get_json()) == 1


def test_a_reported_status_is_listed_with_its_report(world):
    community = make_community('reportspot')
    post = make_post(community, world['member'], ap_id='https://test.piefed.local/post/adminreport')
    report = _report(world, type=REPORT_TYPE_POST, suspect_post_id=post.id, in_community_id=community.id)
    body = _get(world, f'/api/v1/admin/reports/{report.id}').get_json()
    assert [status['id'] for status in body['statuses']] == [ids.status_id(post)]
    assert body['target_account']['username'] == 'member'


def test_resolving_is_the_queues_resolve(world):
    report = _report(world)
    response = _post(world, f'/api/v1/admin/reports/{report.id}/resolve')
    assert response.status_code == 200 and response.get_json()['action_taken'] is True
    db.session.expire_all()
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert _post(world, f'/api/v1/admin/reports/{report.id}/resolve').status_code == 404


@pytest.mark.parametrize('change', ['reopen', 'assign_to_self', 'unassign'])
def test_a_report_nobody_may_see_is_not_found(world, change):
    assert _post(world, f'/api/v1/admin/reports/2147483000/{change}').status_code == 404


def test_reports_need_administer_all_users(world):
    report = _report(world)
    narrow = _role('Federators', 'change instance settings')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    assert _get(world, '/api/v1/admin/reports').status_code == 403
    assert _get(world, f'/api/v1/admin/reports/{report.id}').status_code == 403
    assert _get(world, '/api/v1/admin/accounts').status_code == 403
    assert _get(world, f"/api/v1/admin/accounts/{world['member'].id}").status_code == 403


def test_a_domain_block_is_the_federation_pages(world):
    response = _post(world, '/api/v1/admin/domain_blocks', {'domain': 'Bad.Example.Test', 'public_comment': 'spam'})
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert DOMAIN_BLOCK_FIELDS <= set(body)
    assert body['domain'] == 'bad.example.test' and body['severity'] == 'suspend' and body['public_comment'] == 'spam'
    row = BannedInstances.query.one()
    assert row.reason == 'spam' and row.initiator == 'staffer'
    assert ModLog.query.filter_by(action='defederate').count() == 1
    assert _post(world, '/api/v1/admin/domain_blocks', {'domain': 'bad.example.test'}).status_code == 422
    listed = _get(world, '/api/v1/admin/domain_blocks').get_json()
    assert [entry['domain'] for entry in listed] == ['bad.example.test']
    assert _get(world, f'/api/v1/admin/domain_blocks/{row.id}').get_json()['id'] == str(row.id)
    changed = _call(world, 'put', f'/api/v1/admin/domain_blocks/{row.id}', json={'public_comment': 'worse'})
    assert changed.get_json()['public_comment'] == 'worse'
    assert ModLog.query.filter_by(action='edit_defederation').count() == 1
    assert _call(world, 'delete', f'/api/v1/admin/domain_blocks/{row.id}').get_json() == {}
    assert BannedInstances.query.count() == 0
    assert ModLog.query.filter_by(action='undo_defederate').count() == 1
    assert _get(world, f'/api/v1/admin/domain_blocks/{row.id}').status_code == 404


@pytest.mark.parametrize('body', [{'domain': 'x.example.test', 'severity': 'silence'},
                                  {'domain': 'x.example.test', 'obfuscate': True},
                                  {'domain': 'x.example.test', 'private_comment': 'between us'},
                                  {'domain': 'x.example.test', 'reject_media': False},
                                  {'domain': ''}, {'domain': 'a.example.test b.example.test'},
                                  {'domain': 'test.piefed.local'}])
def test_a_block_piefed_cannot_make_is_refused(world, body):
    assert _post(world, '/api/v1/admin/domain_blocks', body).status_code == 422
    assert BannedInstances.query.count() == 0


def test_a_subscriptions_block_is_not_the_admins_to_change(world):
    """The list a site subscribes to made it, so it is neither listed nor found; the admin's own beside it is."""
    subscription = DefederationSubscription(domain='blocklist.example.test')
    db.session.add(subscription)
    db.session.flush()
    theirs = BannedInstances(domain='subscribed.example.test', reason='listed', subscription_id=subscription.id)
    db.session.add_all([theirs, BannedInstances(domain='own.example.test', subscription_id=None)])
    db.session.commit()
    path = f'/api/v1/admin/domain_blocks/{theirs.id}'

    listed = _get(world, '/api/v1/admin/domain_blocks').get_json()
    assert [entry['domain'] for entry in listed] == ['own.example.test']
    assert _get(world, path).status_code == 404
    assert _call(world, 'put', path, json={'public_comment': 'mine now'}).status_code == 404
    assert _call(world, 'delete', path).status_code == 404

    db.session.refresh(theirs)
    assert (theirs.domain, theirs.reason) == ('subscribed.example.test', 'listed')


def test_a_domain_allow_is_the_federation_pages(world):
    response = _post(world, '/api/v1/admin/domain_allows', {'domain': 'Good.Example.Test'})
    assert response.status_code == 200
    body = response.get_json()
    assert body['domain'] == 'good.example.test' and set(body) == {'id', 'domain', 'created_at'}
    again = _post(world, '/api/v1/admin/domain_allows', {'domain': 'good.example.test'})
    assert again.get_json()['id'] == body['id'] and AllowedInstances.query.count() == 1
    assert ModLog.query.filter_by(action='allow_instance').count() == 1
    assert [entry['domain'] for entry in _get(world, '/api/v1/admin/domain_allows').get_json()] == ['good.example.test']
    assert _get(world, f"/api/v1/admin/domain_allows/{body['id']}").get_json() == body
    assert _post(world, '/api/v1/admin/domain_allows', {'domain': ''}).status_code == 422
    assert _call(world, 'delete', f"/api/v1/admin/domain_allows/{body['id']}").get_json() == {}
    assert AllowedInstances.query.count() == 0
    assert _call(world, 'delete', f"/api/v1/admin/domain_allows/{body['id']}").status_code == 404


def test_federation_lists_need_change_instance_settings(world):
    narrow = _role('UserAdmins', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    for path in ('/api/v1/admin/domain_blocks', '/api/v1/admin/domain_allows', '/api/v1/admin/domain_blocks/1',
                 '/api/v1/admin/domain_allows/1'):
        assert _get(world, path).status_code == 403
    assert _post(world, '/api/v1/admin/domain_allows', {'domain': 'a.example.test'}).status_code == 403
    assert _call(world, 'delete', '/api/v1/admin/domain_blocks/1').status_code == 403


@pytest.mark.parametrize('kind', ['ip_blocks', 'email_domain_blocks', 'canonical_email_blocks'])
def test_blocks_need_manage_blocklists(world, kind):
    """The staff role here lacks 'manage blocklists' (tests/test_sign_up_blocks.py has the lists themselves)."""
    assert _get(world, f'/api/v1/admin/{kind}').status_code == 403
    assert _post(world, f'/api/v1/admin/{kind}', {'domain': 'x.example.test'}).status_code == 403


@pytest.fixture
def domains(world):
    """Two domains, each with a person who has an open application and a report against them, and an admin whose role
    holds on the first domain alone.
    """
    x = SiteDomain(domain='x.scoped.example.test', scheme='https', federates=True)
    y = SiteDomain(domain='y.scoped.example.test', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    people = {}
    for tag, domain in (('x', x), ('y', y)):
        person = make_user(None, f'{tag}homed', local=True)
        person.site_domain_id = domain.id
        db.session.commit()
        make_user_registration(person, status=0)
        db.session.add(Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=world['nobody'].id,
                              suspect_user_id=person.id, status=REPORT_STATE_NEW))
        people[tag] = person
    scoped = limit_role(_role('XOnly', *EVERYTHING), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'xadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, scoped)
    return {'x': people['x'], 'y': people['y'], 'token': world['token'](holder)}


def test_a_domain_scoped_admin_sees_and_acts_on_their_domain_alone(world, domains):
    token = domains['token']
    listed = {entry['username'] for entry in _get(world, '/api/v1/admin/accounts', token).get_json()}
    assert 'xhomed' in listed and 'yhomed' not in listed and 'member' not in listed
    assert _get(world, f"/api/v1/admin/accounts/{domains['y'].id}", token).status_code == 404
    assert _get(world, f"/api/v1/admin/accounts/{domains['x'].id}", token).status_code == 200
    targets = {entry['target_account']['username'] for entry in _get(world, '/api/v1/admin/reports', token).get_json()}
    assert targets == {'xhomed'}
    assert _post(world, f"/api/v1/admin/accounts/{domains['y'].id}/reject", token=token).status_code == 404
    assert _post(world, f"/api/v1/admin/accounts/{domains['y'].id}/action", {'type': 'suspend'}, token
                 ).status_code == 404
    assert UserRegistration.query.filter_by(user_id=domains['y'].id).count() == 1


def test_an_action_reads_a_form_too(world):
    response = world['client'].post(f"/api/v1/admin/accounts/{world['member'].id}/action", data={'type': 'suspend'},
                                    headers={'Authorization': f"Bearer {world['admin_token']}"})
    assert response.status_code == 200
    assert db.session.get(User, world['member'].id).banned is True


def test_the_accounts_filter_by_origin_domain_address_and_since(world):
    remote = make_user(make_instance('far.example.test'), 'faraway')
    assert {entry['username'] for entry in _get(world, '/api/v1/admin/accounts?local=true').get_json()} >= \
        {'member', 'staffer'}
    assert 'faraway' not in {entry['username'] for entry in _get(world, '/api/v1/admin/accounts?local=true').get_json()}
    by_domain = _get(world, '/api/v1/admin/accounts?by_domain=FAR.example.test').get_json()
    assert [entry['username'] for entry in by_domain] == ['faraway'] and by_domain[0]['domain'] == 'far.example.test'
    assert by_domain[0]['email'] == '' and by_domain[0]['ip'] is None
    assert [entry['username'] for entry in _get(world, '/api/v2/admin/accounts?origin=remote').get_json()] == \
        ['faraway']
    assert [entry['username'] for entry in _get(world, '/api/v1/admin/accounts?ip=192.0.2.7').get_json()] == ['member']
    newer = _get(world, f"/api/v1/admin/accounts?since_id={world['member'].id}").get_json()
    assert all(int(entry['id']) > world['member'].id for entry in newer) and str(remote.id) in \
        [entry['id'] for entry in newer]


def test_a_report_about_a_comment_names_its_author(world):
    community = make_community('replyspot')
    post = make_post(community, world['nobody'], ap_id='https://test.piefed.local/post/adminreplyreport')
    reply = make_post_reply(post, world['member'])
    report = _report(world, type=REPORT_TYPE_REPLY, suspect_post_reply_id=reply.id, in_community_id=community.id)
    body = _get(world, f'/api/v1/admin/reports/{report.id}').get_json()
    assert body['target_account']['username'] == 'member'
    assert [status['id'] for status in body['statuses']] == [ids.status_id(reply)]


def test_a_report_with_no_one_who_filed_it_names_nobody(world):
    report = _report(world)
    report.reporter_id = None
    db.session.commit()
    assert _get(world, f'/api/v1/admin/reports/{report.id}').get_json()['account']['id'] == '0'
    assert [entry['account']['id'] for entry in _get(world, '/api/v1/admin/reports').get_json()] == ['0']


def test_a_suspension_the_ban_page_refuses_by_permission_is_forbidden(world):
    with patch('app.mastodon.admin.ban_refusal', return_value='forbidden'):
        assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action", {'type': 'suspend'}
                     ).status_code == 403


def test_a_ban_that_fails_is_answered_as_mastodon_answers_a_failure(world):
    with patch('app.mastodon.admin.shared_user.ban_user', side_effect=Exception('Already gone')):
        response = _post(world, f"/api/v1/admin/accounts/{world['member'].id}/action", {'type': 'suspend'})
    assert response.status_code == 422 and response.get_json() == {'error': 'Already gone'}


def test_an_unsuspension_the_profile_refuses_is_refused(world):
    world['member'].banned = True
    db.session.commit()
    with patch('app.mastodon.admin.unban_refusal', return_value='cannot_unban_self'):
        assert _post(world, f"/api/v1/admin/accounts/{world['member'].id}/unsuspend").status_code == 422


def test_unknown_accounts_are_not_found_for_every_write(world):
    for path in ('approve', 'reject', 'unsuspend', 'enable'):
        assert _post(world, f'/api/v1/admin/accounts/2147483000/{path}').status_code == 404
    assert _call(world, 'delete', '/api/v1/admin/accounts/2147483000').status_code == 404


def test_a_scope_held_nowhere_lists_nothing(world):
    with patch('app.mastodon.admin.shared_admin.accounts', return_value=None):
        assert _get(world, '/api/v1/admin/accounts').status_code == 403
    with patch('app.mastodon.admin.shared_admin.reports', return_value=None):
        assert _get(world, '/api/v1/admin/reports').status_code == 403
    assert shared_admin.accounts(world['nobody']) is None
    assert shared_admin.applications(world['nobody']) is None
    assert shared_admin.reports(world['staffer'], 'nonsense') is None
    assert shared_admin.reports(world['nobody']) is None


def test_a_block_is_changed_only_as_a_suspension(world):
    row = _post(world, '/api/v1/admin/domain_blocks', {'domain': 'edited.example.test'}).get_json()
    assert _call(world, 'put', f"/api/v1/admin/domain_blocks/{row['id']}", json={'severity': 'noop'}
                 ).status_code == 422
    unchanged = _call(world, 'put', f"/api/v1/admin/domain_blocks/{row['id']}", json={})
    assert unchanged.status_code == 200 and unchanged.get_json()['public_comment'] is None
    assert _call(world, 'put', '/api/v1/admin/domain_blocks/2147483000', json={}).status_code == 404
    narrow = _role('NoFederation', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    assert _post(world, '/api/v1/admin/domain_blocks', {'domain': 'other.example.test'}).status_code == 403


def _split(world, limited):
    """Two domains, a person homed on each, and a holder of every permission instance-wide but those `limited`, which
    their role reaches on x alone."""
    x = SiteDomain(domain='x.split.example.test', scheme='https', federates=True)
    y = SiteDomain(domain='y.split.example.test', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    homed = {}
    for tag, domain, ip in (('x', x, '198.51.100.1'), ('y', y, '198.51.100.2')):
        person = make_user(None, f'{tag}split', local=True)
        person.site_domain_id, person.ip_address, person.email = domain.id, ip, f'{tag}split@example.test'
        db.session.commit()
        homed[tag] = person
    role = _role('SplitRole', *EVERYTHING)
    for row in RolePermission.query.filter_by(role_id=role.id):
        if row.permission in limited:
            row.all_domains = False
            row.domains = [RolePermissionDomain(role_id=role.id, permission=row.permission, site_domain_id=x.id)]
    db.session.commit()
    set_setting(admin_scopes.SETTING, role.id)
    holder = make_user(None, 'splitadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, role)
    return {**homed, 'token': world['token'](holder)}


def test_a_domain_scoped_admin_finds_nobody_by_another_domains_address(world):
    """Users are administered everywhere, account details seen on x alone: the address search reaches x's alone."""
    split = _split(world, ('view user details',))
    assert _get(world, '/api/v1/admin/accounts?ip=198.51.100.2', split['token']).get_json() == []
    found = _get(world, '/api/v1/admin/accounts?ip=198.51.100.1', split['token']).get_json()
    assert [entry['username'] for entry in found] == ['xsplit'] and found[0]['ip'] == '198.51.100.1'


def test_a_report_shows_no_personal_data_of_an_account_outside_the_scope(world):
    """The queue lists a report by the account it is about (x's). The one who filed it is y's, whose address and e-mail
    the holder may not see.
    """
    split = _split(world, ('view user details', 'administer all users'))
    db.session.add(Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=split['y'].id,
                          suspect_user_id=split['x'].id, status=REPORT_STATE_NEW))
    db.session.commit()
    [entry] = _get(world, '/api/v1/admin/reports', split['token']).get_json()
    assert entry['target_account']['email'] == 'xsplit@example.test'
    reporter = entry['account']
    assert reporter['username'] == 'ysplit'
    assert reporter['email'] == '' and reporter['ip'] is None and reporter['ips'] == [] \
        and reporter['invite_request'] is None


def test_an_instance_wide_admin_still_sees_everything(world):
    split = _split(world, ('view user details', 'administer all users'))
    make_admin(world['staffer'])
    db.session.add(Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=split['y'].id,
                          suspect_user_id=split['x'].id, status=REPORT_STATE_NEW))
    db.session.commit()
    assert [entry['username'] for entry in _get(world, '/api/v1/admin/accounts?ip=198.51.100.2').get_json()] == \
        ['ysplit']
    [entry] = _get(world, '/api/v1/admin/reports').get_json()
    assert entry['account']['email'] == 'ysplit@example.test' and entry['account']['ip'] == '198.51.100.2'


def test_a_hidden_reporter_is_not_named_but_the_report_is_listed(world):
    """As in the web's queue: the report stays and its reporter is nobody. Filtering by the hidden account's id must say
    no more than filtering by an id nobody holds.
    """
    closed = SiteDomain(domain='closed.masto.example.test', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    reporter = make_user(None, 'mastohiddenreporter', local=True)
    reporter.site_domain_id = closed.id
    reporter.email = 'hidden@example.test'
    db.session.commit()
    report = _report(world)
    report.reporter_id = reporter.id
    db.session.commit()
    [entry] = _get(world, '/api/v1/admin/reports').get_json()
    assert entry['id'] == str(report.id) and ADMIN_REPORT_FIELDS <= set(entry)
    named = entry['account']
    assert named['id'] == '0' and named['username'] == '' and named['email'] == '' and named['ip'] is None
    assert named['account']['id'] == '0' and 'mastohiddenreporter' not in str(entry)
    assert _get(world, f'/api/v1/admin/reports/{report.id}').get_json()['account']['id'] == '0'
    assert _get(world, f'/api/v1/admin/reports?account_id={reporter.id}').get_json() == \
        _get(world, '/api/v1/admin/reports?account_id=2147483000').get_json() == \
        _get(world, '/api/v1/admin/reports?account_id=nobody').get_json() == []
    assert _post(world, f'/api/v1/admin/reports/{report.id}/resolve').status_code == 200


def test_a_report_about_no_account_is_not_shown(world):
    """A report on an account since gone names nobody Mastodon's form could show as its target."""
    report = _report(world)
    report.suspect_user_id = None
    db.session.commit()
    assert _get(world, '/api/v1/admin/reports').get_json() == []
    assert _get(world, f'/api/v1/admin/reports/{report.id}').status_code == 404


def test_filtering_reports_by_a_hidden_target_is_filtering_by_nobody(world):
    """The check that hides such reports is switched off, so only the filter itself can answer nothing."""
    closed = SiteDomain(domain='closed.target.example.test', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    world['member'].site_domain_id = closed.id
    db.session.commit()
    with patch('app.shared.admin.without_hidden_reports', side_effect=lambda query: query):
        _report(world)   # would be listed, were the target not hidden
        assert _get(world, f"/api/v1/admin/reports?target_account_id={world['member'].id}").get_json() == []
