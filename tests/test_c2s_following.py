"""The C2S following read, stage 4 (spec docs/superpowers/specs/2026-12-19-c2s-following-read-design.md §5): the owner
reads whom they follow, people and communities, as an OrderedCollection of actor ids; anyone else keeps the count."""
from datetime import datetime
from itertools import count

import pytest

from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.models import CommunityMember, Site
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_follow, make_instance, make_user

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'followingme', local=True, with_keys=True)
    friend = make_user(None, 'followingfriend', local=True, with_keys=True)
    for person in (me, friend):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read:follows')
    return {'me': me, 'friend': friend, 'app': registered, 'token': access, 'client': app.test_client()}


def _following(user, query='') -> str:
    return f'/u/{user.user_name}/following{query}'


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _page(world, query='?page=true') -> dict:
    response = _get(world, _following(world['me'], query), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _person(local=False):
    serial = next(_SERIAL)
    if local:
        person = make_user(None, f'followed{serial}', local=True)
    else:
        person = make_user(make_instance(f'remote{serial}.example'), f'followed{serial}')
    db.session.commit()
    return person


def _community():
    community = make_community(f'followedcommunity{next(_SERIAL)}')
    db.session.commit()
    return community


def _all(world) -> list[str]:
    seen, query = [], '?page=true'
    following = f"{world['me'].public_url()}/following"
    while True:
        page = _page(world, query)
        seen += page['orderedItems']
        if 'next' not in page:
            return seen
        query = page['next'].replace(following, '')


# ------------------------------------------------------------------------------------------------- F1 and F2


def test_the_collection_names_its_first_page_and_is_private(world):
    response = _get(world, _following(world['me']), world['token'])
    assert response.status_code == 200 and response.mimetype == AS
    document = response.get_json()
    following = f"{world['me'].public_url()}/following"
    assert document['type'] == 'OrderedCollection' and document['id'] == following
    assert document['first'] == f'{following}?page=true' and 'totalItems' not in document
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in response.headers['Vary']


def test_a_browser_is_sent_to_the_persons_page(world):
    response = _get(world, _following(world['me']), world['token'], accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_pages_hold_people_newest_first_then_communities_by_a_cursor(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    older, newer = _person(), _person()
    make_follow(world['me'], older)
    make_follow(world['me'], newer)
    first_community, second_community = _community(), _community()
    make_community_member(world['me'], first_community)
    make_community_member(world['me'], second_community)
    following = f"{world['me'].public_url()}/following"
    first = _page(world)
    assert first['type'] == 'OrderedCollectionPage' and first['partOf'] == following
    assert first['id'] == f'{following}?page=true'
    assert first['orderedItems'] == [newer.public_url(), older.public_url()]
    assert first['next'].startswith(f'{following}?page=true&max_id=')
    second = _page(world, first['next'].replace(following, ''))
    assert second['id'] == first['next']
    assert second['orderedItems'] == [second_community.public_url(), first_community.public_url()]
    assert 'next' not in second


def test_every_page_size_reads_everyone_once(world, monkeypatch):
    people = [_person() for _ in range(3)]
    communities = [_community() for _ in range(3)]
    for person in people:
        make_follow(world['me'], person)
    for community in communities:
        make_community_member(world['me'], community)
    expected = sorted(actor.public_url() for actor in people + communities)
    for size in (1, 2, 3, 5, 50):
        monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', size)
        seen = _all(world)
        assert sorted(seen) == expected and len(seen) == len(expected), size


def test_a_cursor_that_does_not_parse_is_the_first_page(world):
    person = _person()
    make_follow(world['me'], person)
    for cursor in ('nonsense', 'x3', 'u', 'c', '', 'u1%0A', 'u1234567890123'):   # %0A: a trailing newline
        page = _page(world, f'?page=true&max_id={cursor}')
        assert page['orderedItems'] == [person.public_url()]
        assert page['id'] == f"{world['me'].public_url()}/following?page=true"


# --------------------------------------------------------------------------------------------------- F3 and F4


def test_it_holds_accepted_follows_and_memberships_only(world):
    kept, pending, rejected, banned, deleted, inward, theirs = (_person() for _ in range(7))
    make_follow(world['me'], kept)
    make_follow(world['me'], pending, is_accepted=None)
    make_follow(world['me'], rejected, is_accepted=False)
    make_follow(world['me'], banned)
    banned.banned = True
    make_follow(world['me'], deleted)
    deleted.deleted = True
    make_follow(world['me'], inward, is_inward=True)   # they follow me
    make_follow(world['friend'], theirs)
    joined, banned_from, banned_community, gone, not_mine = (_community() for _ in range(5))
    for community in (joined, banned_from, banned_community, gone):
        make_community_member(world['me'], community)
    make_community_member(world['friend'], not_mine)
    CommunityMember.query.filter_by(user_id=world['me'].id, community_id=banned_from.id).update({'is_banned': True})
    banned_community.banned = True
    gone.ap_deleted_at = datetime(2026, 12, 1)
    db.session.commit()
    assert _all(world) == [kept.public_url(), joined.public_url()]


def test_local_and_local_only_actors_are_listed_by_their_public_ids(world):
    local = _person(local=True)
    local.local_only = True
    community = _community()
    community.local_only = True
    db.session.commit()
    make_follow(world['me'], local)
    make_community_member(world['me'], community)
    assert _all(world) == [local.public_url(), community.public_url()]


# --------------------------------------------------------------------------------------------------- F5 and F6


def test_without_a_token_everyone_keeps_the_count(world):
    make_follow(world['me'], _person())
    response = _get(world, _following(world['me']))
    assert response.status_code == 200
    document = response.get_json()
    assert document['totalItems'] == 1 and 'first' not in document


def test_a_token_that_does_not_check_out_is_401(world):
    response = _get(world, _following(world['me']), 'nonsense')
    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'


def test_another_persons_token_or_an_apps_is_403(world):
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read:follows')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:follows')
    for token in (theirs, apps):
        assert _get(world, _following(world['me'], '?page=true'), token).status_code == 403


def test_the_owners_token_without_the_scope_is_403_with_it(world):
    reader, _refresh = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    response = _get(world, _following(world['me']), reader)
    assert response.status_code == 403 and 'read:follows' in response.headers['WWW-Authenticate']


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    assert 'activitypub.user_following' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    person = _person()
    make_follow(world['me'], person)
    assert _all(world) == [person.public_url()]
    theirs, _refresh = tokens.issue_token(world['app'], world['friend'], 'read:follows')
    for token in (theirs, None):
        response = _get(world, _following(world['me']), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


def test_secure_modes_minimal_person_document_names_following(world):
    assert 'following' in MINIMAL_ACTOR_FIELDS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['following'] == f"{document['id']}/following"
