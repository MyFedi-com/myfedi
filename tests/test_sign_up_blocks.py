"""IP, e-mail domain and e-mail address blocks (app.shared.sign_up_blocks; owner instruction 2026-11-30): the admin's
sign-up blocks page, Mastodon's `ip_blocks`, `email_domain_blocks` and `canonical_email_blocks`, and their refusal at
sign-up, at an address change and at sign-in."""
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g, session
from flask_wtf.csrf import generate_csrf
from sqlalchemy import inspect

from app import db
from app.models import IpBan, ModLog, Role, RolePermission, Site, User
from app.tables.email_blocks import CanonicalEmailBlock, EmailDomainBlock
from app.oauth_server import admin_scopes, tokens
from app.shared import sign_up_blocks
from app.utils import set_setting
from tests.factories import grant_role, make_admin, make_user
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
    staff = _role('Blockers', 'manage blocklists')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'sbstaff', local=True)
    staffer.email = 'staff@own.example.test'
    grant_role(staffer, staff)
    member = make_user(None, 'sbmember', local=True)
    member.email = 'Jane.Doe+news@mail.example.test'
    member.set_password(PASSWORD)
    db.session.commit()
    return SimpleNamespace(staffer=staffer, member=member, registered=registered, flask=app, client=app.test_client(),
                           token=tokens.issue_token(registered, staffer, ADMIN_SCOPES)[0])


def _call(world, method, path, body=None, token=None):
    return getattr(world.client, method)(path, json=body if body is not None else {},
                                         headers={'Authorization': f'Bearer {token or world.token}'})


# Matching ------------------------------------------------------------------------------------------------------------

def test_an_address_is_canonical_in_every_spelling():
    assert sign_up_blocks.canonical_email(' Jane.Doe+news@Mail.Example.Test. ') == 'janedoe@mail.example.test'
    digest = hashlib.sha256(b'janedoe@mail.example.test').hexdigest()
    assert sign_up_blocks.canonical_hash('janedoe@mail.example.test') == digest
    for nothing in (None, '', 'no-at-sign', '@example.test', 'someone@'):
        assert sign_up_blocks.canonical_email(nothing) is None and sign_up_blocks.canonical_hash(nothing) is None
        # an address that cannot be read is refused at sign-up, as one whose domain cannot (the security review)
        assert sign_up_blocks.email_blocked(nothing) is bool(nothing)
    assert sign_up_blocks.canonical_email('+tag@example.test') is None
    assert sign_up_blocks.email_blocked('a@b@c')   # refused at sign-up; held, it is matched leniently


def test_a_domain_block_reaches_the_domains_under_it(world):
    sign_up_blocks.add_email_domain_block(world.staffer, 'Blocked.TEST')
    assert sign_up_blocks.email_blocked('a@blocked.test') and sign_up_blocks.email_blocked('a@deep.mx.blocked.test')
    assert not sign_up_blocks.email_blocked('a@notblocked.test')
    assert sign_up_blocks.normalised_domain('bücher.example.test') == 'xn--bcher-kva.example.test'
    assert sign_up_blocks.normalised_domain('\udcff.test') is None and sign_up_blocks.normalised_domain(5) is None


def test_an_address_block_reaches_every_spelling(world):
    sign_up_blocks.add_email_block(world.staffer, email='janedoe@mail.example.test')
    assert sign_up_blocks.email_blocked('Jane.Doe+other@MAIL.example.test')
    assert not sign_up_blocks.email_blocked('john@mail.example.test')
    assert sign_up_blocks.user_email_blocked(world.member)
    first = db.session.get(User, 1)
    first.email = 'jane.doe@mail.example.test'
    assert not sign_up_blocks.user_email_blocked(first)   # the first account is never refused


@pytest.mark.parametrize('raw, ip', [('192.0.2.7', '192.0.2.7'), ('192.0.2.7/32', '192.0.2.7'),
                                     ('2001:DB8::1/128', '2001:db8::1'), ('192.0.2.0/24', None), ('nonsense', None),
                                     ('', None), (None, None)])
def test_an_ip_block_is_one_address(raw, ip):
    assert sign_up_blocks.normalised_ip(raw) == ip


def test_each_block_is_made_refused_and_removed(world):
    ip = sign_up_blocks.add_ip_block(world.staffer, '192.0.2.9', ' spammer ', own_ip='192.0.2.1')
    assert (ip.ip_address, ip.notes) == ('192.0.2.9', 'spammer')
    for refused in (lambda: sign_up_blocks.add_ip_block(world.staffer, '192.0.2.9'),
                    lambda: sign_up_blocks.add_ip_block(world.staffer, '192.0.2.0/24'),
                    lambda: sign_up_blocks.add_ip_block(world.staffer, '192.0.2.1', own_ip='192.0.2.1'),
                    lambda: sign_up_blocks.add_email_domain_block(world.staffer, 'own.example.test'),
                    lambda: sign_up_blocks.add_email_domain_block(world.staffer, 'example.test'),
                    lambda: sign_up_blocks.add_email_domain_block(world.staffer, 'localhost'),
                    lambda: sign_up_blocks.add_email_domain_block(world.staffer, 'two words'),
                    lambda: sign_up_blocks.add_email_block(world.staffer, email='Staff@own.example.test'),
                    lambda: sign_up_blocks.add_email_block(world.staffer, email='not an address'),
                    lambda: sign_up_blocks.add_email_block(world.staffer, digest='abc'),
                    lambda: sign_up_blocks.add_email_block(world.staffer)):
        with pytest.raises(sign_up_blocks.BlockRefused):
            refused()
    domain = sign_up_blocks.add_email_domain_block(world.staffer, 'spam.example.test')
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.staffer, 'SPAM.example.test')
    digest = hashlib.sha256(b'x@example.test').hexdigest()
    address = sign_up_blocks.add_email_block(world.staffer, digest=digest.upper())
    assert address.canonical_email_hash == digest
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_block(world.staffer, email='x@example.test')
    sign_up_blocks.update_ip_block(world.staffer, ip, 'changed')
    assert ip.notes == 'changed'
    sign_up_blocks.remove_ip_block(world.staffer, ip)
    sign_up_blocks.remove_email_domain_block(world.staffer, domain)
    sign_up_blocks.remove_email_block(world.staffer, address)
    assert IpBan.query.count() == EmailDomainBlock.query.count() == CanonicalEmailBlock.query.count() == 0
    assert [row.action for row in ModLog.query.order_by(ModLog.id)] == [
        'add_ip_block', 'add_email_domain_block', 'add_email_block', 'remove_ip_block', 'remove_email_domain_block',
        'remove_email_block']
    assert ModLog.query.filter_by(public=True).count() == 0


def test_an_ip_block_is_asked_at_once(world):
    """The cached list of banned addresses is forgotten when one is added or removed."""
    from app.utils import banned_ip_addresses
    assert '192.0.2.44' not in banned_ip_addresses()
    block = sign_up_blocks.add_ip_block(world.staffer, '192.0.2.44')
    assert '192.0.2.44' in banned_ip_addresses()
    sign_up_blocks.remove_ip_block(world.staffer, block)
    assert '192.0.2.44' not in banned_ip_addresses()


# Where an address is refused -----------------------------------------------------------------------------------------

def test_sign_up_refuses_a_blocked_address(world, monkeypatch):
    from app.auth.util import email_or_username_refusal
    sign_up_blocks.add_email_domain_block(world.staffer, 'blocked.example.test')
    form = SimpleNamespace(hp_field=SimpleNamespace(data=''), real_email=SimpleNamespace(data='a@blocked.example.test'),
                           user_name=SimpleNamespace(data='newcomer'))
    with world.flask.test_request_context():
        assert email_or_username_refusal(form, []) is not None
        form.real_email.data = 'a@fine.example.test'
        assert email_or_username_refusal(form, []) is None


def test_sign_in_refuses_a_blocked_address(world, monkeypatch):
    monkeypatch.setitem(world.flask.config, 'ENABLE_ALPHA_API', 'true')
    body = {'username': 'sbmember', 'password': PASSWORD}
    assert world.client.post('/api/alpha/user/login', json=body).status_code == 200
    sign_up_blocks.add_email_domain_block(world.staffer, 'mail.example.test')
    assert world.client.post('/api/alpha/user/login', json=body).get_json()['message'] == 'incorrect_login'
    from app.auth.util import refuse_if_banned
    with world.flask.test_request_context():
        g.site = db.session.get(Site, 1)
        assert refuse_if_banned(world.member, '192.0.2.1') is False


def test_a_connected_account_is_refused_by_its_address(world):
    from app.auth.oauth_util import handle_oauth_authorize, refuse_banned_visitor
    sign_up_blocks.add_email_domain_block(world.staffer, 'mail.example.test')
    world.member.google_oauth_id = 'g-blocked'
    db.session.commit()
    with world.flask.test_request_context():
        g.site = db.session.get(Site, 1)
        assert refuse_banned_visitor('new@mail.example.test').status_code == 302
        assert refuse_banned_visitor('new@fine.example.test') is None
        assert refuse_banned_visitor() is None
        with patch('app.auth.oauth_util.get_token_and_user_info', return_value=('t', {'id': 'g-blocked'})), \
                patch('app.auth.oauth_util.can_user_register', return_value=True), \
                patch('app.auth.oauth_util.get_country', return_value=None), \
                patch('app.auth.oauth_util.finalize_user_login') as login_:
            handle_oauth_authorize('google', 'x', 'google_oauth_id')
    login_.assert_not_called()


def test_an_address_change_to_a_blocked_one_is_refused(world):
    from app.user.forms import ProfileForm
    sign_up_blocks.add_email_domain_block(world.staffer, 'blocked.example.test')
    with world.flask.test_request_context():
        from flask_login import login_user
        login_user(world.member)
        form = ProfileForm(meta={'csrf': False})
        from wtforms.validators import ValidationError
        with pytest.raises(ValidationError):
            form.validate_email(SimpleNamespace(data='me@blocked.example.test'))
        form.validate_email(SimpleNamespace(data='me@fine.example.test'))
        sign_up_blocks.add_email_domain_block(world.staffer, 'mail.example.test')
        form.validate_email(SimpleNamespace(data=world.member.email))   # keeping one's own address is no change


# Mastodon's admin API ------------------------------------------------------------------------------------------------

def test_mastodon_ip_blocks(world):
    made = _call(world, 'post', '/api/v1/admin/ip_blocks', {'ip': '192.0.2.10/32', 'comment': 'spam'})
    assert made.status_code == 200
    entity = made.get_json()
    assert {key: entity[key] for key in ('ip', 'severity', 'comment', 'expires_at')} == {
        'ip': '192.0.2.10/32', 'severity': 'no_access', 'comment': 'spam', 'expires_at': None}
    assert [row['id'] for row in _call(world, 'get', '/api/v1/admin/ip_blocks').get_json()] == [entity['id']]
    assert _call(world, 'get', f"/api/v1/admin/ip_blocks/{entity['id']}").get_json()['ip'] == '192.0.2.10/32'
    updated = _call(world, 'put', f"/api/v1/admin/ip_blocks/{entity['id']}", {'comment': 'still spam'})
    assert updated.get_json()['comment'] == 'still spam'
    assert _call(world, 'put', f"/api/v1/admin/ip_blocks/{entity['id']}", {'ip': '192.0.2.10'}).status_code == 200
    for body in ({'severity': 'sign_up_block'}, {'expires_in': 3600}, {'ip': '192.0.2.11'}):
        assert _call(world, 'put', f"/api/v1/admin/ip_blocks/{entity['id']}", body).status_code == 422
    assert _call(world, 'put', '/api/v1/admin/ip_blocks/99999', {}).status_code == 404
    for body in ({'ip': '192.0.2.12', 'severity': 'sign_up_requires_approval'},
                 {'ip': '192.0.2.12', 'expires_in': 86400}, {'ip': '192.0.2.0/24'}):
        assert _call(world, 'post', '/api/v1/admin/ip_blocks', body).status_code == 422
    assert _call(world, 'delete', f"/api/v1/admin/ip_blocks/{entity['id']}").get_json() == {}
    assert _call(world, 'delete', f"/api/v1/admin/ip_blocks/{entity['id']}").status_code == 404
    assert _call(world, 'get', f"/api/v1/admin/ip_blocks/{entity['id']}").status_code == 404


def test_an_ip_ban_made_by_a_ban_is_listed_as_it_is(world):
    db.session.add(IpBan(ip_address='not-an-address', notes=None))
    db.session.commit()
    entity = _call(world, 'get', '/api/v1/admin/ip_blocks').get_json()[0]
    assert entity['ip'] == 'not-an-address' and entity['comment'] == ''


def test_mastodon_email_domain_blocks(world):
    made = _call(world, 'post', '/api/v1/admin/email_domain_blocks', {'domain': 'spam.example.test'}).get_json()
    assert made['domain'] == 'spam.example.test' and made['history'] == []
    assert _call(world, 'post', '/api/v1/admin/email_domain_blocks',
                 {'domain': 'other.example.test', 'allow_with_approval': True}).status_code == 422
    assert _call(world, 'post', '/api/v1/admin/email_domain_blocks', {'domain': 'nope'}).status_code == 422
    assert len(_call(world, 'get', '/api/v1/admin/email_domain_blocks').get_json()) == 1
    assert _call(world, 'delete', f"/api/v1/admin/email_domain_blocks/{made['id']}").status_code == 200
    assert EmailDomainBlock.query.count() == 0


def test_mastodon_canonical_email_blocks(world):
    made = _call(world, 'post', '/api/v1/admin/canonical_email_blocks', {'email': 'Jane.Doe@mail.example.test'})
    digest = hashlib.sha256(b'janedoe@mail.example.test').hexdigest()
    assert made.get_json()['canonical_email_hash'] == digest
    matched = _call(world, 'post', '/api/v1/admin/canonical_email_blocks/test', {'email': 'janedoe+x@mail.example.test'})
    assert [row['canonical_email_hash'] for row in matched.get_json()] == [digest]
    assert _call(world, 'post', '/api/v1/admin/canonical_email_blocks/test', {'email': 'b@x.example.test'}).get_json() \
        == []
    assert _call(world, 'post', '/api/v1/admin/canonical_email_blocks/test', {}).get_json() == []
    by_hash = _call(world, 'post', '/api/v1/admin/canonical_email_blocks',
                    {'canonical_email_hash': hashlib.sha256(b'z@example.test').hexdigest()})
    assert by_hash.status_code == 200
    assert _call(world, 'post', '/api/v1/admin/canonical_email_blocks', {}).status_code == 422


@pytest.mark.parametrize('kind', ['ip_blocks', 'email_domain_blocks', 'canonical_email_blocks'])
def test_blocks_need_the_permission_and_the_scope(world, kind):
    nobody = make_user(None, 'sbnobody', local=True)
    token = tokens.issue_token(world.registered, nobody, ADMIN_SCOPES)[0]
    reader = tokens.issue_token(world.registered, world.staffer, 'read admin:read')[0]
    assert _call(world, 'get', f'/api/v1/admin/{kind}', token=token).status_code == 403
    assert _call(world, 'get', f'/api/v1/admin/{kind}/1', token=token).status_code == 403
    assert _call(world, 'post', f'/api/v1/admin/{kind}', {}, token=token).status_code == 403
    assert _call(world, 'post', f'/api/v1/admin/{kind}', {}, token=reader).status_code == 403
    assert _call(world, 'delete', f'/api/v1/admin/{kind}/1', token=token).status_code == 403
    assert _call(world, 'post', '/api/v1/admin/canonical_email_blocks/test', {}, token=token).status_code == 403
    assert _call(world, 'put', '/api/v1/admin/ip_blocks/1', {}, token=token).status_code == 403


# The web page --------------------------------------------------------------------------------------------------------

def _logged_in(app, user):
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


def test_the_page_lists_adds_and_removes_each_kind(world):
    admin = make_admin(make_user(None, 'sbweb', local=True))
    client = _logged_in(world.flask, admin)
    assert client.get('/admin/sign_up_blocks').status_code == 200
    for kind, fields in (('ip', {'ip-ip': '192.0.2.20', 'ip-comment': 'bot'}),
                         ('domain', {'domain-domain': 'spam.example.test'}),
                         ('email', {'email-email': 'spammer@example.test'})):
        response = client.post('/admin/sign_up_blocks', data={'kind': kind, 'csrf_token': client.csrf, **fields})
        assert response.status_code == 302
    page = client.get('/admin/sign_up_blocks').data
    assert b'192.0.2.20' in page and b'spam.example.test' in page and b'spammer' not in page
    assert IpBan.query.count() == EmailDomainBlock.query.count() == CanonicalEmailBlock.query.count() == 1
    client.post('/admin/sign_up_blocks', data={'kind': 'ip', 'csrf_token': client.csrf, 'ip-ip': '192.0.2.20'})
    client.post('/admin/sign_up_blocks', data={'kind': 'nothing', 'csrf_token': client.csrf})
    assert IpBan.query.count() == 1
    for kind, model in (('ip', IpBan), ('domain', EmailDomainBlock), ('email', CanonicalEmailBlock)):
        row = model.query.one()
        response = client.post(f'/admin/sign_up_blocks/{kind}/{row.id}/delete', data={'csrf_token': client.csrf})
        assert response.status_code == 302 and model.query.count() == 0
    assert client.post('/admin/sign_up_blocks/ip/99999/delete', data={'csrf_token': client.csrf}).status_code == 404


def test_the_page_needs_manage_blocklists(world):
    plain = make_user(None, 'sbplain', local=True)
    response = _logged_in(world.flask, plain).get('/admin/sign_up_blocks')
    assert response.status_code == 302 and 'permission' in response.headers['Location']


# The migration -------------------------------------------------------------------------------------------------------

def test_the_migration_adds_and_removes_the_tables(world):
    migration = load_revision('9c4f2e7a1b53_*.py')
    assert migration.down_revision == '5b8e1c3a9d27'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert not {'email_domain_block', 'canonical_email_block'} & set(inspect(connection).get_table_names())
            migration.upgrade()
            assert {'email_domain_block', 'canonical_email_block'} <= set(inspect(connection).get_table_names())
        connection.commit()
    sign_up_blocks.add_email_domain_block(world.staffer, 'after.example.test')
    assert sign_up_blocks.email_blocked('a@after.example.test')
