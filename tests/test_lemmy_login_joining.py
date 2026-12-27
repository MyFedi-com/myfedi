"""A password login for an account that has not finished joining: its application waits for an admin, or its address is
not checked yet. Neither Lemmy's login nor the alpha API's may give it a token, because the web's login does not let it
in either.
"""
import pytest

from app import cache, db
from app.models import UserRegistration
from tests.factories import make_user

PASSWORD = 'a-good-password'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A local account with a password, ready to log in."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    person = make_user(None, 'joining', local=True)
    person.set_password(PASSWORD)
    db.session.commit()
    return {'person': person, 'client': app.test_client()}


def _lemmy(world):
    return world['client'].post('/api/v3/user/login', json={'username_or_email': 'joining', 'password': PASSWORD})


def _alpha(world):
    return world['client'].post('/api/alpha/user/login', json={'username': 'joining', 'password': PASSWORD})


def test_a_member_who_has_finished_joining_logs_in(world):
    assert _lemmy(world).status_code == 200 and _lemmy(world).get_json()['jwt']
    assert _alpha(world).status_code == 200 and _alpha(world).get_json()['jwt']


def test_an_application_waiting_for_an_admin_gets_no_token(world):
    db.session.add(UserRegistration(user_id=world['person'].id, status=0))
    db.session.commit()
    for response in (_lemmy(world), _alpha(world)):
        assert response.status_code == 400, response.get_data(as_text=True)
        assert 'jwt' not in response.get_json()
    assert _lemmy(world).get_json() == {'error': 'registration_application_is_pending'}


def test_an_address_not_checked_yet_gets_no_token(world):
    world['person'].verified = False
    db.session.commit()
    for response in (_lemmy(world), _alpha(world)):
        assert response.status_code == 400, response.get_data(as_text=True)
        assert 'jwt' not in response.get_json()
    assert _lemmy(world).get_json() == {'error': 'email_not_verified'}


def test_a_wrong_password_says_nothing_of_the_account_joining(world):
    world['person'].verified = False
    db.session.commit()
    response = world['client'].post('/api/v3/user/login', json={'username_or_email': 'joining', 'password': 'wrong'})
    assert response.get_json() == {'error': 'incorrect_login'}
