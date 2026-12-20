"""The C2S comment read, stage 7 (spec docs/superpowers/specs/2026-12-20-c2s-comments-read-design.md §5): the owner
reads a post's comments as this server shows them, threaded, oldest first."""
from itertools import count

import pytest

from app import cache, db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS
from app.activitypub.routes import readers_create
from app.constants import VISIBILITY_FOLLOWERS
from app.models import Site, UserBlock
from app.oauth_server import tokens
from app.utils import blocked_users
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'threadme', local=True, with_keys=True)
    other = make_user(None, 'threadother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    db.session.commit()
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    follows, _refresh = tokens.issue_token(registered, me, 'read:follows')
    community = make_community('threadcommunity')
    post = make_post(community, other, ap_id=f'https://test.piefed.local/post/th{next(_SERIAL)}')
    return {'me': me, 'other': other, 'app': registered, 'statuses': statuses, 'follows': follows,
            'community': community, 'post': post, 'client': app.test_client()}


def _comment(world, parent=None, author=None, **columns):
    reply = make_post_reply(world['post'], author or world['other'], body=f'comment {next(_SERIAL)}')
    reply.ap_id = f'https://test.piefed.local/comment/th{reply.id}'
    if parent is not None:
        reply.parent_id = parent.id
        reply.depth = (parent.depth or 0) + 1
    for column, value in columns.items():
        setattr(reply, column, value)
    db.session.commit()
    return reply


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _address(world, post=None) -> str:
    return f"{world['me'].public_url()}/posts/{(post or world['post']).id}/comments"


def _path(world, post=None, query='') -> str:
    return f"/u/{world['me'].user_name}/posts/{(post or world['post']).id}/comments{query}"


def _thread(world, post=None) -> list[str]:
    """The ids of every comment the collection lists, page after page."""
    seen, query = [], '?page=1'
    while True:
        response = _get(world, _path(world, post, query), world['statuses'])
        assert response.status_code == 200, response.get_data(as_text=True)
        page = response.get_json()
        seen += [item['object']['id'] for item in page['orderedItems']]
        if 'next' not in page:
            return seen
        query = page['next'].replace(_address(world, post), '')


# ------------------------------------------------------------------------------------------------------------- C1


def test_a_listed_post_or_comment_names_its_posts_comments_and_the_term_is_defined(world):
    comment = _comment(world)
    assert readers_create(world['post'], world['me'])['object']['comments'] == _address(world)
    assert readers_create(comment, world['me'])['object']['comments'] == _address(world)   # its post's
    assert 'comments' not in readers_create(world['post'])['object']
    page = _get(world, f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true",
                world['statuses']).get_json()
    assert page['orderedItems'][0]['object']['comments'] == _address(world)
    terms = next(part for part in page['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['comments'] == {'@id': 'c2s:comments', '@type': '@id'}


def test_the_owners_outbox_names_comments_and_the_public_one_does_not(world):
    mine = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/th{next(_SERIAL)}')
    own = _get(world, f"/u/{world['me'].user_name}/outbox?page=1", world['statuses']).get_json()
    assert own['orderedItems'][0]['object']['comments'] == _address(world, mine)
    assert any(isinstance(part, dict) and 'comments' in part for part in own['@context'])
    public = _get(world, f"/u/{world['me'].user_name}/outbox?page=1").get_json()
    assert 'comments' not in str(public)   # readers_create without an owner names none (the first test)


# ------------------------------------------------------------------------------------------------------------- C2


def test_depth_first_each_level_oldest_first_in_numbered_pages(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    first = _comment(world)
    second = _comment(world)
    under_first = _comment(world, parent=first)
    under_that = _comment(world, parent=under_first)
    later_under_first = _comment(world, parent=first)
    assert _thread(world) == [row.ap_id for row in (first, under_first, under_that, later_under_first, second)]
    collection = _get(world, _path(world), world['statuses']).get_json()
    assert collection['type'] == 'OrderedCollection' and collection['id'] == _address(world)
    assert collection['totalItems'] == 5 and collection['first'] == f"{_address(world)}?page=1"
    assert 'orderedItems' not in collection
    page = _get(world, _path(world, query='?page=2'), world['statuses']).get_json()
    assert page['type'] == 'OrderedCollectionPage' and page['partOf'] == _address(world)
    assert page['prev'] == f"{_address(world)}?page=1" and page['next'] == f"{_address(world)}?page=3"
    item = page['orderedItems'][0]
    assert item['type'] == 'Create' and item['object']['inReplyTo'] == under_first.ap_id
    assert item['object']['comments'] == _address(world)
    assert _get(world, _path(world, query='?page=9'), world['statuses']).get_json()['orderedItems'] == []
    for bad in ('0', 'x', '²', '9' * 16):
        assert _get(world, _path(world, query=f'?page={bad}'), world['statuses']).status_code == 400


# ------------------------------------------------------------------------------------------------------------- C3


def test_deleted_blocked_and_unviewable_comments_go_with_everything_below_them(world):
    kept = _comment(world)
    deleted = _comment(world, deleted=True)
    _comment(world, parent=deleted)
    stranger = make_user(None, 'threadstranger', local=True)
    blocked = _comment(world, author=stranger)
    _comment(world, parent=blocked)
    hidden = _comment(world, visibility=VISIBILITY_FOLLOWERS)   # followers-only, and the owner follows nobody
    _comment(world, parent=hidden)
    db.session.add(UserBlock(blocker_id=world['me'].id, blocked_id=stranger.id))
    db.session.commit()
    cache.delete_memoized(blocked_users, world['me'].id)
    assert _thread(world) == [kept.ap_id]


# ------------------------------------------------------------------------------------------------------------- C4


def test_a_post_they_may_not_open_or_that_does_not_exist_is_404(world):
    deleted = make_post(world['community'], world['other'], ap_id=f'https://test.piefed.local/post/th{next(_SERIAL)}')
    deleted.deleted = True
    private = make_community('threadprivate')
    private.private = True
    db.session.commit()
    closed = make_post(private, world['other'], ap_id=f'https://test.piefed.local/post/th{next(_SERIAL)}')
    for post_id in (deleted.id, closed.id, 99999999, 2 ** 40):
        response = _get(world, f"/u/{world['me'].user_name}/posts/{post_id}/comments?page=1", world['statuses'])
        assert response.status_code == 404


def test_a_remote_posts_comments_are_this_servers(world):
    remote = make_user(make_instance('remote.example'), 'threadremote', local=False)
    post = make_post(world['community'], remote, ap_id='https://remote.example/post/1')
    world['post'] = post
    comment = _comment(world, author=remote)
    assert _thread(world, post) == [comment.ap_id]


# ------------------------------------------------------------------------------------------------------------- C5


def test_who_may_read(world):
    path = _path(world, query='?page=1')
    for token in (None, 'nonsense'):
        response = _get(world, path, token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:statuses')
    for token in (theirs, apps):
        assert _get(world, path, token).status_code == 403
    response = _get(world, path, world['follows'])
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']
    response = _get(world, path, world['statuses'])
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Vary'].startswith('Accept, Authorization')
    browser = _get(world, path, world['statuses'], accept='text/html')
    assert browser.status_code == 302 and browser.headers['Location'].endswith(f"/post/{world['post'].id}")


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    assert 'activitypub.user_post_comments' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    comment = _comment(world)
    assert _thread(world) == [comment.ap_id]
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    for token in (theirs, None):
        response = _get(world, _path(world, query='?page=1'), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'
