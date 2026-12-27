"""`process_delete_request`: a remote user who deleted their account. It marks the user deleted, removes their
dependencies, and in some cases purges their content, files included.

Both callers, the shared inbox and `replay_inbox_request`, already refuse the self-delete of an actor this
instance does not know, so the `if user:` here is only a safeguard.
"""
import pytest
from flask import g

from app import db
from app.activitypub.routes import process_delete_request
from app.models import ActivityPubLog, Post, Site, User, utcnow
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.delete.test'


@pytest.fixture
def env(app, db_session):
    """A remote user with a post, and a local bystander whose content must stay."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    make_user(local, 'founder', local=True)  # Takes id 1, the site owner's.
    peer = make_instance(PEER)
    remote = make_user(peer, 'departing')
    remote.ap_profile_id = f'https://{PEER}/u/departing'
    remote.ap_public_url = f'https://{PEER}/u/departing'
    bystander = make_user(peer, 'staying')
    bystander.ap_profile_id = f'https://{PEER}/u/staying'
    community = make_community('general')
    db.session.commit()
    make_community_member(remote, community)
    their_post = make_post(community, remote, f'https://{PEER}/p/1',
                           title='THEIRPOST')
    other_post = make_post(community, bystander, f'https://{PEER}/p/2',
                           title='OTHERPOST')
    db.session.commit()
    g.admin_ids = []
    return remote, bystander, their_post, other_post


def a_delete(actor=f'https://{PEER}/u/departing', **extra):
    body = {'id': f'https://{PEER}/activities/delete/1', 'type': 'Delete',
            'actor': actor, 'object': actor}
    body.update(extra)
    return body


@pytest.fixture
def logging_on(app, monkeypatch):
    """`log_incoming_ap` writes nothing unless `LOG_ACTIVITYPUB_TO_DB` is on, and the test config leaves it off:
    without this a log assertion could pass for the wrong reason.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)


class TestASelfDelete:
    def test_the_user_is_marked_deleted(self, app, env):
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=False)

        db.session.expire_all()
        assert db.session.get(User, remote.id).deleted is True

    def test_it_is_recorded_as_their_own_doing(self, app, env):
        """Comparing `deleted_by` with the author is how content deleted by its author is told apart, so a
        self-delete has to say so.
        """
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=False)

        db.session.expire_all()
        row = db.session.get(User, remote.id)
        assert row.deleted_by == row.id

    def test_the_bystander_is_untouched(self, app, env):
        """A delete that took more than the one user would pass every other test here."""
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=False)

        db.session.expire_all()
        assert db.session.get(User, bystander.id).deleted is not True

    def test_it_is_logged_as_a_success(self, app, env, logging_on):
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=False)

        logged = ActivityPubLog.query.all()
        assert len(logged) == 1
        assert logged[0].activity_id == f'https://{PEER}/activities/delete/1'

    def test_the_activity_is_stored_when_asked(self, app, env, logging_on):
        """`store_ap_json` says whether the body is kept for the admin's activity viewer."""
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=True)

        assert ActivityPubLog.query.one().activity_json is not None

    def test_the_activity_is_not_stored_otherwise(self, app, env, logging_on):
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(), store_ap_json=False)

        assert ActivityPubLog.query.one().activity_json is None


class TestWhenTheContentIsPurged:
    def _aged(self, user, days):
        user.created = utcnow() - __import__('datetime').timedelta(days=days)
        db.session.commit()

    def test_remove_data_true_purges(self, app, env):
        remote, bystander, their_post, other_post = env
        self._aged(remote, 30)
        post_id = their_post.id

        process_delete_request(a_delete(removeData=True), store_ap_json=False)

        db.session.expire_all()
        post = db.session.get(Post, post_id)
        assert post is None or post.deleted is True

    def test_an_established_account_keeps_its_content_without_remove_data(
            self, app, env):
        """A Delete with no `removeData`, from an account older than a day, leaves the posts alone."""
        remote, bystander, their_post, other_post = env
        self._aged(remote, 30)
        post_id = their_post.id

        process_delete_request(a_delete(), store_ap_json=False)

        db.session.expire_all()
        post = db.session.get(Post, post_id)
        assert post is not None and post.deleted is not True

    def test_a_brand_new_account_is_purged_anyway(self, app, env):
        """An account under a day old is purged whether the peer asked or not: one that deletes itself so soon
        is usually a spammer's.
        """
        remote, bystander, their_post, other_post = env
        self._aged(remote, 0)
        post_id = their_post.id

        process_delete_request(a_delete(), store_ap_json=False)

        db.session.expire_all()
        post = db.session.get(Post, post_id)
        assert post is None or post.deleted is True

    @pytest.mark.parametrize('value', ['true', 'True', 1, ['yes'], {}, 'false',
                                       0, None])
    def test_only_a_real_true_purges(self, app, env, value):
        """`is True` is on purpose: a peer that sends "true" or 1 gets no purge, the safe side for an operation
        that deletes files.
        """
        remote, bystander, their_post, other_post = env
        self._aged(remote, 30)
        post_id = their_post.id

        process_delete_request(a_delete(removeData=value), store_ap_json=False)

        db.session.expire_all()
        post = db.session.get(Post, post_id)
        assert post is not None and post.deleted is not True

    def test_the_user_is_deleted_either_way(self, app, env):
        """Whatever happens to the content, the account goes."""
        remote, bystander, their_post, other_post = env
        self._aged(remote, 30)

        process_delete_request(a_delete(removeData='not a bool'),
                               store_ap_json=False)

        db.session.expire_all()
        assert db.session.get(User, remote.id).deleted is True


class TestAnActorThisInstanceDoesNotKnow:
    def test_nothing_happens_and_nothing_raises(self, app, env):
        """The callers refuse such a Delete first; if one ever does not, it must still do no harm."""
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(actor=f'https://{PEER}/u/nobody'),
                               store_ap_json=False)

        db.session.expire_all()
        assert db.session.get(User, remote.id).deleted is not True

    def test_it_is_not_logged_as_a_success(self, app, env, logging_on):
        """The callers log an unknown actor themselves."""
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(actor=f'https://{PEER}/u/nobody'),
                               store_ap_json=False)

        assert ActivityPubLog.query.count() == 0

    def test_the_actor_is_matched_case_insensitively(self, app, env):
        """A peer may write its actor id with other casing than the one stored."""
        remote, bystander, their_post, other_post = env

        process_delete_request(a_delete(actor=f'https://{PEER.upper()}/u/DEPARTING'),
                               store_ap_json=False)

        db.session.expire_all()
        assert db.session.get(User, remote.id).deleted is True
