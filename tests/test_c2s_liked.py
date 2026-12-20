"""The C2S liked read, stage 3 (spec docs/superpowers/specs/2026-12-19-c2s-liked-read-design.md §5): the owner reads
their likes, newest first, as an OrderedCollection of Like activities; anyone else keeps the count."""
from datetime import datetime, timedelta
from itertools import count

import pytest

from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS
from app.models import Site
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_post_reply, make_post_reply_vote, make_post_vote, \
    make_user

_SERIAL = count()
AS = 'application/activity+json'
_NOW = datetime(2026, 12, 1, 12, 0, 0)


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'likedme', local=True, with_keys=True)
    friend = make_user(None, 'likedfriend', local=True, with_keys=True)
    for person in (me, friend):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    cooking = make_community('likedcooking')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read:favourites')
    return {'me': me, 'friend': friend, 'cooking': cooking, 'app': registered, 'token': access,
            'client': app.test_client()}


def _liked(user, query='') -> str:
    return f'/u/{user.user_name}/liked{query}'


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _page(world, query='?page=true') -> dict:
    response = _get(world, _liked(world['me'], query), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _objects(page) -> list[str]:
    return [item['object'] for item in page['orderedItems']]


def _post(world):
    post = make_post(world['cooking'], world['friend'], ap_id=f'https://test.piefed.local/post/liked{next(_SERIAL)}')
    db.session.commit()
    return post


def _comment(world):
    reply = make_post_reply(_post(world), world['friend'])
    reply.ap_id = f'https://test.piefed.local/comment/liked{next(_SERIAL)}'
    db.session.commit()
    return reply


def _like(world, target, minutes, effect=1.0, user=None):
    make = make_post_vote if hasattr(target, 'title') else make_post_reply_vote
    vote = make(user or world['me'], target, effect)
    vote.created_at = _NOW + timedelta(minutes=minutes) if minutes is not None else None
    db.session.commit()
    return vote


# ------------------------------------------------------------------------------------------------- L1 and L2


def test_the_collection_names_its_first_page_and_is_private(world):
    response = _get(world, _liked(world['me']), world['token'])
    assert response.status_code == 200 and response.mimetype == AS
    document = response.get_json()
    liked = f"{world['me'].public_url()}/liked"
    assert document['type'] == 'OrderedCollection' and document['id'] == liked
    assert document['first'] == f'{liked}?page=true' and 'totalItems' not in document
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in response.headers['Vary']


def test_a_browser_is_sent_to_the_persons_page(world):
    response = _get(world, _liked(world['me']), world['token'], accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_pages_run_newest_first_across_posts_and_comments_by_a_cursor(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    oldest, middle, newest = _post(world), _comment(world), _post(world)
    _like(world, oldest, 1)
    _like(world, middle, 2)
    _like(world, newest, 3)
    first = _page(world)
    liked = f"{world['me'].public_url()}/liked"
    assert first['type'] == 'OrderedCollectionPage' and first['partOf'] == liked
    assert first['id'] == f'{liked}?page=true'
    assert _objects(first) == [newest.ap_id, middle.ap_id]
    assert first['next'].startswith(f'{liked}?page=true&max_id=')   # an opaque keyset cursor (L2)
    _like(world, _post(world), 4)   # a like made between the two reads
    second = _page(world, first['next'].replace(liked, ''))
    assert _objects(second) == [oldest.ap_id] and 'next' not in second
    assert second['id'] == first['next']


def test_likes_at_one_time_page_without_a_gap_or_a_repeat(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    targets = [_post(world), _comment(world), _post(world), _comment(world)]
    for target in targets:
        _like(world, target, 5)
    seen, query = [], '?page=true'
    liked = f"{world['me'].public_url()}/liked"
    while True:
        page = _page(world, query)
        seen += _objects(page)
        if 'next' not in page:
            break
        query = page['next'].replace(liked, '')
    assert sorted(seen) == sorted(target.ap_id for target in targets) and len(seen) == len(targets)
    kinds = ['post' if '/post/' in seen_id else 'comment' for seen_id in seen]
    assert kinds == ['post', 'post', 'comment', 'comment']   # a post before a comment at one time


def test_a_cursor_that_does_not_parse_is_the_first_page(world):
    post = _post(world)
    _like(world, post, 1)
    for cursor in ('nonsense', '12-x3', '1-p', '', '99999999999999999-p1%0A'):   # %0A: a trailing newline
        page = _page(world, f'?page=true&max_id={cursor}')
        assert _objects(page) == [post.ap_id]
        assert page['id'] == f"{world['me'].public_url()}/liked?page=true"


# --------------------------------------------------------------------------------------------------- L3 and L4


def test_it_holds_current_likes_only_not_downvotes_undone_votes_deleted_objects_or_others(world):
    kept, down, undone, gone, theirs = (_post(world) for _ in range(5))
    _like(world, kept, 1)
    _like(world, down, 2, effect=-1.0)
    _like(world, undone, 3, effect=0.0)
    _like(world, gone, 4)
    gone.deleted = True
    _like(world, theirs, 5, user=world['friend'])
    db.session.commit()
    assert _objects(_page(world)) == [kept.ap_id]


def test_a_comment_on_a_deleted_post_is_not_listed(world):
    kept, orphan = _comment(world), _comment(world)
    _like(world, kept, 1)
    _like(world, orphan, 2)
    orphan.post.deleted = True
    db.session.commit()
    assert _objects(_page(world)) == [kept.ap_id]


def test_private_votes_and_local_only_content_are_still_the_owners(world):
    world['me'].vote_privately = True
    local = _post(world)
    local.local_only = True
    db.session.commit()
    _like(world, local, 1)
    assert _objects(_page(world)) == [local.ap_id]


def test_each_item_is_a_like_with_its_time(world):
    post = _post(world)
    _like(world, post, 7)
    item = _page(world)['orderedItems'][0]
    assert item == {'type': 'Like', 'actor': world['me'].public_url(), 'object': post.ap_id,
                    'published': '2026-12-01T12:07:00+00:00'}


def test_a_vote_with_no_recorded_time_comes_last_as_the_earliest(world):
    timeless, timed = _post(world), _post(world)
    _like(world, timeless, None)
    _like(world, timed, 1)
    items = _page(world)['orderedItems']
    assert [item['object'] for item in items] == [timed.ap_id, timeless.ap_id]
    assert items[1]['published'] == '1970-01-01T00:00:00+00:00'


# --------------------------------------------------------------------------------------------------------- L5


def test_without_a_token_everyone_keeps_the_count(world):
    _like(world, _post(world), 1)
    response = _get(world, _liked(world['me']))
    assert response.status_code == 200
    document = response.get_json()
    assert document['totalItems'] == 0 and document['orderedItems'] == [] and 'first' not in document   # interop C5


def test_a_token_that_does_not_check_out_is_401(world):
    response = _get(world, _liked(world['me']), 'nonsense')
    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'


def test_another_persons_token_or_an_apps_is_403(world):
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read:favourites')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:favourites')
    for token in (theirs, apps):
        assert _get(world, _liked(world['me'], '?page=true'), token).status_code == 403


def test_the_owners_token_without_the_scope_is_403_with_it(world):
    reader, _refresh = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    response = _get(world, _liked(world['me']), reader)
    assert response.status_code == 403 and 'read:favourites' in response.headers['WWW-Authenticate']


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    assert 'activitypub.user_liked' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    post = _post(world)
    _like(world, post, 1)
    assert _objects(_page(world)) == [post.ap_id]
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read:favourites')
    for token in (theirs, None):
        response = _get(world, _liked(world['me']), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'
