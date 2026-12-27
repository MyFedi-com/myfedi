"""The one normal form that sign-up blocks and IP bans are matched in (app/email_address.py), stored with each account's
address and each IP ban, and kept up to date.

Sign-in, sessions, tokens and the check before an e-mail block is made read the stored values, so that check finds
every account the block would stop. An existing address that does not parse is still matched, leniently. Domains are
IDNA2008, and sign-up refuses one that IDNA2003 reads differently (ß, ς, joiners).

An IP ban that a user ban made, or that covers a banned account's address, is not the blocklist's to remove.
"""
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from app import db
from app.email_address import canonical_hash, sign_up_domain, stored_domain
from app.models import IP_BAN_FROM_BAN, IP_BAN_FROM_SIGN_UP_BLOCK, IpBan, Role, RolePermission, User, load_user
from app.oauth_server import tokens
from app.shared import sign_up_blocks
from tests.factories import grant_role, make_admin, make_user
from tests.schema_history import load_revision


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    blocker = make_user(None, 'nfblocker', local=True)
    blocker.email = 'blocker@own.example.test'
    grant_role(blocker, _role('Blockers', 'manage blocklists'))
    db.session.commit()
    return SimpleNamespace(blocker=blocker, flask=app)


def _person(name, email, admin=False):
    person = make_user(None, name, local=True)
    if admin:
        make_admin(person)
    person.email = email
    db.session.commit()
    return person


def test_an_accounts_address_is_kept_in_its_normal_form(world):
    person = _person('nfkept', 'Jane.Doe+x@BÜCHER.example.test')
    assert person.email_normal_domain == 'xn--bcher-kva.example.test'
    assert person.email_canonical_hash == canonical_hash('janedoe@xn--bcher-kva.example.test')
    person.email = 'other@plain.example.test'
    db.session.commit()
    assert db.session.get(User, person.id).email_normal_domain == 'plain.example.test'
    person.email = None
    assert person.email_normal_domain is None and person.email_canonical_hash is None


def test_an_address_that_does_not_parse_is_still_matched(world):
    person = _person('nfodd', 'Odd@Bad_Label.Example.Test.')
    assert person.email_normal_domain == 'bad_label.example.test'
    sign_up_blocks.add_email_domain_block(make_admin(_person('nfadm', 'a@adm.other.test')), 'example.test')
    assert sign_up_blocks.user_email_blocked(db.session.get(User, person.id))
    assert load_user(str(person.id)) is None and not tokens.usable_user(db.session.get(User, person.id))


@pytest.mark.parametrize('email', ['boss@pre.example.test', 'Boss@PRE.Example.Test', 'boss@deep.pre.example.test',
                                   'boss@bad_label.pre.example.test', 'boss@pre.example.test.'])
def test_the_pre_check_finds_a_protected_account_in_every_form_the_matcher_accepts(world, email):
    _person('nfboss', email, admin=True)
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.blocker, 'pre.example.test')


def test_the_pre_check_finds_a_protected_unicode_account_by_its_punycode_block(world):
    _person('nfuniboss', 'boss@bücher.example.test', admin=True)
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.blocker, 'xn--bcher-kva.example.test')
    _person('nfpunyboss', 'boss@xn--dr-yja.example.test', admin=True)
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.add_email_domain_block(world.blocker, 'ñdr.example.test')


def test_a_unicode_domain_and_its_punycode_are_one(world):
    assert stored_domain('a@bücher.example.test') == stored_domain('a@xn--bcher-kva.example.test')
    admin = make_admin(_person('nfadm2', 'a@adm2.other.test'))
    sign_up_blocks.add_email_domain_block(admin, 'bücher.example.test')
    assert sign_up_blocks.email_blocked('x@xn--bcher-kva.example.test')
    sign_up_blocks.add_email_domain_block(admin, 'xn--dr-yja.example.test')
    assert sign_up_blocks.email_blocked('x@ñdr.example.test')


@pytest.mark.parametrize('domain', ['straße.example.test', 'ς.example.test', 'a‍b.example.test'])
def test_a_deviation_character_is_refused_at_sign_up(world, domain):
    assert sign_up_domain(f'a@{domain}') is None
    assert sign_up_blocks.email_blocked(f'a@{domain}')


def test_a_deviation_domain_is_stored_as_idna2008(world):
    """IDNA2008 keeps ß where IDNA2003 made it ss, so a block of one does not reach the other."""
    assert stored_domain('a@straße.example.test') == 'xn--strae-oqa.example.test'


def test_a_user_ban_takes_over_a_blocklists_row_for_its_address(world):
    from app.utils import record_ip_ban
    row = sign_up_blocks.add_ip_block(world.blocker, '2001:db8::20')
    record_ip_ban('2001:DB8:0::20', 'banned user')
    assert db.session.get(IpBan, row.id).source == IP_BAN_FROM_BAN
    assert IpBan.query.count() == 1
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.remove_ip_block(world.blocker, row)


def test_a_banned_accounts_address_is_the_bans_whatever_made_it(world):
    row = sign_up_blocks.add_ip_block(world.blocker, '192.0.2.30')
    person = _person('nfbanned', 'b@plain.example.test')
    person.ip_address = '192.0.2.30'
    person.banned = True
    db.session.commit()
    assert row.source == IP_BAN_FROM_SIGN_UP_BLOCK
    with pytest.raises(sign_up_blocks.BlockRefused):
        sign_up_blocks.remove_ip_block(world.blocker, row)


def test_an_ip_ban_keeps_its_address_in_one_form(world):
    db.session.add(IpBan(ip_address='::FFFF:192.0.2.31'))
    db.session.commit()
    assert IpBan.query.one().ip == '192.0.2.31'


def test_the_ban_flows_record_through_one_function(world, monkeypatch):
    """Banning a user and both sign-ins of a banned account must go through `record_ip_ban`, which takes over a
    blocklist's row.
    """
    import inspect as source
    from app.auth import util as auth_util
    from app.shared import auth as shared_auth
    from app.shared import user as shared_user
    for module in (auth_util, shared_auth, shared_user):
        assert 'IpBan(' not in source.getsource(module)


def test_the_migration_backfills_and_removes_the_stored_forms(world):
    migration = load_revision('*_stored_normal_forms.py')
    blocker_id = world.blocker.id
    db.session.commit()
    db.session.close()   # the session must hold no lock on the tables the migration alters
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'email_domain' not in {c['name'] for c in inspect(connection).get_columns('user')}
            assert 'ip' not in {c['name'] for c in inspect(connection).get_columns('ip_ban')}
            connection.execute(text("UPDATE \"user\" SET email = 'Back.Fill+x@BÜCHER.example.test' WHERE id = :id"),
                               {'id': blocker_id})
            connection.execute(text("INSERT INTO ip_ban (ip_address, notes, source) VALUES ('2001:DB8::40', '', 'ban')"))
            migration.upgrade()
        connection.commit()
    db.session.expire_all()
    blocker = db.session.get(User, blocker_id)
    assert blocker.email_normal_domain == 'xn--bcher-kva.example.test'
    assert blocker.email_canonical_hash == canonical_hash('backfill@xn--bcher-kva.example.test')
    assert IpBan.query.filter_by(ip_address='2001:DB8::40').one().ip == '2001:db8::40'


def test_a_domain_idna2003_cannot_read_is_refused_at_sign_up(world):
    """UTS-46 ignores U+2061 and IDNA2003 prohibits it, so the two read the domain differently."""
    assert stored_domain('a@a⁡b.example.test') == 'ab.example.test'
    assert sign_up_domain('a@a⁡b.example.test') is None


def test_a_banned_account_at_a_blocked_address_makes_the_row_the_bans(world):
    """A banned account's sign-in records or takes over its address. An account that is only refused for its address
    records nothing.
    """
    from flask import g
    from app.auth.util import handle_banned_user
    from app.models import Site
    row = sign_up_blocks.add_ip_block(world.blocker, '192.0.2.80')
    banned = _person('nfbannedweb', 'bw@plain.example.test')
    banned.banned = True
    plain = _person('nfplainweb', 'pw@plain.example.test')
    db.session.commit()
    with world.flask.test_request_context():
        g.site = db.session.get(Site, 1)
        handle_banned_user(plain, '192.0.2.81')
        assert IpBan.query.count() == 1
        handle_banned_user(banned, '192.0.2.80')
    assert db.session.get(IpBan, row.id).source == IP_BAN_FROM_BAN and IpBan.query.count() == 1
