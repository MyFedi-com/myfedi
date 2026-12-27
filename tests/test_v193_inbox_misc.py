"""Smaller inbox rules in app/activitypub/routes.py: only the content's own community may vouch for a Lock, Unlock or
Restore, only the account itself may send its Move, never by Announce, and a private message keeps its Markdown source
and its owner on an update.
"""
from datetime import timedelta

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, ChatMessage, Post, PostReply, utcnow
from tests.factories import inbox_activity, make_community, make_conversation, make_instance, make_post, \
    make_post_reply, make_site, make_user
from tests.test_account_migration import accounts, follows, move  # noqa: F401 (accounts: a fixture)
from tests.test_inbox_dispatch_chat import chat_activity, seed_chat_pair
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def last_log():
    return ActivityPubLog.query.order_by(ActivityPubLog.id.desc()).first()


@pytest.fixture
def two_communities(app, db_session, monkeypatch):
    """`announcer` (announcer.example) Announces; the content is in `home` (peer.example)."""
    from types import SimpleNamespace
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    announcer_instance = make_instance('announcer.example')
    make_user(announcer_instance, 'community_owner')
    announcer = make_community('loud', host='announcer.example')
    peer = make_instance('peer.example')
    home = make_community('home', host='peer.example')
    for community in (announcer, home):
        community.ap_fetched_at = utcnow()
    author = make_user(peer, 'author')
    mod = make_user(peer, 'moduser')
    mod.ap_fetched_at = utcnow()
    db.session.commit()
    post = make_post(home, author, ap_id='https://peer.example/post/1')
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://peer.example/comment/{reply.id}'
    reply.path = [0, reply.id]
    db.session.commit()
    return SimpleNamespace(announcer=announcer, home=home, post=post, reply=reply, mod=mod)


def announced(world, inner):
    """The inner id is on its actor's host, as Lemmy and Mbin send it. A Group vouches for no other shape."""
    inner = {'id': f'https://peer.example/activities/{inner["type"].lower()}/1', 'actor': world.mod.ap_profile_id,
             **inner}
    return inbox_activity(world.announcer, activity_type='Announce', object=inner)


def lock(world, target):
    return {'type': 'Lock', 'object': target.ap_id}


@pytest.mark.parametrize('which', ['post', 'reply'])
def test_an_announced_lock_from_another_community_is_refused(two_communities, which):
    target = two_communities.post if which == 'post' else two_communities.reply
    dispatch(announced(two_communities, lock(two_communities, target)))
    assert last_log().exception_message == 'Lock: Announced by a different community'
    db.session.expire_all()
    assert db.session.get(Post, two_communities.post.id).comments_enabled is not False
    assert db.session.get(PostReply, two_communities.reply.id).replies_enabled is not False


@pytest.mark.parametrize('which', ['post', 'reply'])
def test_an_announced_unlock_from_another_community_is_refused(two_communities, which):
    target = two_communities.post if which == 'post' else two_communities.reply
    two_communities.post.comments_enabled = False
    two_communities.reply.replies_enabled = False
    db.session.commit()
    undo = {'type': 'Undo', 'object': {'type': 'Lock', 'actor': two_communities.mod.ap_profile_id,
                                       'object': target.ap_id}}
    dispatch(announced(two_communities, undo))
    assert last_log().exception_message == 'Unlock: Announced by a different community'
    db.session.expire_all()
    assert db.session.get(Post, two_communities.post.id).comments_enabled is False
    assert db.session.get(PostReply, two_communities.reply.id).replies_enabled is False


def test_an_announced_restore_from_another_community_is_refused(two_communities, monkeypatch):
    calls = record_moderation(monkeypatch, 'restore_post_or_comment')
    two_communities.post.deleted = True
    db.session.commit()
    undo = {'type': 'Undo', 'object': {'type': 'Delete', 'actor': two_communities.mod.ap_profile_id,
                                       'object': two_communities.post.ap_id}}
    dispatch(announced(two_communities, undo))
    assert last_log().exception_message == 'Restore: Announced by a different community'
    assert calls['restore_post_or_comment'] == []


def test_an_announced_account_move_is_refused(two_communities, monkeypatch):
    calls = record_moderation(monkeypatch, 'process_account_move')
    inner = {'type': 'Move', 'object': two_communities.mod.ap_profile_id,
             'target': 'https://elsewhere.example/users/moduser'}
    dispatch(announced(two_communities, inner))
    assert last_log().exception_message == 'Announced account Move refused: only the account itself may send it'
    assert calls['process_account_move'] == []


def test_a_move_to_itself_or_to_nowhere_is_refused(app, accounts, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    old, new, fan = accounts
    dispatch(move(old, old.ap_profile_id))
    assert last_log().exception_message == 'Account Move target not found'
    activity = move(old, None)
    del activity['target']
    dispatch(activity)
    assert last_log().exception_message == 'Account Move target not found'
    assert follows(fan, old) is not None


def test_a_move_from_a_local_account_is_refused(app, accounts, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    old, new, fan = accounts
    activity_routes = activitypub_routes
    activity_routes.process_account_move(new, {'object': new.ap_profile_id, 'target': old.ap_profile_id},
                                         'https://x.example/activities/move/1', None)
    activity_routes.process_account_move(None, {}, 'https://x.example/activities/move/2', None)
    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert [log.exception_message for log in logs] == ['Account Move from a local or unknown actor refused'] * 2


def test_a_remote_targets_single_alias_is_read_as_a_list(app, accounts, monkeypatch):  # noqa: F811
    """A remote actor document may give `alsoKnownAs` as one string instead of a list."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    old, new, fan = accounts
    target = make_user(old.instance, 'wakko_two')
    target.ap_fetched_at = utcnow()
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'remote_object_to_json',
                        lambda url, **kwargs: {'alsoKnownAs': old.ap_profile_id} if url == target.ap_profile_id
                        else None)
    dispatch(move(old, target.ap_profile_id))
    assert last_log().result == 'success', last_log().exception_message
    assert follows(fan, target) is not None


@pytest.fixture
def chat(app, db_session, monkeypatch):
    """A remote sender and a local recipient who may exchange messages, with the live events replaced."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, recipient = seed_chat_pair()
    sender.created = utcnow() - timedelta(days=2)
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')
    return sender, recipient


def stored_message():
    db.session.expire_all()
    return ChatMessage.query.one()


def test_a_new_message_keeps_its_markdown_source(chat):
    sender, recipient = chat
    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='<p><strong>hi</strong></p>',
                           source={'content': '**hi**', 'mediaType': 'text/markdown'}, id='https://peer.example/pm/1'))
    message = stored_message()
    assert message.body == '**hi**'
    assert '<strong>hi</strong>' in message.body_html


@pytest.mark.parametrize('source', [{'content': 7}, 'not a dict', {'content': ''}])
def test_a_source_that_is_no_markdown_string_is_ignored(chat, source):
    sender, recipient = chat
    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='<p>plain</p>', source=source,
                           id='https://peer.example/pm/1'))
    message = stored_message()
    assert message.body_html == '<p>plain</p>' and 'plain' in message.body


def test_an_update_takes_the_new_markdown_source(chat):
    sender, recipient = chat
    conversation = make_conversation(sender, recipient)
    db.session.add(ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id,
                               body='old', body_html='<p>old</p>', ap_id='https://peer.example/pm/1', read=True))
    db.session.commit()
    dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='<p><em>new</em></p>',
                           source={'content': '*new*'}, id='https://peer.example/pm/1'))
    message = stored_message()
    assert message.body == '*new*' and '<em>new</em>' in message.body_html
    assert message.read is False


def test_an_update_of_someone_elses_message_is_refused(chat):
    sender, recipient = chat
    impostor = make_user(sender.instance, 'impostor')
    impostor.created = utcnow() - timedelta(days=2)
    impostor.ap_fetched_at = utcnow()
    db.session.commit()
    conversation = make_conversation(sender, recipient)
    db.session.add(ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id,
                               body='mine', body_html='<p>mine</p>', ap_id='https://peer.example/pm/1'))
    db.session.commit()
    dispatch(chat_activity(impostor, to=recipient.ap_profile_id, content='<p>hijacked</p>',
                           id='https://peer.example/pm/1'))
    assert last_log().exception_message == 'Message belongs to a different sender or recipient'
    message = stored_message()
    assert message.body == 'mine' and message.sender_id == sender.id
