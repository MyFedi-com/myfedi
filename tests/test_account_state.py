"""An admin's states short of a ban, and warnings (app.shared.account_state; owner instruction 2026-11-30): Mastodon's
admin `disable`, `silence`, `sensitive`, their reverses and warnings, the admin's edit page, and each state's effect
wherever PieFed signs someone in or takes a post."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g, session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import inspect

from app import db
from app.constants import COMMUNITY_KIND_MICROBLOGS, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import AccountWarning, ModLog, Notification, Post, Report, Role, RolePermission, Site, User, \
    load_user
from app.oauth_server import admin_scopes, tokens
from app.shared import account_state
from app.utils import set_setting
from app.shared.new_content import new_post
from tests.factories import grant_role, make_admin, make_community, make_instance, make_user
from tests.schema_history import load_revision

ADMIN_SCOPES = 'read write admin:read admin:write'
PASSWORD = 'a-good-password'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    staff = _role('Staff', 'administer all users', 'ban users')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'stateadmin', local=True)
    grant_role(staffer, staff)
    member = make_user(None, 'statemember', local=True)
    member.set_password(PASSWORD)
    remote = make_user(make_instance('remote.example.test'), 'stateremote')
    db.session.commit()

    def token(person, scope=ADMIN_SCOPES):
        return tokens.issue_token(registered, person, scope)[0]

    return SimpleNamespace(staff=staff, staffer=staffer, member=member, remote=remote, token=token,
                           admin_token=token(staffer), app=registered, client=app.test_client(), flask=app)


def _post(world, path, body=None, token=None):
    return world.client.post(path, json=body or {}, headers={'Authorization': f'Bearer {token or world.admin_token}'})


def _get(world, path, token=None):
    return world.client.get(path, headers={'Authorization': f'Bearer {token or world.admin_token}'})


def _fresh(person):
    db.session.expire_all()
    return db.session.get(User, person.id)


# The shared rules ----------------------------------------------------------------------------------------------------

def test_each_state_is_set_lifted_and_logged_once(world):
    member = world.member
    account_state.set_login_disabled(world.staffer, member, True)
    account_state.set_login_disabled(world.staffer, member, True)   # twice is once
    account_state.set_silenced(world.staffer, member, True)
    account_state.set_sensitized(world.staffer, member, True)
    member = _fresh(member)
    assert member.login_disabled and member.ban_posts and member.ban_comments and member.sensitized
    assert account_state.is_silenced(member)
    account_state.set_login_disabled(world.staffer, member, False)
    account_state.set_silenced(world.staffer, member, False)
    account_state.set_silenced(world.staffer, member, False)
    account_state.set_sensitized(world.staffer, member, False)
    member = _fresh(member)
    assert not (member.login_disabled or member.ban_posts or member.ban_comments or member.sensitized)
    logged = [row.action for row in ModLog.query.order_by(ModLog.id)]
    assert logged == ['disable_user', 'silence_user', 'sensitize_user', 'enable_user', 'unsilence_user',
                      'unsensitize_user']
    assert ModLog.query.filter_by(public=True).count() == 0


def test_a_half_silenced_account_is_not_silenced_and_silencing_completes_it(world):
    world.member.ban_posts = True
    db.session.commit()
    assert not account_state.is_silenced(world.member)
    account_state.set_silenced(world.staffer, world.member, True)
    assert account_state.is_silenced(_fresh(world.member))


@pytest.mark.parametrize('change', [account_state.set_login_disabled, account_state.set_silenced,
                                    account_state.set_sensitized])
def test_nobody_changes_their_own_state_or_the_first_accounts(world, change):
    with pytest.raises(account_state.StateRefused):
        change(world.staffer, world.staffer, True)
    first = db.session.get(User, 1)
    with pytest.raises(account_state.StateRefused):
        change(world.staffer, first, True)


def test_only_a_local_login_is_disabled(world):
    with pytest.raises(account_state.StateRefused):
        account_state.set_login_disabled(world.staffer, world.remote, True)
    account_state.set_sensitized(world.staffer, world.remote, True)   # what arrives from it is marked
    assert _fresh(world.remote).sensitized


def test_a_warning_is_kept_and_told_to_a_local_account(world):
    warning = account_state.warn(world.staffer, world.member, 'none', '  mind the rules  ')
    assert (warning.text, warning.action, warning.account_id) == ('mind the rules', 'none', world.staffer.id)
    note = Notification.query.filter_by(user_id=world.member.id, subtype='account_warning').one()
    assert note.url == '/user/warnings' and _fresh(world.member).unread_notifications == 1
    assert ModLog.query.filter_by(action='warn_user').count() == 1
    assert [row.id for row in account_state.warnings_of(world.member)] == [warning.id]


@pytest.mark.parametrize('case', ['empty', 'remote', 'self', 'unknown'])
def test_a_warning_is_refused_where_it_reaches_nobody(world, case):
    target = {'remote': world.remote, 'self': world.staffer}.get(case, world.member)
    with pytest.raises(account_state.StateRefused):
        account_state.warn(world.staffer, target, 'bogus' if case == 'unknown' else 'none',
                           '' if case == 'empty' else 'words')
    assert AccountWarning.query.count() == 0


def test_an_actions_record_on_a_remote_account_tells_nobody(world):
    account_state.warn(world.staffer, world.remote, 'suspend', '')
    assert AccountWarning.query.count() == 1 and Notification.query.count() == 0
    assert ModLog.query.filter_by(action='warn_user').count() == 0


# A disabled login signs in nowhere -----------------------------------------------------------------------------------

def _disable(world):
    account_state.set_login_disabled(world.staffer, world.member, True)
    return _fresh(world.member)


def test_a_disabled_accounts_tokens_stop_acting(world):
    access = world.token(world.member, 'read')
    jwt = world.member.encode_jwt_token()
    assert world.client.get('/api/v1/accounts/verify_credentials',
                            headers={'Authorization': f'Bearer {access}'}).status_code == 200
    member = _disable(world)
    assert not tokens.usable_user(member)
    assert world.client.get('/api/v1/accounts/verify_credentials',
                            headers={'Authorization': f'Bearer {access}'}).status_code == 401
    from app.utils import Authorised, authorise_api_user
    for auth in (f'Bearer {jwt}', Authorised(member)):
        with world.flask.test_request_context():
            with pytest.raises(Exception, match='incorrect_login'):
                authorise_api_user(auth)


def test_a_disabled_account_has_no_web_session(world):
    assert load_user(str(world.member.id)) is not None
    _disable(world)
    assert load_user(str(world.member.id)) is None
    assert load_user('99999') is None


def test_a_disabled_account_logs_in_by_no_password(world, monkeypatch):
    monkeypatch.setitem(world.flask.config, 'ENABLE_ALPHA_API', 'true')
    body = {'username': 'statemember', 'password': PASSWORD}
    assert world.client.post('/api/alpha/user/login', json=body).status_code == 200
    _disable(world)
    refused = world.client.post('/api/alpha/user/login', json=body)
    assert refused.status_code == 400 and refused.get_json()['message'] == 'incorrect_login'


def test_the_web_login_refuses_a_disabled_account(world):
    from app.auth.util import refuse_if_banned
    with world.flask.test_request_context():
        g.site = db.session.get(Site, 1)
        assert refuse_if_banned(world.member, '192.0.2.1') is True
        member = _disable(world)
        assert refuse_if_banned(member, '192.0.2.1') is False


def test_a_connected_account_login_refuses_a_disabled_account(world):
    from app.auth.oauth_util import handle_oauth_authorize
    world.member.google_oauth_id = 'g-disabled'
    db.session.commit()
    _disable(world)
    with world.flask.test_request_context():
        g.site = db.session.get(Site, 1)
        g.site.registration_mode = 'Open'
        with patch('app.auth.oauth_util.get_token_and_user_info', return_value=('t', {'id': 'g-disabled'})), \
                patch('app.auth.oauth_util.can_user_register', return_value=True), \
                patch('app.auth.oauth_util.get_country', return_value=None), \
                patch('app.auth.oauth_util.finalize_user_login') as login_:
            response = handle_oauth_authorize('google', 'x', 'google_oauth_id')
    assert response.status_code == 302 and '/auth/login' in response.headers['Location']
    login_.assert_not_called()


# A sensitized account's posts are marked -----------------------------------------------------------------------------

def test_a_sensitized_accounts_new_post_is_marked(world):
    make_community('microblogs').kind = COMMUNITY_KIND_MICROBLOGS
    poster = make_user(None, 'stateposter', local=True, with_keys=True)
    db.session.commit()
    account_state.set_sensitized(world.staffer, poster, True)
    access = world.token(poster, 'read write')
    response = world.client.post('/api/v1/statuses', json={'status': 'look at this'},
                                 headers={'Authorization': f'Bearer {access}'})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['sensitive'] is True
    assert Post.query.filter_by(user_id=poster.id).one().nsfw is True


def test_what_arrives_from_a_sensitized_account_is_marked(world):
    g.site = db.session.get(Site, 1)
    g.admin_ids = []
    community = make_community('stateland')
    author = world.remote
    author.sensitized = True
    db.session.commit()
    public = 'https://www.w3.org/ns/activitystreams#Public'
    document = {'id': 'https://remote.example.test/p/1', 'type': 'Page', 'name': 'a post',
                'attributedTo': author.ap_profile_id, 'to': [public], 'published': '2026-01-01T00:00:00Z',
                'content': '<p>body</p>', 'sensitive': False}
    post = new_post(author, community, {'id': 'https://remote.example.test/c/1', 'type': 'Create', 'to': [public],
                                        'object': document})
    assert post.nsfw is True
    from app.activitypub.util import update_post_from_activity
    post.nsfw = False
    db.session.commit()
    update_post_from_activity(post, {'object': {**document, 'content': '<p>edited</p>', 'sensitive': False}})
    assert post.nsfw is True
    author.sensitized = False
    update_post_from_activity(post, {'object': {**document, 'content': '<p>again</p>', 'sensitive': False}})
    assert post.nsfw is False


# Mastodon's admin API ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('kind, column', [('disable', 'login_disabled'), ('sensitive', 'sensitized'),
                                          ('silence', 'ban_comments')])
def test_mastodons_actions_set_the_state_and_record_a_warning(world, kind, column):
    response = _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': kind, 'text': 'why'})
    assert response.status_code == 200 and response.get_json() == {}
    assert getattr(_fresh(world.member), column) is True
    warning = AccountWarning.query.one()
    assert (warning.action, warning.text) == (kind, 'why')
    entity = _get(world, f'/api/v1/admin/accounts/{world.member.id}').get_json()
    field = {'disable': 'disabled', 'sensitive': 'sensitized', 'silence': 'silenced'}[kind]
    assert entity[field] is True


@pytest.mark.parametrize('kind, lift, column', [('disable', 'enable', 'login_disabled'),
                                                ('sensitive', 'unsensitive', 'sensitized'),
                                                ('silence', 'unsilence', 'ban_posts')])
def test_each_state_is_lifted(world, kind, lift, column):
    _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': kind})
    response = _post(world, f'/api/v1/admin/accounts/{world.member.id}/{lift}')
    assert response.status_code == 200 and response.get_json()['username'] == 'statemember'
    assert getattr(_fresh(world.member), column) is False


def test_the_accounts_list_filters_by_each_state(world):
    other = make_user(None, 'stateother', local=True)
    for kind in ('disable', 'sensitive', 'silence'):
        _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': kind})
    for v1, v2 in (('disabled', 'disabled'), ('sensitized', None), ('silenced', 'silenced')):
        names = {entry['username'] for entry in _get(world, f'/api/v1/admin/accounts?{v1}=true').get_json()}
        assert names == {'statemember'}
        if v2:
            names = {entry['username'] for entry in _get(world, f'/api/v2/admin/accounts?status={v2}').get_json()}
            assert names == {'statemember'}
    assert other.user_name not in names


def test_a_warning_alone_is_a_warning(world):
    report = Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=world.staffer.id,
                    suspect_user_id=world.member.id, status=REPORT_STATE_NEW)
    db.session.add(report)
    db.session.commit()
    response = _post(world, f'/api/v1/admin/accounts/{world.member.id}/action',
                     {'type': 'none', 'text': 'stop it', 'report_id': str(report.id)})
    assert response.status_code == 200
    warning = AccountWarning.query.one()
    assert (warning.action, warning.text, warning.report_id) == ('none', 'stop it', report.id)
    assert db.session.get(Report, report.id).status == REPORT_STATE_RESOLVED
    assert _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': 'none'}).status_code == 200
    assert AccountWarning.query.count() == 1   # nothing done, nothing said: nothing kept


def test_mastodon_refusals(world):
    assert _post(world, f'/api/v1/admin/accounts/{world.remote.id}/action', {'type': 'disable'}).status_code == 422
    assert _post(world, f'/api/v1/admin/accounts/{world.remote.id}/action',
                 {'type': 'none', 'text': 'hi'}).status_code == 422
    assert _post(world, f'/api/v1/admin/accounts/{world.staffer.id}/enable').status_code == 422
    assert _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': 'bogus'}).status_code == 422
    assert _post(world, '/api/v1/admin/accounts/99999/action', {'type': 'silence'}).status_code == 404


def test_only_an_admin_changes_an_admins_state(world):
    boss = make_admin(make_user(None, 'stateboss', local=True))
    for path, body in (('action', {'type': 'silence'}), ('action', {'type': 'none', 'text': 'x'}),
                       ('unsilence', None)):
        assert _post(world, f'/api/v1/admin/accounts/{boss.id}/{path}', body).status_code == 403
    assert not _fresh(boss).ban_posts and AccountWarning.query.count() == 0


def test_a_role_without_the_users_page_changes_no_state(world):
    narrow = _role('Bans only', 'ban users')
    set_setting(admin_scopes.SETTING, narrow.id)
    holder = make_user(None, 'statebans', local=True)
    grant_role(holder, narrow)
    token = world.token(holder)
    assert _post(world, f'/api/v1/admin/accounts/{world.member.id}/action', {'type': 'disable'}, token
                 ).status_code == 403
    assert _post(world, f'/api/v1/admin/accounts/{world.member.id}/enable', None, token).status_code == 403


# The web ------------------------------------------------------------------------------------------------------------

def _logged_in(app, user):
    """A client signed in as `user`, holding a CSRF token its forms send (`client.csrf`)."""
    client = app.test_client()
    with app.test_request_context():
        g.pop('csrf_token', None)   # the fixture's app context keeps an earlier client's
        client.csrf = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['csrf_token'] = raw
    return client


def _edit_form(client, user, **changes):
    form = {'csrf_token': client.csrf, 'bot': '', 'verified': 'y' if user.verified else '', 'hide_nsfw': '1', 'hide_nsfl': '1',
            'admin_note': '', 'submit': 'Save'}
    form.update({key: 'y' for key, on in changes.items() if on})
    return form


def test_the_edit_page_sets_and_shows_both_new_states(world):
    admin = make_admin(make_user(None, 'stateweb', local=True))
    client = _logged_in(world.flask, admin)
    page = client.get(f'/admin/user/{world.member.id}/edit')
    assert page.status_code == 200 and b'login_disabled' in page.data and b'id="warn-user"' in page.data
    response = client.post(f'/admin/user/{world.member.id}/edit',
                           data=_edit_form(client, world.member, login_disabled=True, sensitized=True))
    assert response.status_code == 302
    member = _fresh(world.member)
    assert member.login_disabled and member.sensitized
    assert b'checked' in client.get(f'/admin/user/{world.member.id}/edit').data
    client.post(f'/admin/user/{world.member.id}/edit', data=_edit_form(client, world.member))
    assert not _fresh(world.member).login_disabled


def test_the_edit_page_says_why_a_state_was_not_changed(world):
    admin = make_admin(make_user(None, 'stateself', local=True))
    client = _logged_in(world.flask, admin)
    client.post(f'/admin/user/{admin.id}/edit', data=_edit_form(client, admin, login_disabled=True))
    assert not _fresh(admin).login_disabled


def test_the_edit_page_warns_and_lists_the_warnings(world):
    admin = make_admin(make_user(None, 'statewarner', local=True))
    client = _logged_in(world.flask, admin)
    response = client.post(f'/admin/user/{world.member.id}/warn', data={'csrf_token': client.csrf, 'text': 'be kind', 'submit': 'Send'})
    assert response.status_code == 302 and AccountWarning.query.one().text == 'be kind'
    assert b'be kind' in client.get(f'/admin/user/{world.member.id}/edit').data
    client.post(f'/admin/user/{world.member.id}/warn', data={'csrf_token': client.csrf, 'text': ''})
    client.post(f'/admin/user/{admin.id}/warn', data={'csrf_token': client.csrf, 'text': 'to myself'})
    assert AccountWarning.query.count() == 1
    assert client.post('/admin/user/99999/warn', data={'csrf_token': client.csrf, 'text': 'x'}).status_code == 404


def test_the_warn_page_needs_the_users_pages_rule(world):
    boss = make_admin(make_user(None, 'statechief', local=True))
    plain = _role('Plain', 'administer all users')
    holder = make_user(None, 'stateplain', local=True)
    grant_role(holder, plain)
    client = _logged_in(world.flask, holder)
    response = client.post(f'/admin/user/{boss.id}/warn', data={'csrf_token': client.csrf, 'text': 'x'})
    assert response.status_code == 302 and 'permission' in response.headers['Location']
    assert AccountWarning.query.count() == 0


def test_the_account_sees_its_own_warnings(world):
    account_state.warn(world.staffer, world.member, 'none', 'a quiet word')
    account_state.warn(world.staffer, world.member, 'silence', '')
    page = _logged_in(world.flask, world.member).get('/user/warnings')
    assert page.status_code == 200 and b'a quiet word' in page.data and b'Posting limited' in page.data
    g.pop('_login_user', None)   # the fixture's app context would keep the first request's person
    other = _logged_in(world.flask, world.staffer).get('/user/warnings')
    assert b'a quiet word' not in other.data and b'No moderator has acted' in other.data
    g.pop('_login_user', None)
    assert world.client.get('/user/warnings').status_code == 302


# The migration -------------------------------------------------------------------------------------------------------

def test_the_migration_adds_and_removes_the_columns_and_the_table(world):
    migration = load_revision('402d1d231e40_*.py')
    assert migration.down_revision == '7427f50bb006'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            inspector = inspect(connection)
            assert 'account_warning' not in inspector.get_table_names()
            assert not {'login_disabled', 'sensitized'} & {column['name'] for column in inspector.get_columns('user')}
            migration.upgrade()
            inspector = inspect(connection)
            assert 'account_warning' in inspector.get_table_names()
            assert {'login_disabled', 'sensitized'} <= {column['name'] for column in inspector.get_columns('user')}
        connection.commit()
    person = make_user(None, 'statemig', local=True)
    assert person.login_disabled is False and person.sensitized is False
    account_state.warn(world.staffer, person, 'none', 'kept')
    Notification.query.filter_by(user_id=person.id).delete()
    db.session.delete(db.session.get(User, person.id))   # the account's warnings go with it
    db.session.commit()
    assert AccountWarning.query.count() == 0
