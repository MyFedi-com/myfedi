"""send_message and update_message in app/chat/util.py: what a remote recipient is sent, and whom a message or an edit
notifies.

The recipient's software decides two things apart: Lemmy and Mbin get a ChatMessage and everyone else a Note, and all
but Lemmy and PieFed get a Mention tag. It takes the four software names used here to test both.
"""
import pytest
from unittest.mock import patch

from app import db
from app.chat.util import chat_message_ap_object, send_message, update_message
from app.models import ChatMessage, Notification, Site
from tests.factories import make_conversation, make_file, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed(software):
    """A local sender and a remote recipient on `software`. The private key can be any string, because delivery is
    patched and nothing signs.
    """
    local = make_instance('test.piefed.local', software='piefed')
    burn = make_user(local, 'burnseat', local=True)
    assert burn.id == 1
    sender = make_user(local, 'sender', local=True)
    sender.private_key = 'a-private-key'
    remote_instance = make_instance('remote.example', software=software)
    recipient = make_user(remote_instance, 'recipient', local=False)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return sender, recipient


def _send(app, sender, recipient, body='hello over there'):
    """Start a conversation, send one message and return (conversation, reply, the patched delivery)."""
    conversation = make_conversation(sender, recipient)
    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            reply = send_message(body, conversation.id, user=sender)
    return conversation, reply, delivery


@pytest.mark.parametrize('software, ap_type, tagged', [
    ('lemmy', 'ChatMessage', False),
    ('mbin', 'ChatMessage', True),
    ('piefed', 'Note', False),
    ('mastodon', 'Note', True),
])
def test_the_remote_object_matches_the_recipients_software(app, db_session, software,
                                                           ap_type, tagged):
    sender, recipient = _seed(software)

    conversation, reply, delivery = _send(app, sender, recipient)

    payload = delivery.call_args.args[1]
    assert payload['object']['type'] == ap_type
    assert ('tag' in payload['object']) is tagged
    if tagged:
        assert payload['object']['tag'] == [{
            'href': recipient.public_url(),
            'name': recipient.mention_tag(),
            'type': 'Mention',
        }]


def test_the_remote_message_is_delivered_to_the_recipients_inbox(app, db_session):
    """Signed with the sender's key and addressed to the recipient."""
    sender, recipient = _seed('piefed')

    conversation, reply, delivery = _send(app, sender, recipient)

    inbox, payload, private_key, key_id = delivery.call_args.args
    assert inbox == recipient.ap_inbox_url
    assert private_key == 'a-private-key'
    assert key_id == sender.public_url() + '#main-key'
    assert payload['type'] == 'Create'
    assert payload['actor'] == sender.public_url()
    assert payload['to'] == [recipient.public_url()]
    assert payload['object']['attributedTo'] == sender.public_url()
    assert payload['object']['id'] == reply.ap_id
    assert payload['object']['content'] == reply.body_html


def test_the_remote_message_threads_onto_the_senders_last_message(app, db_session):
    """`inReplyTo` is the last message the recipient sent, so the earlier message is seeded from the recipient."""
    sender, recipient = _seed('piefed')
    conversation = make_conversation(sender, recipient)
    earlier = ChatMessage(sender_id=recipient.id, recipient_id=sender.id,
                          conversation_id=conversation.id, body='earlier',
                          body_html='<p>earlier</p>',
                          ap_id='https://remote.example/private_message/7')
    db.session.add(earlier)
    db.session.commit()

    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            send_message('a reply', conversation.id, user=sender)

    payload = delivery.call_args.args[1]
    assert payload['object']['inReplyTo'] == 'https://remote.example/private_message/7'


def test_a_conversation_with_no_earlier_message_threads_onto_nothing(app, db_session):
    sender, recipient = _seed('piefed')

    conversation, reply, delivery = _send(app, sender, recipient)

    assert delivery.call_args.args[1]['object']['inReplyTo'] == ''


def test_the_remote_message_is_stored_and_addressed(app, db_session):
    """The ap_id is ours even though the message goes elsewhere."""
    sender, recipient = _seed('piefed')

    conversation, reply, delivery = _send(app, sender, recipient)

    stored = ChatMessage.query.one()
    assert stored.id == reply.id
    assert stored.sender_id == sender.id
    assert stored.recipient_id == recipient.id
    assert stored.body == 'hello over there'
    assert stored.ap_id.endswith(f'/private_message/{stored.id}')
    assert stored.conversation_id == conversation.id


def _edited(sender, recipient, conversation, ap_id='https://test.piefed.local/private_message/1'):
    """A stored message that has been edited."""
    from app.models import utcnow
    reply = ChatMessage(sender_id=sender.id, recipient_id=recipient.id,
                        conversation_id=conversation.id, body='edited',
                        body_html='<p>edited</p>', ap_id=ap_id,
                        edited_at=utcnow())
    db.session.add(reply)
    db.session.commit()
    return reply


def test_an_edited_message_federates_as_an_update(app, db_session):
    """A Create would give the peer a second message instead of an edit. Only the wrapper changes type, not the object.
    """
    from app.chat.util import update_message
    sender, recipient = _seed('piefed')
    conversation = make_conversation(sender, recipient)
    reply = _edited(sender, recipient, conversation)

    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            update_message(reply)

    payload = delivery.call_args.args[1]
    assert payload['type'] == 'Update'
    assert payload['object']['type'] == 'Note'
    assert '/activities/update/' in payload['id']


def _local_pair():
    """A local sender and a local recipient, for the arm that notifies instead of federating."""
    local = make_instance('test.piefed.local', software='piefed')
    burn = make_user(local, 'burnseat', local=True)
    assert burn.id == 1
    sender = make_user(local, 'sender', local=True)
    sender.private_key = 'a-private-key'
    recipient = make_user(local, 'recipient', local=True)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return sender, recipient


def test_editing_a_message_with_no_recipient_notifies_nobody(app, db_session):
    """`recipient_id` is nullable, so an edit must cope with nobody to tell."""
    sender, recipient = _local_pair()
    conversation = make_conversation(sender, recipient)
    reply = _edited(sender, recipient, conversation)
    reply.recipient_id = None
    db.session.commit()

    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as sent:
            update_message(reply)

    assert Notification.query.count() == 0
    assert sent.call_count == 0


def test_editing_a_message_notifies_a_local_recipient(app, db_session):
    from app.chat.util import update_message
    from app.models import Notification, User
    sender, recipient = _local_pair()
    conversation = make_conversation(sender, recipient)
    reply = _edited(sender, recipient, conversation)

    with app.test_request_context():
        update_message(reply)

    notification = Notification.query.one()
    assert notification.user_id == recipient.id
    assert notification.author_id == sender.id
    assert notification.title.startswith('Updated message from ')
    assert notification.url == f'/chat/{conversation.id}#message_{reply.id}'
    assert notification.targets == {'gen': '0', 'conversation_id': conversation.id,
                                    'message_id': reply.id}
    assert db.session.get(User, recipient.id).unread_notifications == 1


@pytest.mark.parametrize('software, ap_type, tagged', [
    ('lemmy', 'ChatMessage', False),
    ('mbin', 'ChatMessage', True),
    ('piefed', 'Note', False),
    ('mastodon', 'Note', True),
])
def test_the_edited_object_matches_the_recipients_software(app, db_session, software,
                                                           ap_type, tagged):
    """An edit builds its object in chat_message_ap_object, apart from send_message, so it needs its own four cases."""
    from app.chat.util import update_message
    sender, recipient = _seed(software)
    conversation = make_conversation(sender, recipient)
    reply = _edited(sender, recipient, conversation)

    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            update_message(reply)

    payload = delivery.call_args.args[1]
    assert payload['object']['type'] == ap_type
    assert ('tag' in payload['object']) is tagged
    if tagged:
        assert payload['object']['tag'][0]['href'] == recipient.public_url()


def test_the_edit_carries_both_timestamps_and_the_senders_key(app, db_session):
    """The two timestamps differ, so that swapping them would fail."""
    from app.chat.util import update_message
    from app.models import utcnow
    from datetime import timedelta
    sender, recipient = _seed('piefed')
    conversation = make_conversation(sender, recipient)
    reply = _edited(sender, recipient, conversation)
    reply.created_at = utcnow() - timedelta(days=3)
    db.session.commit()

    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            update_message(reply)

    inbox, payload, private_key, key_id = delivery.call_args.args
    assert inbox == recipient.ap_inbox_url
    assert private_key == 'a-private-key'
    assert key_id == sender.public_url() + '#main-key'
    assert payload['object']['published'] == reply.created_at.isoformat() + 'Z'
    assert payload['object']['updated'] == reply.edited_at.isoformat() + 'Z'
    assert payload['object']['id'] == reply.ap_id
    assert payload['object']['content'] == reply.body_html
    assert payload['actor'] == sender.public_url()


def _picture(name, alt='a picture'):
    """An uploaded picture with alt text and a size."""
    picture = make_file(file_path=f'app/static/media/posts/aa/{name}.png',
                        source_url=f'https://test.piefed.local/static/media/posts/aa/{name}.png')
    picture.alt_text, picture.width, picture.height = alt, 320, 240
    db.session.commit()
    return picture


def test_a_message_carries_its_pictures_in_order_and_federates_them(app, db_session):
    """They go out as the object's attachment, one Document each, as a post's pictures do. They are given out of id
    order to prove the order kept is the sender's.
    """
    sender, recipient = _seed('pixelfed')
    first, second = _picture('one', 'the first'), _picture('two', 'the second')
    conversation = make_conversation(sender, recipient)
    with app.test_request_context():
        with patch('app.chat.util.send_post_request') as delivery:
            reply = send_message('look', conversation.id, user=sender, files=[second, first])

    assert [file.id for file in reply.files] == [second.id, first.id]
    attachment = delivery.call_args.args[1]['object']['attachment']
    assert [(item['type'], item['mediaType'], item['url'], item['name']) for item in attachment] == [
        ('Document', 'image/png', second.source_url, 'the second'),
        ('Document', 'image/png', first.source_url, 'the first')]
    assert attachment[0]['width'] == 320
    assert chat_message_ap_object(reply, recipient)['attachment'] == attachment  # an Update or a fetch gives the same


def test_a_message_without_pictures_has_no_attachment(app, db_session):
    sender, recipient = _seed('pixelfed')
    conversation, reply, delivery = _send(app, sender, recipient)
    assert 'attachment' not in delivery.call_args.args[1]['object'] and reply.files == []


@pytest.mark.parametrize('state', ['muted', 'request'])
def test_editing_a_message_does_not_notify_where_a_new_one_would_not(app, db_session, state):
    from app.chat import membership
    from app.chat.util import update_message
    from app.models import Notification, User
    sender, recipient = _local_pair()
    conversation = make_conversation(sender, recipient)
    if state == 'muted':
        membership.update_member(conversation.id, recipient.id, muted=True)
    else:
        membership.update_member(conversation.id, recipient.id, state=membership.REQUEST)
    reply = _edited(sender, recipient, conversation)

    with app.test_request_context():
        update_message(reply)

    assert Notification.query.count() == 0
    assert db.session.get(User, recipient.id).unread_notifications == 0
