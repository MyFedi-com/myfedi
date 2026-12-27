"""On a storefront that is not the primary domain, the login form says how an account from another domain logs in. A
bare name there means that storefront's own account, so a member of the primary domain would only see "Login failed".
The hint names no other domain, so that one storefront does not say which others belong with it.
"""
from html import unescape

import pytest

from app import db
from app.models import SiteDomain
from app.storefront import clear_domain_cache
from tests.test_onion_guard_limits import PROXY, a_session, onion_get

pytestmark = pytest.mark.usefixtures('site')

HINT = ('A bare user name logs in to an account on abc.onion. Account from another of our sites? Log in as '
        'name@its-domain.')


@pytest.fixture
def onion(app, db_session, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'ONION_PROXY_IP', PROXY)
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the form renders form.csrf_token()
    if db.session.query(SiteDomain).filter_by(is_primary=True).first() is None:
        db.session.add(SiteDomain(domain=app.config['SERVER_NAME'], scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain='abc.onion', scheme='http', federates=False))
    db.session.commit()
    clear_domain_cache()
    yield
    clear_domain_cache()


def test_the_onion_login_form_says_how_a_primary_domain_account_logs_in(app, onion):
    client = app.test_client()
    a_session(client)
    response = onion_get(client, '/auth/login')
    assert response.status_code == 200
    page = unescape(response.get_data(as_text=True))
    assert HINT in page
    assert page.index('name="user_name"') < page.index(HINT) < page.index('log_in_with_passkey')
    assert app.config['SERVER_NAME'] not in page[page.index('name="user_name"'):page.index('log_in_with_passkey')]


def test_the_primary_domain_login_form_has_no_hint(app, onion):
    response = app.test_client().get('/auth/login')
    assert response.status_code == 200
    assert 'user_name_hint' not in response.get_data(as_text=True)
