"""`delete_old_soft_deleted_content` hard-deletes soft-deleted posts a batch per commit, not a commit per post.

Each post was loaded, cleaned up, deleted and committed on its own, and its CDN URLs were flushed on their own too
(`delete_dependencies` without `cache_urls` queues one purge per post). A post whose image another post shares was
loaded every night only to be skipped. Now:

- the posts are deleted `POST_BATCH` to a commit, and the CDN is asked once a batch (D1350);
- each post is in a savepoint of its own: its files leave the disk before the commit, so one that fails rolls back
  alone and is logged, the rest of its batch is kept, the replies still have their turn, and the step then fails;
- the select leaves out a post whose image another post uses, so it is not loaded at all.

The task runs on its own connection (`get_task_session`): rows are committed before it runs and read again by id
after `db.session.expire_all()` (see tests/test_shared_tasks_maintenance_lifecycle.py).
"""
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from app import db
from app.models import Post, PostReply, utcnow
from app.shared.tasks import maintenance
from app.shared.tasks.maintenance import delete_old_soft_deleted_content
from tests.factories import make_community, make_file, make_instance, make_post, make_post_reply, make_user

OLD = timedelta(days=8)


@pytest.fixture
def world(db_session):
    instance = make_instance('peer.example')
    user = make_user(instance, 'reader', local=True)
    community = make_community()
    return user, community


def _deleted_post(community, user, n, image=None):
    post = make_post(community, user, f'https://peer.example/p/{n}')
    post.deleted = True
    post.deleted_by = 1
    post.reply_count = 0
    post.posted_at = utcnow() - OLD
    if image is not None:
        post.image_id = image.id
    db.session.commit()
    return post.id


def _exists(model, row_id):
    db.session.expire_all()
    return db.session.query(model).filter_by(id=row_id).first() is not None


@pytest.fixture
def commits(monkeypatch):
    """How many times the task's own session commits."""
    count = {'n': 0}
    real = maintenance.get_task_session

    def counting():
        session = real()
        commit = session.commit

        def counted():   # session.commit itself: after_commit also fires for each savepoint released
            count['n'] += 1
            commit()

        session.commit = counted
        return session

    monkeypatch.setattr(maintenance, 'get_task_session', counting)
    return count


@pytest.fixture
def loaded(monkeypatch):
    """The post ids `delete_dependencies` runs for, each handing in one CDN URL, and the purges asked for."""
    seen = {'posts': [], 'purges': []}

    def recording(self, cache_urls=None):
        seen['posts'].append(self.id)
        cache_urls.append(f'https://cdn.example/{self.id}.png')

    monkeypatch.setattr(Post, 'delete_dependencies', recording)
    monkeypatch.setattr(maintenance, 'flush_cdn_cache', lambda urls: seen['purges'].append(list(urls)))
    return seen


def test_posts_go_a_batch_to_a_commit_and_one_purge_a_batch(world, commits, loaded, monkeypatch):
    user, community = world
    monkeypatch.setattr(maintenance, 'POST_BATCH', 2)
    ids = [_deleted_post(community, user, n) for n in range(5)]

    delete_old_soft_deleted_content()

    assert not any(_exists(Post, post_id) for post_id in ids)
    assert loaded['posts'] == ids
    assert commits['n'] == 3   # 5 posts at 2 a commit; was 5
    assert loaded['purges'] == [[f'https://cdn.example/{i}.png' for i in ids[0:2]],
                                [f'https://cdn.example/{i}.png' for i in ids[2:4]],
                                [f'https://cdn.example/{ids[4]}.png']]


def test_a_batch_with_nothing_to_purge_asks_the_cdn_nothing(world, loaded, monkeypatch):
    user, community = world
    monkeypatch.setattr(Post, 'delete_dependencies', lambda self, cache_urls=None: None)
    gone = _deleted_post(community, user, 1)

    delete_old_soft_deleted_content()

    assert not _exists(Post, gone)
    assert loaded['purges'] == []


def test_a_post_that_fails_rolls_back_alone_and_the_step_fails_after_the_replies(world, loaded, monkeypatch, caplog):
    user, community = world
    ids = [_deleted_post(community, user, n) for n in range(3)]
    bad = ids[1]
    survivor = make_post(community, user, 'https://peer.example/p/live')
    reply = make_post_reply(survivor, user)
    reply.deleted = True
    reply.posted_at = utcnow() - OLD
    db.session.commit()
    reply_id = reply.id

    def failing(self, cache_urls=None):
        loaded['posts'].append(self.id)
        if self.id == bad:
            raise RuntimeError('a bad post')

    monkeypatch.setattr(Post, 'delete_dependencies', failing)

    with caplog.at_level('ERROR'), pytest.raises(RuntimeError, match=r'1 soft-deleted post\(s\) not deleted, first: \[' + str(bad)):
        delete_old_soft_deleted_content()

    assert _exists(Post, bad)
    assert not _exists(Post, ids[0]) and not _exists(Post, ids[2])   # its batch kept
    assert not _exists(PostReply, reply_id)   # the replies still had their turn
    assert any(f'post {bad} not deleted' in r.getMessage() and r.exc_info for r in caplog.records)


def test_a_post_whose_image_another_post_uses_is_not_loaded(world, loaded):
    user, community = world
    shared = make_file(file_path='/static/shared.png')
    skipped = _deleted_post(community, user, 1, image=shared)
    other = make_post(community, user, 'https://peer.example/p/2')
    other.image_id = shared.id
    own = make_file(file_path='/static/own.png')
    gone = _deleted_post(community, user, 3, image=own)

    delete_old_soft_deleted_content()

    assert loaded['posts'] == [gone]   # the shared one is not even loaded
    assert _exists(Post, skipped) and not _exists(Post, gone)


def test_a_post_gone_before_its_turn_is_passed_over(world, loaded, monkeypatch):
    user, community = world
    first = _deleted_post(community, user, 1)
    second = _deleted_post(community, user, 2)
    real_get = Session.get

    def vanishing(self, model, ident, *args, **kwargs):
        if model is Post and ident == second:
            return None   # deleted by someone else between the select and its turn
        return real_get(self, model, ident, *args, **kwargs)

    monkeypatch.setattr(Session, 'get', vanishing)

    delete_old_soft_deleted_content()

    assert loaded['posts'] == [first]
