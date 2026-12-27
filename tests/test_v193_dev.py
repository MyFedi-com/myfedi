"""/dev/tools/send_activity: sending a hand-written activity, signed as the signed-in admin, to any inbox."""
from unittest.mock import patch

import pytest

from tests.test_dev_tools import _seed, csrf, login

pytestmark = pytest.mark.usefixtures('site')

ACTIVITY = '{"type": "Follow", "id": "https://test.piefed.local/activities/follow/1"}'


def send(app, client, **data):
    """Post the form with the page, the sending and the flash replaced. Returns the response and the three doubles."""
    with patch('app.dev.routes.render_template', return_value='rendered') as render, \
            patch('app.dev.routes.send_post_request') as sent, \
            patch('app.dev.routes.flash') as flashed:
        response = client.post('/dev/tools/send_activity', data={**data, 'csrf_token': csrf(app, client)})
    return response, render, sent, flashed


def test_the_send_activity_form_renders(app, db_session):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    with patch('app.dev.routes.render_template', return_value='rendered') as render:
        response = client.get('/dev/tools/send_activity')
    assert response.status_code == 200
    assert render.call_args.args[0] == 'admin/dev_send_activity.html'


def test_an_activity_is_sent_signed_as_the_admin(app, db_session):
    instance, alice = _seed()
    alice.private_key = 'a private key'
    client = app.test_client()
    login(client, alice)

    response, render, sent, flashed = send(app, client, inbox='https://peer.example/inbox', activity=ACTIVITY)

    assert response.status_code == 200
    inbox, activity, key, key_id = sent.call_args.args
    assert inbox == 'https://peer.example/inbox'
    assert activity == {'type': 'Follow', 'id': 'https://test.piefed.local/activities/follow/1'}
    assert key == 'a private key' and key_id == alice.public_url() + '#main-key'
    assert str(flashed.call_args.args[0]) == 'Activity sent'


@pytest.mark.parametrize('data', [{'inbox': 'https://peer.example/inbox'}, {'activity': ACTIVITY}])
def test_an_incomplete_form_sends_nothing(app, db_session, data):
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)
    response, render, sent, flashed = send(app, client, **data)
    assert response.status_code == 200
    sent.assert_not_called()
    flashed.assert_not_called()


def test_an_activity_that_is_not_json_is_refused_not_a_500(app, db_session):
    """It answers as the replay form beside it does: a message, and nothing sent."""
    instance, alice = _seed()
    client = app.test_client()
    login(client, alice)

    response, render, sent, flashed = send(app, client, inbox='https://peer.example/inbox', activity='{not json')

    assert response.status_code == 200
    sent.assert_not_called()
    assert 'Invalid json' in str(flashed.call_args.args[0]) and flashed.call_args.args[1] == 'error'


def test_sending_needs_the_instance_settings_permission(app, db_session):
    from app.models import Instance
    from tests.factories import make_user
    from app import db
    instance, alice = _seed()
    nobody = make_user(db.session.get(Instance, instance.id), 'nobody', local=True)
    client = app.test_client()
    login(client, nobody)
    response, render, sent, flashed = send(app, client, inbox='https://peer.example/inbox', activity=ACTIVITY)
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    sent.assert_not_called()
