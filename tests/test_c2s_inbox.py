"""The C2S inbox read, stage 2 (spec docs/superpowers/specs/2026-12-19-c2s-inbox-read-design.md §5): the owner
reads their feed, built on request, as an OrderedCollection of Create activities."""
from datetime import datetime, timedelta
from itertools import count

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS
from app.constants import COMMUNITY_KIND_MICROBLOGS, VISIBILITY_FOLLOWERS
from app.mastodon.ids import status_id
from app.models import CommunityMember, Site
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_follow, make_post, make_post_reply, \
    make_user, make_user_block

_SERIAL = count()
AS = 'application/activity+json'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
_NOW = datetime(2026, 12, 1, 12, 0, 0)


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):
        raise AssertionError('the inbox read fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'inboxme', local=True, with_keys=True)
    friend = make_user(None, 'inboxfriend', local=True, with_keys=True)
    stranger = make_user(None, 'inboxstranger', local=True, with_keys=True)
    for person in (me, friend, stranger):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    microblogs = make_community('microblogs')
    microblogs.kind = COMMUNITY_KIND_MICROBLOGS
    cooking = make_community('cooking')
    gardening = make_community('gardening')
    db.session.commit()
    make_follow(me, friend)
    make_community_member(me, cooking)
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'friend': friend, 'stranger': stranger, 'microblogs': microblogs, 'cooking': cooking,
            'gardening': gardening, 'app': registered, 'token': access, 'client': app.test_client()}


def _inbox(user, query='') -> str:
    return f'/u/{user.user_name}/inbox{query}'


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _page(world, query='?page=true') -> dict:
    response = _get(world, _inbox(world['me'], query), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _ids(page) -> list[str]:
    return [item['object']['id'] for item in page['orderedItems']]


def _post(world, community, author, minutes=0, **fields):
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/inbox{next(_SERIAL)}', **fields)
    post.posted_at = post.created_at = _NOW + timedelta(minutes=minutes)
    db.session.commit()
    return post


def _comment(post, author, minutes=0):
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/inbox{next(_SERIAL)}'
    reply.posted_at = reply.created_at = _NOW + timedelta(minutes=minutes)
    db.session.commit()
    return reply


# ------------------------------------------------------------------------------------------------- I1 and I2


def test_the_collection_names_its_first_page_and_is_private(world):
    response = _get(world, _inbox(world['me']), world['token'])
    assert response.status_code == 200 and response.mimetype == AS
    document = response.get_json()
    inbox = f"{world['me'].public_url()}/inbox"
    assert document['type'] == 'OrderedCollection' and document['id'] == inbox
    assert document['first'] == f'{inbox}?page=true' and 'totalItems' not in document
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in response.headers['Vary']


def test_a_browser_is_sent_to_the_persons_page(world):
    response = _get(world, _inbox(world['me']), world['token'], accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_pages_run_newest_first_by_a_cursor_that_new_items_do_not_shift(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    oldest, middle, newest = (_post(world, world['microblogs'], world['friend'], minutes=m) for m in (1, 2, 3))
    first = _page(world)
    inbox = f"{world['me'].public_url()}/inbox"
    assert first['type'] == 'OrderedCollectionPage' and first['partOf'] == inbox
    assert first['id'] == f'{inbox}?page=true'
    assert _ids(first) == [newest.ap_id, middle.ap_id]
    assert first['next'] == f'{inbox}?page=true&max_id={status_id(middle)}'
    _post(world, world['microblogs'], world['friend'], minutes=4)   # arrives between the two reads
    second = _page(world, first['next'].replace(inbox, ''))
    assert _ids(second) == [oldest.ap_id] and 'next' not in second
    assert second['id'] == first['next']


def test_a_cursor_that_is_no_status_id_is_the_first_page(world):
    post = _post(world, world['microblogs'], world['friend'])
    page = _page(world, '?page=true&max_id=notanid')
    assert _ids(page) == [post.ap_id] and page['id'].endswith('?page=true')


def test_a_cursor_naming_what_the_owner_may_not_read_pages_from_its_second(world):
    before = _post(world, world['microblogs'], world['friend'], minutes=4)
    hidden = _post(world, world['gardening'], world['stranger'], minutes=5)
    hidden.visibility = VISIBILITY_FOLLOWERS
    _post(world, world['microblogs'], world['friend'], minutes=6)
    db.session.commit()
    assert _ids(_page(world, f'?page=true&max_id={status_id(hidden)}')) == [before.ap_id]


# --------------------------------------------------------------------------------------------------------- I3


def test_it_holds_people_followed_and_joined_communities_once_each(world):
    world['friend'].microblog_feed = 'all'   # their comments are in their feed (app.microblog_feed)
    followed = _post(world, world['microblogs'], world['friend'], minutes=1)
    joined = _post(world, world['cooking'], world['stranger'], minutes=2)
    both = _post(world, world['cooking'], world['friend'], minutes=3)   # a followed person in a joined community
    their_comment = _comment(_post(world, world['gardening'], world['stranger'], minutes=4), world['friend'],
                             minutes=5)
    _post(world, world['gardening'], world['stranger'], minutes=6)   # neither followed nor joined
    _post(world, world['cooking'], world['me'], minutes=7)   # the owner's own: their outbox
    _comment(followed, world['me'], minutes=8)
    _comment(joined, world['stranger'], minutes=9)   # a joined community's comments are not its posts
    assert _ids(_page(world)) == [their_comment.ap_id, both.ap_id, joined.ap_id, followed.ap_id]


def test_a_banned_membership_and_blocked_people_are_left_out(world):
    _post(world, world['cooking'], world['stranger'])
    membership = CommunityMember.query.filter_by(user_id=world['me'].id, community_id=world['cooking'].id).one()
    membership.is_banned = True
    blocked = make_user(None, 'inboxblocked', local=True)
    make_follow(world['me'], blocked)
    make_user_block(world['me'], blocked)
    db.session.commit()
    _post(world, world['microblogs'], blocked)
    assert _ids(_page(world)) == []


def test_followers_only_posts_of_people_followed_are_in_it_and_others_are_not(world):
    theirs = _post(world, world['microblogs'], world['friend'], minutes=1)
    stranger = _post(world, world['cooking'], world['stranger'], minutes=2)
    for post in (theirs, stranger):
        post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    assert _ids(_page(world)) == [theirs.ap_id]


# --------------------------------------------------------------------------------------------------------- I4


def test_items_are_creates_naming_the_community_as_audience(world):
    world['friend'].microblog_feed = 'all'
    post = _post(world, world['cooking'], world['stranger'], minutes=1)
    reply = _comment(post, world['friend'], minutes=2)
    created_reply, created_post = _page(world)['orderedItems']
    assert created_post['type'] == 'Create' and created_post['audience'] == world['cooking'].public_url()
    assert created_post['object']['id'] == post.ap_id and PUBLIC in created_post['to']
    assert created_reply['object']['inReplyTo'] == post.ap_id
    assert created_reply['object']['id'] == reply.ap_id


def test_a_followers_only_comment_never_names_public(world):
    post = _post(world, world['microblogs'], world['friend'], minutes=1)
    post.visibility = VISIBILITY_FOLLOWERS
    reply = _comment(post, world['friend'], minutes=2)
    reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    created = _page(world)['orderedItems'][0]
    assert created['object']['id'] == reply.ap_id
    for document in (created, created['object']):
        assert PUBLIC not in document['to'] + document['cc']
    assert created['object']['to'] == [world['friend'].followers_url()]
    assert 'audience' not in created['object']


def test_a_remote_followers_only_object_is_addressed_to_its_authors_followers(world):
    remote = make_user(None, 'inboxfar', local=True)
    remote.ap_id = 'inboxfar@far.example'
    remote.ap_followers_url = 'https://far.example/u/inboxfar/followers'
    make_follow(world['me'], remote)
    post = _post(world, world['microblogs'], remote)
    post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    created = _page(world)['orderedItems'][0]
    assert created['object']['to'] == ['https://far.example/u/inboxfar/followers']
    assert created['object']['cc'] == [] and 'audience' not in created['object']
    assert PUBLIC not in created['to'] + created['cc']


# --------------------------------------------------------------------------------------------------------- I5


def test_no_token_or_one_that_does_not_check_out_is_401(world):
    for token in (None, 'nonsense'):
        response = _get(world, _inbox(world['me']), token)
        assert response.status_code == 401
        assert response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'


def test_another_persons_token_or_an_apps_is_403(world):
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read')
    for token in (theirs, apps):
        assert _get(world, _inbox(world['me'], '?page=true'), token).status_code == 403


def test_the_owners_token_without_read_is_403_with_the_scope(world):
    writer, _refresh = tokens.issue_token(world['app'], world['me'], 'write')
    response = _get(world, _inbox(world['me']), writer)
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']


def test_nobodys_inbox_is_404(world):
    assert _get(world, '/u/nobodyhere/inbox', world['token']).status_code == 404


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    assert 'activitypub.read_user_inbox' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    post = _post(world, world['microblogs'], world['friend'])
    assert _ids(_page(world)) == [post.ap_id]
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read')
    for token in (theirs, None):
        response = _get(world, _inbox(world['me']), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


def test_a_peer_still_posts_to_the_inbox(world):
    # the GET is added beside the federation POST, which keeps its own route
    response = world['client'].post(_inbox(world['me']), data='{}', content_type=AS)
    assert response.status_code != 405


# --------------------------------------------------------------------------------------------------------- I6


def test_the_owners_outbox_lists_their_comments_under_their_followers_only_posts(world):
    mine = _post(world, world['microblogs'], world['me'], minutes=1)
    mine.visibility = VISIBILITY_FOLLOWERS
    reply = _comment(mine, world['me'], minutes=2)
    reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    own = _get(world, f"/u/{world['me'].user_name}/outbox", world['token']).get_json()
    items = {item['object']['id']: item for item in own['orderedItems']}
    assert set(items) == {mine.ap_id, reply.ap_id}
    created = items[reply.ap_id]
    assert PUBLIC not in created['to'] + created['cc'] + created['object']['to'] + created['object']['cc']
    public = _get(world, f"/u/{world['me'].user_name}/outbox").get_json()
    assert public['totalItems'] == 0


def test_the_owners_outbox_lists_their_comments_under_followers_only_posts_they_can_open(world):
    followed = _post(world, world['microblogs'], world['friend'], minutes=1)
    unfollowed = _post(world, world['microblogs'], world['stranger'], minutes=2)
    for post in (followed, unfollowed):
        post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    open_reply = _comment(followed, world['me'], minutes=3)
    closed_reply = _comment(unfollowed, world['me'], minutes=4)
    for reply in (open_reply, closed_reply):
        reply.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    own = _get(world, f"/u/{world['me'].user_name}/outbox", world['token']).get_json()
    items = {item['object']['id']: item for item in own['orderedItems']}
    assert set(items) == {open_reply.ap_id}, 'not the one under a post they can no longer open'
    created = items[open_reply.ap_id]
    assert PUBLIC not in created['to'] + created['cc'] + created['object']['to'] + created['object']['cc']
    assert created['object']['inReplyTo'] == followed.ap_id
    public = _get(world, f"/u/{world['me'].user_name}/outbox").get_json()
    assert public['totalItems'] == 0
