"""What `retrieve_mods_and_backfill` accepts from another server when it backfills a remote community: who becomes a
moderator, which posts and replies are skipped, and what a lost race does. Malformed documents are covered in
tests/test_community_backfill.py.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g
from sqlalchemy.exc import IntegrityError

from app import db
from app.community.backfill import retrieve_mods_and_backfill
from app.models import Community, CommunityMember, Post, PostReply, Site, User
from app.shared.new_content import new_reply
from tests.factories import make_community, make_instance, make_user
from tests.app_source import app_trees

MODS_URL = 'https://remote.test/c/faraway/moderators'
OUTBOX_URL = 'https://remote.test/c/faraway/outbox'
PEER = 'remote.test'


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('faraway', host=PEER)
    community.ap_id = f'faraway@{PEER}'
    community.ap_moderators_url = MODS_URL
    community.ap_outbox_url = OUTBOX_URL
    db.session.commit()
    return SimpleNamespace(app=app, community=community, baseline=api_baseline)


def backfill(env, answers, community_json=None):
    """Run the task with `remote_object_to_json` answering from `answers`, keyed by url. `sleep` is patched out because
    the task waits after each moderator.
    """
    def fake(url, *args, **kwargs):
        return answers.get(url)

    with patch('app.community.backfill.remote_object_to_json', side_effect=fake), \
            patch('app.community.backfill.sleep'):
        retrieve_mods_and_backfill(env.community.id, PEER, 'faraway', community_json)
    db.session.expire_all()


def a_remote_user(name):
    """A user on the community's own server, where a moderator must be."""
    from app.models import Instance
    instance = db.session.query(Instance).filter_by(domain=PEER).first() or make_instance(PEER)
    user = make_user(instance, name)
    db.session.commit()
    return user


def is_moderator(community_id, user_id):
    row = db.session.query(CommunityMember).filter_by(community_id=community_id,
                                                      user_id=user_id).first()
    return bool(row and row.is_moderator)


class TestWhoTheModeratorsCollectionMakesAModerator:
    """Moderators read from the community's moderators collection."""

    def test_an_actor_in_the_collection_becomes_a_moderator(self, env):
        """Moderators can remove posts and ban accounts here, on the word of another server's list."""
        mod = a_remote_user('themod')

        with patch('app.community.backfill.find_actor_or_create', return_value=mod):
            backfill(env, {MODS_URL: {'type': 'OrderedCollection',
                                      'orderedItems': [f'https://{PEER}/u/themod']},
                           OUTBOX_URL: None})

        assert is_moderator(env.community.id, mod.id)

    def test_an_existing_member_is_promoted_rather_than_added_again(self, env):
        """A second row would break the unique constraint, and the subscriber would get no moderator rights."""
        mod = a_remote_user('subscriber')
        db.session.add(CommunityMember(community_id=env.community.id, user_id=mod.id,
                                       is_moderator=False))
        db.session.commit()

        with patch('app.community.backfill.find_actor_or_create', return_value=mod):
            backfill(env, {MODS_URL: {'type': 'OrderedCollection',
                                      'orderedItems': [f'https://{PEER}/u/subscriber']},
                           OUTBOX_URL: None})

        rows = db.session.query(CommunityMember).filter_by(community_id=env.community.id,
                                                          user_id=mod.id).all()
        assert len(rows) == 1
        assert rows[0].is_moderator is True

    def test_an_actor_that_will_not_resolve_is_skipped(self, env):
        """A banned actor, or one that cannot be fetched, must not stop the rest of the list from being read."""
        good = a_remote_user('goodmod')
        answers = iter([None, good])

        with patch('app.community.backfill.find_actor_or_create',
                   side_effect=lambda *a, **k: next(answers)):
            backfill(env, {MODS_URL: {'type': 'OrderedCollection',
                                      'orderedItems': [f'https://{PEER}/u/gone',
                                                       f'https://{PEER}/u/goodmod']},
                           OUTBOX_URL: None})

        assert is_moderator(env.community.id, good.id)

    def test_a_racing_duplicate_membership_is_rolled_back_and_the_loop_continues(self, env):
        """Two backfills of one community can run at once, and the slower one's INSERT breaks the unique constraint. The
        loop must go on to the next moderator.

        The race cannot happen inside one test transaction, so the task's session is replaced by a proxy whose first
        membership commit fails.
        """
        first = a_remote_user('firstmod')
        second = a_remote_user('secondmod')
        actors = iter([first, second])
        from app.utils import get_task_session

        real_session = get_task_session()

        class TheFirstMembershipInsertFails:
            """Fail the first commit that has a pending `CommunityMember`, and no other. Only those commits are guarded.
            """

            def __init__(self, inner):
                self.inner = inner
                self.failures = 0
                self.commits = 0

            def commit(self):
                self.commits += 1
                pending = any(isinstance(obj, CommunityMember) for obj in self.inner.new)
                if pending and self.failures == 0:
                    self.failures += 1
                    raise IntegrityError('INSERT INTO community_member', {},
                                         Exception('duplicate key value'))
                return self.inner.commit()

            def __getattr__(self, name):
                return getattr(self.inner, name)

        proxy = TheFirstMembershipInsertFails(real_session)

        with patch('app.community.backfill.get_task_session', return_value=proxy), \
                patch('app.community.backfill.find_actor_or_create',
                      side_effect=lambda *a, **k: next(actors)):
            backfill(env, {MODS_URL: {'type': 'OrderedCollection',
                                      'orderedItems': [f'https://{PEER}/u/firstmod',
                                                       f'https://{PEER}/u/secondmod']},
                           OUTBOX_URL: None})

        assert proxy.failures == 1
        assert is_moderator(env.community.id, second.id)


class TestAModeratorsCollectionOnAnotherHost:
    """Moderator is a power on this instance, and a collection on a different server could name anyone. It is not
    fetched, and the refusal is logged.
    """

    def test_it_is_not_read(self, env, caplog):
        foreign_url = 'https://elsewhere.example/c/faraway/moderators'
        env.community.ap_moderators_url = foreign_url
        db.session.commit()
        mod = a_remote_user('foreignmod')
        fetched = []

        def fake(url, *args, **kwargs):
            fetched.append(url)
            return {foreign_url: {'type': 'OrderedCollection',
                                  'orderedItems': [f'https://{PEER}/u/foreignmod']}}.get(url)

        with patch('app.community.backfill.remote_object_to_json', side_effect=fake), \
                patch('app.community.backfill.sleep'), \
                patch('app.community.backfill.find_actor_or_create', return_value=mod):
            retrieve_mods_and_backfill(env.community.id, PEER, 'faraway')

        assert foreign_url not in fetched
        assert not is_moderator(env.community.id, mod.id)
        assert 'elsewhere.example' in caplog.text


class TestWhoTheAttributedToListMakesAModerator:
    """Some servers list their moderators on the Group document itself. A separate copy of the collection reader's code
    handles that.
    """

    def _group(self, *actors):
        return {'type': 'Group', 'id': f'https://{PEER}/c/faraway',
                'preferredUsername': 'faraway',
                'attributedTo': list(actors)}

    def test_an_actor_in_the_list_becomes_a_moderator(self, env):
        mod = a_remote_user('listmod')
        env.community.ap_moderators_url = None
        db.session.commit()

        with patch('app.community.backfill.find_actor_or_create', return_value=mod):
            backfill(env, {OUTBOX_URL: None},
                     community_json=self._group(f'https://{PEER}/u/listmod'))

        assert is_moderator(env.community.id, mod.id)

    def test_an_existing_member_is_promoted_here_too(self, env):
        mod = a_remote_user('listsubscriber')
        db.session.add(CommunityMember(community_id=env.community.id, user_id=mod.id,
                                       is_moderator=False))
        db.session.commit()
        env.community.ap_moderators_url = None
        db.session.commit()

        with patch('app.community.backfill.find_actor_or_create', return_value=mod):
            backfill(env, {OUTBOX_URL: None},
                     community_json=self._group(f'https://{PEER}/u/listsubscriber'))

        rows = db.session.query(CommunityMember).filter_by(community_id=env.community.id,
                                                          user_id=mod.id).all()
        assert len(rows) == 1
        assert rows[0].is_moderator is True

    def test_an_actor_in_the_list_that_will_not_resolve_is_skipped(self, env):
        """Without the check, the rest of the list would be lost."""
        good = a_remote_user('goodlistmod')
        env.community.ap_moderators_url = None
        db.session.commit()
        answers = iter([None, good])

        with patch('app.community.backfill.find_actor_or_create',
                   side_effect=lambda *a, **k: next(answers)):
            backfill(env, {OUTBOX_URL: None},
                     community_json=self._group(f'https://{PEER}/u/gone',
                                                f'https://{PEER}/u/goodlistmod'))

        assert is_moderator(env.community.id, good.id)

    def test_an_actor_on_another_host_is_skipped(self, env, caplog):
        """It is skipped and logged, and the rest of the list is still read."""
        foreign = a_remote_user('foreignlistmod')
        local = a_remote_user('locallistmod')
        env.community.ap_moderators_url = None
        db.session.commit()

        def resolve(actor, *args, **kwargs):
            return foreign if 'foreignlistmod' in actor else local

        with patch('app.community.backfill.find_actor_or_create', side_effect=resolve):
            backfill(env, {OUTBOX_URL: None},
                     community_json=self._group('https://elsewhere.example/u/foreignlistmod',
                                                f'https://{PEER}/u/locallistmod'))

        assert not is_moderator(env.community.id, foreign.id)
        assert is_moderator(env.community.id, local.id)
        assert 'elsewhere.example' in caplog.text

    def test_the_collection_wins_when_both_are_published(self, env):
        """The collection has a url of its own, so it can be read again later."""
        collection_mod = a_remote_user('collectionmod')
        list_mod = a_remote_user('listonlymod')

        def resolve(actor, *args, **kwargs):
            return collection_mod if 'collectionmod' in actor else list_mod

        with patch('app.community.backfill.find_actor_or_create', side_effect=resolve):
            backfill(env, {MODS_URL: {'type': 'OrderedCollection',
                                      'orderedItems': [f'https://{PEER}/u/collectionmod']},
                           OUTBOX_URL: None},
                     community_json=self._group(f'https://{PEER}/u/listonlymod'))

        assert is_moderator(env.community.id, collection_mod.id)
        assert not is_moderator(env.community.id, list_mod.id)


class TestBackfilledContentWithNoUsableAuthor:
    """Outbox entries whose author cannot be resolved, or is a local account."""

    def _outbox(self, *activities):
        return {'type': 'OrderedCollection', 'orderedItems': list(activities)}

    def _create(self, number, **object_extra):
        return {'type': 'Create',
                'id': f'https://{PEER}/activities/create/{number}',
                'attributedTo': f'https://{PEER}/u/poster',
                'object': {'id': f'https://{PEER}/post/{number}',
                           'type': 'Page',
                           'name': f'A backfilled post {number}',
                           'content': '<p>some content</p>',
                           'attributedTo': f'https://{PEER}/u/poster',
                           'to': ['https://www.w3.org/ns/activitystreams#Public'],
                           **object_extra}}

    def test_a_post_whose_author_will_not_resolve_is_skipped(self, env):
        """There is nobody to attribute the post to, but the rest of the outbox is still read."""
        with patch('app.community.backfill.find_actor_or_create', return_value=None):
            backfill(env, {MODS_URL: None, OUTBOX_URL: self._outbox(self._create(1))})

        assert db.session.query(Post).filter_by(ap_id=f'https://{PEER}/post/1').count() == 0

    def test_a_post_whose_author_is_local_is_skipped(self, env):
        """A remote outbox cannot speak for a local account, and whatever that account wrote is here already."""
        local = make_user(None, 'localposter', local=True)
        db.session.commit()

        with patch('app.community.backfill.find_actor_or_create', return_value=local):
            backfill(env, {MODS_URL: None, OUTBOX_URL: self._outbox(self._create(2))})

        assert db.session.query(Post).filter_by(ap_id=f'https://{PEER}/post/2').count() == 0


class TestABackfilledReplyThisInstanceWillNotStore:
    """The replies collection of a backfilled post.

    The outbox entry is an Announce wrapping a Create, as Lemmy and PieFed send. A bare Create takes a different path
    that reads no replies.
    """

    AUTHOR = f'https://{PEER}/u/someone'
    POST_ID = f'https://{PEER}/p/1'
    REPLIES_URL = f'https://{PEER}/p/1/replies'

    @pytest.fixture
    def seeded(self, env):
        env.community.ap_profile_id = f'https://{PEER}/c/faraway'
        author = make_user(env.baseline.instance_remote, 'someone')
        author.ap_id = f'someone@{PEER}'
        author.ap_domain = PEER  # an inbound author's host, which the Create check reads
        author.ap_profile_id = self.AUTHOR
        author.ap_public_url = self.AUTHOR
        db.session.commit()
        env.author = author
        return env

    def _announce(self):
        post = {'id': self.POST_ID, 'type': 'Page', 'name': 'a backfilled post',
                'attributedTo': self.AUTHOR,
                'to': ['https://www.w3.org/ns/activitystreams#Public'],
                'published': '2026-01-01T00:00:00Z',
                'replies': self.REPLIES_URL}
        return {'id': f'{self.POST_ID}/announce', 'type': 'Announce',
                'object': {'id': self.POST_ID, 'type': 'Create', 'object': post}}

    def _reply(self, reply_id, **extra):
        reply = {'id': reply_id, 'type': 'Note', 'attributedTo': self.AUTHOR,
                 'to': ['https://www.w3.org/ns/activitystreams#Public'],
                 'inReplyTo': self.POST_ID, 'content': 'a backfilled reply'}
        reply.update(extra)
        return reply

    def _run(self, seeded, replies, resolve=None):
        answers = {MODS_URL: {'type': 'OrderedCollection', 'orderedItems': []},
                   OUTBOX_URL: {'type': 'OrderedCollection',
                                'orderedItems': [self._announce()]},
                   self.REPLIES_URL: {'type': 'OrderedCollection',
                                      'orderedItems': list(replies)}}
        patches = [patch('app.community.backfill.remote_object_to_json',
                         side_effect=lambda url, *a, **k: answers.get(url)),
                   patch('app.community.backfill.sleep')]
        if resolve is not None:
            patches.append(patch('app.community.backfill.find_actor_or_create',
                                 side_effect=resolve))
        from contextlib import ExitStack
        with ExitStack() as stack:
            for one in patches:
                stack.enter_context(one)
            retrieve_mods_and_backfill(seeded.community.id, PEER, 'faraway')
        db.session.expire_all()

    def _replies_here(self, seeded):
        return [reply.ap_id for reply in
                db.session.query(PostReply).filter_by(
                    community_id=seeded.community.id).all()]

    def test_an_ordinary_reply_is_stored(self, seeded):
        """The control for the two refusals below."""
        self._run(seeded, [self._reply(f'https://{PEER}/r/1')])

        assert self._replies_here(seeded) == [f'https://{PEER}/r/1']

    def test_a_reply_whose_author_will_not_resolve_is_skipped(self, seeded):
        """The post is still stored, which shows that only the reply was refused."""
        # The same url is asked for twice: first for the post's author, then for the reply's.
        answers = iter([seeded.author, None])
        attempted = []
        real_new = new_reply

        def recording_new(user, *args, **kwargs):
            attempted.append(user)
            return real_new(user, *args, **kwargs)

        # The absence of a row is not enough. Without the check, `new_reply` would be called with None and the error
        # swallowed, so record whether it is called at all.
        with patch('app.community.backfill.new_reply', recording_new):
            self._run(seeded, [self._reply(f'https://{PEER}/r/2')],
                      resolve=lambda *a, **k: next(answers, None))

        assert attempted == []
        assert self._replies_here(seeded) == []
        assert db.session.query(Post).filter_by(ap_id=self.POST_ID).count() == 1

    def test_a_reply_whose_id_is_not_an_http_url_is_skipped(self, seeded):
        """The id becomes `PostReply.ap_id`, which a template renders as a link. This reply was fetched, so the inbox's
        checks never saw it.
        """
        self._run(seeded, [self._reply('javascript:alert(document.domain)')])

        assert self._replies_here(seeded) == []
        assert db.session.query(Post).filter_by(ap_id=self.POST_ID).count() == 1


class TestNobodyCatchesThePsycopg2IntegrityError:
    """SQLAlchemy raises its own IntegrityError, so a handler for psycopg2's would never run, and losing a race for a
    unique row would crash the task. This guards against such an import anywhere under `app/`.
    """

    def test_the_two_classes_are_unrelated(self):
        import psycopg2
        import sqlalchemy.exc

        assert not issubclass(sqlalchemy.exc.IntegrityError, psycopg2.IntegrityError)

    def test_no_module_under_app_imports_integrityerror_from_psycopg2(self):
        import ast
        import pathlib

        offenders = []
        for path, _source, tree in app_trees():
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('psycopg2'):
                    for alias in node.names:
                        if alias.name == 'IntegrityError':
                            offenders.append(f'{path}:{node.lineno}')
        assert offenders == [], \
            f'psycopg2.IntegrityError cannot catch what SQLAlchemy raises: {offenders}'

    def test_the_inbox_catches_the_one_sqlalchemy_raises(self, env):
        """The lost race itself is in test_inbox_dispatch_accept_reject.py."""
        import sqlalchemy.exc

        import app.activitypub.routes as ap_routes

        assert ap_routes.IntegrityError is sqlalchemy.exc.IntegrityError
