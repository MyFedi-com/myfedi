"""The chat message factory writes what the code reads."""
from tests.factories import make_chat_message, make_instance, make_user


def test_make_chat_message_builds_a_row_reachable_by_ap_id_and_sender(app, db_session):
    """Undo and Delete look a private message up by ap_id and sender_id together. `deleted` is passed as True, so that
    the test sees the parameter and not the column's default.
    """
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    recipient = make_user(None, 'recipient', local=True)

    message = make_chat_message(sender, recipient, 'https://peer.example/pm/1', deleted=True)

    assert message.id is not None
    assert message.sender_id == sender.id
    assert message.recipient_id == recipient.id
    assert message.ap_id == 'https://peer.example/pm/1'
    assert message.deleted is True
    assert message.conversation_id is None
