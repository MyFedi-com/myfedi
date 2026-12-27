"""Moderation activities about a followers-only object are not federated to a local community's followers.

They never received the object, so its Delete, Undo(Delete), Lock, Undo(Lock), Add and Remove (sticky) must not reach
them. test_visibility_relays.py covers the same rule for activities we receive. A public or unlisted object is still
federated: Announced to each following instance for a local community, or sent to the inbox of a remote one.
"""
from unittest.mock import patch

import pytest

from app import db
from app.community.util import (
    delete_post_from_community_task,
    delete_post_reply_from_community_task,
)
from app.models import ActivityBatch
from app.shared.tasks import adds, deletes, likes, locks, removes
from tests.factories import (
    make_community_member,
    make_follow,
    make_instance,
    make_user,
    make_visibility_world,
)
from tests.test_visibility_moderation import web

# (name, task, kind of object it acts on)
TASKS = [
    ('lock_post', locks.lock_post, 'post'),
    ('unlock_post', locks.unlock_post, 'post'),
    ('lock_post_reply', locks.lock_post_reply, 'reply'),
    ('unlock_post_reply', locks.unlock_post_reply, 'reply'),
    ('sticky_post', adds.sticky_post, 'post'),
    ('unsticky_post', removes.unsticky_post, 'post'),
    ('delete_post', deletes.delete_post, 'post'),
    ('restore_post', deletes.restore_post, 'post'),
    ('delete_reply', deletes.delete_reply, 'reply'),
    ('restore_reply', deletes.restore_reply, 'reply'),
]
MODULES = ('app.shared.tasks.locks', 'app.shared.tasks.adds', 'app.shared.tasks.removes', 'app.shared.tasks.deletes')


class Sent(list):
    """Records the inbox of each send_post_request."""

    def __call__(self, inbox, *args, **kwargs):
        self.append(inbox)


@pytest.fixture
def sent(monkeypatch):
    recorder = Sent()
    for module in MODULES:
        monkeypatch.setattr(f'{module}.send_post_request', recorder)
    return recorder


def follow_the_community(w):
    """A remote instance with a member in the community, as following_instances() returns. It is a group server, which
    takes the community's Announce of whatever happens in it; a microblog server gets only what it can act on
    (tests/test_ap_contract_mastodon_sent.py).
    """
    instance = make_instance('f.example', software='lemmy')
    instance.inbox = 'https://f.example/inbox'
    make_community_member(make_user(instance, 'follower_of_community'), w.community)
    db.session.commit()


def make_remote(w):
    """Make the community one of a remote instance."""
    home = make_instance('c.example')
    w.community.ap_id = 'c1@c.example'
    w.community.ap_profile_id = 'https://c.example/c/c1'
    w.community.ap_public_url = 'https://c.example/c/c1'
    w.community.ap_inbox_url = 'https://c.example/c/c1/inbox'
    w.community.ap_domain = 'c.example'
    w.community.instance_id = home.id
    db.session.commit()


def scene(db_session, remote):
    """The visibility world, its community remote or local with a remote follower."""
    w = make_visibility_world()
    w.community.local_only = False
    if remote:
        make_remote(w)
    else:
        follow_the_community(w)
    return w


def target_of(w, kind, open_):
    """The id of an open or a followers-only object of `kind`."""
    if kind == 'post':
        return (w.public_post if open_ else w.post).id
    return (w.public_child if open_ else w.reply).id


@pytest.mark.parametrize('remote', [False, True], ids=['local-community', 'remote-community'])
@pytest.mark.parametrize('name, task, kind', TASKS, ids=[t[0] for t in TASKS])
def test_an_open_object_is_federated(db_session, sent, name, task, kind, remote):
    w = scene(db_session, remote)
    task(None, w.stranger.id, target_of(w, kind, open_=True))
    assert sent, name


@pytest.mark.parametrize('remote', [False, True], ids=['local-community', 'remote-community'])
@pytest.mark.parametrize('name, task, kind', TASKS, ids=[t[0] for t in TASKS])
def test_a_followers_only_object_is_not_federated(db_session, sent, name, task, kind, remote):
    """A remote community is the object's home and already holds it, so its own inbox is still sent the activity. Only
    a local community's fan-out to its followers is skipped.
    """
    w = scene(db_session, remote)
    task(None, w.stranger.id, target_of(w, kind, open_=False))
    assert sent == (['https://c.example/c/c1/inbox'] if remote else []), name


WHO_HEARS = [(False, 'public', True), (False, 'unlisted', True), (False, 'followers', False),
             (True, 'public', True), (True, 'unlisted', True), (True, 'followers', True)]
WHO_HEARS_IDS = [f"{'remote' if r else 'local'}-community-{v}" for r, v, _ in WHO_HEARS]


@pytest.mark.parametrize('remote, visibility, federated', WHO_HEARS, ids=WHO_HEARS_IDS)
def test_the_author_deleting_their_own_post_or_reply(db_session, remote, visibility, federated):
    w = scene(db_session, remote)
    w.post.visibility = w.reply.visibility = visibility
    w.post.user_id = w.reply.user_id = w.stranger.id
    db.session.commit()
    with patch('app.community.util.send_post_request') as direct, \
            patch('app.community.util.send_to_remote_instance') as announce:
        delete_post_from_community_task(w.post.id, w.stranger.id)
        delete_post_reply_from_community_task(w.reply.id, w.stranger.id)
    assert bool(direct.call_count + announce.call_count) is federated
    if remote:
        assert announce.call_count == 0


@pytest.mark.parametrize('remote, visibility, federated', WHO_HEARS, ids=WHO_HEARS_IDS)
def test_a_web_reply_restore(app, visibility_moderation_world, remote, visibility, federated):
    w = visibility_moderation_world
    w.community.local_only = False
    if remote:
        make_remote(w)
    else:
        follow_the_community(w)
    reply = w.reply
    reply.visibility = visibility
    reply.deleted, reply.deleted_by = True, reply.user_id
    reply.user_id = w.admin.id  # the admin restores their own deletion, so no moderator permission is in question
    reply.deleted_by = w.admin.id
    db.session.commit()
    with patch('app.post.routes.send_post_request') as direct, patch('app.post.routes.send_to_remote_instance') as announce:
        response = web(app, w.admin, f'/post/{w.public_post.id}/comment/{reply.id}/restore', {})
    assert response.status_code in (200, 302)
    db.session.expire_all()
    assert reply.deleted is False
    assert bool(direct.call_count + announce.call_count) is federated


# A vote is an activity about its object too, so a local community's Announce of it, or the ActivityBatch row that a
# PieFed instance gets, is skipped as well.
VOTES = [
    ('like', None, 'upvote', None),
    ('dislike', None, 'downvote', None),
    ('undo', 'Like', 'upvote', None),
    ('emoji', None, 'upvote', 'x'),
]


@pytest.mark.parametrize('software', ['mastodon', 'piefed'])
@pytest.mark.parametrize('kind', ['post', 'reply'])
@pytest.mark.parametrize('open_', [True, False], ids=['open', 'followers-only'])
@pytest.mark.parametrize('name, undo, direction, emoji', VOTES, ids=[v[0] for v in VOTES])
def test_a_vote_in_a_local_community_is_announced_only_for_an_open_object(
        db_session, monkeypatch, name, undo, direction, emoji, open_, kind, software):
    w = scene(db_session, remote=False)
    for instance in w.community.following_instances():
        instance.software = software
    db.session.commit()
    recorder = Sent()
    monkeypatch.setattr('app.shared.tasks.likes.send_post_request', recorder)
    task = likes.vote_for_post if kind == 'post' else likes.vote_for_reply
    task(None, w.stranger.id, target_of(w, kind, open_), undo, direction, emoji=emoji)
    announced = bool(recorder) or ActivityBatch.query.count() > 0
    assert announced is open_, name


@pytest.mark.parametrize('open_', [True, False], ids=['open', 'followers-only'])
def test_a_vote_in_a_remote_community_still_goes_to_its_inbox(db_session, monkeypatch, open_):
    """The remote community is the object's home and already holds it."""
    w = scene(db_session, remote=True)
    recorder = Sent()
    monkeypatch.setattr('app.shared.tasks.likes.send_post_request', recorder)
    likes.vote_for_post(None, w.stranger.id, target_of(w, 'post', open_), None, 'upvote')
    assert recorder == ['https://c.example/c/c1/inbox']


@pytest.mark.parametrize('remote', [False, True], ids=['local-community', 'remote-community'])
def test_the_author_deleting_a_followers_only_post_still_tells_their_own_followers(db_session, sent, remote):
    """Only the community fan-out is skipped, not delete_object's send to the author's followers, who are the audience
    the post was delivered to. The Delete does not go to a remote community either: send_post never sent it a local
    author's followers-only post.
    """
    w = scene(db_session, remote)
    home = make_instance('g.example')
    home.inbox = 'https://g.example/inbox'
    make_follow(w.stranger, make_user(home, 'reader'), is_inward=True)
    w.post.user_id = w.stranger.id
    db.session.commit()

    deletes.delete_post(None, w.stranger.id, w.post.id)

    assert sent == ['https://g.example/inbox']
