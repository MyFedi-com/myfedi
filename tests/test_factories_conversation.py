"""The conversation factory writes what the code reads."""
from app.models import Conversation
from tests.factories import make_conversation, make_instance, make_user


def test_make_conversation_is_findable_by_the_lookup_process_chat_uses(app, db_session):
    """`Conversation.find_existing_conversation`, which `process_chat` uses, joins `conversation_member` twice and needs
    a row for each party. It is called both ways round, because a factory that wrote only one row would be invisible to
    it.
    """
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    recipient = make_user(None, 'recipient', local=True)

    conversation = make_conversation(sender, recipient)

    assert conversation.id is not None
    assert conversation.user_id == sender.id
    assert {m.id for m in conversation.members} == {sender.id, recipient.id}
    assert Conversation.find_existing_conversation(
        recipient=recipient, sender=sender).id == conversation.id
    assert Conversation.find_existing_conversation(
        recipient=sender, sender=recipient).id == conversation.id
