"""Removing a follower. Mastodon's POST /api/v1/accounts/:id/remove_from_followers and the web profile's followers tab
both run app.shared.user.remove_follower: the follow's row goes with its counts, a remote follower's server gets a
Reject of its Follow, and the API answers with the Relationship.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import User, UserFollower
from app.oauth_server import tokens
from app.shared import user as shared_user
from tests.factories import make_instance, make_user
from tests.v193_helpers import csrf, logged_in


@pytest.fixture
def world(app, api_baseline):
    """A local member with an app token that may write follows."""
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'removerme', local=True, with_keys=True)
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'app': registered, 'headers': {'Authorization': f'Bearer {access}'}, 'client': app.test_client()}


def _remove(world, account_id, headers=None):
    return world['client'].post(f'/api/v1/accounts/{account_id}/remove_from_followers',
                                headers=headers or world['headers'])


def _remote_follower(me, name='farfollower', accepted=True):
    follower = make_user(make_instance(f'{name}.example'), name)
    db.session.add(UserFollower(local_user_id=me.id, remote_user_id=follower.id, is_inward=True, is_accepted=accepted))
    db.session.commit()
    return follower


def test_a_remote_follower_is_removed_and_its_server_told_by_a_reject(world):
    me = world['me']
    follower = _remote_follower(me)
    assert world['client'].get(f'/api/v1/accounts/relationships?id={follower.id}',
                               headers=world['headers']).get_json()[0]['followed_by'] is True
    with patch('app.activitypub.signature.send_post_request') as send:
        response = _remove(world, follower.id)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['followed_by'] is False and response.get_json()['id'] == str(follower.id)
    assert UserFollower.query.filter_by(local_user_id=me.id, remote_user_id=follower.id).count() == 0
    (call,) = send.call_args_list
    activity = call.args[1]
    assert activity['type'] == 'Reject' and activity['object']['type'] == 'Follow'
    assert activity['object']['actor'] == follower.public_url() and activity['actor'] == me.public_url()


def test_a_local_follower_is_removed_with_the_counts(world):
    me = world['me']
    neighbour = make_user(None, 'removerneighbour', local=True)
    db.session.add(UserFollower(local_user_id=neighbour.id, remote_user_id=me.id, is_inward=False, is_accepted=True))
    neighbour.num_following, me.num_followers = 1, 1
    db.session.commit()
    with patch('app.activitypub.signature.send_post_request') as send:
        body = _remove(world, neighbour.id).get_json()
    send.assert_not_called()
    assert body['followed_by'] is False
    db.session.expire_all()
    assert (db.session.get(User, neighbour.id).num_following, db.session.get(User, me.id).num_followers) == (0, 0)
    assert UserFollower.query.filter_by(local_user_id=neighbour.id, remote_user_id=me.id).count() == 0


def test_a_pending_local_request_goes_without_touching_the_counts(world):
    me = world['me']
    neighbour = make_user(None, 'removerasker', local=True)
    db.session.add(UserFollower(local_user_id=neighbour.id, remote_user_id=me.id, is_inward=False, is_accepted=None))
    db.session.commit()
    assert _remove(world, neighbour.id).get_json()['requested_by'] is False
    db.session.expire_all()
    assert db.session.get(User, me.id).num_followers == 0


def test_someone_who_does_not_follow_gets_the_relationship_and_nothing_is_sent(world):
    stranger = make_user(make_instance('stranger.example'), 'stranger')
    with patch('app.activitypub.signature.send_post_request') as send:
        response = _remove(world, stranger.id)
    assert response.status_code == 200 and response.get_json()['followed_by'] is False
    send.assert_not_called()
    assert shared_user.remove_follower(world['me'], world['me'].id) is False   # oneself: nothing to remove


def test_an_already_refused_follow_is_left_as_it_is(world):
    follower = _remote_follower(world['me'], 'refusedfollower', accepted=False)
    with patch('app.activitypub.signature.send_post_request') as send:
        _remove(world, follower.id)
    send.assert_not_called()
    assert UserFollower.query.filter_by(remote_user_id=follower.id, is_accepted=False).count() == 1


def test_nobody_and_a_row_hidden_here_are_one_answer(world):
    assert _remove(world, 99999999).status_code == 404
    assert _remove(world, 2 ** 40).status_code == 404
    follower = _remote_follower(world['me'], 'hiddenfollower')
    with patch('app.shared.user.found_here', return_value=None):   # hidden here, as found_here answers it
        assert shared_user.remove_follower(world['me'], follower.id) is False
    assert UserFollower.query.filter_by(remote_user_id=follower.id).count() == 1


def test_it_needs_the_follows_write_scope(world):
    reader, _refresh = tokens.issue_token(world['app'], world['me'], 'read')
    follower = _remote_follower(world['me'], 'scopedfollower')
    assert _remove(world, follower.id, {'Authorization': f'Bearer {reader}'}).status_code == 403


@pytest.fixture
def web(app, site, api_baseline):
    me = make_user(None, 'webremover', local=True, with_keys=True)
    db.session.commit()
    return me


def test_the_web_profile_offers_its_owner_a_remove_and_it_removes(app, web):
    follower = _remote_follower(web, 'webfollower')
    client = logged_in(app, web)
    page = client.get(f'/u/{web.user_name}').get_data(as_text=True)
    assert f'/user/follower/{follower.id}/remove' in page
    with patch('app.activitypub.signature.send_post_request') as send:
        response = client.post(f'/user/follower/{follower.id}/remove', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/u/{web.link()}')
    assert send.call_args.args[1]['type'] == 'Reject'
    assert UserFollower.query.filter_by(remote_user_id=follower.id).count() == 0
    again = client.post(f'/user/follower/{follower.id}/remove', data={'csrf_token': csrf(app, client)})
    assert again.status_code == 302


def test_another_viewer_sees_no_remove(app, web):
    follower = _remote_follower(web, 'webfollower2')
    viewer = make_user(None, 'webviewer', local=True)
    db.session.commit()
    page = logged_in(app, viewer).get(f'/u/{web.user_name}').get_data(as_text=True)
    assert f'/user/follower/{follower.id}/remove' not in page
