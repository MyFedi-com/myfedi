"""Two admin actions that cannot be undone: replaying a stored inbox activity, which applies it again, and deleting a
community, which bans it at once and leaves the slow part, removing it, for later.

For a remote community the deletion task first unsubscribes the local members and waits five seconds for outbound
federation. `sleep` is patched out here.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.admin.routes import (unsubscribe_everyone_then_delete,
                              unsubscribe_everyone_then_delete_task)
from app.models import ActivityPubLog, Community, CommunityMember, Site
from tests.factories import (grant_permissions, COMMUNITY_ADMINISTRATION, grant_permission, make_community, make_community_member,
                             make_instance, make_user)


def csrf(app, client):
    """A CSRF token set in the client's session. `login_required(csrf=True)` checks it whatever `WTF_CSRF_ENABLED`
    says, and before the permission, so without one a permission test would pass for the wrong reason.
    """
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    admin = make_user(api_baseline.instance_local, 'siteadmin', local=True)
    admin.verified = True
    admin.private_key = 'x'
    grant_permission(admin, 'change instance settings')
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, site=site, admin=admin, client=client,
                           anonymous=app.test_client(), baseline=api_baseline)


class TestReplayingAStoredActivity:

    @pytest.fixture
    def stored(self, env):
        activity = ActivityPubLog(
            direction='in', activity_id='https://peer.example/activities/1',
            activity_type='Create', result='failure',
            activity_json=json.dumps({'id': 'https://peer.example/activities/1',
                                      'type': 'Create',
                                      'actor': 'https://peer.example/u/someone'}))
        db.session.add(activity)
        db.session.commit()
        env.activity = activity
        return env

    def test_the_stored_json_is_fed_back_through_the_inbox(self, stored):
        """An activity that failed runs again as it arrived. The route parses the stored text, so the replay gets a
        dict, not a string.
        """
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get(
                f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 200
        assert response.get_data(as_text=True) == 'Ok'
        assert replayed == [{'id': 'https://peer.example/activities/1',
                             'type': 'Create',
                             'actor': 'https://peer.example/u/someone'}]

    @pytest.mark.parametrize('message', [
        'Could not verify HTTP signature: Invalid signature',
        'Could not verify LD signature: Invalid signature',
        'Precheck failed: Digest is incorrect',
    ])
    def test_an_activity_that_failed_signature_verification_is_not_replayed(self, stored, message):
        """Replay checks no signature, so it would process what a peer could not prove it sent. The messages are the
        ones `shared_inbox` logs for its refusals.
        """
        stored.activity.exception_message = message
        db.session.commit()
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get(
                f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 400
        assert 'signature' in response.get_data(as_text=True)
        assert replayed == []

    @pytest.mark.parametrize('message', [
        'LD-signed',
        'LD-signed: Already aware of this activity',
        'LD-signed activity dropped: the fetched object is not attributed to the Announced activity actor',
    ])
    def test_an_activity_accepted_on_an_ld_signature_is_not_replayed(self, stored, message):
        """Such an activity is processed only after it is fetched again from its origin, which replay does not do.
        `log_incoming_ap` marks every row that one logs.
        """
        stored.activity.exception_message = message
        db.session.commit()
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get(
                f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 400
        assert 'LD signature' in response.get_data(as_text=True)
        assert replayed == []

    def test_a_repeat_logged_before_its_signature_was_checked_is_not_replayed(self, stored):
        """The inbox logs a repeated activity before it checks any signature, so anyone could have sent the body."""
        stored.activity.exception_message = 'Already aware of this activity (before any signature check)'
        db.session.commit()
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get(
                f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 400
        assert 'before its signature was checked' in response.get_data(as_text=True)
        assert replayed == []

    def test_an_activity_that_failed_for_another_reason_is_still_replayed(self, stored):
        """Only a signature failure is refused."""
        stored.activity.exception_message = 'Actor could not be found 1 - : x, actor object: None'
        db.session.commit()
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get(
                f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 200
        assert len(replayed) == 1

    def test_an_activity_that_does_not_exist_is_a_404(self, stored):
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = stored.client.get('/admin/activity_json/999999/replay')

        assert response.status_code == 404
        assert replayed == []

    def test_an_ordinary_account_cannot_replay_anything(self, stored):
        """Replaying applies whatever the activity did: a delete, a ban or a vote."""
        ordinary = make_user(stored.baseline.instance_local, 'nosy', local=True)
        ordinary.verified = True
        db.session.commit()
        client = stored.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(ordinary.id)
            session['_fresh'] = True
        replayed = []

        with patch('app.admin.routes.replay_inbox_request',
                   side_effect=lambda payload: replayed.append(payload)):
            response = client.get(f'/admin/activity_json/{stored.activity.id}/replay')

        assert response.status_code == 302
        assert replayed == []


class TestDeletingACommunity:

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('deleter.example')
        remote = make_community('goneaway', host='deleter.example')
        remote.instance_id = peer.id
        remote.ap_id = 'goneaway@deleter.example'
        member = make_user(env.baseline.instance_local, 'joiner', local=True)
        db.session.commit()
        make_community_member(member, remote)
        db.session.commit()
        env.peer = peer
        env.remote = remote
        env.member = member
        return env

    def test_the_route_bans_the_community_and_leaves_the_slow_half_for_later(self, seeded):
        """The ban keeps the community hidden, with nobody joining, through the grace period and while it is torn down.
        The click commits it and starts nothing: the daily job does that once the deletion is due.
        """
        from sqlalchemy import text
        from app.models import CommunityDeletion

        with patch('app.admin.routes.unsubscribe_everyone_then_delete') as dispatch:
            response = seeded.client.post(
                f'/admin/community/{seeded.remote.id}/delete',
                data={'csrf_token': csrf(seeded.app, seeded.client), 'confirm_name': seeded.remote.name,
                      'reason': 'closing it'})

        assert response.status_code == 302
        assert dispatch.call_count == 0
        # Read over a separate connection: the test's own session would show the attribute even if it had not been
        # committed
        with db.engine.connect() as connection:
            assert connection.execute(text('SELECT banned FROM community WHERE id = :id'),
                                      {'id': seeded.remote.id}).scalar_one() is True
        assert db.session.get(CommunityDeletion, seeded.remote.id) is not None

    def test_a_community_that_does_not_exist_is_a_404(self, seeded):
        with patch('app.admin.routes.unsubscribe_everyone_then_delete') as dispatch:
            response = seeded.client.post(
                '/admin/community/999999/delete',
                data={'csrf_token': csrf(seeded.app, seeded.client)})

        assert response.status_code == 404
        assert dispatch.call_count == 0

    def test_an_ordinary_account_cannot_delete_a_community(self, seeded):
        ordinary = make_user(seeded.baseline.instance_local, 'nosy', local=True)
        ordinary.verified = True
        db.session.commit()
        client = seeded.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(ordinary.id)
            session['_fresh'] = True

        with patch('app.admin.routes.unsubscribe_everyone_then_delete') as dispatch:
            response = client.post(
                f'/admin/community/{seeded.remote.id}/delete',
                data={'csrf_token': csrf(seeded.app, client)})

        assert response.status_code == 302
        assert dispatch.call_count == 0
        assert db.session.get(Community, seeded.remote.id) is not None

    def test_in_production_the_work_is_queued(self, seeded, monkeypatch):
        monkeypatch.setattr(seeded.app, 'debug', False)
        queued = []

        with patch('app.admin.routes.unsubscribe_everyone_then_delete_task') as task:
            task.delay.side_effect = lambda cid: queued.append(cid)
            unsubscribe_everyone_then_delete(seeded.remote.id)

        assert queued == [seeded.remote.id]

    def test_in_debug_it_runs_inline(self, seeded, monkeypatch):
        monkeypatch.setattr(seeded.app, 'debug', True)
        ran = []

        with patch('app.admin.routes.unsubscribe_everyone_then_delete_task') as task:
            task.side_effect = lambda cid: ran.append(cid)
            unsubscribe_everyone_then_delete(seeded.remote.id)

            assert task.delay.call_count == 0

        assert ran == [seeded.remote.id]


class TestTheDeletionTaskItself:

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('deleter.example')
        remote = make_community('goneaway', host='deleter.example')
        remote.instance_id = peer.id
        remote.ap_id = 'goneaway@deleter.example'
        local = make_community('stayingput')
        first = make_user(env.baseline.instance_local, 'joiner1', local=True)
        second = make_user(env.baseline.instance_local, 'joiner2', local=True)
        db.session.commit()
        make_community_member(first, remote)
        make_community_member(second, remote)
        make_community_member(first, local)
        db.session.commit()
        env.remote = remote
        env.local = local
        env.members = [first, second]
        return env

    def test_every_member_of_a_remote_community_is_unsubscribed_then_it_is_deleted(
            self, seeded):
        """Each member's unsubscribing sends an Undo of their Follow to the community's own server, so one call per
        member is expected.
        """
        unsubscribed = []
        community_id = seeded.remote.id

        with patch('app.admin.routes.unsubscribe_from_community',
                   side_effect=lambda community, user: unsubscribed.append(user.id)), \
                patch('app.admin.routes.sleep'):
            unsubscribe_everyone_then_delete_task(community_id)

        assert sorted(unsubscribed) == sorted(u.id for u in seeded.members)
        # The task may commit in a session of its own, so this one must forget the rows it holds.
        db.session.expire_all()
        assert db.session.get(Community, community_id) is None

    def test_a_local_community_is_deleted_without_unsubscribing_anyone(self, seeded):
        """A local community's members are on this instance. Its deletion is not federated to its followers yet."""
        unsubscribed = []
        community_id = seeded.local.id

        with patch('app.admin.routes.unsubscribe_from_community',
                   side_effect=lambda community, user: unsubscribed.append(user.id)), \
                patch('app.admin.routes.sleep'):
            unsubscribe_everyone_then_delete_task(community_id)

        assert unsubscribed == []
        db.session.expire_all()
        assert db.session.get(Community, community_id) is None

    def test_the_membership_rows_go_with_it(self, seeded):
        """A membership left behind would break the community's own deletion, by its foreign key."""
        community_id = seeded.remote.id

        with patch('app.admin.routes.unsubscribe_from_community'), \
                patch('app.admin.routes.sleep'):
            unsubscribe_everyone_then_delete_task(community_id)

        db.session.expire_all()
        assert CommunityMember.query.filter_by(community_id=community_id).count() == 0
        # the other community's membership is untouched
        assert CommunityMember.query.filter_by(
            community_id=seeded.local.id).count() == 1

    def test_a_failure_rolls_back_rather_than_leaving_it_half_deleted(self, seeded):
        """A failure before the end must not leave a community without its members, and must not be swallowed."""
        community_id = seeded.remote.id

        with patch('app.admin.routes.unsubscribe_from_community',
                   side_effect=Exception('the peer is unreachable')), \
                patch('app.admin.routes.sleep'):
            with pytest.raises(Exception, match='unreachable'):
                unsubscribe_everyone_then_delete_task(community_id)

        db.session.expire_all()
        assert db.session.get(Community, community_id) is not None
        assert CommunityMember.query.filter_by(community_id=community_id).count() == 2
