"""Background tasks and one memoized check that must raise their own failure, so that a half-done job is not reported as
finished: `instance_banned`, `new_instance_profile_task`, `get_nodebb_replies_in_background`, `make_image_sizes_async`,
`retrieve_mods_and_backfill` and `process_delete_request`.

The rollback before each raise is not tested: closing the session ends its transaction anyway.
"""
from unittest.mock import patch

import pytest
from flask import g
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import Community, CommunityMember, Instance, Site, User
from tests.factories import (make_community, make_community_member, make_instance, make_post,
                             make_user)


def _session_whose_get_raises(message):
    """A task session whose `get` raises, and which otherwise delegates. Several of these tasks swallow every fetch
    failure, so the row lookup at the top is where a failure can still reach the outer handler.
    """
    class GetRaises:
        def __init__(self, inner):
            self.inner = inner

        def get(self, *args, **kwargs):
            raise RuntimeError(message)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    from app.utils import get_task_session

    return GetRaises(get_task_session())


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('failland')
    author = make_user(api_baseline.instance_local, 'failauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestWhenTheBanListCannotBeRead:
    """`instance_banned`."""

    def test_the_error_reaches_the_caller(self, env):
        """The answer is memoized and gates both inbound and outbound federation. A swallowed failure would cache "not
        banned" for every peer.
        """
        from app.utils import instance_banned

        with patch('app.utils.inbox_domain', side_effect=RuntimeError('cannot read the list')):
            with pytest.raises(RuntimeError, match='cannot read the list'):
                instance_banned('probe-unique-1.example')

    def test_a_working_read_still_answers(self, env):
        """The control: an unknown host is not banned."""
        from app.utils import instance_banned

        assert instance_banned('probe-unique-2.example') is False


class TestWhenAPeersProfileCannotBeRecorded:
    """`new_instance_profile_task`."""

    def test_the_error_reaches_the_caller(self, env):
        """Failed fetches are handled inside the task, so what reaches the outer handler is a local fault that Celery
        must record.
        """
        from app.activitypub.util import new_instance_profile_task

        peer = make_instance('profileless.example')
        db.session.commit()

        # The fetches have handlers of their own, so the failure is injected at the row lookup.
        with patch('app.activitypub.util.get_task_session',
                   return_value=_session_whose_get_raises('the worker broke')):
            with pytest.raises(RuntimeError, match='the worker broke'):
                new_instance_profile_task(peer.id)

    def test_a_peer_that_answers_nothing_is_not_an_error(self, env):
        """A peer that does not answer is ordinary. The row keeps what it held."""
        import httpx

        from app.activitypub.util import new_instance_profile_task

        peer = make_instance('silent.example')
        peer.software = 'lemmy'
        db.session.commit()

        with patch('app.activitypub.util.get_request',
                   side_effect=httpx.HTTPError('no answer')):
            new_instance_profile_task(peer.id)

        db.session.expire_all()
        assert db.session.get(Instance, peer.id).software == 'lemmy'


class TestWhenTheNodebbReplyFetchFails:
    """`get_nodebb_replies_in_background`."""

    def test_the_error_reaches_the_caller(self, env):
        """Failures of single replies are caught and logged inside the loop, so only something else gets this far."""
        from app.activitypub.util import get_nodebb_replies_in_background

        with patch('app.activitypub.util.db.session.get',
                   side_effect=RuntimeError('the session broke')):
            with pytest.raises(RuntimeError, match='the session broke'):
                get_nodebb_replies_in_background(['https://peer.example/r/1'],
                                                 env.community.id)

    def test_one_reply_that_cannot_be_resolved_is_only_logged(self, env):
        """The control: the loop goes on after a reply that cannot be resolved."""
        from app.activitypub.util import get_nodebb_replies_in_background

        resolved = []

        def failing(uri, *args, **kwargs):
            resolved.append(uri)
            raise RuntimeError('that reply is gone')

        with patch('app.activitypub.util.resolve_remote_post', side_effect=failing):
            get_nodebb_replies_in_background(['https://peer.example/r/1',
                                              'https://peer.example/r/2'],
                                             env.community.id)

        assert resolved == ['https://peer.example/r/1', 'https://peer.example/r/2']


class TestWhenAnAccountDeletingItselfFails:
    """`process_delete_request`."""

    def test_the_error_reaches_the_caller(self, env):
        """A failure part way must not leave a half-deleted account behind a delete that was reported as done."""
        from app.activitypub.routes import process_delete_request

        remote = make_user(env.baseline.instance_remote, 'selfdeleter')
        remote.ap_profile_id = 'https://remote.piefed.test/u/selfdeleter'
        db.session.commit()

        with patch.object(User, 'delete_dependencies',
                          side_effect=RuntimeError('the delete broke')):
            with pytest.raises(RuntimeError, match='the delete broke'):
                process_delete_request({'id': 'https://remote.piefed.test/activities/delete/1',
                                        'type': 'Delete',
                                        'actor': 'https://remote.piefed.test/u/selfdeleter'},
                                       False)

        db.session.expire_all()
        assert db.session.get(User, remote.id).deleted is False

    def test_a_delete_naming_an_unknown_account_is_not_an_error(self, env):
        """Nothing to do, so not an error. Nobody is created or deleted for it."""
        from app.activitypub.routes import process_delete_request

        before = [(user.id, user.deleted) for user in User.query.order_by(User.id)]
        process_delete_request({'id': 'https://remote.piefed.test/activities/delete/2',
                                'type': 'Delete',
                                'actor': 'https://remote.piefed.test/u/never-seen'}, False)
        assert [(user.id, user.deleted) for user in User.query.order_by(User.id)] == before


class TestWhenTheBackfillFails:
    """`retrieve_mods_and_backfill`."""

    def test_the_error_reaches_the_caller(self, env):
        """Swallowing the error would leave the community created but empty, with a success in the log."""
        from app.community.backfill import retrieve_mods_and_backfill

        # the moderators are read only from the community's own host
        env.community.ap_profile_id = 'https://peer.example/c/x'
        env.community.ap_id = 'x@peer.example'  # a remote community: a local one is never backfilled
        env.community.ap_moderators_url = 'https://peer.example/c/x/moderators'
        db.session.commit()

        with patch('app.community.backfill.remote_object_to_json',
                   side_effect=RuntimeError('the fetch broke')), \
                patch('app.community.backfill.sleep'):
            with pytest.raises(RuntimeError, match='the fetch broke'):
                retrieve_mods_and_backfill(env.community.id, 'peer.example', 'x')

    def test_a_racing_membership_in_the_attributed_to_branch_is_caught(self, env):
        """The branch that reads `attributedTo` has its own copy of the handler; tests/test_coverage_tail_268.py covers
        the one for a moderators collection.

        The failure is injected through a proxy session, at the first commit with a pending `CommunityMember`.
        """
        from app.community.backfill import retrieve_mods_and_backfill
        from app.utils import get_task_session

        peer = make_instance('peer.example')  # a moderator is a user on the community's own server
        first = make_user(peer, 'attrmod1')
        second = make_user(peer, 'attrmod2')
        db.session.commit()
        # `attributedTo` moderators must be on the community's own host
        env.community.ap_profile_id = 'https://peer.example/c/x'
        env.community.ap_id = 'x@peer.example'  # a remote community: a local one is never backfilled
        env.community.ap_moderators_url = None
        db.session.commit()
        actors = iter([first, second])

        class TheFirstMembershipInsertFails:
            def __init__(self, inner):
                self.inner = inner
                self.failures = 0

            def commit(self):
                pending = any(isinstance(obj, CommunityMember) for obj in self.inner.new)
                if pending and self.failures == 0:
                    self.failures += 1
                    raise IntegrityError('INSERT INTO community_member', {},
                                         Exception('duplicate key value'))
                return self.inner.commit()

            def __getattr__(self, name):
                return getattr(self.inner, name)

        proxy = TheFirstMembershipInsertFails(get_task_session())

        with patch('app.community.backfill.get_task_session', return_value=proxy), \
                patch('app.community.backfill.find_actor_or_create',
                      side_effect=lambda *a, **k: next(actors)), \
                patch('app.community.backfill.remote_object_to_json', return_value=None), \
                patch('app.community.backfill.sleep'):
            retrieve_mods_and_backfill(
                env.community.id, 'peer.example', 'x',
                community_json={'type': 'Group', 'id': 'https://peer.example/c/x',
                                'preferredUsername': 'x',
                                'attributedTo': ['https://peer.example/u/attrmod1',
                                                 'https://peer.example/u/attrmod2']})

        assert proxy.failures == 1
        db.session.expire_all()
        row = db.session.query(CommunityMember).filter_by(
            community_id=env.community.id, user_id=second.id).first()
        assert row is not None and row.is_moderator is True


class TestWhenAnImageResizeFails:
    """`make_image_sizes_async`."""

    def test_the_error_reaches_the_caller(self, env):
        """The task writes the `File` row that names the resized files, so a hidden failure could leave it naming files
        that were never made.
        """
        from app.shared.post_images import make_image_sizes_async
        from app.models import File

        image = File(source_url='https://peer.example/x.png')
        db.session.add(image)
        db.session.commit()

        # The fetch has a handler of its own, so the failure is injected at the session lookup.
        with patch('app.shared.post_images.get_task_session',
                   return_value=_session_whose_get_raises('the resize broke')):
            with pytest.raises(RuntimeError, match='the resize broke'):
                make_image_sizes_async(image.id, 170, 512, 'posts', False)
