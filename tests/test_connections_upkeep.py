"""Connected accounts: the daily check of YouTube connections. Access removed at Google is noticed, and what came from
YouTube is deleted within the 30 days its policies allow.
"""
import time
from datetime import timedelta

import httpx
import pytest

from app import cli, db
from app.clock import utcnow
from app.connections import upkeep
from app.connections.tokens import seal_tokens
from app.models import Notification
from app.tables.connections import SocialConnection

TOKEN = 'https://oauth2.googleapis.com/token'
REVOKE = 'https://oauth2.googleapis.com/revoke'
CHANNELS = 'https://www.googleapis.com/youtube/v3/channels'


@pytest.fixture
def channel(connections_world, monkeypatch):
    """Makes the author's YouTube connection; the fake service's own connection is there too, and is never touched."""
    for name in ('YOUTUBE_OAUTH_CLIENT_ID', 'YOUTUBE_OAUTH_SECRET'):
        monkeypatch.setitem(connections_world.app.config, name, 'client-1')

    def make(expires_in=3600, **columns):
        row = SocialConnection(user_id=connections_world.author.id, service='youtube', remote_id='UC1',
                               remote_name='Old name', app_client_id='client-1', sealed_tokens=seal_tokens(
                                   {'access_token': 'at-1', 'refresh_token': 'rt-1',
                                    'expires_at': time.time() + expires_in}))
        for name, value in columns.items():
            setattr(row, name, value)
        db.session.add(row)
        db.session.commit()
        return row.id
    return make


def after_the_check(connection_id):
    """The connection as the daily check leaves it, or None if it deleted it."""
    upkeep.daily()
    db.session.expire_all()
    return db.session.get(SocialConnection, connection_id)


def notes(subtype):
    return Notification.query.filter_by(subtype=subtype).count()


def test_a_working_connections_name_is_read_again(channel, http_mock):
    http_mock.get(CHANNELS).respond(200, json={'items': [{'id': 'UC1', 'snippet': {'title': 'New name'}}]})
    connection = after_the_check(channel())
    assert (connection.state, connection.remote_name, connection.reauth_at) == ('ok', 'New name', None)


def test_access_removed_at_google_is_noticed(channel, http_mock):
    http_mock.post(TOKEN).respond(400, json={'error': 'invalid_grant'})
    connection = after_the_check(channel(expires_in=-1))
    assert connection.state == 'reauth' and utcnow() - connection.reauth_at < timedelta(minutes=1)
    assert notes('connection_reauth') == 1


@pytest.mark.parametrize('answer', [httpx.Response(401, json={}), httpx.Response(200, json={'items': []})])
def test_a_refused_token_or_a_channel_that_is_gone(channel, http_mock, answer):
    http_mock.get(CHANNELS).mock(return_value=answer)
    assert after_the_check(channel()).state == 'reauth'


def test_another_app(channel):
    assert after_the_check(channel(app_client_id='another')).state == 'reauth'


def test_no_app_left(channel, connections_world, monkeypatch):
    connection_id = channel()
    monkeypatch.setitem(connections_world.app.config, 'YOUTUBE_OAUTH_SECRET', '')
    assert after_the_check(connection_id).state == 'reauth'


def test_google_being_down_changes_nothing(channel, http_mock):
    http_mock.get(CHANNELS).respond(503)
    connection = after_the_check(channel())
    assert (connection.state, connection.remote_name) == ('ok', 'Old name')


def test_an_unexpected_failure_leaves_the_connection(channel, monkeypatch):
    monkeypatch.setattr(upkeep, 'check', lambda *args: 1 / 0)
    assert after_the_check(channel()).state == 'ok'


def test_a_connection_is_deleted_in_time(channel, connections_world, http_mock):
    http_mock.post(REVOKE).respond(400, json={'error': 'invalid_token'})   # gone already: no reason to keep it
    assert after_the_check(channel(state='reauth', reauth_at=utcnow() - timedelta(days=28, minutes=1))) is None
    assert notes('connection_forgotten') == 1
    assert db.session.get(SocialConnection, connections_world.connection.id) is not None


def test_without_the_sites_key_nothing_is_checked_but_the_due_one_is_deleted(channel, connections_world, monkeypatch):
    working = channel()
    due = channel(remote_id='UC2', state='reauth', reauth_at=utcnow() - timedelta(days=29))
    monkeypatch.setitem(connections_world.app.config, 'CONNECTIONS_SECRETS_KEY', '')
    assert after_the_check(working).state == 'ok'   # its tokens cannot be opened: no call made
    assert db.session.get(SocialConnection, due) is None


def test_until_then_it_waits_and_the_member_is_told(channel, connections_world):
    assert after_the_check(channel(state='reauth', reauth_at=utcnow() - timedelta(days=27))) is not None
    assert b'removed from here after 28 days' in connections_world.client.get('/user/settings/connections').data


def test_daily_maintenance_runs_it():
    assert cli.check_connections is upkeep.daily and cli.check_connections_task is upkeep.daily_task


def test_the_task(channel, http_mock):
    http_mock.get(CHANNELS).respond(200, json={'items': [{'id': 'UC1'}]})
    connection_id = channel()
    upkeep.daily_task()
    db.session.expire_all()
    assert db.session.get(SocialConnection, connection_id).remote_name == 'UC1'
