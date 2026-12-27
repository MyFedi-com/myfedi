"""Every row of the table in app.peertube.absent, asked signed out and signed in, and as an admin where the row is
administration. These are operations of PeerTube's that PieFed has nothing for: each is answered empty, accepted, not
found or refused, as its row says.
"""
import re

import pytest

from app.peertube.absent import ACCEPTED, ADMIN, EMPTY, MISSING, OPEN, OPTIONAL, PERSON, REFUSED, TABLE
from tests.factories import make_user
from tests.peertube_world import build, call, token_for

CASES = [(path, method, kind, who, detail, names) for path, methods, kind, who, detail, names in TABLE
         for method in methods]


@pytest.fixture
def world(app, api_baseline):
    built = build(app, 'ptab')
    built['admin'] = api_baseline.user1   # the baseline's first account is an admin
    return built


def _concrete(path: str, world) -> str:
    """The row's path with each placeholder filled in, by something that exists where the world has one."""
    values = {'video_id': str(world['post'].id), 'handle': world['community'].name, 'user_id': str(world['person'].id),
              'registration_id': '1', 'abuse_id': '1', 'playlist_id': '1', 'comment_id': '1', '_ref': '1',
              '_video': '1', '_answer': 'accept'}

    def value(match):
        converter, name = (match.group(1) or ''), match.group(2)
        if converter.startswith('any('):
            return re.findall(r'"?([\w-]+)"?', converter[4:-1])[0]
        if converter == 'path:':
            return 'max-quality'
        if name == 'handle' and '/accounts/' in path:
            return world['person'].user_name
        return values.get(name, 'x')
    return re.sub(r'<((?:any\([^)]*\)|\w+):)?(\w+)>', value, path)


def _ask(world, method, path, headers):
    return call(world, method.lower(), path, headers=headers, json={})


@pytest.mark.parametrize('path, method, kind, who, detail, names', CASES,
                         ids=[f'{method} {path}' for path, method, *_rest in CASES])
def test_each_operation_is_answered_honestly(world, path, method, kind, who, detail, names):
    concrete = _concrete(path, world)
    signed_out = _ask(world, method, concrete, None)
    if who == PERSON:
        assert signed_out.status_code == 401 and signed_out.get_json()['code'] == 'invalid_token'
    response = _ask(world, method, concrete, True)
    if kind == ADMIN:
        assert response.status_code == 403 and 'web pages' in response.get_json()['detail']
        assert _ask(world, method, concrete, token_for(world['admin'])).status_code == 403   # admins too
    elif kind == REFUSED:
        assert response.status_code == 403 and response.get_json()['detail'] == detail
        assert response.mimetype == 'application/problem+json'
    elif kind == MISSING:
        assert response.status_code == 404 and response.get_json()['code'] == 'not_found'
    elif kind == ACCEPTED:
        assert response.status_code == 204
    else:
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json() == (detail if detail is not None else {'total': 0, 'data': []})
    if who in (OPEN, OPTIONAL) and kind != ADMIN:
        assert signed_out.status_code == response.status_code


@pytest.mark.parametrize('path, method, kind, who, detail, names', [case for case in CASES if case[5] is not None],
                         ids=[f'{case[1]} {case[0]}' for case in CASES if case[5] is not None])
def test_what_names_nothing_is_not_found(world, path, method, kind, who, detail, names):
    concrete = _concrete(path, world)
    concrete = concrete.replace(f"/{world['post'].id}", '/99999999').replace(f"/{world['community'].name}", '/nobody') \
        .replace(f"/{world['person'].user_name}", '/nobody')
    assert _ask(world, method, concrete, True).status_code == 404


def test_every_kind_is_used():
    assert {kind for _p, _m, kind, *_rest in TABLE} == {ADMIN, REFUSED, MISSING, EMPTY, ACCEPTED}


def test_videos_exist_answers_each_video_in_no_playlist(world):
    body = call(world, 'get', '/api/v1/users/me/video-playlists/videos-exist?videoIds=1,2&videoIds[]=3').get_json()
    assert body == {'1': [], '2': [], '3': []}
    assert call(world, 'get', '/api/v1/users/me/video-playlists/videos-exist', headers=None).status_code == 401


def test_a_stranger_reads_another_accounts_empty_lists_too(world):
    stranger = make_user(None, 'ptabstranger', local=True)
    response = call(world, 'get', f"/api/v1/accounts/{world['person'].user_name}/video-channel-syncs",
                    headers=token_for(stranger))
    assert response.get_json() == {'total': 0, 'data': []}
