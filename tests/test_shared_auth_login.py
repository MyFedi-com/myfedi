"""`api_log_user_in` (app/shared/auth.py), the alpha API's password login. A user who is banned, or whose IP address or
browser is banned, is refused with the same answer as a wrong password. User 1 is exempt from every ban.
"""
import contextlib
from datetime import timedelta
from types import SimpleNamespace

import pytest

import app.shared.auth as auth_module
from app import db
from app.models import Instance, IpBan, User, utcnow
from app.shared.auth import api_log_user_in
from tests.factories import make_instance, make_user


def _seed_login_user(name='loginuser', password='correct horse battery'):
    """A local user with a real password, who is not user 1: that account is exempt from every ban check, so the ban
    tests would pass without testing anything. make_user(None) puts the user on instance 1, which must exist first."""
    if not db.session.get(Instance, 1):
        make_instance('test.piefed.local', software='piefed')
    burn = make_user(None, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 exemption at :57 moved; re-derive this'

    user = make_user(None, name, local=True)
    user.set_password(password)
    db.session.commit()
    return SimpleNamespace(user=user, password=password)


@contextlib.contextmanager
def _ban_state(monkeypatch, ip_banned=False, cookie_banned=False, ip='203.0.113.7'):
    """Sets the answers of the login's ban checks, and the address it comes from. They are replaced in app.shared.auth,
    which imported them by name: replacing them in app.utils would have no effect."""
    monkeypatch.setattr('app.shared.auth.ip_address', lambda *a, **k: ip)
    monkeypatch.setattr('app.shared.auth.user_ip_banned', lambda *a, **k: ip_banned)
    monkeypatch.setattr('app.shared.auth.user_cookie_banned', lambda *a, **k: cookie_banned)
    yield


def test_log_user_in_api_returns_a_jwt(app, db_session, monkeypatch):
    s = _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            result = api_log_user_in({'username': 'loginuser',
                                      'password': s.password})

    assert set(result) == {'jwt'}
    assert result['jwt']


def test_log_user_in_api_matches_the_username_case_insensitively(app, db_session, monkeypatch):
    s = _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            result = api_log_user_in({'username': 'LOGINUSER',
                                      'password': s.password})

    assert result['jwt']


def test_log_user_in_api_falls_back_to_the_email_address(app, db_session, monkeypatch):
    """`find_user`, shared with the web login, takes the address in any case."""
    s = _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            result = api_log_user_in({'username': 'LoginUser@Example.com',
                                      'password': s.password})

    assert result['jwt']


def test_log_user_in_api_refuses_an_unknown_account(app, db_session, monkeypatch):
    _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'nobody', 'password': 'whatever'})


def test_log_user_in_api_refuses_a_wrong_password(app, db_session, monkeypatch):
    _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'loginuser', 'password': 'wrong'})


def test_log_user_in_api_bans_the_ip_of_a_banned_user_and_refuses(app, db_session, monkeypatch):
    """Banning the new address is what this state adds, so the row is checked as well as the refusal."""
    s = _seed_login_user()
    s.user.banned = True
    db.session.commit()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, ip_banned=False):
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'loginuser',
                                 'password': s.password})

    assert db.session.query(IpBan).filter_by(ip_address='203.0.113.7').count() == 1


def test_log_user_in_api_refuses_a_banned_user_whose_ip_is_already_banned(app, db_session, monkeypatch):
    """The state the first refused attempt leaves behind: every later one comes from an address already banned. The
    ban's row is not doubled."""
    s = _seed_login_user()
    s.user.banned = True
    db.session.add(IpBan(ip_address='203.0.113.7', notes='pre-existing ban from row one'))
    db.session.commit()
    assert db.session.query(IpBan).filter_by(ip_address='203.0.113.7').count() == 1

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, ip_banned=True):
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'loginuser',
                                 'password': s.password})

    assert db.session.query(IpBan).filter_by(ip_address='203.0.113.7').count() == 1


def test_log_user_in_api_refuses_an_ip_banned_user_who_is_not_banned(app, db_session, monkeypatch):
    """The check on the patched predicate guards against a wrong patch target, and no address is banned, because the
    user is not."""
    s = _seed_login_user()
    assert s.user.banned is False

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, ip_banned=True):
            assert auth_module.user_ip_banned() is True, \
                '_ban_state did not intercept; the patch target is wrong'
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'loginuser',
                                 'password': s.password})

    assert db.session.query(IpBan).count() == 0


def test_log_user_in_api_refuses_a_cookie_banned_user(app, db_session, monkeypatch):
    """Checked in the same way as an IP ban."""
    s = _seed_login_user()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, cookie_banned=True):
            assert auth_module.user_cookie_banned() is True, \
                '_ban_state did not intercept; the patch target is wrong'
            with pytest.raises(Exception, match='incorrect_login'):
                api_log_user_in({'username': 'loginuser',
                                 'password': s.password})

    assert db.session.query(IpBan).count() == 0


def test_log_user_in_exempts_the_id_1_account_from_every_ban_check(app, db_session, monkeypatch):
    """Even banned and with a banned address: it is the account that set the instance up."""
    if not db.session.get(Instance, 1):
        make_instance('test.piefed.local', software='piefed')
    first = make_user(None, 'firstaccount', local=True)
    assert first.id == 1
    first.set_password('correct horse battery')
    first.banned = True
    db.session.commit()

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, ip_banned=True):
            result = api_log_user_in({'username': 'firstaccount',
                                      'password': 'correct horse battery'})

    assert result['jwt']


def test_only_the_id_1_account_is_ban_exempt(app, db_session):
    """`User.is_ban_exempt` is the one statement of the exemption, which the ban checks use."""
    if not db.session.get(Instance, 1):
        make_instance('test.piefed.local', software='piefed')
    first = make_user(None, 'firstaccount', local=True)
    second = make_user(None, 'secondaccount', local=True)
    db.session.commit()

    assert first.id == 1
    assert first.is_ban_exempt() is True
    assert second.is_ban_exempt() is False


def test_log_user_in_stamps_last_seen_and_ip(app, db_session, monkeypatch):
    """`last_seen` starts a month old, as the column has a default that would look like a stamp."""
    s = _seed_login_user()
    s.user.last_seen = utcnow() - timedelta(days=30)
    db.session.commit()
    assert s.user.ip_address is None

    with app.test_request_context('/'):
        with _ban_state(monkeypatch, ip='198.51.100.9'):
            api_log_user_in({'username': 'loginuser', 'password': s.password})

    db.session.expire_all()
    stored = db.session.get(User, s.user.id)
    assert stored.ip_address == '198.51.100.9'
    assert utcnow() - stored.last_seen < timedelta(minutes=5)


def test_log_user_in_survives_a_failing_ldap_sync(app, db_session, monkeypatch):
    s = _seed_login_user()

    def _boom(*args, **kwargs):
        raise RuntimeError('ldap is down')

    monkeypatch.setattr('app.shared.auth.sync_user_to_ldap', _boom)

    with app.test_request_context('/'):
        with _ban_state(monkeypatch):
            result = api_log_user_in({'username': 'loginuser',
                                      'password': s.password})

    assert result['jwt']
