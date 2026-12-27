"""PeerTube's per-event notification settings mapped onto PieFed's real switches. Each event reports what PieFed does:
the web bit when it makes such a notification, the email bit when `email_unread` mails the digest. A PUT changes only
the email bits of the notified events, all together, through `email_unread`, and refuses (422) what no switch changes.
"""
import pytest

from app import db
from app.models import User
from app.peertube.me import NOTIFIED_EVENTS, SILENT_EVENTS
from tests.peertube_world import build, call

PATH = '/api/v1/users/me/notification-settings'


@pytest.fixture
def world(app, api_baseline):
    return build(app, 'ptnotif')


def _me(world) -> User:
    db.session.expire_all()
    return db.session.get(User, world['person'].id)


def _settings(world) -> dict:
    response = call(world, 'get', PATH)
    assert response.status_code == 200
    return response.get_json()


@pytest.mark.parametrize('email_unread, notified', [(True, 3), (False, 1)])
def test_each_event_reports_what_piefed_does(world, email_unread, notified):
    world['person'].email_unread = email_unread
    db.session.commit()
    settings = _settings(world)
    assert {name: settings[name] for name in NOTIFIED_EVENTS} == dict.fromkeys(NOTIFIED_EVENTS, notified)
    assert {name: settings[name] for name in SILENT_EVENTS} == dict.fromkeys(SILENT_EVENTS, 0)
    assert call(world, 'get', '/api/v1/users/me').get_json()['notificationSettings'] == settings
    assert 'newVideoFromSubscription' in SILENT_EVENTS and 'commentMention' in NOTIFIED_EVENTS


def test_the_email_bits_set_the_digest_switch(world):
    world['person'].email_unread = True
    db.session.commit()
    off = {name: 1 for name in NOTIFIED_EVENTS} | {name: 0 for name in SILENT_EVENTS}
    assert call(world, 'put', PATH, json=off).status_code == 204
    assert _me(world).email_unread is False
    assert call(world, 'put', PATH, json={'newFollow': 3, 'commentMention': 3}).status_code == 204   # only some
    assert _me(world).email_unread is True
    assert call(world, 'put', PATH, json={'notAPeerTubeEvent': 7}).status_code == 204
    assert _me(world).email_unread is True


@pytest.mark.parametrize('body', [{'newFollow': 0}, {'newVideoFromSubscription': 1}, {'myVideoPublished': 2},
                                  {'newFollow': 3, 'commentMention': 1}, {'newFollow': 2}])
def test_what_no_switch_changes_is_refused_and_nothing_changes(world, body):
    world['person'].email_unread = True
    db.session.commit()
    response = call(world, 'put', PATH, json=body)
    assert response.status_code == 422 and response.mimetype == 'application/problem+json'
    assert _me(world).email_unread is True


@pytest.mark.parametrize('body', [{'newFollow': 4}, {'newFollow': -1}, {'newFollow': '3'}, {'newFollow': True}, []])
def test_a_value_that_is_no_bitmask_is_a_bad_request(world, body):
    assert call(world, 'put', PATH, json=body).status_code == 400


def test_a_form_is_read_as_well_as_json(world):
    world['person'].email_unread = False
    db.session.commit()
    assert call(world, 'put', PATH, data={'newFollow': '3'}).status_code == 204
    assert _me(world).email_unread is True


def test_it_needs_a_signed_in_person_and_write(world, app):
    assert call(world, 'get', PATH, headers=False).status_code == 401
    assert call(world, 'put', PATH, headers=False, json={}).status_code == 401
