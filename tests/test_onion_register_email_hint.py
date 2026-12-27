"""The onion's sign-up page recommends a privacy-preserving email service, and the primary domain's page does not."""
import pytest

from app import db
from app.models import Site
from tests.test_onion_guard_limits import a_session, onion_get

pytestmark = pytest.mark.usefixtures('site')

FORM_TEXT = 'Create new account'
HINT = 'We recommend registering with ProtonMail or another privacy-preserving email service.'


@pytest.fixture
def open_registration(app, site, onion_guard_limits_onion, monkeypatch):
    """Open registration, with the real form on the page."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the open form renders a csrf_token field
    monkeypatch.setattr('app.auth.routes.handle_abandoned_open_instance', lambda: None)   # no admin has logged in here
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()


def test_onion_register_page_recommends_a_private_email(app, open_registration):
    client = app.test_client()
    a_session(client)
    page = onion_get(client, '/auth/register').get_data(as_text=True)
    assert FORM_TEXT in page
    assert HINT in page


def test_default_domain_register_page_has_no_recommendation(app, open_registration):
    page = app.test_client().get('/auth/register').get_data(as_text=True)
    assert FORM_TEXT in page        # the form is there, so the missing sentence is not a missing page
    assert HINT not in page
