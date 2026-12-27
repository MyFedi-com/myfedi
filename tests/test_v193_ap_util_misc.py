"""Smaller ActivityPub rules: a community's contentRetention and taking back a vote the account may no longer cast
(app/activitypub/util.py), and a blocklist collection asked for by a remote address (app/activitypub/routes.py).
"""
import pytest

import app.activitypub.util as ap_util
from app import db
from app.activitypub.util import refresh_community_profile_task, undo_vote
from app.models import Community, Post, PostVote
from tests.factories import make_community, make_instance, make_post, make_post_vote, make_user, \
    seed_community_owner

PEER = 'peer.example'


def remote_community():
    """A community of the peer."""
    seed_community_owner(PEER)
    community = make_community('memes')
    community.ap_id = f'memes@{PEER}'
    community.ap_profile_id = f'https://{PEER}/c/memes'
    community.ap_public_url = f'https://{PEER}/c/memes'
    db.session.commit()
    return community


def group(**fields):
    """The peer's Group document for `remote_community`, with `fields` added."""
    document = {'type': 'Group', 'id': f'https://{PEER}/c/memes', 'preferredUsername': 'memes', 'name': 'Memes',
                'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'}}
    document.update(fields)
    return document


@pytest.mark.parametrize('sent, stored', [(-1, -1), (30, 30), (36500, 36500), (0, 7), (36501, 7),
                                          ('soon', 7)])
def test_only_a_sane_content_retention_is_stored(app, db_session, http_mock, sent, stored):
    community = remote_community()
    community.content_retention = 7  # a value out of range must leave this as it was
    db.session.commit()
    refresh_community_profile_task(community.id, group(contentRetention=sent))
    db.session.expire_all()
    refreshed = db.session.get(Community, community.id)
    assert refreshed.title == 'Memes'
    assert refreshed.content_retention == stored


@pytest.mark.usefixtures('site')
def test_no_collection_is_served_for_a_remote_blocklists_address(app):
    response = app.test_client().get('/b/theirs@peer.example/following',
                                     headers={'Accept': 'application/activity+json'})
    assert response.status_code == 400


@pytest.fixture
def voted(app, db_session):
    """A local post and a remote account that may vote on it."""
    seed_community_owner(PEER)
    community = make_community('probeland')
    author = make_user(make_instance('test.piefed.local', software='piefed'), 'author', local=True)
    voter = make_user(make_instance('remote.example'), 'faraway')
    post = make_post(community, author, ap_id='https://test.piefed.local/p/1')
    db.session.commit()
    return post, voter


@pytest.mark.parametrize('effect, rule', [(1, 'can_upvote'), (-1, 'can_downvote')])
def test_a_vote_the_account_may_no_longer_cast_is_not_taken_back(voted, monkeypatch, effect, rule):
    post, voter = voted
    make_post_vote(voter, post, effect)
    monkeypatch.setattr(ap_util, rule, lambda *args, **kwargs: False)
    assert undo_vote(None, post, post.ap_id, voter) is None
    assert PostVote.query.filter_by(user_id=voter.id, post_id=post.id).count() == 1
    assert db.session.get(Post, post.id) is not None
