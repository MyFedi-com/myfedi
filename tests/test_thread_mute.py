"""Ruling R4 (2026-11-30): a person mutes one post's thread (Mastodon's conversation mute). Every path that notifies of a
reply in the thread asks it, and each is tested here: a top-level reply to a post one follows
(top_level_comment_on_followed_post), a reply to a comment one follows (new_reply_on_followed_comment), a mention in a
reply that arrives (create_post_reply), in one edited (update_post_reply_from_activity) and in one made here
(send_reply). Served by Mastodon's statuses/:id/mute and unmute (and Status `muted`), Lemmy v4's post/notifications
`mute` (and PostActions `notifications`), and the web's toggle beside the replies bell."""
import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from app import db
from app.activitypub.util import update_post_reply_from_activity
from app.shared.post_notices import notify_about_post_reply
from app.constants import NOTIF_POST, NOTIF_REPLY
from app.mastodon import ids
from app.models import Notification, NotificationSubscription, Post, ThreadMute, User
from app.oauth_server import tokens
from app.shared.post import mute_thread
from tests import test_ap_create_reply as create_reply
from tests import test_ap_update_pair as update_pair
from tests import test_shared_tasks_send_reply as send_reply_tests
from tests.factories import make_community, make_post, make_post_reply, make_user
from tests.schema_history import load_revision
from tests.v193_helpers import csrf, logged_in

redis_lock_only_double = update_pair.redis_lock_only_double


def _notified(user_id: int, subtype: str) -> int:
    return Notification.query.filter_by(user_id=user_id, subtype=subtype).count()


# the notification paths ------------------------------------------------------------------------------------------------

@pytest.fixture
def thread(app, api_baseline, redis_lock_only_double):
    author, follower, replier = (make_user(None, name, local=True) for name in ('tmauthor', 'tmfollower', 'tmreplier'))
    post = make_post(make_community('threadmute'), author, ap_id='https://test.piefed.local/post/tm1')
    comment = make_post_reply(post, follower, body='a comment')
    comment.path, comment.depth = [0, comment.id], 0
    db.session.add_all([NotificationSubscription(user_id=follower.id, entity_id=post.id, type=NOTIF_POST),
                        NotificationSubscription(user_id=follower.id, entity_id=comment.id, type=NOTIF_REPLY)])
    db.session.commit()
    return SimpleNamespace(author=author, follower=follower, replier=replier, post=post, comment=comment)


@pytest.mark.parametrize('muted', [False, True])
def test_a_top_level_reply_to_a_followed_post(thread, muted):
    if muted:
        mute_thread(thread.follower.id, thread.post, True)
    reply = make_post_reply(thread.post, thread.replier, body='top level')
    notify_about_post_reply(None, reply)
    assert _notified(thread.follower.id, 'top_level_comment_on_followed_post') == (0 if muted else 1)


@pytest.mark.parametrize('muted', [False, True])
def test_a_reply_to_a_followed_comment(thread, muted):
    if muted:
        mute_thread(thread.follower.id, thread.post, True)
    reply = make_post_reply(thread.post, thread.replier, body='nested')
    reply.parent_id = thread.comment.id
    db.session.commit()
    notify_about_post_reply(thread.comment, reply)
    assert _notified(thread.follower.id, 'new_reply_on_followed_comment') == (0 if muted else 1)


def test_another_threads_mute_changes_nothing(thread):
    other = make_post(thread.post.community, thread.author, ap_id='https://test.piefed.local/post/tm2')
    mute_thread(thread.follower.id, other, True)
    notify_about_post_reply(None, make_post_reply(thread.post, thread.replier, body='top level'))
    assert _notified(thread.follower.id, 'top_level_comment_on_followed_post') == 1


@pytest.mark.parametrize('muted', [False, True])
def test_a_mention_in_a_reply_that_arrives(app, db_session, redis_lock_only_double, muted):
    community, post, replier = create_reply._seed_scenario()
    recipient = make_user(None, 'tmmentioned', local=True)
    recipient.ap_profile_id = 'https://test.piefed.local/u/tmmentioned'
    db.session.commit()
    if muted:
        mute_thread(recipient.id, post, True)
    document = create_reply._reply_doc(content='hello', tag=[{'type': 'Mention', 'href': recipient.ap_profile_id}])
    assert create_reply._create(community, post, replier, document=document) is not None
    assert _notified(recipient.id, 'comment_mention') == (0 if muted else 1)


@pytest.mark.parametrize('muted', [False, True])
def test_a_mention_in_a_reply_edited(app, db_session, redis_lock_only_double, muted):
    reply = update_pair._seed_reply()
    recipient = update_pair._seed_local_recipient()
    if muted:
        mute_thread(recipient.id, reply.post, True)
    update_post_reply_from_activity(reply, update_pair._update(content='hello', tag=[update_pair._mention()]))
    assert _notified(recipient.id, 'comment_mention') == (0 if muted else 1)


@pytest.mark.parametrize('muted', [False, True])
def test_a_mention_in_a_reply_made_here(db_session, muted):
    seeded = send_reply_tests._seed(body='hello @tmlocal@test.piefed.local')
    mentioned = make_user(seeded.instance, 'tmlocal', local=True)
    if muted:
        mute_thread(mentioned.id, seeded.post, True)
    send_reply_tests._send(seeded)
    assert _notified(mentioned.id, 'comment_mention') == (0 if muted else 1)


def test_muting_twice_and_unmuting_twice_change_nothing(thread):
    for _ in range(2):
        mute_thread(thread.follower.id, thread.post, True)
    assert ThreadMute.query.filter_by(user_id=thread.follower.id).count() == 1
    assert thread.post.thread_muted_by(thread.follower.id) is True
    for _ in range(2):
        mute_thread(thread.follower.id, thread.post, False)
    assert ThreadMute.query.count() == 0


# Mastodon ---------------------------------------------------------------------------------------------------------------

@pytest.fixture
def masto(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'tmmasto', local=True)
    post = make_post(make_community('tmmasto'), me, ap_id='https://test.piefed.local/post/tmm')
    reply = make_post_reply(post, me, body='in the thread')
    reply.path, reply.depth = [0, reply.id], 0
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return SimpleNamespace(me=me, post=post, reply=reply, client=app.test_client(), app=registered,
                           headers={'Authorization': f'Bearer {access}'})


def test_mastodon_mutes_the_thread_of_a_reply_and_says_so(masto):
    reply_id, post_id = ids.status_id(masto.reply), ids.status_id(masto.post)
    muted = masto.client.post(f'/api/v1/statuses/{reply_id}/mute', headers=masto.headers)
    assert muted.status_code == 200, muted.get_data(as_text=True)
    assert muted.get_json()['muted'] is True
    assert ThreadMute.muted(masto.me.id, masto.post.id)
    assert masto.client.get(f'/api/v1/statuses/{post_id}', headers=masto.headers).get_json()['muted'] is True
    unmuted = masto.client.post(f'/api/v1/statuses/{post_id}/unmute', headers=masto.headers)
    assert unmuted.get_json()['muted'] is False and not ThreadMute.muted(masto.me.id, masto.post.id)


def test_mastodon_refuses_a_status_nobody_holds_and_a_token_without_the_scope(masto):
    assert masto.client.post('/api/v1/statuses/99999999/mute', headers=masto.headers).status_code == 404
    assert masto.client.post('/api/v1/statuses/99999999/unmute', headers=masto.headers).status_code == 404
    reader, _refresh = tokens.issue_token(masto.app, masto.me, 'read')
    response = masto.client.post(f'/api/v1/statuses/{ids.status_id(masto.post)}/mute',
                                 headers={'Authorization': f'Bearer {reader}'})
    assert response.status_code == 403


# Lemmy v4 ---------------------------------------------------------------------------------------------------------------

def test_lemmy_v4s_mute_mode_mutes_and_the_other_modes_lift_it(masto, monkeypatch, app):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    headers = {'Authorization': f'Bearer {masto.me.encode_jwt_token()}'}

    def notifications(mode):
        return masto.client.put('/api/v4/post/notifications', json={'post_id': masto.post.id, 'mode': mode},
                                headers=headers)

    assert notifications('mute').status_code == 200 and ThreadMute.muted(masto.me.id, masto.post.id)
    view = masto.client.get(f'/api/v4/post?id={masto.post.id}', headers=headers).get_json()
    assert view['post_view']['post_actions']['notifications'] == 'mute'
    # the author is subscribed to their own post, so replies_and_mentions changes the subscription as well
    assert notifications('all_comments').status_code == 200 and not ThreadMute.muted(masto.me.id, masto.post.id)
    assert notifications('mute').status_code == 200
    assert notifications('replies_and_mentions').status_code == 200
    assert not ThreadMute.muted(masto.me.id, masto.post.id)
    assert notifications('all_comments').status_code == 200
    assert notifications('all_comments').status_code == 400   # as before: already so, and nothing muted
    assert notifications('replies_and_mentions').status_code == 200
    assert notifications('mute').status_code == 200
    # unsubscribed already: the subscription refuses, but lifting the mute was the change asked
    assert notifications('replies_and_mentions').status_code == 200 and not ThreadMute.muted(masto.me.id, masto.post.id)
    assert notifications('loud').status_code == 400
    assert masto.client.put('/api/v4/post/notifications', json={'post_id': 99999999, 'mode': 'mute'},
                            headers=headers).status_code in (400, 404)


# the web ---------------------------------------------------------------------------------------------------------------

def test_the_web_toggle_mutes_and_unmutes(app, site, masto, monkeypatch):
    client = logged_in(app, masto.me)
    with monkeypatch.context() as patched:
        patched.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the post page renders form.csrf_token
        page = client.get(f'/post/{masto.post.id}').get_data(as_text=True)
    assert f'/post/{masto.post.id}/mute' in page and 'Mute thread' in page
    swapped = client.post(f'/post/{masto.post.id}/mute', data={'csrf_token': csrf(app, client)},
                          headers={'HX-Request': 'true'})
    assert swapped.status_code == 200 and 'Unmute thread' in swapped.get_data(as_text=True)
    assert ThreadMute.muted(masto.me.id, masto.post.id)
    back = client.post(f'/post/{masto.post.id}/mute', data={'csrf_token': csrf(app, client)})
    assert back.status_code == 302 and not ThreadMute.muted(masto.me.id, masto.post.id)


def test_the_web_toggle_refuses_a_post_one_cannot_see(app, site, masto):
    client = logged_in(app, masto.me)
    assert client.post('/post/99999999/mute', data={'csrf_token': csrf(app, client)}).status_code == 404
    other = make_user(None, 'tmother', local=True)
    db.session.commit()
    hidden = make_post(masto.post.community, other, ap_id='https://test.piefed.local/post/tmh')
    hidden.deleted = True
    db.session.commit()
    assert client.post(f'/post/{hidden.id}/mute', data={'csrf_token': csrf(app, client)}).status_code == 404
    with patch('app.post.routes.can_view', return_value=False):
        visible = make_post(masto.post.community, other, ap_id='https://test.piefed.local/post/tmv')
        assert client.post(f'/post/{visible.id}/mute', data={'csrf_token': csrf(app, client)}).status_code == 404
    assert ThreadMute.query.count() == 0


# the migration ---------------------------------------------------------------------------------------------------------

def test_the_migration_chains_from_the_head_and_reverses(app, api_baseline):
    migration = load_revision('bdd8ca197bc6_thread_mute.py')
    assert (migration.revision, migration.down_revision) == ('bdd8ca197bc6', 'c4a9e2f7b6d1')
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'thread_mute' not in inspect(connection).get_table_names()
            migration.upgrade()
            assert 'thread_mute' in inspect(connection).get_table_names()
            assert {index['name'] for index in inspect(connection).get_indexes('thread_mute')} == \
                {'ix_thread_mute_post_id'}
        connection.commit()
    user = make_user(None, 'tmmigrated', local=True)
    post = make_post(make_community('tmmigrated'), user, ap_id='https://test.piefed.local/post/tmmig')
    mute_thread(user.id, post, True)
    db.session.delete(db.session.get(Post, post.id))   # a purged post takes its mutes with it
    db.session.commit()
    assert ThreadMute.query.count() == 0 and db.session.get(User, user.id) is not None
    assert importlib.import_module('app.models').ThreadMute.__tablename__ == 'thread_mute'
