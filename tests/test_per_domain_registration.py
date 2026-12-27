"""Creating accounts on each hosted domain. The domain's registration mode decides whether the sign-up page is open. It
does not stop an admin adding an account, and a new OAuth account is refused off the primary domain in any mode.
"""
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.api.alpha.views import site_view
from app.models import Instance, Role, RolePermission, Site, SiteDomain, User, role_grant
from app.storefront import clear_domain_cache, domain_for_host, public_registration_open
from tests.factories import make_instance, make_user
from tests.test_admin_user_administration import _add_payload
from tests.test_community_lifecycle import csrf, login
from tests.test_onion_guard_limits import FROM_CADDY, MARKER, ONION_URL, a_session, onion_get, onion_post

pytestmark = pytest.mark.usefixtures('site')

CLOSED_TEXT = 'Registration is closed. Only admins can create accounts.'
FORM_TEXT = 'Create new account'


def _mode(mode):
    db.session.get(Site, 1).registration_mode = mode
    db.session.commit()


def _onion_row(registration_mode):
    """Set the onion's own registration mode; None follows the primary domain's."""
    row = SiteDomain.query.filter_by(domain='abc.onion').one()
    row.registration_mode = registration_mode
    db.session.commit()
    clear_domain_cache()
    return row


def _register_payload(**overrides):
    data = {'user_name': 'newcomer', 'real_email': 'newcomer@example.com', 'password': 'password123',
            'password2': 'password123', 'timezone': 'UTC', 'submit': 'Register'}
    data.update(overrides)
    return data


def test_the_onion_register_page_refuses(app, onion_guard_limits_onion):
    _mode('Open')
    _onion_row('Closed')
    client = app.test_client()
    a_session(client)
    page = onion_get(client, '/auth/register')
    assert CLOSED_TEXT in page.get_data(as_text=True)
    assert FORM_TEXT not in page.get_data(as_text=True)
    posted = onion_post(client, '/auth/register', data=_register_payload())
    assert CLOSED_TEXT in posted.get_data(as_text=True)
    assert User.query.filter_by(user_name='newcomer').count() == 0


def test_a_staff_row_refuses_public_sign_up(app, onion_guard_limits_onion):
    _mode('Open')
    _onion_row('Closed')
    client = app.test_client()
    a_session(client)
    assert CLOSED_TEXT in onion_get(client, '/auth/register').get_data(as_text=True)
    onion_post(client, '/auth/register', data=_register_payload())
    assert User.query.filter_by(user_name='newcomer').count() == 0


@pytest.mark.parametrize('mode,closed', [('Open', False), ('RequireApplication', False), ('Closed', True)])
def test_a_blank_row_follows_the_default_domains_registration_mode(app, onion_guard_limits_onion, mode, closed, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the open form renders a csrf_token field
    monkeypatch.setattr('app.auth.routes.handle_abandoned_open_instance', lambda: None)   # no admin has logged in here
    _mode(mode)
    _onion_row(None)
    client = app.test_client()
    a_session(client)
    text = onion_get(client, '/auth/register').get_data(as_text=True)
    assert (CLOSED_TEXT in text) is closed
    assert (FORM_TEXT in text) is not closed


def test_public_registration_open_is_false_only_where_closed(app, onion_guard_limits_onion):
    _mode('Open')
    for registration_mode, expected in ((None, True), ('Closed', False), ('RequireApplication', True)):
        _onion_row(registration_mode)
        assert public_registration_open(domain_for_host('abc.onion')) is expected


def test_api_registration_follows_the_storefront(app, onion_guard_limits_onion):
    """The site API advertises the mode of the domain it was asked on, so a client does not offer a sign-up that is
    refused.
    """
    _mode('Open')
    for registration_mode, advertised in ((None, 'Open'), ('Closed', 'Closed')):
        _onion_row(registration_mode)
        with app.test_request_context():
            g.site = db.session.get(Site, 1)
            g.storefront = domain_for_host('abc.onion')
            assert site_view(None)['site']['registration_mode'] == advertised


def _staff_and_admin(onion_row_registration):
    """The onion's row, a user whose role may administer all users, and a user with the built-in Admin role. A founder
    takes user id 1, which is an admin whatever its roles.
    """
    instance = db.session.get(Instance, 1) or make_instance('test.piefed.local')
    make_user(instance, 'founder', local=True)
    staff = make_user(instance, 'staffer', local=True)
    staff.verified = True
    admin = make_user(instance, 'useradmin', local=True)
    admin.verified = True
    db.session.commit()
    staff_role = Role(name='Staff')
    admin_role = Role(name='Admin', built_in=True)
    db.session.add_all([Role(name='Anonymous user'), Role(name='Authenticated user'),
                        staff_role, admin_role])
    db.session.commit()
    for role in (staff_role, admin_role):
        db.session.add(RolePermission(role_id=role.id, permission='administer all users'))
    db.session.execute(role_grant.insert().values(user_id=staff.id, role_id=staff_role.id))
    db.session.execute(role_grant.insert().values(user_id=admin.id, role_id=admin_role.id))
    db.session.commit()
    return _onion_row(onion_row_registration), staff, admin


def _add_user(app, who, domain_id):
    """Post the admin form that adds the user `newbie` on the given domain, signed in as `who`."""
    client = app.test_client()
    g.pop('_login_user', None)   # g outlives a request here, and holds the previous request's user
    g.pop('csrf_token', None)    # generate_csrf caches in g
    login(client, who)
    token = csrf(app, client)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        with patch('app.shared.admin.finalize_user_setup'):
            return client.post('/admin/users/add', data=_add_payload(token, site_domain=str(domain_id)),
                               content_type='multipart/form-data')


def test_adding_a_user_to_a_closed_row_allows_a_holder_of_the_permission(app, onion_guard_limits_onion):
    row, staff, admin = _staff_and_admin('Closed')
    _add_user(app, staff, row.id)
    assert User.query.filter_by(user_name='newbie').one().site_domain_id == row.id


@pytest.mark.parametrize('mode, staff_may', [('Open', True), ('RequireApplication', True), ('Closed', True)])
def test_adding_a_primary_domain_user_is_open_to_an_instance_wide_holder_in_every_mode(app, onion_guard_limits_onion, mode, staff_may):
    """An instance-wide holder of `administer all users` adds accounts whatever the mode, Closed included."""
    _, staff, admin = _staff_and_admin(None)
    _mode(mode)
    default = SiteDomain.query.filter_by(is_primary=True).one()
    assert (_add_user(app, staff, default.id).status_code != 403) is staff_may
    assert User.query.filter_by(user_name='newbie').count() == (1 if staff_may else 0)
    if not staff_may:
        _add_user(app, admin, default.id)
        assert User.query.filter_by(user_name='newbie').count() == 1


@pytest.mark.parametrize('mode,closed', [('Open', False), ('Closed', True)])
def test_the_primary_domain_follows_its_mode(app, onion_guard_limits_onion, monkeypatch, mode, closed):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setattr('app.auth.routes.handle_abandoned_open_instance', lambda: None)
    _mode(mode)
    text = app.test_client().get('/auth/register').get_data(as_text=True)
    assert (CLOSED_TEXT in text) is closed
    assert (FORM_TEXT in text) is not closed


def test_a_new_oauth_account_is_refused_off_the_primary_domain(app, onion_guard_limits_onion):
    from app.auth.oauth_util import refuse_new_oauth_account
    _mode('Open')
    _onion_row(None)
    for host, refused in (('abc.onion', True), ('test.piefed.local', False)):
        with app.test_request_context():
            g.site = db.session.get(Site, 1)
            g.storefront = domain_for_host(host)
            assert (refuse_new_oauth_account() is not None) is refused


def test_an_existing_oauth_user_logs_in_on_a_refused_storefront(app, onion_guard_limits_onion):
    from app.auth.oauth_util import handle_oauth_authorize
    _mode('Open')
    _onion_row('Closed')
    instance = db.session.get(Instance, 1) or make_instance('test.piefed.local')
    make_user(instance, 'founder', local=True)
    existing = make_user(instance, 'oauthy', local=True)
    existing.google_oauth_id = 'g-1'
    db.session.commit()
    with app.test_request_context():
        g.site = db.session.get(Site, 1)
        g.storefront = domain_for_host('abc.onion')
        with patch('app.auth.oauth_util.get_token_and_user_info', return_value=('t', {'id': 'g-1'})), \
                patch('app.auth.oauth_util.get_country', return_value=None), \
                patch('app.auth.oauth_util.finalize_user_login', return_value='logged in') as login_:
            assert handle_oauth_authorize('google', 'x', 'google_oauth_id') == 'logged in'
    login_.assert_called_once()
    assert User.query.filter_by(google_oauth_id='g-1').count() == 1
