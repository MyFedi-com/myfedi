"""Direct messages received by the inbox: `process_chat` and how the Create/Update arm calls it. Covers who may message
a local user, what is refused, conversations, message requests, notifications and attached pictures.

`publish_sse_event` is doubled in tests where a message is accepted, because it reaches an external event stream.
"""
from datetime import timedelta

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.chat import membership
from app.models import (ActivityPubLog, ChatMessage, Conversation, Notification, Site,
                        User, utcnow)
from tests.factories import (inbox_activity, make_conversation, make_follow, make_instance,
                             make_instance_block, make_site, make_user, make_user_block)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def test_a_brand_new_sender_is_refused(app, db_session, monkeypatch):
    """An account under a day old may not send messages."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow()
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Sender is too new'
    assert db_session.query(ChatMessage).count() == 0


def test_an_old_sender_is_not_refused_for_newness(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_brand_new_sender_from_fediseer_is_refused_like_any_other(app, db_session, monkeypatch):
    """fediseer.com has no exemption: its senders sign their activities like any other."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(host='fediseer.com')
    sender.created = utcnow()
    sender.ap_domain = 'fediseer.com'
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Sender is too new'


def test_a_sender_blocked_by_the_recipient_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    make_user_block(recipient, sender)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Sender blocked by recipient'
    assert db_session.query(ChatMessage).count() == 0


def test_a_sender_on_a_blocked_instance_is_refused(app, db_session, monkeypatch):
    """There is no UserBlock here, so the instance block alone must refuse."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    make_instance_block(recipient, instance)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Sender blocked by recipient'
    assert db_session.query(ChatMessage).count() == 0


def chat_activity(sender, **objfields):
    """A Create of a ChatMessage from `sender`, with the object's fields as keywords. Leave a field out to test its
    absence.
    """
    obj = {'type': 'ChatMessage'}
    obj.update(objfields)
    return inbox_activity(sender, activity_type='Create', object=obj)


def seed_chat_pair(host='peer.example', accept=3, trusted=False):
    """A remote sender and a local recipient, with their instance. `accept` is the recipient's private message setting:
    None or 0 is off, 1 local only, 2 trusted instances, 3 anyone.

    The sender is two days old, because a newer account is refused first. The recipient gets the `ap_profile_id` that
    registration sets and `make_user` does not; messages are addressed by it.
    """
    from flask import current_app
    make_site()
    instance = make_instance(host)
    instance.trusted = trusted
    sender = make_user(instance, 'sender')
    sender.created = utcnow() - timedelta(days=2)
    recipient = make_user(None, 'recipient', local=True)
    recipient.ap_profile_id = f"{current_app.config['SERVER_URL']}/u/recipient".lower()
    recipient.accept_private_messages = accept
    db.session.commit()
    return instance, sender, recipient


@pytest.mark.parametrize('accept', [None, 0])
def test_a_recipient_with_pms_off_refuses(app, db_session, monkeypatch, accept):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(accept=accept)
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Recipient has turned off PMs'
    assert db_session.query(ChatMessage).count() == 0


def test_a_recipient_accepting_only_local_pms_refuses_a_remote_sender(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(accept=1)
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Recipient only accepts local PMs'


def test_a_trusted_instances_recipient_refuses_an_untrusted_sender(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(accept=2, trusted=False)
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Sender from untrusted instance'


def test_a_trusted_instances_recipient_refuses_a_sender_with_no_instance(app, db_session, monkeypatch):
    """`User.instance` can be null. A sender without one is not from a trusted instance."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(accept=2, trusted=True)
    activity = chat_activity(sender, to=recipient.ap_profile_id,
                             content='hello', id='https://peer.example/pm/1')
    sender.instance_id = None
    db.session.commit()

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Sender from untrusted instance'
    assert db_session.query(ChatMessage).count() == 0


def test_a_trusted_instances_recipient_accepts_a_trusted_sender(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair(accept=2, trusted=True)
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_string_recipient_is_accepted_as_a_sole_jsonld_element(app, db_session, monkeypatch):
    """JSON-LD lets an array of one be written as the bare value, so `to` may be a string."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    assert db_session.query(ChatMessage).filter_by(ap_id='https://peer.example/pm/1').one()
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_list_recipient_takes_its_first_element(app, db_session, monkeypatch):
    """The second entry is a URL nobody has, so delivery proves the first was read."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=[recipient.ap_profile_id, 'https://peer.example/u/nobody'],
                           content='hello', id='https://peer.example/pm/1'))

    assert db_session.query(ChatMessage).filter_by(ap_id='https://peer.example/pm/1').one()


@pytest.mark.parametrize('objfields,description', [
    ({}, "no 'to' key at all"),
    ({'to': []}, "'to' is an empty list"),
])
def test_an_unresolvable_recipient_is_refused_and_reports_not_handled(
        app, db_session, monkeypatch, objfields, description):
    """For a ChatMessage the arm ignores `process_chat`'s return value, so only the log and the missing row show here.
    The Page tests below cover the return value.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()

    dispatch(chat_activity(sender, content='hello', id='https://peer.example/pm/1', **objfields))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure', description
    assert log.exception_message == 'Chat recipient is invalid', description
    assert db_session.query(ChatMessage).count() == 0, description


def test_a_remote_recipient_is_refused_as_not_local(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    other_remote = make_user(instance, 'remoterecipient')
    db.session.commit()

    dispatch(chat_activity(sender, to=other_remote.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'ChatMessage target is not local'
    assert db_session.query(ChatMessage).count() == 0


def test_a_handled_chat_stops_the_arm_from_treating_it_as_content(app, db_session, monkeypatch):
    """A Page that names no community is offered to `process_chat` first. When it returns True the arm must stop, so
    `ensure_domains_match` is never reached.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    record_moderation(monkeypatch, 'publish_sse_event')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    calls = record_moderation(monkeypatch, 'ensure_domains_match')

    activity = inbox_activity(sender, activity_type='Create',
                              object={'type': 'Page', 'to': recipient.ap_profile_id,
                                      'content': 'hello', 'id': 'https://peer.example/pm/1'})
    dispatch(activity)

    assert calls['ensure_domains_match'] == []
    assert db_session.query(ChatMessage).filter_by(ap_id='https://peer.example/pm/1').one()


def test_a_content_less_page_reaching_process_chat_is_logged_as_a_page(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)

    activity = inbox_activity(sender, activity_type='Create',
                              object={'type': 'Page', 'to': recipient.ap_profile_id,
                                      'id': 'https://peer.example/post/1'})
    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Page has no content'
    assert log.activity_type == 'Create'


def test_a_page_delivered_as_a_message_is_logged_under_create(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    record_moderation(monkeypatch, 'publish_sse_event')
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)

    dispatch(inbox_activity(sender, activity_type='Create',
                            object={'type': 'Page', 'to': recipient.ap_profile_id,
                                    'content': 'hello', 'id': 'https://peer.example/pm/1'}))

    assert [(entry.activity_type, entry.result) for entry in ActivityPubLog.query.all()] == [('Create', 'success')]


def test_an_unhandled_chat_lets_the_arm_continue_to_the_domain_check(app, db_session, monkeypatch):
    """When `process_chat` returns False the arm goes on to treat the object as content. The declined attempt logs no
    failure of its own.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: False)

    activity = inbox_activity(sender, activity_type='Create',
                              object={'type': 'Page', 'content': 'hello',
                                      'id': 'https://peer.example/pm/1'})
    dispatch(activity)

    messages = [entry.exception_message for entry in ActivityPubLog.query.all()]
    assert messages == ['Domains do not match']


def test_a_public_note_tried_as_a_chat_logs_no_false_failure(app, db_session, monkeypatch):
    """A Mastodon or Pixelfed post names no community, so it is offered to `process_chat` first, and its first recipient
    is the Public collection. Declining it must not log a failure for every such post.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: False)

    dispatch(inbox_activity(sender, activity_type='Create',
                            object={'type': 'Note', 'content': 'a photo',
                                    'to': ['https://www.w3.org/ns/activitystreams#Public'],
                                    'id': 'https://peer.example/p/1'}))

    assert [entry.exception_message for entry in ActivityPubLog.query.all()] == ['Domains do not match']


def test_a_message_containing_a_blocked_phrase_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db_session.get(Site, 1).blocked_phrases = 'buymynft\nspamword'
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello buymynft friend', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Blocked because phrase buymynft'
    assert db_session.query(ChatMessage).count() == 0


def test_a_message_containing_no_blocked_phrase_is_delivered(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db_session.get(Site, 1).blocked_phrases = 'buymynft\nspamword'
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='an ordinary message', id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_existing_conversation_is_reused_rather_than_duplicated(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    existing = make_conversation(sender, recipient)
    existing_id = existing.id
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    db.session.expire_all()
    assert db_session.query(Conversation).count() == 1
    message = db_session.query(ChatMessage).one()
    assert message.conversation_id == existing_id


def test_a_first_message_creates_the_conversation(app, db_session, monkeypatch):
    """`find_existing_conversation` finds it only when both parties are stored as members."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    db.session.expire_all()
    assert db_session.query(Conversation).count() == 1
    assert Conversation.find_existing_conversation(recipient=recipient, sender=sender) is not None


def test_a_chat_message_with_empty_string_content_is_stored(app, db_session, monkeypatch):
    """An empty string is still a string, unlike the values refused below."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='', id='https://peer.example/pm/empty'))

    db.session.expire_all()
    message = db_session.query(ChatMessage).one()
    assert message.body_html == ''
    assert message.ap_id == 'https://peer.example/pm/empty'
    assert ActivityPubLog.query.one().result == 'success'


def test_a_new_message_is_stored_with_both_body_forms_and_notifies(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    recipient.unread_notifications = 0
    make_follow(recipient, sender)  # otherwise it is a message request, which notifies nobody
    db.session.commit()
    recipient_id = recipient.id
    calls = record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='<p>hello there</p>', id='https://peer.example/pm/1'))

    db.session.expire_all()
    message = db_session.query(ChatMessage).one()
    assert message.body_html == '<p>hello there</p>'
    assert 'hello there' in message.body
    assert message.sender_id == sender.id and message.recipient_id == recipient_id

    assert len(calls['publish_sse_event']) == 1
    notification = db_session.query(Notification).one()
    assert notification.user_id == recipient_id
    assert notification.title.startswith('New message from')
    assert db_session.get(User, recipient_id).unread_notifications == 1

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_repeat_ap_id_updates_the_existing_message_and_says_so(app, db_session, monkeypatch):
    """The message starts as read, so that it becomes unread is evidence of the update."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    conversation = make_conversation(sender, recipient)
    existing = ChatMessage(sender_id=sender.id, recipient_id=recipient.id,
                           conversation_id=conversation.id, body='old', body_html='<p>old</p>',
                           ap_id='https://peer.example/pm/1', read=True)
    db.session.add(existing)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='<p>new text</p>', id='https://peer.example/pm/1'))

    db.session.expire_all()
    assert db_session.query(ChatMessage).count() == 1
    message = db_session.query(ChatMessage).one()
    assert message.body_html == '<p>new text</p>'
    assert message.read is False

    notification = db_session.query(Notification).one()
    assert notification.title.startswith('Updated message from')


def test_an_encrypted_flag_is_carried_through_and_defaults_to_none(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='hello',
                           id='https://peer.example/pm/1', encrypted='pgp'))

    assert db_session.query(ChatMessage).filter_by(
        ap_id='https://peer.example/pm/1').one().encrypted == 'pgp'

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='hello again',
                           id='https://peer.example/pm/2'))

    assert db_session.query(ChatMessage).filter_by(
        ap_id='https://peer.example/pm/2').one().encrypted is None


def test_a_chat_message_with_no_content_is_refused_not_crashed(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert 'content' in log.exception_message.lower()
    assert db_session.query(ChatMessage).count() == 0


@pytest.mark.parametrize('content', [{'x': 1}, ['hello'], 0, False],
                         ids=['dict', 'list', 'zero', 'false'])
def test_a_chat_message_whose_content_is_not_a_string_is_refused(app, db_session, monkeypatch, content):
    """The falsy values matter: a check for truth would skip the blocked-phrase scan and store them."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content=content, id='https://peer.example/pm/1'))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'ChatMessage has no content'
    assert db_session.query(ChatMessage).count() == 0


def test_a_chat_message_with_no_id_is_refused_not_crashed(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='hello'))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'ChatMessage has no id'
    assert db_session.query(ChatMessage).count() == 0


@pytest.mark.parametrize('ap_id', [['https://peer.example/pm/1'], 42, {'id': 'x'}],
                         ids=['list', 'int', 'dict'])
def test_a_chat_message_whose_id_is_not_a_string_is_refused(app, db_session, monkeypatch, ap_id):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='hello', id=ap_id))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'ChatMessage has no id'
    assert db_session.query(ChatMessage).count() == 0


def test_the_inner_is_local_check_can_never_be_false(app, db_session, monkeypatch):
    """Every accepted message publishes the live event and notifies. The recipient is known to be local by then, so no
    second check of that can stop it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    recipient.unread_notifications = 0
    make_follow(recipient, sender)  # otherwise it is a message request, which notifies nobody
    db.session.commit()
    recipient_id = recipient.id
    calls = record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    db.session.expire_all()
    assert len(calls['publish_sse_event']) == 1
    assert db_session.query(Notification).count() == 1
    assert db_session.get(User, recipient_id).unread_notifications == 1


def test_a_first_message_from_someone_not_followed_is_a_request_that_notifies_nobody(app, db_session, monkeypatch):
    """It stays a request until the recipient accepts or answers."""
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    calls = record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    conversation = db_session.query(Conversation).one()
    assert membership.member(conversation.id, recipient.id).state == membership.REQUEST
    assert db_session.query(ChatMessage).count() == 1 and db_session.query(Notification).count() == 0
    assert len(calls['publish_sse_event']) == 1  # a page showing the chat still hears of it


def test_a_message_into_a_muted_conversation_notifies_nobody(app, db_session, monkeypatch):
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    conversation = make_conversation(sender, recipient)
    membership.update_member(conversation.id, recipient.id, muted=True, hidden=True)
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id,
                           content='hello', id='https://peer.example/pm/1'))

    assert db_session.query(ChatMessage).count() == 1 and db_session.query(Notification).count() == 0
    assert membership.member(conversation.id, recipient.id).hidden is False



def test_a_message_s_pictures_are_taken_with_it(app, db_session, monkeypatch):
    """Image attachments become the message's pictures: at most four, over https only. They are kept by their address
    and not fetched here.
    """
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')
    pictures = [{'type': 'Document', 'mediaType': 'image/jpeg', 'url': f'https://peer.example/m/{n}.jpg',
                 'name': f'picture {n}'} for n in range(5)]
    others = [{'type': 'Document', 'mediaType': 'video/mp4', 'url': 'https://peer.example/m/clip.mp4'},
              {'type': 'Image', 'url': 'http://peer.example/m/plain.jpg'},
              {'type': 'Image', 'url': {'type': 'Link', 'href': 'https://peer.example/m/linked.png'}},
              'https://peer.example/m/bare.jpg', {'type': 'Image'}]

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='look',
                           id='https://peer.example/pm/1', attachment=others + pictures))   # the rejects first

    message = db_session.query(ChatMessage).one()
    assert [file.source_url for file in message.files] == \
        ['https://peer.example/m/linked.png'] + [f'https://peer.example/m/{n}.jpg' for n in range(3)]
    assert [file.alt_text for file in message.files][1:] == ['picture 0', 'picture 1', 'picture 2']


def test_one_picture_alone_is_taken_too(app, db_session, monkeypatch):
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='look', id='https://peer.example/pm/1',
                           attachment={'type': 'Image', 'mediaType': 'image/png', 'url': 'https://peer.example/a.png'}))

    assert [file.source_url for file in db_session.query(ChatMessage).one().files] == ['https://peer.example/a.png']


def test_a_peer_cannot_name_an_address_of_ours_as_its_picture(app, db_session, monkeypatch):
    """An attachment at one of our own addresses would be shown as ours, in an <img> whose request carries the reader's
    cookies.
    """
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')
    ours = app.config['SERVER_URL']

    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='look', id='https://peer.example/pm/1',
                           attachment=[{'type': 'Image', 'url': f'{ours}/static/media/posts/aa/x.png'},
                                       {'type': 'Image', 'url': f'{ours}/u/someone/block'},
                                       {'type': 'Image', 'url': 'https://peer.example/ok.png'}]))

    assert [f.source_url for f in db_session.query(ChatMessage).one().files] == ['https://peer.example/ok.png']
