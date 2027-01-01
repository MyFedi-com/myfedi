"""What PeerTube's app shows a person about their own account and videos, and about the instance: the avatar, a
comment's replies, the comments on their own videos, a video's statistics (always empty), the file token, a download,
and the instance's counts.
"""
import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from app import cache, db
from app.models import User
from app.peertube import entities
from tests import peertube_app_contract as contract
from tests.factories import make_post_reply, make_user
from tests.peertube_world import a_video, build, call, token_for


@pytest.fixture
def world(app, api_baseline):
    return build(app, 'ptcr')


def test_an_avatar_is_picked_through_the_profile_pages_upload(world):
    with patch('app.peertube.creator.replace_avatar') as replaced:
        response = call(world, 'post', '/api/v1/users/me/avatar/pick',
                        data={'avatarfile': (io.BytesIO(b'\x89PNG'), 'me.png')}, content_type='multipart/form-data')
    assert response.status_code == 200, response.get_data(as_text=True)
    assert replaced.call_args.args[0].id == world['person'].id
    assert isinstance(response.get_json()['avatars'], list)


def test_an_avatar_must_be_an_image_that_is_there(world):
    assert call(world, 'post', '/api/v1/users/me/avatar/pick', data={},
                content_type='multipart/form-data').status_code == 400
    with patch('app.peertube.creator.replace_avatar', side_effect=BadRequest()):
        response = call(world, 'post', '/api/v1/users/me/avatar/pick',
                        data={'avatarfile': (io.BytesIO(b'no'), 'me.png')}, content_type='multipart/form-data')
    assert response.status_code == 400 and 'image' in response.get_json()['detail']


def test_an_avatar_over_the_size_cap_is_a_413(world):
    with patch('app.peertube.creator.replace_avatar', side_effect=RequestEntityTooLarge()):
        response = call(world, 'post', '/api/v1/users/me/avatar/pick',
                        data={'avatarfile': (io.BytesIO(b'big'), 'me.png')}, content_type='multipart/form-data')
    assert response.status_code == 413 and 'too large' in response.get_json()['detail']


def test_an_avatar_is_removed(world):
    with patch('app.peertube.creator.remove_avatar_of') as removed:
        assert call(world, 'delete', '/api/v1/users/me/avatar').status_code == 204
    assert removed.call_args.args[0].id == world['person'].id
    assert call(world, 'delete', '/api/v1/users/me/avatar', headers=None).status_code == 401


def test_a_comments_replies_are_its_direct_children_as_trees(world):
    post = world['post']
    top = make_post_reply(post, world['author'], 'top')
    first = make_post_reply(post, world['person'], 'first')
    second = make_post_reply(post, world['person'], 'second')
    deeper = make_post_reply(post, world['author'], 'deeper')
    for reply, parent in ((first, top), (second, top), (deeper, first)):
        reply.parent_id, reply.root_id, reply.depth = parent.id, top.id, parent.depth + 1
    db.session.commit()
    body = call(world, 'get', f'/api/v1/videos/{post.id}/comments/{top.id}/replies').get_json()
    assert body['total'] == 2 and [entry['comment']['id'] for entry in body['data']] == [first.id, second.id]
    assert body['data'][0]['children'][0]['comment']['id'] == deeper.id
    assert body['data'][0]['comment']['threadId'] == top.id
    for entry in body['data']:
        assert contract.problems(entry, 'VideoCommentThreadTree') == []
    newest = call(world, 'get', f'/api/v1/videos/{post.id}/comments/{top.id}/replies?sort=-createdAt&count=1')
    assert [entry['comment']['id'] for entry in newest.get_json()['data']] == [second.id]
    nested = call(world, 'get', f'/api/v1/videos/{post.id}/comments/{first.id}/replies').get_json()
    assert [entry['comment']['id'] for entry in nested['data']] == [deeper.id]
    assert nested['data'][0]['comment']['threadId'] == top.id


def test_a_reply_in_a_later_thread_is_found(world):
    post = world['post']
    first, second = make_post_reply(post, world['author'], 'first'), make_post_reply(post, world['author'], 'second')
    under_first, under_second = (make_post_reply(post, world['person'], text) for text in ('a', 'b'))
    for reply, parent in ((under_first, first), (under_second, second)):
        reply.parent_id, reply.root_id, reply.depth = parent.id, parent.id, 1
    db.session.commit()
    body = call(world, 'get', f'/api/v1/videos/{post.id}/comments/{under_second.id}/replies').get_json()
    assert body == {'total': 0, 'data': []}


def test_replies_of_a_comment_not_shown_are_not_found(world):
    post = world['post']
    gone = make_post_reply(post, world['author'], 'gone')
    gone.deleted = True
    db.session.commit()
    assert call(world, 'get', f'/api/v1/videos/{post.id}/comments/{gone.id}/replies').status_code == 404
    assert call(world, 'get', f'/api/v1/videos/{post.id}/comments/99999999/replies').status_code == 404
    assert call(world, 'get', '/api/v1/videos/99999999/comments/1/replies').status_code == 404


def test_the_comments_on_my_videos_newest_first(app, world):
    mine = a_video(app, world['community'], world['person'], 'Mine')
    other = a_video(app, world['community'], world['person'], 'Mine too')
    first = make_post_reply(mine, world['author'], 'nice one')
    second = make_post_reply(other, world['author'], 'great stuff')
    make_post_reply(world['post'], world['author'], 'not on mine')
    gone = make_post_reply(mine, world['author'], 'deleted')
    gone.deleted = True
    db.session.commit()
    body = call(world, 'get', '/api/v1/users/me/videos/comments').get_json()
    assert [row['id'] for row in body['data']] == [second.id, first.id] and body['total'] == 2
    assert body['data'][0]['video']['id'] == other.id and body['data'][0]['heldForReview'] is False
    oldest = call(world, 'get', '/api/v1/users/me/videos/comments?sort=createdAt').get_json()['data']
    assert [row['id'] for row in oldest] == [first.id, second.id]
    narrowed = call(world, 'get', f'/api/v1/users/me/videos/comments?videoId={mine.id}').get_json()['data']
    assert [row['id'] for row in narrowed] == [first.id]
    assert call(world, 'get', '/api/v1/users/me/videos/comments?videoId=nonsense').get_json()['total'] == 0
    found = call(world, 'get', '/api/v1/users/me/videos/comments?search=GREAT%25').get_json()['data']
    assert found == []
    found = call(world, 'get', '/api/v1/users/me/videos/comments?search=great').get_json()['data']
    assert [row['id'] for row in found] == [second.id]
    assert call(world, 'get', '/api/v1/users/me/videos/comments?isHeldForReview=true').get_json()['total'] == 0
    assert call(world, 'get', '/api/v1/users/me/videos/comments', headers=None).status_code == 401


@pytest.mark.parametrize('path, expected', [
    ('stats/overall', {'averageWatchTime': 0, 'totalWatchTime': 0, 'totalViewers': 0, 'viewersPeak': 0,
                       'viewersPeakDate': None, 'countries': [], 'subdivisions': []}),
    ('stats/retention', {'data': []}),
    ('stats/user-agent', {'clients': [], 'devices': [], 'operatingSystems': []}),
    ('stats/timeseries/viewers', {'groupInterval': '1 day', 'data': []}),
])
def test_a_videos_statistics_are_its_owners_and_count_nothing(app, world, path, expected):
    mine = a_video(app, world['community'], world['person'], 'Mine')
    assert call(world, 'get', f'/api/v1/videos/{mine.id}/{path}').get_json() == expected
    refused = call(world, 'get', f"/api/v1/videos/{world['post'].id}/{path}")
    assert refused.status_code == 403 and refused.get_json()['code'] == 'forbidden'
    assert call(world, 'get', f'/api/v1/videos/99999999/{path}').status_code == 404


def test_an_unknown_statistic_is_refused(app, world):
    mine = a_video(app, world['community'], world['person'], 'Mine')
    assert call(world, 'get', f'/api/v1/videos/{mine.id}/stats/timeseries/nonsense').status_code == 400


def test_the_file_token_is_empty_since_none_is_needed(world):
    body = call(world, 'post', f"/api/v1/videos/{world['post'].id}/token").get_json()
    assert body['files']['token'] == '' and body['files']['expires'].endswith('Z')
    assert call(world, 'post', '/api/v1/videos/99999999/token').status_code == 404


def test_a_download_goes_to_the_largest_file_stored_here(app, world):
    response = call(world, 'get', f"/download/videos/generate/{world['post'].id}", headers=None)
    assert response.status_code == 302
    assert response.headers['Location'] == f"{app.config['SERVER_URL']}{world['post'].url[len(app.config['SERVER_URL']):]}"
    assert call(world, 'get', '/download/videos/generate/99999999', headers=None).status_code == 404


def _remote_file(app, world, url):
    post = a_video(app, world['community'], world['author'], 'Elsewhere')
    post.url = url
    post.extensions = {}   # no media record: a post whose URL is itself a video file
    db.session.commit()
    return post


@pytest.mark.parametrize('url', ['https://peer.example/files/video.mp4', 'http://peer.example/video.webm',
                                 'javascript:alert(document.cookie)//x.mp4', 'data:text/html,x//a.mp4',
                                 'JaVaScRiPt:alert(1)//x.mp4'],
                         ids=['peer-https', 'peer-http', 'javascript', 'data', 'javascript-case'])
def test_a_download_never_redirects_off_this_site(app, world, url):
    """Anything else would be an open redirect on our domain, even to a post's `javascript:` or `data:` URL. PeerTube
    too offers downloads of its own files alone.
    """
    post = _remote_file(app, world, url)
    response = call(world, 'get', f'/download/videos/generate/{post.id}', headers=None)
    assert response.status_code == 404 and 'Location' not in response.headers
    assert response.mimetype == 'application/problem+json'


def test_a_download_of_a_video_with_no_file_is_not_found(world, monkeypatch):
    monkeypatch.setattr('app.peertube.creator.entities.files', lambda post: [])
    response = call(world, 'get', f"/download/videos/generate/{world['post'].id}", headers=None)
    assert response.status_code == 404


def test_the_instances_counts(app, world):
    cache.clear()
    a_video(app, world['community'], world['person'], 'Another')
    make_post_reply(world['post'], world['author'], 'a comment')
    gone = make_post_reply(world['post'], world['author'], 'deleted')
    gone.deleted = True
    db.session.commit()
    body = call(world, 'get', '/api/v1/server/stats', headers=None).get_json()
    assert body['totalVideos'] == 2 and body['totalLocalVideos'] == 2
    assert body['totalVideoComments'] == 1 and body['totalLocalVideoComments'] == 1
    assert body['totalLocalVideoViews'] == 0 and body['totalLocalPlaylists'] == 0
    assert body['totalUsers'] >= 2 and body['totalLocalVideoChannels'] >= 1
    assert isinstance(body['totalDailyActiveUsers'], int) and body['videosRedundancy'] == []


def test_stats_need_a_token_on_a_private_instance(world, api_baseline):
    cache.clear()
    api_baseline.site.private_instance = True
    db.session.commit()
    assert call(world, 'get', '/api/v1/server/stats', headers=None).status_code == 401
    stranger = make_user(None, 'ptcrstranger', local=True)
    assert call(world, 'get', '/api/v1/server/stats', headers=token_for(stranger)).status_code == 200
    assert db.session.get(User, stranger.id) is not None


def test_on_an_onion_a_video_is_an_upload_alone(world, monkeypatch):
    """A viewer of an onion must reach nothing but the onion, so a remote file is never offered there."""
    monkeypatch.setattr(entities, 'current_storefront', lambda: SimpleNamespace(is_onion=True))
    assert 'LOWER(POST.URL)' not in str(entities.playable_clause()).upper()
    monkeypatch.setattr(entities, 'current_storefront', lambda: SimpleNamespace(is_onion=False))
    assert 'LOWER(POST.URL)' in str(entities.playable_clause()).upper()
