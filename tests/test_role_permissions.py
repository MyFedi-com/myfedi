"""The permission vocabulary (`ROLE_PERMISSIONS`, app/permissions.py) and the guards of /admin/permissions and
/admin/masquerade. The role pages themselves are tested in tests/test_role_admin_routes.py.
"""
import ast
import pathlib
import re
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app import cache, db
from app.permissions import ROLE_PERMISSIONS
from app.roles import seed_default_roles
from app.models import Role, RolePermission, role_grant
from app.utils import role_access, user_access
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / 'app'


def _permission_strings_in_source():
    """Every literal handed to `permission_required(...)` or `user_access(...)`.

    An AST walk, because a regex would also match these words in docstrings and comments. Only literal arguments are
    collected: a computed one cannot be checked here.
    """
    found = {}
    for path in sorted(APP_ROOT.rglob('*.py')):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
            if name not in ('permission_required', 'user_access'):
                continue
            if not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.setdefault(first.value, []).append(
                    f'{path.relative_to(APP_ROOT.parent)}:{node.lineno}')
    return found


def test_the_permission_vocabulary_matches_the_codebase():
    """`ROLE_PERMISSIONS` must name every permission the code checks.

    One the code checks but no role can be given makes that check fail for everyone but admins; one that nothing checks
    is dead UI.
    """
    in_source = _permission_strings_in_source()

    unreachable = sorted(set(in_source) - set(ROLE_PERMISSIONS))
    assert unreachable == [], (
        'checked in the code but absent from ROLE_PERMISSIONS, so the '
        'permissions page cannot grant it and the check can never pass: '
        + '; '.join(f'{p} ({", ".join(in_source[p])})' for p in unreachable))

    unused = set(ROLE_PERMISSIONS) - set(in_source)
    assert unused == NOT_YET_CHECKED, (
        f'offered by the permissions page but checked nowhere: {sorted(unused - NOT_YET_CHECKED)}; '
        f'now checked, so take them off NOT_YET_CHECKED: {sorted(NOT_YET_CHECKED - unused)}')


# Every permission in the catalogue is checked somewhere now (RBAC step 10). A new one that is not goes here with why.
NOT_YET_CHECKED = set()


def test_the_vocabulary_has_no_duplicates():
    """The role form renders one checkbox per name, so a duplicate would appear twice."""
    assert len(ROLE_PERMISSIONS) == len(set(ROLE_PERMISSIONS))


def _roles():
    """The roles `flask init-db` seeds (the built-in Admin, and Staff with its permissions) plus an empty Moderator."""
    roles = seed_default_roles()
    roles['Moderator'] = Role(name='Moderator')
    db.session.add(roles['Moderator'])
    db.session.commit()
    return roles


def _grant(role, *permissions):
    for permission in permissions:
        db.session.add(RolePermission(role_id=role.id, permission=permission))
    db.session.commit()


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A form token `client` may post, with its session holding the raw half."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture(autouse=True)
def no_memoized_answers():
    """`user_access` is memoized, so one test's answers would reach the next."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def permissions_admin(app, db_session):
    """(client, form token, roles, admin): signed in as an admin who is not user 1 and holds the built-in Admin role."""
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1
    admin = make_user(instance, 'roleadmin', local=True)
    admin.verified = True
    db.session.commit()
    assert admin.id != 1

    roles = _roles()
    db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                 role_id=roles['Admin'].id))
    db.session.commit()

    client = app.test_client()
    login(client, admin)
    return client, csrf(app, client), roles, admin


def test_the_permissions_page_is_refused_to_a_plain_user(app, db_session):
    """The page about what every role may do is Admin's alone."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    client = app.test_client()
    login(client, ordinary)

    response = client.get('/admin/permissions')

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_masquerade_needs_the_settings_permission(app, db_session):
    """`/admin/masquerade/<id>` logs the caller in as another account with no confirmation, so the guard is all that
    stands between a staff account and every local account."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    target = make_user(instance, 'target', local=True)
    db.session.commit()
    client = app.test_client()
    login(client, ordinary)

    response = client.get(f'/admin/masquerade/{target.id}')

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']
    with client.session_transaction() as session:
        assert session['_user_id'] == str(ordinary.id), 'the session changed anyway'


def test_masquerade_becomes_the_named_local_user(permissions_admin):
    """Asserted on the session: a route that redirected without logging anyone in would pass a status-code check."""
    client, token, roles, admin = permissions_admin
    instance = make_instance('other.example', software='piefed')
    target = make_user(instance, 'target', local=True)
    db.session.commit()

    response = client.get(f'/admin/masquerade/{target.id}')

    assert response.status_code == 302
    assert response.headers['Location'] == '/'
    with client.session_transaction() as session:
        # str() on both sides: the session holds an int or a string, whichever type last wrote it
        assert str(session['_user_id']) == str(target.id)


def test_masquerade_does_not_set_a_remember_me_cookie(permissions_admin):
    """With a `remember_token` cookie the admin would still be the target after closing the browser, with nothing on
    screen to say so.
    """
    client, token, roles, admin = permissions_admin
    instance = make_instance('other.example', software='piefed')
    target = make_user(instance, 'target', local=True)
    db.session.commit()

    response = client.get(f'/admin/masquerade/{target.id}')

    cookies = response.headers.getlist('Set-Cookie')
    assert not any('remember_token' in cookie for cookie in cookies), cookies


def test_masquerade_refuses_a_remote_account(permissions_admin):
    """A local session for an account this instance does not own would federate whatever is done in it under that
    account's name."""
    client, token, roles, admin = permissions_admin
    remote_instance = make_instance('remote.example', software='mastodon')
    remote = make_user(remote_instance, 'remoteuser', local=False)
    db.session.commit()

    response = client.get(f'/admin/masquerade/{remote.id}')

    assert response.status_code == 200
    assert response.get_data() == b''
    with client.session_transaction() as session:
        assert session['_user_id'] == str(admin.id)


def test_masquerade_refuses_an_id_that_does_not_exist(permissions_admin):
    """A stale link or a typo must not reach `login_user(None, ...)`."""
    client, token, roles, admin = permissions_admin

    response = client.get('/admin/masquerade/999999')

    assert response.status_code == 200
    assert response.get_data() == b''
    with client.session_transaction() as session:
        assert session['_user_id'] == str(admin.id)
