"""The security review of app.shared.sign_up_blocks (2026-11-30), each finding's test failing on the code before it:

1. a block may not shut out an account the person could not act on (an admin, a role holder, the first account);
2. an address is matched in one normal form, its domain in IDNA (punycode), on both sides;
3. a block stops an account's live web session and its tokens, as a ban does;
4. 'manage blocklists' removes only the IP blocks it made; an IP ban made by a user ban needs the ban permission."""
from types import SimpleNamespace

import pytest
from flask import g, session
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import IpBan, Role, RolePermission, User, load_user
from app.oauth_server import admin_scopes, tokens
from app.shared import sign_up_blocks
from app.utils import Authorised, authorise_api_user, set_setting
from tests.factories import grant_role, make_admin, make_user

ADMIN_SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    blockers = _role('Blockers', 'manage blocklists')
    set_setting(admin_scopes.SETTING, blockers.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    blocker = make_user(None, 'secblocker', local=True)
    blocker.email = 'blocker@own.example.test'
    grant_role(blocker, blockers)
    member = make_user(None, 'secmember', local=True)
    member.email = 'member@plain.example.test'
    member.ip_address = '192.0.2.50'
    db.session.commit()
    return SimpleNamespace(blocker=blocker, member=member, registered=registered, flask=app, client=app.test_client(),
                           token=tokens.issue_token(registered, blocker, ADMIN_SCOPES)[0])


# 1. Hierarchy ------------------------------------------------------------------------------------------------------

def _boss(name, email, ip=None):
    boss = make_admin(make_user(None, name, local=True))
    boss.email = email
    boss.ip_address = ip
    db.session.commit()
    return boss


@pytest.mark.parametrize('make', [
    lambda world: sign_up_blocks.add_email_domain_block(world.blocker, 'boss.example.test'),
    lambda world: sign_up_blocks.add_email_domain_block(world.blocker, 'example.test'),
    lambda world: sign_up_blocks.add_email_block(world.blocker, email='The.Boss+x@boss.example.test'),
    lambda world: sign_up_blocks.add_email_block(world.blocker, digest=sign_up_blocks.canonical_hash(
        'theboss@boss.example.test')),
    lambda world: sign_up_blocks.add_ip_block(world.blocker, '192.0.2.60'),
])
def test_a_block_may_not_shut_out_an_admin(world, make):
    _boss('secboss', 'theboss@boss.example.test', '192.0.2.60')
    with pytest.raises(sign_up_blocks.BlockRefused):
        make(world)


def test_a_block_may_not_shut_out_another_role_holder(world):
    peer = make_user(None, 'secpeer', local=True)
    peer.email = 'peer@peer.example.test'
    peer.ip_address = '192.0.2.61'
    db.session.commit()
    grant_role(peer, _role('Moderators', 'administer all users'))
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.blocker, 'peer.example.test')
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_ip_block(world.blocker, '192.0.2.61')


def test_a_block_may_not_shut_out_the_first_account(world):
    first = db.session.get(User, 1)
    first.email = 'founder@founder.example.test'
    db.session.commit()
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.blocker, 'founder.example.test')


def test_an_admin_may_block_an_ordinary_accounts_address(world):
    admin = _boss('secadmin', 'admin@admin.example.test')
    sign_up_blocks.add_email_domain_block(admin, 'plain.example.test')
    sign_up_blocks.add_ip_block(admin, '192.0.2.50')
    assert sign_up_blocks.user_email_blocked(world.member)


def test_mastodon_answers_the_hierarchy_refusal(world):
    _boss('secboss2', 'boss@boss2.example.test')
    response = world.client.post('/api/v1/admin/email_domain_blocks', json={'domain': 'boss2.example.test'},
                                 headers={'Authorization': f'Bearer {world.token}'})
    assert response.status_code == 422


# 2. One normal form ------------------------------------------------------------------------------------------------

def test_a_unicode_address_meets_its_punycode_block_and_the_reverse(world):
    sign_up_blocks.add_email_domain_block(world.blocker, 'xn--bcher-kva.example.test')
    assert sign_up_blocks.email_blocked('a@bücher.example.test')
    assert sign_up_blocks.email_blocked('a@BÜCHER.example.test')
    sign_up_blocks.add_email_domain_block(world.blocker, 'straße.example.test')
    assert sign_up_blocks.email_blocked('a@xn--strae-oqa.example.test') or \
        sign_up_blocks.email_blocked('a@strasse.example.test')
    sign_up_blocks.add_email_block(world.blocker, email='someone@ñandú.example.test')
    assert sign_up_blocks.email_blocked('Some.One@xn--and-6ma2c.example.test')


def test_an_address_whose_domain_cannot_be_read_is_refused_at_sign_up(world):
    assert sign_up_blocks.email_blocked('a@bad_label.example.test')
    assert sign_up_blocks.email_blocked('a@\udcff.example.test')
    world.member.email = 'member@bad_label.example.test'   # an existing account is not shut out by it
    assert not sign_up_blocks.user_email_blocked(world.member)


@pytest.mark.parametrize('raw, ip', [('::FFFF:192.0.2.7', '192.0.2.7'), ('2001:DB8:0::1', '2001:db8::1')])
def test_an_ip_is_matched_in_one_form(world, raw, ip):
    from app.utils import user_ip_banned
    sign_up_blocks.add_ip_block(world.blocker, ip)
    with world.flask.test_request_context(environ_base={'REMOTE_ADDR': raw}):
        assert user_ip_banned()


# 3. Live sessions and tokens ---------------------------------------------------------------------------------------

def test_a_block_ends_a_live_session_and_live_tokens(world):
    access = tokens.issue_token(world.registered, world.member, 'read')[0]
    jwt = world.member.encode_jwt_token()
    assert load_user(str(world.member.id)) is not None
    sign_up_blocks.add_email_domain_block(world.blocker, 'plain.example.test')
    member = db.session.get(User, world.member.id)
    assert load_user(str(member.id)) is None
    assert not tokens.usable_user(member)
    assert world.client.get('/api/v1/accounts/verify_credentials',
                            headers={'Authorization': f'Bearer {access}'}).status_code == 401
    for auth in (f'Bearer {jwt}', Authorised(member)):
        with world.flask.test_request_context():
            with pytest.raises(Exception, match='incorrect_login'):
                authorise_api_user(auth)


# 4. Whose IP ban it is ---------------------------------------------------------------------------------------------

def test_a_ban_made_ip_ban_is_not_the_blocklists_to_remove(world):
    banned = IpBan(ip_address='192.0.2.70', notes='banned user used it')
    db.session.add(banned)
    db.session.commit()
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.remove_ip_block(world.blocker, banned)
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.update_ip_block(world.blocker, banned, 'renamed')
    assert db.session.get(IpBan, banned.id) is not None
    response = world.client.delete(f'/api/v1/admin/ip_blocks/{banned.id}',
                                   headers={'Authorization': f'Bearer {world.token}'})
    assert response.status_code == 403 and db.session.get(IpBan, banned.id) is not None
    made = sign_up_blocks.add_ip_block(world.blocker, '192.0.2.71')
    assert made.source == 'sign_up_block'
    sign_up_blocks.remove_ip_block(world.blocker, made)   # its own it removes


def test_the_ban_permission_removes_a_ban_made_ip_ban(world):
    banned = IpBan(ip_address='192.0.2.72')
    db.session.add(banned)
    db.session.commit()
    assert banned.source == 'ban'
    sign_up_blocks.remove_ip_block(_boss('secbanner', 'b@banner.example.test'), banned)
    assert db.session.get(IpBan, banned.id) is None


def test_the_web_page_refuses_removing_a_ban_made_ip_ban(world):
    banned = IpBan(ip_address='192.0.2.73')
    db.session.add(banned)
    db.session.commit()
    client = world.flask.test_client()
    with world.flask.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['_user_id'] = str(world.blocker.id)
        sess['_fresh'] = True
        sess['csrf_token'] = raw
    response = client.post(f'/admin/sign_up_blocks/ip/{banned.id}/delete', data={'csrf_token': token})
    assert response.status_code == 302 and db.session.get(IpBan, banned.id) is not None


def test_existing_ip_bans_are_the_bans(world):
    """Every row before the column came from a ban (a user ban, or a banned account's new address)."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text
    from tests.schema_history import load_revision
    migration = load_revision('*_ip_ban_source.py')
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'source' not in {c['name'] for c in inspect(connection).get_columns('ip_ban')}
            connection.execute(text("INSERT INTO ip_ban (ip_address, notes) VALUES ('192.0.2.74', 'old')"))
            migration.upgrade()
        connection.commit()
    assert IpBan.query.filter_by(ip_address='192.0.2.74').one().source == 'ban'


def test_a_ban_made_ip_bans_comment_is_not_the_blocklists_to_change(world):
    banned = IpBan(ip_address='192.0.2.75')
    db.session.add(banned)
    db.session.commit()
    response = world.client.put(f'/api/v1/admin/ip_blocks/{banned.id}', json={'comment': 'mine now'},
                                headers={'Authorization': f'Bearer {world.token}'})
    assert response.status_code == 403 and db.session.get(IpBan, banned.id).notes is None


def test_a_block_matching_only_ordinary_accounts_is_made(world):
    other = make_user(None, 'secv6', local=True)
    other.ip_address = '2001:db8::99'
    other.email = 'someone.else@plain.example.test'
    db.session.commit()
    _boss('secboss3', 'boss@boss3.example.test', '2001:db8::98')
    sign_up_blocks.add_ip_block(world.blocker, '2001:db8::99')
    sign_up_blocks.add_email_block(world.blocker, email='member@plain.example.test')
    assert sign_up_blocks.user_email_blocked(world.member) and not sign_up_blocks.user_email_blocked(other)


def test_a_domain_block_does_not_read_a_lookalike_as_under_it(world):
    for name, email in (('seclook', 'a@notplain.example.test'), ('secuni', 'a@bücher.example.test')):
        person = make_admin(make_user(None, name, local=True))
        person.email = email
    db.session.add(IpBan(ip_address='2001:db8::7'))
    db.session.commit()
    admin = _boss('secadmin2', 'admin@admin2.example.test')
    sign_up_blocks.add_email_domain_block(admin, 'plain.example.test')   # neither admin is at it
    sign_up_blocks.add_ip_block(admin, '2001:db8::8')
    assert sign_up_blocks.user_email_blocked(world.member)
