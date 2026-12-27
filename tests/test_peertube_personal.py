"""A person's own records from PeerTube's app: blocks of accounts and servers through the shared block code, the
blocklist status, one subscription, their sessions, their votes on videos, and a person's followers under their privacy
setting.
"""
import pytest

from app import db
from app.models import (BannedInstances, CommunityMember, InstanceBlock, OAuthToken, PostVote, UserBlock,
                        UserFollower)
from app.oauth_server import tokens
from tests.factories import make_instance, make_user
from tests.peertube_world import build, call, token_for


@pytest.fixture
def world(app, api_baseline):
    built = build(app, 'ptpe')
    built['peer'] = make_instance('peer.example')
    db.session.commit()
    return built


def test_accounts_are_blocked_listed_and_unblocked(world):
    target = world['author']
    assert call(world, 'post', '/api/v1/users/me/blocklist/accounts',
                json={'accountName': target.user_name}).status_code == 204
    assert UserBlock.query.filter_by(blocker_id=world['person'].id, blocked_id=target.id).count() == 1
    body = call(world, 'get', '/api/v1/users/me/blocklist/accounts').get_json()
    assert body['total'] == 1 and body['data'][0]['blockedAccount']['id'] == target.id
    status = call(world, 'get', f'/api/v1/blocklist/status?accounts={target.user_name},nobodyhere').get_json()
    assert status['accounts'][target.user_name] == {'blockedByServer': False, 'blockedByUser': True}
    assert status['accounts']['nobodyhere'] == {'blockedByServer': False, 'blockedByUser': False}
    assert call(world, 'delete', f'/api/v1/users/me/blocklist/accounts/{target.user_name}').status_code == 204
    assert UserBlock.query.filter_by(blocker_id=world['person'].id).count() == 0
    assert call(world, 'delete', f'/api/v1/users/me/blocklist/accounts/{target.user_name}').status_code == 404


def test_blocking_nobody_or_oneself_is_refused(world):
    assert call(world, 'post', '/api/v1/users/me/blocklist/accounts', json={'accountName': 'nobodyhere'}) \
        .status_code == 404
    assert call(world, 'post', '/api/v1/users/me/blocklist/accounts', json={'accountName': 5}).status_code == 404
    response = call(world, 'post', '/api/v1/users/me/blocklist/accounts',
                    json={'accountName': world['person'].user_name})
    assert response.status_code == 400


def test_servers_are_blocked_listed_and_unblocked(world):
    assert call(world, 'post', '/api/v1/users/me/blocklist/servers', json={'host': 'Peer.Example'}).status_code == 204
    assert InstanceBlock.query.filter_by(user_id=world['person'].id, instance_id=world['peer'].id).count() == 1
    body = call(world, 'get', '/api/v1/users/me/blocklist/servers').get_json()
    assert body['total'] == 1 and body['data'][0]['blockedServer'] == {'host': 'peer.example'}
    status = call(world, 'get', '/api/v1/blocklist/status?hosts=peer.example').get_json()
    assert status['hosts']['peer.example'] == {'blockedByServer': False, 'blockedByUser': True}
    assert call(world, 'delete', '/api/v1/users/me/blocklist/servers/peer.example').status_code == 204
    assert call(world, 'delete', '/api/v1/users/me/blocklist/servers/peer.example').status_code == 404
    assert call(world, 'delete', '/api/v1/users/me/blocklist/servers/unknown.example').status_code == 404


def test_an_unknown_server_is_not_blocked(world):
    for host in ('unknown.example', '', None):
        response = call(world, 'post', '/api/v1/users/me/blocklist/servers', json={'host': host})
        assert response.status_code == 400


def test_the_status_says_which_hosts_the_site_banned_signed_out_too(world):
    db.session.add(BannedInstances(domain='peer.example'))
    db.session.commit()
    status = call(world, 'get', '/api/v1/blocklist/status?hosts[]=peer.example&hosts[]=other.example',
                  headers=None).get_json()
    assert status['hosts'] == {'peer.example': {'blockedByServer': True, 'blockedByUser': False},
                               'other.example': {'blockedByServer': False, 'blockedByUser': False}}
    assert status['accounts'] == {}


def test_a_refused_server_block_is_a_400(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception('You cannot block your own instance')
    monkeypatch.setattr('app.peertube.blocklist.block_remote_instance', refuse)
    response = call(world, 'post', '/api/v1/users/me/blocklist/servers', json={'host': 'peer.example'})
    assert response.status_code == 400 and 'own instance' in response.get_json()['detail']


def test_one_subscription_is_the_channel_when_joined(world):
    path = f"/api/v1/users/me/subscriptions/{world['community'].name}"
    assert call(world, 'get', path).status_code == 404
    db.session.add(CommunityMember(user_id=world['person'].id, community_id=world['community'].id))
    db.session.commit()
    assert call(world, 'get', path).get_json()['id'] == world['community'].id
    assert call(world, 'get', '/api/v1/users/me/subscriptions/nobodyhere').status_code == 404


def test_sessions_are_ones_own_tokens_on_this_domain(world):
    local, _secret = tokens.local_client()
    tokens.issue_token(local, world['person'], tokens.LOCAL_CLIENT_SCOPE)
    other = tokens.issue_token(local, world['author'], tokens.LOCAL_CLIENT_SCOPE)
    assert other
    base = f"/api/v1/users/{world['person'].id}/token-sessions"
    body = call(world, 'get', base).get_json()
    assert body['total'] == 2 and sum(1 for row in body['data'] if row['currentSession']) == 1
    assert body['data'][0]['loginIP'] is None and body['data'][0]['loginDevice']
    assert call(world, 'get', f"/api/v1/users/{world['author'].id}/token-sessions").status_code == 403
    spare = next(row['id'] for row in body['data'] if not row['currentSession'])
    assert call(world, 'get', f'{base}/{spare}/revoke').status_code == 200
    assert db.session.get(OAuthToken, spare).revoked_at is not None
    assert call(world, 'get', f'{base}/{spare}/revoke').status_code == 404
    theirs = OAuthToken.query.filter_by(user_id=world['author'].id).first().id
    assert call(world, 'get', f'{base}/{theirs}/revoke').status_code == 404
    assert call(world, 'get', f"/api/v1/users/{world['author'].id}/token-sessions/{theirs}/revoke") \
        .status_code == 403


def test_ratings_are_ones_own_votes_on_videos(world):
    db.session.add(PostVote(user_id=world['person'].id, author_id=world['author'].id, post_id=world['post'].id,
                            effect=1))
    db.session.commit()
    path = f"/api/v1/accounts/{world['person'].user_name}/ratings"
    body = call(world, 'get', path).get_json()
    assert body['total'] == 1 and body['data'][0]['rating'] == 'like'
    assert body['data'][0]['video']['id'] == world['post'].id
    assert call(world, 'get', f'{path}?rating=dislike').get_json()['total'] == 0
    assert call(world, 'get', f'{path}?rating=like').get_json()['total'] == 1
    vote = PostVote.query.filter_by(user_id=world['person'].id).one()
    vote.effect = -1
    db.session.commit()
    assert call(world, 'get', path).get_json()['data'][0]['rating'] == 'dislike'
    assert call(world, 'get', f"/api/v1/accounts/{world['author'].user_name}/ratings").status_code == 403
    assert call(world, 'get', '/api/v1/accounts/nobodyhere/ratings').status_code == 404


def test_a_persons_followers_under_their_setting(world):
    follower = make_user(None, 'ptpefollower', local=True)
    db.session.add(UserFollower(local_user_id=follower.id, remote_user_id=world['author'].id, is_inward=False,
                                is_accepted=True))
    db.session.commit()
    path = f"/api/v1/accounts/{world['author'].user_name}/followers"
    body = call(world, 'get', path, headers=None).get_json()
    assert body['total'] == 1 and body['data'][0]['follower']['id'] == follower.id
    world['author'].profile_followers = 'count'
    db.session.commit()
    assert call(world, 'get', path, headers=None).get_json() == {'total': 0, 'data': []}
    assert call(world, 'get', path, headers=token_for(world['author'])).get_json()['total'] == 1   # one's own
    assert call(world, 'get', '/api/v1/accounts/nobodyhere/followers').status_code == 404
