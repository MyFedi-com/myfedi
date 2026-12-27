"""v1.9.3's private-message warnings (`pm_warnings`), shown where a conversation is read and where a new message is
written, and the summary a remote Flag carries for a chat report with no description.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import db
from app.chat.util import pm_warnings
from tests.factories import make_conversation, make_instance, make_user
from tests.test_chat_routes import _aged, _remote_conversation, _report_post, _seed, login
from tests.v193_helpers import flashes

pytestmark = pytest.mark.usefixtures('site')

YOU_WONT_HEAR = 'You will not receive a reply from'
THEY_WONT_GET = 'will not receive your messages because they do not allow messages from your instance.'


@pytest.fixture
def people(app, db_session):
    """Three local members, and a remote one on a peer."""
    instance, alice, bob, carol = _seed()
    peer = make_instance('peer.example')
    remote = make_user(peer, 'remotebob')
    return SimpleNamespace(alice=alice, bob=bob, carol=carol, remote=remote, peer=peer)


def test_no_warning_when_both_sides_accept_each_other(people):
    assert pm_warnings(people.alice, [people.alice, people.bob, people.remote]) == []


def test_the_sender_is_never_warned_about_themself(people):
    people.alice.accept_private_messages = 0
    db.session.commit()
    assert pm_warnings(people.alice, [people.alice]) == []


@pytest.mark.parametrize('setting', [None, 0])
def test_a_sender_who_accepts_no_messages_is_told_no_reply_will_come(people, setting):
    people.alice.accept_private_messages = setting
    db.session.commit()
    warning, = pm_warnings(people.alice, [people.bob])
    assert warning.startswith(YOU_WONT_HEAR) and people.bob.display_name() in warning


def test_a_sender_who_accepts_only_this_instance_is_warned_about_a_remote_recipient_only(people):
    people.alice.accept_private_messages = 1
    db.session.commit()
    warning, = pm_warnings(people.alice, [people.bob, people.remote])
    assert warning.startswith(YOU_WONT_HEAR) and people.remote.display_name() in warning


@pytest.mark.parametrize('setting', [None, 0, 1])
def test_a_remote_recipient_who_refuses_the_sender_is_warned_about(people, setting):
    """1 means "this instance" on THEIR server, which a sender here is never on."""
    people.remote.accept_private_messages = setting
    db.session.commit()
    warning, = pm_warnings(people.alice, [people.remote])
    assert warning == f'{people.remote.display_name()} {THEY_WONT_GET}'


@pytest.mark.parametrize('setting', [2, 3])
def test_a_remote_recipient_who_may_accept_the_sender_is_not_warned_about(people, setting):
    people.remote.accept_private_messages = setting
    people.peer.trusted = True
    db.session.commit()
    assert pm_warnings(people.alice, [people.remote]) == []


def test_a_local_recipient_is_never_reported_as_refusing(people):
    """A local recipient is checked at delivery; the warning is about other servers."""
    people.bob.accept_private_messages = 0
    db.session.commit()
    assert pm_warnings(people.alice, [people.bob]) == []


def test_both_warnings_for_one_recipient(people):
    people.alice.accept_private_messages = 1
    people.remote.accept_private_messages = 0
    db.session.commit()
    warnings = pm_warnings(people.alice, [people.remote])
    assert len(warnings) == 2
    assert warnings[0].startswith(YOU_WONT_HEAR) and warnings[1].endswith(THEY_WONT_GET)


def test_reading_a_conversation_shows_its_warnings(app, people):
    people.alice.accept_private_messages = 1
    db.session.commit()
    conversation = make_conversation(people.alice, people.remote)
    client = app.test_client()
    login(client, people.alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    (category, message), = flashes(client)
    assert category == 'warning' and message.startswith(YOU_WONT_HEAR)


def test_writing_a_new_message_shows_its_warnings(app, people):
    _aged(people.alice)
    people.remote.accept_private_messages = 0
    db.session.commit()
    client = app.test_client()
    login(client, people.alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{people.remote.id}/new')

    assert response.status_code == 200 and render.call_args.args[0] == 'chat/new_message.html'
    assert flashes(client) == [('warning', f'{people.remote.display_name()} {THEY_WONT_GET}')]


def test_writing_to_someone_who_accepts_is_not_warned(app, people):
    _aged(people.alice)
    client = app.test_client()
    login(client, people.alice)
    with patch('app.chat.routes.render_template', return_value='rendered'):
        client.get(f'/chat/{people.bob.id}/new')
    assert flashes(client) == []


def test_a_remote_flag_without_a_description_carries_the_reasons_alone(app, db_session):
    instance, alice, bob, carol = _seed()
    peer, remote, conversation = _remote_conversation(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.shared.tasks.flags.send_post_request') as send:
        response = _report_post(app, client, conversation.id, report_remote='y', description='')

    assert response.status_code == 302
    assert send.call_args.args[1]['summary'] == 'Spam'

