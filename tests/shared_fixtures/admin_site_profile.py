"""Shared fixture: a logged-in client, with its CSRF token, for the settings admin that tests of the site settings
pages use.
"""
import pytest

from tests.test_admin_site_profile import _seed, _settings_admin, csrf, login


@pytest.fixture
def admin_site_profile_admin_client(app, db_session):
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    return client, csrf(app, client)
