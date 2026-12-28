"""Local-only posts and comments in the owner's C2S outbox: the owner sees them, addressed to their community and never
to Public. The public outbox does not list them.
"""
from itertools import count

import pytest
from sqlalchemy import false

import app.activitypub.actor as activitypub_actor
import app.activitypub.routes as ap_routes
from app import db
from app.activitypub.routes import readers_create
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_STATUS_REVIEWING, VISIBILITY_FOLLOWERS
from app.models import Post, PostReply
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """Two local people, a full token for `me`, and four communities: microblogs, an open one, a local-only one (`here`)
    and a private one (`club`). Any fetch of a URL fails the test.
    """
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'lome', local=True, with_keys=True)
    other = make_user(None, 'loother', local=True, with_keys=True)
    microblogs = make_community('microblogs')
    microblogs.kind = COMMUNITY_KIND_MICROBLOGS
    cooking = make_community('cooking')
    here = make_community('here')
    here.local_only = True
    club = make_community('club')
    club.private, club.local_only = True, True
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'other': other, 'microblogs': microblogs, 'cooking': cooking, 'here': here, 'club': club,
            'token': access, 'client': app.test_client()}


def _post(community, author, local_only=False) -> Post:
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/lo{next(_SERIAL)}')
    post.local_only = local_only
    db.session.commit()
    return post


def _comment(post, author, local_only=False) -> PostReply:
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/lo{next(_SERIAL)}'
    reply.local_only = local_only
    db.session.commit()
    return reply


def _outbox(world, token=True) -> dict:
    """The first page of the outbox with its `totalItems`, read as the owner or as the public."""
    headers = {'Accept': AS}
    if token:
        headers['Authorization'] = f"Bearer {world['token']}"
    response = world['client'].get(f"/u/{world['me'].user_name}/outbox", headers=headers)
    assert response.status_code == 200
    if token:
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert response.headers['Vary'].startswith('Accept, Authorization')
    document = response.get_json()
    if 'orderedItems' not in document:
        document = world['client'].get(document['first'], headers=headers).get_json() | {
            'totalItems': document['totalItems']}
    return document


def _items(document) -> dict:
    return {item['object']['id']: item for item in document['orderedItems']}


def _addressed_to(item, community):
    """The Create and its object go to the community alone, never to Public."""
    obj = item['object']
    assert obj['to'] == [community.public_url()] and obj['cc'] == [], obj
    assert item['to'] == [community.public_url()] and item['cc'] == [], item
    assert PUBLIC not in str(item)
    assert 'searchableBy' not in obj
    assert obj['interactionPolicy'] == {'canQuote': {'automaticApproval': [item['actor']]}}
    assert obj.get('audience', community.public_url()) == community.public_url()


def test_the_owner_lists_their_posts_and_comments_in_a_local_only_community_and_the_public_does_not(world):
    post = _post(world['here'], world['me'], local_only=True)
    theirs = _post(world['here'], world['other'], local_only=True)
    reply = _comment(theirs, world['me'], local_only=True)
    own = _items(_outbox(world))
    assert set(own) == {post.ap_id, reply.ap_id}
    _addressed_to(own[post.ap_id], world['here'])
    _addressed_to(own[reply.ap_id], world['here'])
    public = _outbox(world, token=False)
    assert public['totalItems'] == 0 and public['orderedItems'] == []


def test_every_kind_of_local_only_post_is_listed_each_to_its_community(world, monkeypatch):
    monkeypatch.setattr('app.microblog_feed.shows_community_posts', lambda user: True)
    private_microblog = _post(world['microblogs'], world['me'], local_only=True)  # stamped, in an open community
    unstamped = _post(world['here'], world['me'])  # an older row, not stamped
    under_stamped = _comment(_post(world['cooking'], world['other'], local_only=True), world['me'])
    open_one = _post(world['cooking'], world['me'])
    own = _items(_outbox(world))
    assert set(own) == {private_microblog.ap_id, unstamped.ap_id, under_stamped.ap_id, open_one.ap_id}
    _addressed_to(own[private_microblog.ap_id], world['microblogs'])
    _addressed_to(own[unstamped.ap_id], world['here'])
    _addressed_to(own[under_stamped.ap_id], world['cooking'])
    assert PUBLIC in own[open_one.ap_id]['to'], 'an open post in an open community is addressed as before'
    assert _outbox(world, token=False)['totalItems'] == 1


def test_the_outboxs_other_gates_still_hold(world):
    deleted = _post(world['here'], world['me'], local_only=True)
    deleted.deleted = True
    reviewing = _post(world['here'], world['me'], local_only=True)
    reviewing.status = POST_STATUS_REVIEWING
    banned = make_community('banned')
    banned.local_only, banned.banned = True, True
    db.session.commit()
    in_banned = _post(banned, world['me'], local_only=True)
    under_deleted = _comment(deleted, world['me'], local_only=True)
    deleted_reply = _comment(_post(world['here'], world['other'], local_only=True), world['me'], local_only=True)
    deleted_reply.deleted = True
    db.session.commit()
    assert set(_items(_outbox(world))) == set(), (in_banned, under_deleted)


def test_followers_only_ones_follow_the_owners_view_and_stay_addressed_as_pushed(world):
    mine = _post(world['microblogs'], world['me'], local_only=True)
    mine.visibility = VISIBILITY_FOLLOWERS
    stranger = _post(world['microblogs'], world['other'], local_only=True)
    stranger.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    closed = _comment(stranger, world['me'], local_only=True)
    closed.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    own = _items(_outbox(world))
    assert set(own) == {mine.ap_id}, 'not the comment under a followers-only post they cannot open'
    assert PUBLIC not in str(own[mine.ap_id])
    assert own[mine.ap_id]['object']['to'] == [world['me'].followers_url()]


def test_a_private_community_only_while_they_are_a_member_who_is_not_banned(world):
    post = _post(world['club'], world['me'], local_only=True)
    reply = _comment(_post(world['club'], world['other'], local_only=True), world['me'], local_only=True)
    assert _items(_outbox(world)) == {}, 'not a member'
    member = make_community_member(world['me'], world['club'])
    db.session.commit()
    own = _items(_outbox(world))
    assert set(own) == {post.ap_id, reply.ap_id}
    _addressed_to(own[post.ap_id], world['club'])
    member.is_banned = True
    db.session.commit()
    assert _items(_outbox(world)) == {}, 'banned there'
    member.is_banned = False
    db.session.commit()
    assert set(_items(_outbox(world))) == {post.ap_id, reply.ap_id}, 'unbanned'


def test_what_this_storefront_hides_from_a_signed_in_reader_stays_out(world, monkeypatch):
    """A domain may hide content from everyone it serves, so the outbox must ask as for a signed-in reader."""
    hidden_post = _post(world['here'], world['me'], local_only=True)
    shown_post = _post(world['here'], world['me'], local_only=True)
    hidden_reply = _comment(shown_post, world['me'], local_only=True)
    asked = []

    def hiding(model, signed_in=None):
        asked.append((model, signed_in))
        return model.id == (hidden_post.id if model is Post else hidden_reply.id)
    monkeypatch.setattr(ap_routes, 'hidden_here_clause', hiding)
    assert set(_items(_outbox(world))) == {shown_post.ap_id}
    assert (Post, True) in asked and (PostReply, True) in asked
    monkeypatch.setattr(ap_routes, 'hidden_here_clause', lambda model, signed_in=None: false())
    assert set(_items(_outbox(world))) == {hidden_post.ap_id, shown_post.ap_id, hidden_reply.ap_id}


def test_every_owner_read_addresses_what_stays_here_to_its_community(world):
    """The inbox and a community's posts are built by `readers_create` too."""
    theirs = _post(world['here'], world['other'])  # not stamped
    _addressed_to(readers_create(theirs), world['here'])
    in_club = _post(world['club'], world['other'], local_only=True)
    _addressed_to(readers_create(in_club), world['club'])
    reply = _comment(_post(world['cooking'], world['other']), world['other'], local_only=True)
    _addressed_to(readers_create(reply), world['cooking'])
    open_reply = _comment(_post(world['cooking'], world['other']), world['other'])
    assert PUBLIC in readers_create(open_reply)['to']
