"""Pixelfed's admin API (app.mastodon.pixelfed_admin): stats, reports, users, profiles and instances.

An endpoint that matches an admin page does what that page does, with its permission on the row acted on. Only a token
holding the admin scopes reaches it, and no further than the role those scopes map to. What PieFed keeps none of is
answered as a Pixelfed with none answers; moderation PieFed has no form of is refused.
tests/test_pixelfed_admin_posts.py covers the posts screens and borrows the helpers here.
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_COMMUNITY, \
    REPORT_TYPE_POST, REPORT_TYPE_REPLY, REPORT_TYPE_USER
from app.mastodon import ids
from app.models import BannedInstances, Instance, ModLog, Report, Role, RolePermission, RolePermissionDomain, \
    SiteDomain, User, UserRegistration, UserTotpSecret
from app.oauth_server import admin_scopes, tokens
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_admin, make_community, make_instance, make_post, \
    make_post_reply, make_user

ADMIN_SCOPES = 'read write follow push admin:read admin:write'  # what Pixelfed's app asks for
EVERYTHING = ('administer all users', 'ban users', 'approve registrations', 'change instance settings',
              'view user details', 'manage remote instances')
ADMIN_USER_FIELDS = {'id', 'profile_id', 'name', 'username', 'is_admin', 'email', 'email_verified_at',
                     'two_factor_enabled', 'register_source', 'app_register_ip', 'has_interstitial', 'last_active_at',
                     'created_at', 'avatar', 'bio', 'statuses_count', 'following_count', 'followers_count',
                     'is_private'}
ADMIN_INSTANCE_FIELDS = {'id', 'domain', 'software', 'unlisted', 'auto_cw', 'banned', 'user_count', 'status_count',
                         'last_crawled_at', 'notes', 'base_domain', 'ban_subdomains', 'actors_last_synced_at',
                         'created_at'}
STATS_FIELDS = {'contact', 'contact_monthly', 'reports', 'reports_monthly', 'statuses', 'profiles', 'users',
                'instances', 'autospam_count'}
READS = ['/api/admin/profiles/list', '/api/admin/profiles/get?id=1', '/api/admin/supported', '/api/admin/stats', '/api/admin/mod-reports/list', '/api/admin/autospam/list',
         '/api/admin/config', '/api/admin/users/list', '/api/admin/users/get?user_id=1',
         '/api/admin/instances/list', '/api/admin/instances/get?id=1']
WRITES = ['/api/admin/mod-reports/handle', '/api/admin/autospam/handle', '/api/admin/config/update',
          '/api/admin/users/action', '/api/admin/instances/moderate', '/api/admin/profiles/moderate']


def _role(name, *permissions):
    """A role holding these permissions on every domain."""
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer whose role is the one the admin scopes map to, a person with no role, a plain member, and
    `token(person, scope)`, which issues a token of the Pixelfed app.
    """
    staff = _role('Staff', *EVERYTHING)
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'staffer', local=True)
    grant_role(staffer, staff)
    nobody = make_user(None, 'plainperson', local=True)
    member = make_user(None, 'member', local=True)
    member.email, member.ip_address, member.verified = 'member@example.test', '192.0.2.7', True
    db.session.commit()

    def token(person, scope=ADMIN_SCOPES):
        return tokens.issue_token(registered, person, scope)[0]

    return {'staff': staff, 'staffer': staffer, 'nobody': nobody, 'member': member, 'token': token,
            'admin_token': token(staffer), 'client': app.test_client()}


def _call(world, method, path, token=None, **kwargs):
    """Call the API with `token`, by default the staffer's."""
    headers = {'Authorization': f"Bearer {token or world['admin_token']}"}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _get(world, path, token=None):
    return _call(world, 'get', path, token)


def _post(world, path, body=None, token=None):
    return _call(world, 'post', path, token, json=body or {})


def _report(world, status=REPORT_STATE_NEW, **kwargs):
    """A report by the plain person, by default an open one about the member's profile."""
    kwargs.setdefault('type', REPORT_TYPE_USER)
    kwargs.setdefault('suspect_user_id', world['member'].id)
    kwargs.setdefault('reasons', 'Spam')
    report = Report(description='selling', reporter_id=world['nobody'].id, status=status, **kwargs)
    db.session.add(report)
    db.session.commit()
    return report


@pytest.mark.parametrize('path', READS)
def test_a_token_without_the_admin_scopes_is_answered_as_pixelfed_answers_no_admin(world, path):
    """The staffer's token without the admin scopes and a person outside the role get the same 404, as Pixelfed gives.
    """
    assert _get(world, path, world['token'](world['staffer'], 'read write')).status_code == 404
    assert _get(world, path, world['token'](world['nobody'])).status_code == 404


@pytest.mark.parametrize('path', WRITES)
def test_a_write_needs_the_admin_write_scope(world, path):
    read_only = world['token'](world['staffer'], 'read write admin:read')
    assert _post(world, path, {'action': 'delete', 'id': world['member'].id}, read_only).status_code == 404
    assert _post(world, path, {'action': 'delete', 'id': world['member'].id},
                 world['token'](world['nobody'])).status_code == 404
    assert db.session.get(User, world['member'].id).banned is not True


def test_no_token_is_refused(world):
    assert world['client'].get('/api/admin/stats').status_code == 401


def test_the_admin_api_is_supported_for_an_admin(world):
    assert _get(world, '/api/admin/supported').get_json() == {'supported': True}


def test_the_app_is_told_who_may_open_its_admin_screens(world):
    """Pixelfed's app shows its admin screens to an account whose extended form says `is_admin`."""
    def admin_bit(token):
        return _get(world, '/api/v1/accounts/verify_credentials?_pe=1', token).get_json()['is_admin']
    assert admin_bit(world['admin_token']) is True
    assert admin_bit(world['token'](world['staffer'], 'read write')) is False
    assert admin_bit(world['token'](world['nobody'])) is False
    assert 'is_admin' not in _get(world, '/api/v1/accounts/verify_credentials').get_json()


def test_the_role_reaches_only_its_own_permissions(world):
    narrow = _role('Narrow', 'administer all users')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    assert _get(world, '/api/admin/users/list').status_code == 200
    assert _get(world, '/api/admin/instances/list').status_code == 404
    assert _get(world, '/api/admin/config').status_code == 404
    stats = _get(world, '/api/admin/stats').get_json()
    assert stats['instances'] == 0 and stats['users'] >= 2


def test_the_stats_are_the_admin_pages_counts(world):
    _report(world)
    _report(world, status=REPORT_STATE_RESOLVED)
    make_user(make_instance('far.example.test'), 'faraway')
    body = _get(world, '/api/admin/stats').get_json()
    assert set(body) == STATS_FIELDS
    assert body['reports'] == 1 and body['reports_monthly'] == 2
    local = User.query.filter(User.ap_id.is_(None), User.deleted.is_(False)).count()
    assert body['users'] == local and body['profiles'] == local + 1
    assert body['instances'] == Instance.query.count()
    assert body['contact'] == body['contact_monthly'] == body['autospam_count'] == 0
    assert isinstance(body['statuses'], int)


def test_the_reports_are_the_queues_open_ones(world):
    profile = _report(world)
    _report(world, status=REPORT_STATE_DISCARDED)
    community = make_community('reportedcommunity')
    _report(world, type=REPORT_TYPE_COMMUNITY, suspect_user_id=None, suspect_community_id=community.id,
            in_community_id=community.id)
    [entry] = _get(world, '/api/admin/mod-reports/list').get_json()
    assert entry['id'] == profile.id and entry['type'] == 'spam' and entry['message'] == 'selling'
    assert entry['object_type'] == 'App\\Profile' and entry['object_id'] == str(world['member'].id)
    assert entry['account']['username'] == 'member' and entry['account']['user_id'] == str(world['member'].id)
    assert entry['reported_by_account']['username'] == 'plainperson'
    assert 'email' not in str(entry)


def test_a_reported_status_and_its_parent(world):
    community = make_community('reportspot')
    post = make_post(community, world['nobody'], ap_id='https://test.piefed.local/post/pfadminreport')
    reply = make_post_reply(post, world['member'])
    on_post = _report(world, type=REPORT_TYPE_POST, suspect_post_id=post.id, in_community_id=community.id,
                      reasons='Other thing')
    on_reply = _report(world, type=REPORT_TYPE_REPLY, suspect_post_reply_id=reply.id, in_community_id=community.id)
    by_id = {entry['id']: entry for entry in _get(world, '/api/admin/mod-reports/list').get_json()}
    assert by_id[on_post.id]['object_type'] == 'App\\Status' and by_id[on_post.id]['type'] == 'other'
    assert by_id[on_post.id]['object_id'] == ids.status_id(post) and 'parent' not in by_id[on_post.id]
    entry = by_id[on_reply.id]
    assert entry['status']['id'] == ids.status_id(reply) and entry['status']['user_id'] == str(world['member'].id)
    assert entry['parent']['id'] == ids.status_id(post)


def test_a_remote_authors_status_names_no_user(world):
    community = make_community('remotespot')
    remote = make_user(make_instance('far.example.test'), 'pfremoteauthor')
    post = make_post(community, remote, ap_id='https://far.example.test/post/1')
    _report(world, type=REPORT_TYPE_POST, suspect_post_id=post.id, in_community_id=community.id)
    [entry] = _get(world, '/api/admin/mod-reports/list').get_json()
    assert entry['object_id'] == ids.status_id(post) and 'user_id' not in entry['status']


def test_a_reply_to_a_reply_names_its_parent_comment(world):
    community = make_community('replyspot')
    post = make_post(community, world['nobody'], ap_id='https://test.piefed.local/post/pfadminnested')
    first = make_post_reply(post, world['nobody'])
    second = make_post_reply(post, world['member'])
    second.parent_id = first.id
    db.session.commit()
    _report(world, type=REPORT_TYPE_REPLY, suspect_post_reply_id=second.id, in_community_id=community.id)
    [entry] = _get(world, '/api/admin/mod-reports/list').get_json()
    assert entry['parent']['id'] == ids.status_id(first)


def test_a_report_with_nothing_to_show_is_left_out(world):
    gone = _report(world)
    gone.suspect_user_id = None
    community = make_community('unreadablespot')
    post = make_post(community, world['member'], ap_id='https://test.piefed.local/post/pfunreadable')
    _report(world, type=REPORT_TYPE_POST, suspect_post_id=post.id, in_community_id=community.id)
    remote = make_user(make_instance('far.example.test'), 'remotereported')
    db.session.commit()
    remote_report = _report(world, suspect_user_id=remote.id)
    with patch('app.mastodon.pixelfed_admin.readable', return_value=False):
        listed = _get(world, '/api/admin/mod-reports/list').get_json()
    assert [entry['id'] for entry in listed] == [remote_report.id]
    assert 'user_id' not in listed[0]['account']


def test_the_reports_page_by_six(world):
    made = [_report(world).id for _ in range(8)]
    first = [entry['id'] for entry in _get(world, '/api/admin/mod-reports/list').get_json()]
    second = [entry['id'] for entry in _get(world, '/api/admin/mod-reports/list?page=2').get_json()]
    assert len(first) == 6 and len(second) == 2 and sorted(first + second) == sorted(made)
    assert [entry['id'] for entry in _get(world, '/api/admin/mod-reports/list?page=x').get_json()] == first
    assert _get(world, '/api/admin/mod-reports/list?page=10001').get_json() == []


def test_a_hidden_reporter_is_not_named_but_the_report_is_listed(world):
    closed = SiteDomain(domain='closed.pf.example.test', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    reporter = make_user(None, 'pfhiddenreporter', local=True)
    reporter.site_domain_id = closed.id
    db.session.commit()
    report = _report(world)
    report.reporter_id = reporter.id
    db.session.commit()
    [entry] = _get(world, '/api/admin/mod-reports/list').get_json()
    assert entry['id'] == report.id and 'reported_by_account' not in entry
    assert 'pfhiddenreporter' not in str(entry)
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'ignore', 'id': report.id}).status_code == 200


def test_ignoring_is_the_queues_ignore(world):
    report = _report(world)
    response = _post(world, '/api/admin/mod-reports/handle', {'action': 'ignore', 'id': str(report.id)})
    assert response.status_code == 200 and response.get_json() == {'success': True}
    assert db.session.get(Report, report.id).status == REPORT_STATE_DISCARDED
    assert ModLog.query.filter_by(action='ignore_report').count() == 1
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'ignore', 'id': report.id}).status_code == 404


@pytest.mark.parametrize('action', ['cw', 'unlist'])
def test_a_warning_or_unlisting_needs_a_post(world, action):
    report = _report(world)   # about a profile
    response = _post(world, '/api/admin/mod-reports/handle', {'action': action, 'id': report.id})
    assert response.status_code == 422 and 'post' in response.get_json()['error']
    assert db.session.get(Report, report.id).status == REPORT_STATE_NEW


def _mods(world):
    """Give the mapped role 'moderate all communities' too: a role of the person's own would not reach a token."""
    world['staff'].permissions.append(RolePermission(permission='moderate all communities'))
    db.session.commit()


def _reported_post(world, author=None):
    """A post in a new community and an open report about it."""
    post = make_post(make_community('pfreported'), author or world['member'],
                     ap_id='https://test.piefed.local/post/pfrep', title='Reported')
    return post, _report(world, type=REPORT_TYPE_POST, suspect_post_id=post.id, suspect_user_id=post.user_id,
                         in_community_id=post.community_id)


def test_a_reports_warning_marks_its_post_sensitive_and_resolves_it(world):
    _mods(world)
    post, report = _reported_post(world)
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'cw', 'id': report.id}).get_json() == \
        {'success': True}
    assert post.nsfw is True and db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert ModLog.query.filter_by(action='edit_post_labels').count() == 1


def test_a_reports_unlisting_unlists_its_post(world):
    _mods(world)
    post, report = _reported_post(world)
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'unlist', 'id': report.id}).status_code == 200
    assert post.visibility == 'unlisted' and db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED


def test_a_reports_post_needs_the_moderation_permission_and_is_never_an_admins(world):
    post, report = _reported_post(world)  # the mapped role does not hold 'moderate all communities'
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'cw', 'id': report.id}).status_code == 403
    _mods(world)
    admin = make_admin(make_user(None, 'pfadminauthor', local=True))
    theirs = make_post(post.community, admin, ap_id='https://test.piefed.local/post/pfadm', title='x')
    on_admin = _report(world, type=REPORT_TYPE_POST, suspect_post_id=theirs.id, suspect_user_id=world['member'].id,
                       in_community_id=post.community_id)
    response = _post(world, '/api/admin/mod-reports/handle', {'action': 'cw', 'id': on_admin.id})
    assert response.status_code == 400 and theirs.nsfw is not True
    post.deleted = True
    db.session.commit()
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'cw', 'id': report.id}).status_code == 422


@pytest.mark.parametrize('body, status', [({'action': 'delete', 'id': 1}, 403), ({'action': 'ignore'}, 422),
                                          ({'id': 1}, 422), ({'action': ['ignore'], 'id': 1}, 422),
                                          ({'action': 'ignore', 'id': 'x'}, 404),
                                          ({'action': 'ignore', 'id': 2147483648}, 404)])
def test_a_handling_pixelfed_refuses_is_refused(world, body, status):
    assert _post(world, '/api/admin/mod-reports/handle', body).status_code == status


def test_a_community_report_is_not_pixelfeds_to_handle(world):
    community = make_community('communityreport')
    report = _report(world, type=REPORT_TYPE_COMMUNITY, suspect_user_id=None, suspect_community_id=community.id,
                     in_community_id=community.id)
    assert _post(world, '/api/admin/mod-reports/handle', {'action': 'ignore', 'id': report.id}).status_code == 404


def test_no_autospam_is_ever_held(world):
    assert _get(world, '/api/admin/autospam/list').get_json() == []
    assert _post(world, '/api/admin/autospam/handle', {'action': 'approve', 'id': 1}).status_code == 404
    assert _post(world, '/api/admin/autospam/handle', {'action': 'nonsense', 'id': 1}).status_code == 422
    assert _post(world, '/api/admin/autospam/handle', {'action': 'approve'}).status_code == 422


def test_the_configuration_is_pixelfeds_config_cache_turned_off(world):
    assert _get(world, '/api/admin/config').status_code == 400
    response = _post(world, '/api/admin/config/update', {'key': 'pixelfed.open_registration', 'value': True})
    assert response.status_code == 400 and 'admin pages' in response.get_json()['error']


def test_the_users_are_the_users_pages_local_accounts(world):
    make_user(make_instance('far.example.test'), 'faraway')
    response = _get(world, '/api/admin/users/list')
    body = response.get_json()
    names = [entry['username'] for entry in body['data']]
    assert 'member' in names and 'staffer' in names and 'faraway' not in names
    assert all(set(entry) == ADMIN_USER_FIELDS for entry in body['data'])
    ids_listed = [int(entry['id']) for entry in body['data']]
    assert ids_listed == sorted(ids_listed, reverse=True) and len(ids_listed) <= 10
    member = next(entry for entry in body['data'] if entry['username'] == 'member')
    assert member['email'] == 'member@example.test' and member['app_register_ip'] == '192.0.2.7'
    assert member['email_verified_at'] is not None and member['is_admin'] is False
    assert member['two_factor_enabled'] is False
    assert body['meta']['per_page'] == 10 and body['links']['prev'] is None


def test_the_users_page_by_cursor_and_search(world):
    for n in range(12):
        make_user(None, f'pfpaged{n}', local=True)
    first = _get(world, '/api/admin/users/list?sort=asc').get_json()
    assert first['links']['next'].startswith('https://') and 'sort=asc' in first['links']['next']
    cursor = first['meta']['next_cursor']
    second = _get(world, f'/api/admin/users/list?sort=asc&cursor={cursor}').get_json()
    assert int(second['data'][0]['id']) > int(first['data'][-1]['id'])
    assert [entry['username'] for entry in _get(world, '/api/admin/users/list?q=pfpaged1').get_json()['data']] == \
        ['pfpaged11', 'pfpaged10', 'pfpaged1']
    last = _get(world, '/api/admin/users/list?q=pfpaged1').get_json()
    assert last['links']['next'] is None and last['meta']['next_cursor'] is None
    assert _get(world, '/api/admin/users/list?sort=sideways').status_code == 422
    for cursor in ('nope', '1' * 11, 'x' * 300):
        assert _get(world, f'/api/admin/users/list?cursor={cursor}').status_code == 400


def test_one_user_and_its_moderation_meta(world):
    _report(world)
    db.session.add(UserTotpSecret(user_id=world['member'].id, totp_secret='sealed'))
    db.session.commit()
    body = _get(world, f"/api/admin/users/get?user_id={world['member'].id}").get_json()
    assert body['data']['username'] == 'member' and body['data']['two_factor_enabled'] is True
    meta = body['meta']
    assert meta['report_count'] == 1 and meta['account']['id'] == str(world['member'].id)
    assert meta['moderation'] == {'unlisted': False, 'cw': False, 'no_autolink': False}
    assert meta['dms_sent'] is None and meta['remote_report_count'] is None


@pytest.mark.parametrize('raw', ['2147483000', 'nobody', '', '2147483648'])
def test_an_unknown_user_is_not_found(world, raw):
    assert _get(world, f'/api/admin/users/get?user_id={raw}').status_code == 404


def test_a_remote_account_is_no_pixelfed_user(world):
    remote = make_user(make_instance('far.example.test'), 'farperson')
    assert _get(world, f'/api/admin/users/get?user_id={remote.id}').status_code == 404


def test_deleting_is_the_users_pages_delete(world):
    response = _post(world, '/api/admin/users/action', {'action': 'delete', 'id': world['member'].id})
    assert response.status_code == 200 and response.get_json() == {'status': 200, 'msg': 'deleted'}
    db.session.expire_all()
    person = db.session.get(User, world['member'].id)
    assert person is None or person.deleted or person.banned


def test_the_first_account_and_an_admin_are_not_deleted(world):
    """A staffer may not delete an admin. An admin may delete another admin, but nobody the first account."""
    admin = make_admin(make_user(None, 'pfadmin', local=True))
    assert admin.id != 1
    for spared in (admin.id, 1):
        if spared == 1:
            make_admin(world['staffer'])
        response = _post(world, '/api/admin/users/action', {'action': 'delete', 'id': spared})
        assert response.status_code == 400, spared
        assert response.get_json()['error'] == 'Cannot moderate admin accounts'
        person = db.session.get(User, spared)
        db.session.refresh(person)
        assert not person.banned and not person.deleted


@pytest.mark.parametrize('action', ['no_autolink', 'refresh_stats'])
def test_moderation_piefed_has_no_form_of_is_refused(world, action):
    response = _post(world, '/api/admin/users/action', {'action': action, 'id': world['member'].id, 'value': True})
    assert response.status_code == 422 and 'PieFed' in response.get_json()['error']


@pytest.mark.parametrize('action, column, logged', [('unlisted', 'ban_posts', 'silence_user'),
                                                    ('cw', 'sensitized', 'sensitize_user')])
def test_unlisting_and_warning_an_account_toggle_its_states(world, action, column, logged):
    member = world['member']
    body = _post(world, '/api/admin/users/action', {'action': action, 'id': member.id}).get_json()
    assert getattr(member, column) is True and body['meta']['moderation'][action] is True
    assert set(body['data']) == ADMIN_USER_FIELDS and ModLog.query.filter_by(action=logged).count() == 1
    again = _post(world, '/api/admin/users/action', {'action': action, 'id': member.id}).get_json()
    assert getattr(member, column) is False and again['meta']['moderation'][action] is False
    assert _get(world, f'/api/admin/users/get?user_id={member.id}').get_json()['meta']['moderation'][action] is False


def test_checking_an_address_is_the_edit_pages(world):
    member = world['member']
    member.verified = False
    db.session.commit()
    with patch('app.shared.admin.finalize_user_setup') as finalize:
        response = _post(world, '/api/admin/users/action', {'action': 'verify_email', 'id': member.id})
    assert response.status_code == 200 and member.verified is True and finalize.call_count == 1


def test_an_address_waiting_on_its_application_is_not_checked_here(world):
    member = world['member']
    member.verified = False
    db.session.add(UserRegistration(user_id=member.id, answer='hi', status=0))
    db.session.commit()
    response = _post(world, '/api/admin/users/action', {'action': 'verify_email', 'id': member.id})
    assert response.status_code == 422 and member.verified is False


def test_no_state_is_set_on_an_admin_or_oneself(world):
    admin = make_admin(make_user(None, 'pfanotheradmin', local=True))
    for action in ('unlisted', 'cw', 'verify_email'):
        response = _post(world, '/api/admin/users/action', {'action': action, 'id': admin.id})
        assert response.status_code == 400 and response.get_json()['error'] == 'Cannot moderate admin accounts'
    response = _post(world, '/api/admin/users/action', {'action': 'cw', 'id': world['staffer'].id})
    assert response.status_code == 400 and world['staffer'].sensitized is not True


@pytest.mark.parametrize('body', [{'action': 'bogus', 'id': 1}, {'action': 'delete'}])
def test_an_action_pixelfed_refuses_is_refused(world, body):
    assert _post(world, '/api/admin/users/action', body).status_code == 422


def test_an_action_on_nobody_is_not_found(world):
    assert _post(world, '/api/admin/users/action', {'action': 'delete', 'id': 2147483000}).status_code == 404


def test_an_action_reads_a_form_too(world):
    response = world['client'].post('/api/admin/users/action', data={'action': 'no_autolink', 'id': world['member'].id},
                                    headers={'Authorization': f"Bearer {world['admin_token']}"})
    assert response.status_code == 422


def test_the_profiles_are_every_account_the_users_page_lists(world):
    far = make_user(make_instance('far.example.test'), 'pffaraway')
    banned = make_user(None, 'pfbanned', local=True)
    banned.banned = True
    db.session.commit()
    data = _get(world, '/api/admin/profiles/list').get_json()['data']
    by_name = {entry['username']: entry for entry in data}
    assert 'pffaraway' in by_name and 'member' in by_name and 'pfbanned' not in by_name
    assert by_name['pffaraway']['id'] == str(far.id)
    assert by_name['pffaraway']['domain'] == 'far.example.test' and by_name['member']['domain'] is None
    assert by_name['member']['limits'] == {'exist': False, 'autocw': False, 'unlisted': False, 'no_autolink': False,
                                           'banned': False}
    assert 'email' not in by_name['member']
    remote = [entry['username'] for entry in _get(world, '/api/admin/profiles/list?filter=remote').get_json()['data']]
    assert remote == ['pffaraway']
    local = [entry['username'] for entry in _get(world, '/api/admin/profiles/list?filter=local').get_json()['data']]
    assert 'pffaraway' not in local and 'member' in local
    assert [entry['username'] for entry in _get(world, '/api/admin/profiles/list?q=@pffar').get_json()['data']] == \
        ['pffaraway']
    ascending = [int(entry['id']) for entry in
                 _get(world, '/api/admin/profiles/list?sort=asc&sort_by=followers_count').get_json()['data']]
    assert ascending == sorted(ascending)
    for bad in ('sort=up', 'sort_by=size', 'filter=odd', 'q=' + 'x' * 121):
        assert _get(world, f'/api/admin/profiles/list?{bad}').status_code == 422


def test_one_profile_and_its_reports(world):
    _report(world)
    _report(world, status=REPORT_STATE_RESOLVED)
    body = _get(world, f"/api/admin/profiles/get?id={world['member'].id}").get_json()
    assert body['data']['username'] == 'member'
    assert body['meta'] == {'report_count': 2, 'open_report_count': 1, 'autospam_count': 0, 'is_admin': False}
    assert _get(world, '/api/admin/profiles/get?id=2147483000').status_code == 404


def test_a_profiles_limits_are_its_states(world):
    far = make_user(make_instance('far.example.test'), 'pfremote')
    for person in (world['member'], far):
        response = _post(world, '/api/admin/profiles/moderate', {'id': person.id, 'key': 'unlisted', 'value': True})
        assert response.status_code == 200 and response.get_json()['limits']['unlisted'] is True
        response = _post(world, '/api/admin/profiles/moderate', {'id': person.id, 'key': 'cw', 'value': 'true'})
        assert response.get_json()['limits'] == {'exist': True, 'autocw': True, 'unlisted': True,
                                                 'no_autolink': False, 'banned': False}
        response = _post(world, '/api/admin/profiles/moderate', {'id': person.id, 'key': 'cw', 'value': 0})
        assert response.get_json()['limits']['autocw'] is False and person.sensitized is False
    response = _post(world, '/api/admin/profiles/moderate', {'id': world['member'].id, 'key': 'no_autolink',
                                                             'value': True})
    assert response.status_code == 422 and 'PieFed' in response.get_json()['error']
    assert _post(world, '/api/admin/profiles/moderate', {'id': world['member'].id, 'key': 'cw', 'value': 'maybe'}
                 ).status_code == 422
    admin = make_admin(make_user(None, 'pfprofileadmin', local=True))
    assert _post(world, '/api/admin/profiles/moderate', {'id': admin.id, 'key': 'cw', 'value': 1}).status_code == 400
    assert _post(world, '/api/admin/profiles/moderate', {'id': world['staffer'].id, 'key': 'cw', 'value': 1}
                 ).status_code == 400
    assert _post(world, '/api/admin/profiles/moderate', {'id': world['member'].id, 'key': 'banned', 'value': 1}
                 ).status_code == 422
    assert _post(world, '/api/admin/profiles/moderate', {'id': world['member'].id, 'key': 'cw'}).status_code == 422
    assert _post(world, '/api/admin/profiles/moderate', {'id': 2147483000, 'key': 'cw', 'value': 1}
                 ).status_code == 404


def test_the_instances_are_the_instances_pages(world):
    far = make_instance('far.example.test', 'pixelfed')
    far.admin_note = 'noisy'
    db.session.commit()
    body = _get(world, '/api/admin/instances/list').get_json()
    entry = next(row for row in body['data'] if row['domain'] == 'far.example.test')
    assert set(entry) == ADMIN_INSTANCE_FIELDS and entry['software'] == 'pixelfed' and entry['notes'] == 'noisy'
    assert entry['banned'] is False and entry['user_count'] == 0 and entry['status_count'] == 0
    assert _get(world, f'/api/admin/instances/get?id={far.id}').get_json()['domain'] == 'far.example.test'
    for raw in ('2147483000', 'x', ''):
        assert _get(world, f'/api/admin/instances/get?id={raw}').status_code == 404


def test_an_instance_note_needs_the_edit_pages_permission(world):
    narrow = _role('NoNotes', 'change instance settings')
    set_setting(admin_scopes.SETTING, narrow.id)
    grant_role(world['staffer'], narrow)
    far = make_instance('far.example.test')
    far.admin_note = 'secret'
    db.session.commit()
    assert _get(world, f'/api/admin/instances/get?id={far.id}').get_json()['notes'] is None


def test_the_instances_filter_sort_and_page(world):
    for n in range(12):
        make_instance(f'i{n:02d}.example.test')
    db.session.add(BannedInstances(domain='i03.example.test'))
    db.session.commit()
    banned = _get(world, '/api/admin/instances/list?filter=banned').get_json()['data']
    assert [row['domain'] for row in banned] == ['i03.example.test'] and banned[0]['banned'] is True
    assert _get(world, '/api/admin/instances/list?filter=unlisted').get_json()['data'] == []
    silenced = Instance.query.filter_by(domain='i05.example.test').one()
    silenced.silenced = True
    db.session.commit()
    assert [row['domain'] for row in _get(world, '/api/admin/instances/list?filter=unlisted').get_json()['data']] \
        == ['i05.example.test']
    assert _get(world, '/api/admin/instances/list?filter=auto_cw').get_json()['data'] == []
    assert [row['domain'] for row in _get(world, '/api/admin/instances/list?q=i1').get_json()['data']] == \
        ['i11.example.test', 'i10.example.test']
    first = _get(world, '/api/admin/instances/list?sort_by=domain&sort=asc&q=example.test').get_json()
    names = [row['domain'] for row in first['data']]
    assert names == sorted(names) and len(names) == 10
    second = _get(world, f"/api/admin/instances/list?sort_by=domain&sort=asc&q=example.test"
                         f"&cursor={first['meta']['next_cursor']}").get_json()
    assert all(row['domain'] > names[-1] for row in second['data'])
    by_count = _get(world, '/api/admin/instances/list?sort_by=user_count').get_json()['data']
    assert [row['id'] for row in by_count] == sorted((row['id'] for row in by_count), reverse=True)
    for bad in ('sort=up', 'sort_by=size', 'filter=odd'):
        assert _get(world, f'/api/admin/instances/list?{bad}').status_code == 422


def test_a_local_only_domains_instance_is_not_listed_off_its_own_storefront(world):
    onion = SiteDomain(domain='hidden.pf.example.test', scheme='http', federates=False)
    db.session.add(onion)
    db.session.commit()
    clear_domain_cache()
    row = Instance.query.filter_by(domain='hidden.pf.example.test').first()
    assert row is not None
    listed = [entry['domain'] for entry in _get(world, '/api/admin/instances/list?q=hidden').get_json()['data']]
    assert listed == []
    assert _get(world, f'/api/admin/instances/get?id={row.id}').status_code == 404


def test_banning_is_the_federation_pages_blocklist(world):
    far = make_instance('far.example.test')
    response = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'banned', 'value': True})
    assert response.status_code == 200 and response.get_json()['banned'] is True
    assert BannedInstances.query.filter_by(domain='far.example.test').count() == 1
    assert ModLog.query.count() >= 1
    again = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'banned', 'value': 'true'})
    assert again.get_json()['banned'] is True and BannedInstances.query.count() == 1
    lifted = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'banned', 'value': '0'})
    assert lifted.get_json()['banned'] is False and BannedInstances.query.count() == 0
    still = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'banned', 'value': False})
    assert still.get_json()['banned'] is False


def test_warning_an_instance_has_no_piefed_form(world):
    far = make_instance('far.example.test')
    response = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'auto_cw', 'value': True})
    assert response.status_code == 422 and 'PieFed' in response.get_json()['error']


def test_unlisting_an_instance_is_the_edit_pages_silencing(world):
    far = make_instance('far.example.test')
    community = make_community('pfsilenced')
    community.instance_id, community.show_all, community.show_popular = far.id, True, True
    far.trusted = False
    db.session.commit()
    response = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'unlisted', 'value': True})
    assert response.status_code == 200 and response.get_json()['unlisted'] is True
    db.session.refresh(community)
    assert far.silenced is True and community.show_all is False and community.show_popular is False
    assert ModLog.query.filter_by(action='edit_instance').count() == 1
    _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'unlisted', 'value': True})
    assert ModLog.query.filter_by(action='edit_instance').count() == 1   # nothing changed: nothing logged
    lifted = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'unlisted', 'value': False})
    db.session.refresh(community)
    assert lifted.get_json()['unlisted'] is False and community.show_all is True and community.show_popular is False


def test_unlisting_an_instance_needs_the_edit_pages_permission(world):
    narrow = _role('NoInstances', 'change instance settings')
    set_setting(admin_scopes.SETTING, narrow.id)
    holder = make_user(None, 'pfnoinstances', local=True)
    grant_role(holder, narrow)
    far = make_instance('far.example.test')
    response = _post(world, '/api/admin/instances/moderate', {'id': far.id, 'key': 'unlisted', 'value': True},
                     world['token'](holder))
    assert response.status_code == 403 and far.silenced is not True


@pytest.mark.parametrize('body', [{'key': 'banned', 'value': True}, {'id': 1, 'key': 'odd', 'value': True},
                                  {'id': 1, 'key': 'banned'}, {'id': 1, 'key': 'banned', 'value': ''},
                                  {'id': 1, 'key': 'banned', 'value': 'perhaps'}])
def test_a_moderation_pixelfed_refuses_is_refused(world, body):
    assert _post(world, '/api/admin/instances/moderate', body).status_code == 422


def test_a_moderation_of_nothing_is_not_found(world):
    response = _post(world, '/api/admin/instances/moderate', {'id': 2147483000, 'key': 'banned', 'value': True})
    assert response.status_code == 404


def test_this_sites_own_domain_is_not_blocked(world):
    own = Instance.query.filter_by(domain='test.piefed.local').first() or make_instance('test.piefed.local')
    with patch('app.mastodon.pixelfed_admin.domain_for_host', return_value=object()):
        response = _post(world, '/api/admin/instances/moderate', {'id': own.id, 'key': 'banned', 'value': True})
    assert response.status_code == 422 and BannedInstances.query.count() == 0


def _split(world, limited):
    """Two domains, a person homed on each, and a holder of every permission instance-wide except those in `limited`,
    which their role holds on x alone.
    """
    x = SiteDomain(domain='x.pfsplit.example.test', scheme='https', federates=True)
    y = SiteDomain(domain='y.pfsplit.example.test', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    homed = {}
    for tag, domain, ip in (('x', x, '198.51.100.1'), ('y', y, '198.51.100.2')):
        person = make_user(None, f'{tag}pfsplit', local=True)
        person.site_domain_id, person.ip_address, person.email = domain.id, ip, f'{tag}pfsplit@example.test'
        db.session.commit()
        homed[tag] = person
    role = _role('SplitRole', *EVERYTHING)
    for row in RolePermission.query.filter_by(role_id=role.id):
        if row.permission in limited:
            row.all_domains = False
            row.domains = [RolePermissionDomain(role_id=role.id, permission=row.permission, site_domain_id=x.id)]
    db.session.commit()
    set_setting(admin_scopes.SETTING, role.id)
    holder = make_user(None, 'pfsplitadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, role)
    return {**homed, 'token': world['token'](holder)}


def test_a_domain_scoped_admin_sees_and_acts_on_their_domain_alone(world):
    split = _split(world, ('administer all users', 'view user details'))
    token = split['token']
    _report(world, suspect_user_id=split['x'].id)
    _report(world, suspect_user_id=split['y'].id)
    listed = {entry['username'] for entry in _get(world, '/api/admin/users/list', token).get_json()['data']}
    assert 'xpfsplit' in listed and 'ypfsplit' not in listed and 'member' not in listed
    assert _get(world, f"/api/admin/users/get?user_id={split['y'].id}", token).status_code == 404
    assert _get(world, f"/api/admin/users/get?user_id={split['x'].id}", token).status_code == 200
    targets = [entry['account']['username'] for entry in
               _get(world, '/api/admin/mod-reports/list', token).get_json()]
    assert targets == ['xpfsplit']
    stats = _get(world, '/api/admin/stats', token).get_json()
    assert stats['reports'] == 1 and stats['users'] == 2   # x's person and the holder
    assert _post(world, '/api/admin/users/action', {'action': 'delete', 'id': split['y'].id}, token).status_code == 404
    assert db.session.get(User, split['y'].id).banned is not True


def test_a_domain_scoped_admin_sees_no_address_of_another_domains_person(world):
    """This role administers users everywhere but may see their details on x alone."""
    split = _split(world, ('view user details',))
    by_name = {entry['username']: entry for entry in
               _get(world, '/api/admin/users/list?q=pfsplit', split['token']).get_json()['data']}
    assert by_name['xpfsplit']['app_register_ip'] == '198.51.100.1'
    assert by_name['ypfsplit']['app_register_ip'] is None
    assert by_name['ypfsplit']['email'] == 'ypfsplit@example.test'


def test_no_email_without_administering_the_person(world):
    """The role administers users on x alone. The account list is widened by a mock so that y's person appears; the
    row must still carry no personal data.
    """
    split = _split(world, ('administer all users',))
    with patch('app.mastodon.pixelfed_admin.shared_admin.accounts',
               side_effect=lambda actor: User.query.filter(User.deleted.is_(False))):
        entry = next(row for row in _get(world, '/api/admin/users/list?q=pfsplit', split['token']).get_json()['data']
                     if row['username'] == 'ypfsplit')
    assert entry['email'] == '' and entry['email_verified_at'] is None and entry['two_factor_enabled'] is False


def test_an_instance_wide_admin_sees_everything(world):
    split = _split(world, ('view user details', 'administer all users'))
    make_admin(world['staffer'])
    entry = next(row for row in _get(world, '/api/admin/users/list?q=pfsplit').get_json()['data']
                 if row['username'] == 'ypfsplit')
    assert entry['email'] == 'ypfsplit@example.test' and entry['app_register_ip'] == '198.51.100.2'
    assert split['y'].id == int(entry['id'])


def test_an_id_naming_a_hidden_account_answers_as_one_naming_nobody(world):
    closed = SiteDomain(domain='closed.pfuser.example.test', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    hidden = make_user(None, 'pfhiddenuser', local=True)
    hidden.site_domain_id = closed.id
    db.session.commit()
    answers = [_get(world, f'/api/admin/users/get?user_id={raw}') for raw in (hidden.id, 2147483000, 'nobody')]
    assert {response.status_code for response in answers} == {404}
    assert len({response.get_data() for response in answers}) == 1
    assert 'pfhiddenuser' not in str(_get(world, '/api/admin/users/list?q=pfhidden').get_json())
    action = [_post(world, '/api/admin/users/action', {'action': 'delete', 'id': raw}) for raw in (hidden.id, 2147483000)]
    assert {response.get_data() for response in action} == {action[0].get_data()}
    assert db.session.get(User, hidden.id).banned is not True


def test_a_report_id_out_of_reach_answers_as_none(world):
    split = _split(world, ('administer all users',))
    theirs = _report(world, suspect_user_id=split['y'].id)
    answers = [_post(world, '/api/admin/mod-reports/handle', {'action': 'ignore', 'id': raw}, split['token'])
               for raw in (theirs.id, 2147483000)]
    assert {response.status_code for response in answers} == {404}
    assert answers[0].get_data() == answers[1].get_data()
    assert db.session.get(Report, theirs.id).status == REPORT_STATE_NEW


def test_a_path_pixelfed_has_not_got_stays_refused(world):
    assert _get(world, '/api/admin/nothing/here').status_code == 403
    assert _post(world, '/api/admin/nothing/here').status_code == 403
