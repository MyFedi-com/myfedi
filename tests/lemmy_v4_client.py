"""Calling Lemmy 1.0's API in a test: every answer that succeeds is checked against the type lemmy-js-client declares
for it, and every refusal is Lemmy 1.0's error shape."""
from app import cache, db
from tests import lemmy_v4_contract as contract
from tests.factories import make_user

PASSWORD = 'correct horse battery'
API = '/api/v4'


def bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


def signed_in(app, api_baseline, monkeypatch) -> dict:
    """A person signed in to /api/v4, alpha enabled, nothing cached: tests/conftest.py's `lemmy_v4` fixture."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    person = make_user(None, 'lemmyfour', local=True)
    person.set_password(PASSWORD)
    db.session.commit()
    return {'person': person, 'client': app.test_client(), 'headers': bearer(person), 'baseline': api_baseline}


def _send(world, method, path, body=None, headers=None, **kwargs):
    headers = world['headers'] if headers is None else headers
    if method == 'get':
        return world['client'].get(API + path, query_string=body, headers=headers, **kwargs)
    return getattr(world['client'], method)(API + path, json=body, headers=headers, **kwargs)


def call(world, method, path, body=None, model=None, headers=None, **kwargs):
    """The answer to a call that succeeds, checked as `model` (SuccessResponse when none is named)."""
    response = _send(world, method, path, body, headers, **kwargs)
    assert response.status_code == 200, response.get_data(as_text=True)
    contract.check(response.get_json(), model or 'SuccessResponse')
    return response.get_json()


def refused(world, method, path, body=None, headers=None, status=400, **kwargs) -> str:
    """The code a refused call answers, in Lemmy 1.0's shape and status."""
    response = _send(world, method, path, body, headers, **kwargs)
    assert response.status_code == status, response.get_data(as_text=True)
    answer = response.get_json()
    assert set(answer) <= {'error', 'message'}, answer
    return answer['error']
