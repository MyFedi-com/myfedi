"""app/chat/routes.py: reading, writing and starting conversations, the ban view, blocking an instance, reporting,
leaving and deleting, message requests, mute and pictures.

Most tests replace render_template, and those about a page's content read the arguments it was given.
"""
from datetime import timedelta

import pytest
from unittest.mock import patch

from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import NOTIF_MESSAGE
from app.chat import membership
from app.chat.util import attach_files
from app.models import ChatMessage, Conversation, File, InstanceBlock, Notification, Site, User, utcnow
from tests.factories import (make_community, make_conversation, make_file, make_instance, make_user,
                             make_user_block)

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def _aged(user, days=30):
    """Make `user` old enough to reach new_message. A new account is stopped by its trustworthy_account_required
    decorator (a week) and by can_send_pm_to (a day), so an unaged sender would test those instead.
    """
    user.created = utcnow() - timedelta(days=days)
    db.session.commit()
    return user


def _seed():
    """Three local users, none of them user 1: that one counts as an admin, so a throwaway takes the id."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    bob = make_user(instance, 'bob', local=True)
    carol = make_user(instance, 'carol', local=True)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return instance, alice, bob, carol


def test_a_non_member_cannot_post_into_a_conversation(app, db_session):
    """carol is verified and unbanned, so only the membership check can refuse her."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post(f'/chat/{conversation.id}',
                               data={'message': 'i am not a member',
                                     'csrf_token': token, 'submit': 'Reply'})

    assert response.status_code == 400
    assert ChatMessage.query.filter_by(conversation_id=conversation.id).count() == 0


def test_a_member_can_still_post(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post(f'/chat/{conversation.id}',
                               data={'message': 'i am a member',
                                     'csrf_token': token, 'submit': 'Reply'})

    assert response.status_code == 302
    assert response.headers['Location'].endswith('#message')
    sent = ChatMessage.query.filter_by(conversation_id=conversation.id).all()
    assert [(m.sender_id, m.body) for m in sent] == [(alice.id, 'i am a member')]


def test_an_admin_who_is_not_a_member_cannot_post(app, db_session):
    """Stricter than reading on purpose. An admin may need to read a conversation to moderate it, but writing would put
    their message in someone else's thread.
    """
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post(f'/chat/{conversation.id}',
                               data={'message': 'admin writing in',
                                     'csrf_token': token, 'submit': 'Reply'})

    assert response.status_code == 400
    assert ChatMessage.query.filter_by(conversation_id=conversation.id).count() == 0


def _make_admin(user):
    """Grant the built-in Admin role. No other role counts, whatever its name."""
    from app.models import Role, role_grant
    role = Role.admin()
    if role is None:
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def test_posting_to_an_unknown_conversation_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post('/chat/999',
                               data={'message': 'nowhere', 'csrf_token': token,
                                     'submit': 'Reply'})

    assert response.status_code == 404


def test_new_message_redirects_to_an_existing_conversation(app, db_session):
    """The count alone is not enough: a route that made no second conversation but did not redirect would leave the
    user on a dead form.
    """
    instance, alice, bob, carol = _seed()
    _aged(alice)
    _aged(bob)
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 302
    assert response.headers['Location'] == f'/chat/{conversation.id}#message'
    assert Conversation.query.count() == 1


def test_posting_without_a_conversation_id_redirects_to_empty(app, db_session):
    """chat_home also serves /chat, where a POST names no conversation to write into."""
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post('/chat', data={'message': 'no conversation',
                                              'csrf_token': token,
                                              'submit': 'Reply'})

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat/empty'
    assert ChatMessage.query.count() == 0


def _message(conversation, sender, recipient, body='hello', read=False):
    """A ChatMessage inside a conversation, which the factory's make_chat_message deliberately leaves unset."""
    message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id,
                          conversation_id=conversation.id, body=body,
                          body_html=f'<p>{body}</p>', read=read)
    db.session.add(message)
    db.session.commit()
    return message


def _post_reply(app, client, conversation_id, body='a reply'):
    token = csrf(app, client)
    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        return client.post(f'/chat/{conversation_id}',
                           data={'message': body, 'csrf_token': token,
                                 'submit': 'Reply'})


@pytest.mark.parametrize('attribute, value', [
    ('banned', True),
    ('verified', False),
    ('can_send_pm', False),
])
def test_a_sender_who_may_not_send_is_denied(app, db_session, attribute, value):
    """alice is a member, so the refusal comes from her standing and not from the membership check."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    setattr(alice, attribute, value)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    response = _post_reply(app, client, conversation.id)

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat/denied'
    assert ChatMessage.query.count() == 0


def test_the_chat_index_opens_the_most_recently_updated_conversation(app, db_session):
    """The older conversation is created second, so creation order cannot pass for the sort."""
    instance, alice, bob, carol = _seed()
    recent = make_conversation(alice, bob)
    stale = make_conversation(alice, carol)
    recent.updated_at = utcnow() - timedelta(minutes=1)
    stale.updated_at = utcnow() - timedelta(days=2)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get('/chat')

    assert response.status_code == 302
    assert response.headers['Location'] == f'/chat/{recent.id}'


def test_the_chat_index_with_no_conversations_redirects_to_empty(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get('/chat')

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat/empty'


def test_reading_a_conversation_marks_only_the_readers_own_messages_read(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    to_alice = _message(conversation, bob, alice, 'for alice')
    from_alice = _message(conversation, alice, bob, 'from alice')
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(ChatMessage, to_alice.id).read is True
    assert db.session.get(ChatMessage, from_alice.id).read is False
    assert render.call_args.kwargs['conversation'].id == conversation.id


def test_an_admin_may_read_a_conversation_they_are_not_in(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200


def test_a_stranger_cannot_read_a_conversation(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 400


def test_a_member_who_has_left_sees_no_messages(app, db_session):
    """Someone who left still passes is_member, which ignores `joined`, but their conversation list is empty, and then
    the route shows no messages.
    """
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _message(conversation, bob, alice, 'you will not see this')
    db.session.execute(db.text(
        "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"state": False, "person_id": alice.id, "conversation_id": conversation.id})
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['messages'] == []


@pytest.mark.parametrize('leavers, alone', [
    ([], False),
    (['bob'], True),
])
def test_the_alone_flag_counts_joined_members(app, db_session, leavers, alone):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    for name in leavers:
        leaver = User.query.filter_by(user_name=name).one()
        db.session.execute(db.text(
            "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
            "AND conversation_id = :conversation_id"),
            {"state": False, "person_id": leaver.id, "conversation_id": conversation.id})
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['alone'] is alone


def test_the_alone_flag_reads_the_joined_rows_not_every_row(app, db_session):
    """With two members and one gone, the joined and the left rows both number one. A third member tells them apart."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    conversation.members.append(carol)
    db.session.commit()
    db.session.execute(db.text(
        "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"state": False, "person_id": bob.id, "conversation_id": conversation.id})
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['alone'] is False


def _notification(user, url, author):
    notification = Notification(title='New message', url=url, user_id=user.id,
                                author_id=author.id, notif_type=NOTIF_MESSAGE,
                                subtype='chat_message', read=False)
    db.session.add(notification)
    user.unread_notifications = Notification.query.filter_by(user_id=user.id,
                                                             read=False).count()
    db.session.commit()
    return notification


def test_opening_a_conversation_clears_only_that_conversations_notifications(app, db_session):
    """The sweep matches the conversation's url and the reader, then recounts the reader's badge."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    other = make_conversation(alice, carol)
    mine = _notification(alice, f'/chat/{conversation.id}#message_1', bob)
    elsewhere = _notification(alice, f'/chat/{other.id}#message_2', carol)
    # two stay unread, so a recount of the read ones (one) would not match
    also_elsewhere = _notification(alice, f'/chat/{other.id}#message_4', carol)
    someone_elses = _notification(bob, f'/chat/{conversation.id}#message_3', alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{conversation.id}')

    assert response.status_code == 200
    db.session.expire_all()
    assert db.session.get(Notification, mine.id).read is True
    assert db.session.get(Notification, elsewhere.id).read is False
    assert db.session.get(Notification, also_elsewhere.id).read is False
    assert db.session.get(Notification, someone_elses.id).read is False
    assert db.session.get(User, alice.id).unread_notifications == 2


def test_a_sender_who_may_not_send_pms_is_denied(app, db_session):
    """alice is aged past the decorator, and her reputation is below what can_send_pm_to accepts, so the route's own
    check refuses.
    """
    instance, alice, bob, carol = _seed()
    _aged(alice)
    alice.reputation = -20
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat/denied'


@pytest.mark.parametrize('direction', ['recipient_blocked_sender', 'sender_blocked_recipient'])
def test_a_block_in_either_direction_stops_a_new_message(app, db_session, direction):
    instance, alice, bob, carol = _seed()
    _aged(alice)
    if direction == 'recipient_blocked_sender':
        make_user_block(bob, alice)
    else:
        make_user_block(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat/blocked'
    assert Conversation.query.count() == 0


def test_the_new_message_form_renders_when_there_is_no_conversation(app, db_session):
    instance, alice, bob, carol = _seed()
    _aged(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 200
    assert render.call_args.kwargs['recipient'].id == bob.id
    assert render.call_args.args[0] == 'chat/new_message.html'
    assert Conversation.query.count() == 0


def test_sending_a_first_message_creates_the_conversation(app, db_session):
    """Both membership rows matter: without either one, the conversation is missing from the chat index and
    find_existing_conversation cannot see it.
    """
    instance, alice, bob, carol = _seed()
    _aged(alice)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post(f'/chat/{bob.id}/new',
                               data={'message': 'first contact',
                                     'csrf_token': token, 'submit': 'Send'})

    conversation = Conversation.query.one()
    assert response.status_code == 302
    assert response.headers['Location'] == f'/chat/{conversation.id}#message'
    assert conversation.user_id == alice.id
    assert sorted(member.id for member in conversation.members) == sorted([alice.id, bob.id])
    assert [(m.sender_id, m.recipient_id, m.body) for m in ChatMessage.query.all()] == \
        [(alice.id, bob.id, 'first contact')]
    # bob does not follow alice, so it is a message request until he accepts or answers
    assert membership.member(conversation.id, bob.id).state == membership.REQUEST
    assert membership.member(conversation.id, alice.id).state == membership.ACTIVE


def test_a_recipient_who_has_left_still_takes_the_redirect(app, db_session):
    """Despite the name, the sender gets the form: find_existing_conversation ignores `joined`, but the redirect needs
    both members still joined.
    """
    instance, alice, bob, carol = _seed()
    _aged(alice)
    conversation = make_conversation(alice, bob)
    db.session.execute(db.text(
        "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"state": False, "person_id": bob.id, "conversation_id": conversation.id})
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/new_message.html'


def test_a_sender_who_has_left_gets_the_form_not_the_redirect(app, db_session):
    """Redirecting would put alice back in a conversation she has left."""
    instance, alice, bob, carol = _seed()
    _aged(alice)
    conversation = make_conversation(alice, bob)
    db.session.execute(db.text(
        "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"state": False, "person_id": alice.id, "conversation_id": conversation.id})
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{bob.id}/new')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/new_message.html'


@pytest.mark.parametrize('who_left', ['recipient', 'sender'])
def test_messaging_again_after_one_left_reuses_the_conversation(app, db_session, who_left):
    """The owner's ruling: one thread per pair. Whoever left rejoins it and its history is kept."""
    instance, alice, bob, carol = _seed()
    _aged(alice)
    conversation = make_conversation(alice, bob)
    leaver = bob if who_left == 'recipient' else alice
    db.session.execute(db.text(
        "UPDATE conversation_member SET joined = :state WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"state": False, "person_id": leaver.id, "conversation_id": conversation.id})
    db.session.commit()
    conversation_id = conversation.id
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    with patch('app.chat.routes.render_template', return_value='rendered'), \
         patch('app.chat.util.publish_sse_event'):
        response = client.post(f'/chat/{bob.id}/new',
                               data={'message': 'hello again',
                                     'csrf_token': token, 'submit': 'Send'})

    assert response.status_code == 302
    assert response.headers['Location'] == f'/chat/{conversation_id}#message'
    assert [c.id for c in Conversation.query.all()] == [conversation_id]
    joined = db.session.execute(db.text(
        "SELECT user_id, joined FROM conversation_member WHERE conversation_id = :conversation_id"),
        {"conversation_id": conversation_id}).all()
    assert sorted(joined) == sorted([(alice.id, True), (bob.id, True)])
    assert [(m.conversation_id, m.body) for m in ChatMessage.query.all()] == \
        [(conversation_id, 'hello again')]


def test_a_new_message_to_an_unknown_user_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    _aged(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get('/chat/999/new')

    assert response.status_code == 404


def test_the_refresh_marks_only_the_readers_own_messages_read(app, db_session):
    """The route must commit the marks itself: chat_home's are committed by the notification sweep, which this one does
    not have.
    """
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    to_alice = _message(conversation, bob, alice, 'for alice')
    from_alice = _message(conversation, alice, bob, 'from alice')
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/refresh-conversation/{conversation.id}')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/_messages.html'
    db.session.expire_all()
    assert db.session.get(ChatMessage, to_alice.id).read is True
    assert db.session.get(ChatMessage, from_alice.id).read is False


def test_an_admin_may_refresh_a_conversation_they_are_not_in(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/refresh-conversation/{conversation.id}')

    assert response.status_code == 200
    # a refusal is also a 200, with an empty body, so the render is what tells them apart
    assert render.call_args.args[0] == 'chat/_messages.html'
    assert response.get_data(as_text=True) == 'rendered'


def test_the_refresh_gives_a_stranger_an_empty_body(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _message(conversation, bob, alice, 'private')
    client = app.test_client()
    login(client, carol)

    response = client.get(f'/chat/refresh-conversation/{conversation.id}')

    assert response.status_code == 200
    assert response.get_data(as_text=True) == ''


def test_refreshing_an_unknown_conversation_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    response = client.get('/chat/refresh-conversation/999')

    assert response.status_code == 404


def _moderator(user, community):
    from app.models import CommunityMember
    member = CommunityMember(user_id=user.id, community_id=community.id,
                             is_moderator=True)
    db.session.add(member)
    db.session.commit()
    return member


def _mod_log(community, user, action='ban_user', actor=None):
    from app.models import ModLog
    entry = ModLog(community_id=community.id, link='u/' + user.user_name,
                   action=action, user_id=(actor or user).id)
    db.session.add(entry)
    db.session.commit()
    return entry


def test_the_ban_view_shows_the_bans_of_the_user_the_url_names(app, db_session):
    """The viewer has an entry too, which must not appear."""
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _moderator(alice, community)
    _mod_log(community, bob, actor=alice)
    _mod_log(community, alice, actor=alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert response.status_code == 200
    assert [entry.link for entry in render.call_args.kwargs['past_bans'].all()] == \
        ['u/' + bob.user_name]


def test_a_non_moderator_cannot_open_the_ban_view(app, db_session):
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _mod_log(community, bob, actor=alice)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert response.status_code == 401


def test_an_admin_may_open_the_ban_view(app, db_session):
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _mod_log(community, bob, actor=alice)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert response.status_code == 200


@pytest.mark.parametrize('path', ['options', 'report'])
def test_a_stranger_is_refused_rather_than_crashing(app, db_session, path):
    """400, as chat_home answers a stranger."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/{conversation.id}/{path}')

    assert response.status_code == 400


@pytest.mark.parametrize('path', ['options', 'report'])
def test_a_member_still_gets_the_page(app, db_session, path):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}/{path}')

    assert response.status_code == 200
    assert render.call_args.kwargs['conversation'].id == conversation.id


def test_blocking_an_instance_without_a_current_url_still_answers(app, db_session):
    """htmx omits HX-Current-Url when the page has no url to report. The block is written before the header is read, so
    a crash there would hide that it was applied.
    """
    from app.models import InstanceBlock
    instance, alice, bob, carol = _seed()
    remote = make_instance('remote.example', software='lemmy')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{remote.id}/block_instance',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == '/home'
    assert InstanceBlock.query.filter_by(user_id=alice.id,
                                         instance_id=remote.id).count() == 1


def test_blocking_an_instance_from_a_chat_page_sends_the_reader_home(app, db_session):
    instance, alice, bob, carol = _seed()
    remote = make_instance('remote.example', software='lemmy')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{remote.id}/block_instance',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': 'https://test.piefed.local/chat/1'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == '/home'


def test_blocking_an_instance_from_elsewhere_returns_the_reader_there(app, db_session):
    instance, alice, bob, carol = _seed()
    remote = make_instance('remote.example', software='lemmy')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{remote.id}/block_instance',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': 'https://test.piefed.local/u/bob'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == 'https://test.piefed.local/u/bob'


def test_blocking_the_local_instance_from_a_chat_only_says_it_cannot(app, db_session):
    """The shared function flashes the refusal itself, so the route must not add "Instance blocked." to it."""
    instance, alice, bob, carol = _seed()
    assert instance.id == 1
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    client.post(f'/chat/{instance.id}/block_instance', data={'csrf_token': token})

    with client.session_transaction() as sess:
        flashed = [message for _, message in sess.get('_flashes', [])]
    assert flashed == ['You cannot block the local instance.']
    assert InstanceBlock.query.count() == 0


def test_blocking_an_instance_without_htmx_redirects_to_chat(app, db_session):
    instance, alice, bob, carol = _seed()
    remote = make_instance('remote.example', software='lemmy')
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{remote.id}/block_instance',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat'


def _report_post(app, client, conversation_id, **overrides):
    data = {'reasons': ['7'], 'description': 'they will not stop',
            'submit': 'Report'}
    data.update(overrides)
    data['csrf_token'] = csrf(app, client)
    with patch('app.chat.routes.render_template', return_value='rendered'):
        return client.post(f'/chat/{conversation_id}/report', data=data)


def test_the_report_form_arrives_with_the_remote_box_ticked(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}/report')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/report.html'
    assert render.call_args.kwargs['form'].report_remote.data is True
    assert render.call_args.kwargs['conversation'].id == conversation.id


def test_reporting_a_conversation_writes_the_report_and_notifies_every_admin(app, db_session):
    """Two admins, so each one's own counter is seen to rise."""
    from app.constants import REPORT_TYPE_MESSAGE
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    dave = make_user(instance, 'dave', local=True)
    _make_admin(dave)
    client = app.test_client()
    login(client, alice)

    response = _report_post(app, client, conversation.id)

    assert response.status_code == 302
    assert response.headers['Location'] == f'/chat/{conversation.id}'
    report = Report.query.one()
    assert report.reporter_id == alice.id
    assert report.suspect_conversation_id == conversation.id
    assert report.type == REPORT_TYPE_MESSAGE
    assert report.reasons == 'Spam'
    assert report.description == 'they will not stop'
    assert report.targets == {'gen': '0', 'suspect_conversation_id': conversation.id,
                              'reporter_id': alice.id, 'report_id': report.id}
    db.session.expire_all()
    notified = Notification.query.filter_by(subtype='chat_conversation_reported').all()
    # user 1 is an admin by id alone, so the throwaway from _seed is notified too
    assert sorted(n.user_id for n in notified) == sorted([1, carol.id, dave.id])
    assert all(n.url == '/admin/reports' and n.author_id == alice.id for n in notified)
    assert db.session.get(User, carol.id).unread_notifications == 1
    assert db.session.get(User, dave.id).unread_notifications == 1


def test_reporting_joins_the_reasons_in_the_order_they_were_submitted(app, db_session):
    """Submitted backwards, because in the form's own order either loop order would pass."""
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    _report_post(app, client, conversation.id, reasons=['14', '2'])

    assert Report.query.one().reasons == 'Other, Harassment'


def test_a_report_that_fails_validation_writes_nothing(app, db_session):
    """The description is longer than the form allows."""
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    data = {'reasons': ['7'], 'description': 'x' * 300, 'submit': 'Report',
            'csrf_token': csrf(app, client)}
    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.post(f'/chat/{conversation.id}/report', data=data)

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/report.html'
    assert Report.query.count() == 0
    # only a GET ticks the box
    assert render.call_args.kwargs['form'].report_remote.data is False


def _remote_conversation(alice):
    """alice talking to a member of peer.example, who has sent two messages with ap_ids and had one local answer from
    her, without one.
    """
    peer = make_instance('peer.example')
    peer.inbox = 'https://peer.example/inbox'
    remote = make_user(peer, 'remotebob')
    conversation = make_conversation(alice, remote)
    for number in (1, 2):
        db.session.add(ChatMessage(sender_id=remote.id, recipient_id=alice.id, conversation_id=conversation.id,
                                   body=f'message {number}', ap_id=f'https://peer.example/m/{number}'))
    db.session.add(ChatMessage(sender_id=alice.id, recipient_id=remote.id, conversation_id=conversation.id,
                               body='stop it'))
    db.session.commit()
    return peer, remote, conversation


def test_ticking_the_remote_box_flags_the_messages_to_the_reported_members_instance(app, db_session):
    """The Flag's object is the reported account's actor and then its messages, the shape Mastodon and Lemmy read. The
    local report is still written.
    """
    from app.models import Report
    instance, alice, bob, carol = _seed()
    peer, remote, conversation = _remote_conversation(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.shared.tasks.flags.send_post_request') as send:
        _report_post(app, client, conversation.id, report_remote='y')

    assert Report.query.count() == 1
    assert send.call_count == 1
    inbox, flag = send.call_args.args[0], send.call_args.args[1]
    assert inbox == 'https://peer.example/inbox'
    assert flag['type'] == 'Flag'
    assert flag['actor'] == alice.public_url()
    assert flag['object'][0] == remote.ap_profile_id
    assert sorted(flag['object'][1:]) == ['https://peer.example/m/1', 'https://peer.example/m/2']
    assert flag['to'] == [remote.public_url()]
    assert flag['summary'] == 'Spam - they will not stop'
    assert flag['id'].startswith('https://test.piefed.local/activities/flag/')


def test_leaving_the_remote_box_unticked_sends_nothing(app, db_session):
    from app.models import Report
    instance, alice, bob, carol = _seed()
    peer, remote, conversation = _remote_conversation(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.shared.tasks.flags.send_post_request') as send:
        _report_post(app, client, conversation.id)

    assert Report.query.count() == 1
    assert send.call_count == 0


def test_a_local_member_is_not_flagged_anywhere(app, db_session):
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    with patch('app.shared.tasks.flags.send_post_request') as send:
        _report_post(app, client, conversation.id, report_remote='y')

    assert Report.query.count() == 1
    assert send.call_count == 0


def test_a_report_names_the_reported_members_instance_as_its_source(app, db_session):
    from app.models import Report
    instance, alice, bob, carol = _seed()
    peer = make_instance('peer.example')
    remote = make_user(peer, 'remotebob')
    conversation = make_conversation(alice, remote)
    client = app.test_client()
    login(client, alice)

    _report_post(app, client, conversation.id)

    assert Report.query.one().source_instance_id == peer.id


def test_a_report_tolerates_a_reported_member_with_no_instance(app, db_session):
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    bob.instance_id = None
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    _report_post(app, client, conversation.id)

    assert Report.query.one().source_instance_id is None


def test_an_admin_may_report_a_conversation_they_are_not_in(app, db_session):
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    response = _report_post(app, client, conversation.id)

    assert response.status_code == 302
    assert Report.query.one().reporter_id == carol.id


def test_reporting_an_unknown_conversation_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get('/chat/999/report')

    assert response.status_code == 404


def _joined(conversation, user):
    """The member's `joined` flag, or None when they have no row."""
    row = db.session.execute(db.text(
        "SELECT joined FROM conversation_member WHERE user_id = :person_id "
        "AND conversation_id = :conversation_id"),
        {"person_id": user.id, "conversation_id": conversation.id}).first()
    return row[0] if row else None


def test_the_options_page_is_a_404_for_an_unknown_conversation(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get('/chat/999/options')

    assert response.status_code == 404


def test_an_admin_may_open_the_options_of_a_conversation_they_are_not_in(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{conversation.id}/options')

    assert response.status_code == 200
    assert render.call_args.args[0] == 'chat/chat_options.html'


def test_deleting_a_conversation_takes_its_messages_and_its_reports(app, db_session):
    """The messages go with the cascade; the route deletes the reports itself."""
    from app.constants import REPORT_TYPE_MESSAGE
    from app.models import Report
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _message(conversation, bob, alice, 'inside')
    report = Report(reasons='Spam', type=REPORT_TYPE_MESSAGE, reporter_id=alice.id,
                    suspect_conversation_id=conversation.id, source_instance_id=1)
    db.session.add(report)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    response = client.post(f'/chat/{conversation.id}/delete',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert response.headers['Location'] == '/chat'
    assert Conversation.query.count() == 0
    assert ChatMessage.query.count() == 0
    assert Report.query.count() == 0


def test_an_admin_may_delete_a_conversation_they_are_not_in(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    client = app.test_client()
    login(client, carol)

    response = client.post(f'/chat/{conversation.id}/delete',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert Conversation.query.count() == 0


def test_a_stranger_deleting_a_conversation_is_refused(app, db_session):
    """A 403 rather than the member's redirect, so the answer shows that nothing was deleted."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)

    response = client.post(f'/chat/{conversation.id}/delete',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 403
    assert Conversation.query.count() == 1


def test_deleting_an_unknown_conversation_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    response = client.post('/chat/999/delete', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 404


def test_leaving_a_conversation_flips_only_the_leavers_row(app, db_session):
    """The conversation stays because bob is local and still joined."""
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, alice)

    response = client.post(f'/chat/{conversation.id}/leave',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert _joined(conversation, alice) is False
    assert _joined(conversation, bob) is True
    assert Conversation.query.count() == 1


def test_the_last_local_member_leaving_deletes_the_conversation(app, db_session):
    """The other party is remote, and only a joined local member keeps a conversation."""
    instance, alice, bob, carol = _seed()
    remote_instance = make_instance('remote.example', software='lemmy')
    remote = make_user(remote_instance, 'remote', local=False)
    conversation = make_conversation(alice, remote)
    client = app.test_client()
    login(client, alice)

    response = client.post(f'/chat/{conversation.id}/leave',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert Conversation.query.count() == 0


def test_a_stranger_leaving_a_conversation_changes_nothing(app, db_session):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)

    response = client.post(f'/chat/{conversation.id}/leave',
                           data={'csrf_token': csrf(app, client)})

    assert response.status_code == 302
    assert _joined(conversation, alice) is True
    assert _joined(conversation, bob) is True
    assert Conversation.query.count() == 1


def test_leaving_an_unknown_conversation_is_a_404(app, db_session):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    response = client.post('/chat/999/leave', data={'csrf_token': csrf(app, client)})

    assert response.status_code == 404


def test_an_active_ban_hides_the_most_recent_log_entry(app, db_session):
    """With an active ban the newest entry is that ban, not a past one."""
    from app.models import CommunityBan
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _moderator(alice, community)
    older = _mod_log(community, bob, action='ban_user', actor=alice)
    newer = _mod_log(community, bob, action='unban_user', actor=alice)
    older.created_at = utcnow() - timedelta(days=2)
    newer.created_at = utcnow()
    db.session.add(CommunityBan(user_id=bob.id, community_id=community.id,
                                banned_by=alice.id))
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['active_ban'] is not None
    assert [entry.id for entry in render.call_args.kwargs['past_bans'].all()] == [older.id]


def test_without_an_active_ban_every_log_entry_is_shown(app, db_session):
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _moderator(alice, community)
    banned = _mod_log(community, bob, action='ban_user', actor=alice)
    unbanned = _mod_log(community, bob, action='unban_user', actor=alice)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert response.status_code == 200
    assert render.call_args.kwargs['active_ban'] is None
    assert sorted(entry.id for entry in render.call_args.kwargs['past_bans'].all()) == \
        sorted([banned.id, unbanned.id])


def test_the_ban_view_ignores_log_entries_of_other_actions(app, db_session):
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _moderator(alice, community)
    banned = _mod_log(community, bob, action='ban_user', actor=alice)
    _mod_log(community, bob, action='delete_post', actor=alice)
    db.session.commit()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        client.get(f'/chat/ban_from_mod/{bob.id}/{community.id}')

    assert [entry.id for entry in render.call_args.kwargs['past_bans'].all()] == [banned.id]


def test_the_ban_view_is_a_404_for_an_unknown_community(app, db_session):
    instance, alice, bob, carol = _seed()
    _make_admin(alice)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/ban_from_mod/{bob.id}/999')

    assert response.status_code == 404


def test_the_ban_view_is_a_404_for_an_unknown_user(app, db_session):
    instance, alice, bob, carol = _seed()
    community = make_community('testcomm')
    _moderator(alice, community)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered'):
        response = client.get(f'/chat/ban_from_mod/999/{community.id}')

    assert response.status_code == 404


@pytest.mark.parametrize('path, template', [
    ('denied', 'chat/denied.html'),
    ('blocked', 'chat/blocked.html'),
    ('empty', 'chat/empty.html'),
])
def test_the_template_stubs_render(app, db_session, path, template):
    instance, alice, bob, carol = _seed()
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        response = client.get(f'/chat/{path}')

    assert response.status_code == 200
    assert render.call_args.args[0] == template


def test_the_report_loops_already_notified_set_can_never_be_true(app, db_session):
    """Three admins get exactly one notification each. The set in the name is gone; the recipients come from a query
    that lists each user once.
    """
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    _make_admin(carol)
    dave = make_user(instance, 'dave', local=True)
    _make_admin(dave)
    client = app.test_client()
    login(client, alice)

    _report_post(app, client, conversation.id)

    from app.models import Site
    with app.test_request_context():
        admin_ids = sorted(admin.id for admin in Site.admins())
    notified = Notification.query.filter_by(subtype='chat_conversation_reported').all()
    assert len(admin_ids) == len(set(admin_ids)) == 3
    assert sorted(n.user_id for n in notified) == admin_ids


def _request_for(alice, carol):
    """carol messages alice, who does not follow her: a message request of alice's."""
    conversation = membership.start_conversation(carol, alice)
    _message(conversation, carol, alice, 'hello from carol')
    return conversation


def test_requests_are_told_apart_from_the_other_conversations(app, db_session):
    instance, alice, bob, carol = _seed()
    known = make_conversation(alice, bob)
    _message(known, bob, alice, 'hi alice')
    asking = _request_for(alice, carol)
    client = app.test_client()
    login(client, alice)

    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        client.get(f'/chat/{asking.id}')

    context = render.call_args.kwargs
    assert context['requests'] == {asking.id} and context['request_pending'] is True
    assert context['muted'] is False
    with patch('app.chat.routes.render_template', return_value='rendered') as render:
        client.get(f'/chat/{known.id}')
    assert render.call_args.kwargs['request_pending'] is False


def test_the_page_lists_requests_under_their_own_heading_with_accept(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)  # the page's reply form renders its csrf_token
    instance, alice, bob, carol = _seed()
    asking = _request_for(alice, carol)
    client = app.test_client()
    login(client, alice)

    page = client.get(f'/chat/{asking.id}').get_data(as_text=True)

    assert 'Requests' in page and f'/chat/{asking.id}/accept' in page
    assert 'is not someone you follow' in page


def test_accepting_a_request_makes_it_an_ordinary_conversation(app, db_session):
    instance, alice, bob, carol = _seed()
    asking = _request_for(alice, carol)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{asking.id}/accept', data={'csrf_token': token})

    assert response.status_code == 302 and response.headers['Location'] == f'/chat/{asking.id}'
    assert membership.member(asking.id, alice.id).state == membership.ACTIVE


@pytest.mark.parametrize('action,muted', [('mute', True), ('unmute', False)])
def test_a_conversation_is_muted_and_unmuted_from_its_options(app, db_session, action, muted):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    membership.update_member(conversation.id, alice.id, muted=not muted)
    client = app.test_client()
    login(client, alice)
    token = csrf(app, client)

    response = client.post(f'/chat/{conversation.id}/{action}', data={'csrf_token': token})

    assert response.status_code == 302
    assert membership.member(conversation.id, alice.id).muted is muted


@pytest.mark.parametrize('muted,offered', [(False, 'Mute conversation'), (True, 'Unmute conversation')])
def test_the_options_offer_mute_or_unmute(app, db_session, muted, offered):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    membership.update_member(conversation.id, alice.id, muted=muted)
    client = app.test_client()
    login(client, alice)

    assert offered in client.get(f'/chat/{conversation.id}/options').get_data(as_text=True)


@pytest.mark.parametrize('action', ['accept', 'mute', 'unmute'])
def test_only_a_member_changes_their_own_state(app, db_session, action):
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    client = app.test_client()
    login(client, carol)
    token = csrf(app, client)

    assert client.post(f'/chat/{conversation.id}/{action}', data={'csrf_token': token}).status_code == 404
    assert client.post(f'/chat/99999999/{action}', data={'csrf_token': token}).status_code == 404


@pytest.mark.parametrize('on_disk', [True, False])  # an upload through the APIs keeps only its address here
def test_the_page_shows_our_pictures_and_links_a_peer_s(app, db_session, monkeypatch, on_disk):
    """A peer's picture is a link, so no remote server learns who read the chat until the reader opens it."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page's reply form renders its csrf_token
    instance, alice, bob, carol = _seed()
    conversation = make_conversation(alice, bob)
    ours = make_file(file_path='app/static/media/posts/aa/ourpic.png' if on_disk else None,
                     source_url=f"{app.config['SERVER_URL']}/static/media/posts/aa/ourpic.png")
    ours.alt_text = 'our picture'
    theirs = File(source_url='https://peer.example/m/theirpic.jpg', alt_text='their picture')
    message = _message(conversation, bob, alice, 'pictures')
    attach_files(message, [ours, theirs])
    client = app.test_client()
    login(client, alice)

    page = client.get(f'/chat/{conversation.id}').get_data(as_text=True)

    assert '<img' in page and 'ourpic.png' in page and 'alt="our picture"' in page
    assert 'href="https://peer.example/m/theirpic.jpg"' in page and 'their picture' in page
    assert 'src="https://peer.example/m/theirpic.jpg"' not in page


@pytest.mark.parametrize('path,ours', [('/static/media/posts/aa/x.png', True), ('/u/someone/block', False),
                                       ('/static/media/posts/aa/x.png?next=/logout', False),
                                       ('/static/media/../../chat/1/leave', False)])
def test_only_our_media_storage_is_shown_as_ours(app, db_session, path, ours):
    picture = File(source_url=app.config['SERVER_URL'] + path)
    assert picture.stored_here() is ours
    assert File(source_url='https://peer.example/static/media/x.png').stored_here() is False
