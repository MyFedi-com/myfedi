"""Uploading a video from PeerTube's app, in parts or in one request. The post is made once the video's bytes and
details are both there. Public and unlisted become public and internal a local-only post; private and password are
refused. The web's rules hold for who may upload where and how much. Also resuming, cancelling, editing, deleting,
chapters, and the copy sent to the uploader's connected YouTube channel.
"""
import io
import json
import os
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import db
from app.connections import setting_name
from app.connections.dispatch import perform
from app.connections.tokens import seal_tokens
from app.constants import COMMUNITY_KIND_DISCUSSION, COMMUNITY_KIND_VIDEO_CHANNEL, POST_STATUS_PROCESSING, \
    POST_STATUS_PUBLISHED, POST_TYPE_VIDEO
from app.models import Language, Post, Site, VideoUpload, utcnow
from app.tables.connections import SocialConnection, SocialCrosspost
from app.oauth_server import tokens
from app.peertube.entities import video_uuid
from app.sealing import generate_key
from app.shared import video_uploads
from app.local_only import outbound_refusal
from app.shared.media import media_local_path, with_media
from app.shared.tasks import media as media_tasks
from app.utils import set_setting
from tests.factories import make_community, make_community_member, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site', 'private_static_tree')
FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'media')
UPLOAD = '/api/v1/videos/upload-resumable'


def _clip(name='video_h264.mp4') -> bytes:
    with open(os.path.join(FIXTURES, name), 'rb') as clip:
        return clip.read()


@pytest.fixture
def env(app, db_session, monkeypatch):
    """Two video uploaders' accounts: `mod` moderates a video community and a discussion, `stranger` is only a member of
    both.
    """
    db.session.get(Site, 1).private_instance = False
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'founder', local=True)
    mod, stranger = make_user(local, 'ptuploader', local=True), make_user(local, 'ptstranger', local=True)
    for user in (mod, stranger):
        user.verified, user.private_key = True, 'a private key'
    db.session.add_all([Language(code='und', name='Undetermined'), Language(code='en', name='English')])
    chan, talk = make_community('ptchan'), make_community('pttalk')
    chan.kind, talk.kind = COMMUNITY_KIND_VIDEO_CHANNEL, COMMUNITY_KIND_DISCUSSION
    db.session.commit()
    for community in (chan, talk):
        make_community_member(mod, community, is_moderator=True)
        make_community_member(stranger, community)
    set_setting('allow_video_file_uploads', 'users')
    db.session.commit()
    monkeypatch.setattr('app.shared.post.queue_probe', lambda post_id: None)   # the media pipeline has its own tests
    local_client, _secret = tokens.local_client()

    def headers(user):
        access, _refresh = tokens.issue_token(local_client, user, tokens.LOCAL_CLIENT_SCOPE)
        return {'Authorization': f'Bearer {access}'}
    return SimpleNamespace(app=app, client=app.test_client(), mod=mod, stranger=stranger, chan=chan, talk=talk,
                           headers=headers(mod), stranger_headers=headers(stranger))


def _start(env, data=b'', headers=None, **fields):
    """Open a resumable upload for `data`; more `fields` go in its details."""
    body = {'filename': 'clip.mp4', 'name': 'My upload', 'channelId': env.chan.id, **fields}
    return env.client.post(UPLOAD, json=body, headers={**(headers or env.headers),
                                                       'X-Upload-Content-Length': str(len(data) or 1000),
                                                       'X-Upload-Content-Type': 'video/mp4'})


def _upload_id(response) -> str:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.headers['Location'].split('upload_id=')[1]


def _part(env, upload_id, data, first, total, headers=None):
    """Send one part of the upload, starting at byte `first`."""
    last = first + len(data) - 1
    return env.client.put(f'{UPLOAD}?upload_id={upload_id}', data=data,
                          headers={**(headers or env.headers), 'Content-Range': f'bytes {first}-{last}/{total}',
                                   'Content-Type': 'application/octet-stream'})


def _uploaded(env, data, **fields) -> dict:
    """Upload `data` in two parts. Gives the video in the answer and its upload_id."""
    upload_id = _upload_id(_start(env, data, **fields))
    middle = len(data) // 2
    held = _part(env, upload_id, data[:middle], 0, len(data))
    assert held.status_code == 308 and held.headers['Range'] == f'bytes=0-{middle - 1}'
    done = _part(env, upload_id, data[middle:], middle, len(data))
    assert done.status_code == 200, done.get_data(as_text=True)
    return {'upload_id': upload_id, **done.get_json()['video']}


def _details(env, uuid, headers=None, **fields):
    return env.client.put(f'/api/v1/videos/{uuid}', json=fields, headers=headers or env.headers)


def _post_of(upload_id) -> Post:
    upload = VideoUpload.query.filter_by(upload_id=upload_id).one()
    return db.session.get(Post, upload.post_id) if upload.post_id is not None else None


@pytest.mark.usefixtures('nsfw_shown')
def test_a_video_uploaded_in_parts_becomes_a_post_when_its_details_come(env):
    video = _uploaded(env, _clip())
    upload = VideoUpload.query.filter_by(upload_id=video['upload_id']).one()
    assert upload.post_id is None and video['uuid'] == video_uploads.pending_uuid(upload)
    response = _details(env, video['uuid'], name='Renamed', description='About it', privacy=1, nsfw=False,
                        tags=['one', 'two'], category=5, licence=1)
    assert response.status_code == 204, response.get_data(as_text=True)
    post = _post_of(video['upload_id'])
    assert (post.title, post.body, post.type, post.status) == ('Renamed', 'About it', POST_TYPE_VIDEO,
                                                               POST_STATUS_PROCESSING)
    assert not post.local_only and sorted(tag.name for tag in post.tags) == ['one', 'two']
    assert not os.path.exists(upload.path)   # the file went into the media store
    again = _details(env, video['uuid'], name='Named again')   # the upload's uuid names its post from then on
    assert again.status_code == 204 and db.session.get(Post, post.id).title == 'Named again'


@pytest.mark.parametrize('privacy,local_only', [(1, False), (2, False), (4, True)])
def test_public_and_unlisted_are_public_and_internal_is_local_only(env, privacy, local_only):
    video = _uploaded(env, _clip())
    assert _details(env, video['uuid'], privacy=privacy).status_code == 204
    post = _post_of(video['upload_id'])
    assert post.local_only is local_only and post.visibility == 'public'


@pytest.mark.parametrize('privacy', [3, 5, 9, '1', True])
def test_private_password_and_unknown_privacies_are_refused(env, privacy):
    video = _uploaded(env, _clip())
    response = _details(env, video['uuid'], privacy=privacy)
    assert response.status_code == 400 and response.get_json()['code'] == 'invalid_request'
    assert _post_of(video['upload_id']) is None
    assert _start(env, privacy=privacy).status_code == 400


def test_an_upload_whose_start_carried_its_privacy_is_posted_at_its_last_byte(env):
    video = _uploaded(env, _clip(), privacy=4, description='Said at the start')
    post = _post_of(video['upload_id'])
    assert video['uuid'] == video_uuid(post) and video['id'] == post.id
    assert post.local_only and post.body == 'Said at the start'


def test_a_part_from_elsewhere_and_a_question_are_answered_with_what_is_held(env):
    data = _clip()
    upload_id = _upload_id(_start(env, data))
    asked = env.client.put(f'{UPLOAD}?upload_id={upload_id}', headers={**env.headers,
                                                                       'Content-Range': f'bytes */{len(data)}'})
    assert asked.status_code == 308 and 'Range' not in asked.headers
    _part(env, upload_id, data[:100], 0, len(data))
    ahead = _part(env, upload_id, data[200:300], 200, len(data))
    assert ahead.status_code == 308 and ahead.headers['Range'] == 'bytes=0-99'
    assert VideoUpload.query.filter_by(upload_id=upload_id).one().received == 100


@pytest.mark.parametrize('content_range', ['bytes 0-9/7', 'bytes 5-2/1000', 'nonsense', 'bytes 0-1999/1000',
                                           'bytes */999'])
def test_a_range_that_is_not_the_uploads_is_refused(env, content_range):
    upload_id = _upload_id(_start(env, b'x' * 1000))
    response = env.client.put(f'{UPLOAD}?upload_id={upload_id}', data=b'x' * 10,
                              headers={**env.headers, 'Content-Range': content_range})
    assert response.status_code == 400


def test_a_part_whose_body_is_not_its_range_is_refused(env):
    upload_id = _upload_id(_start(env, b'x' * 1000))
    response = env.client.put(f'{UPLOAD}?upload_id={upload_id}', data=b'x' * 5,
                              headers={**env.headers, 'Content-Range': 'bytes 0-9/1000'})
    assert response.status_code == 400


def test_a_short_part_is_taken_back(env):
    upload = VideoUpload.query.filter_by(upload_id=_upload_id(_start(env, b'x' * 1000))).one()
    with pytest.raises(video_uploads.Refused):
        video_uploads.receive(upload, 0, io.BytesIO(b'x' * 5), 10)
    assert os.path.getsize(upload.path) == 0 and upload.received == 0


def test_only_where_the_web_takes_an_upload(env):
    assert _start(env, headers=env.stranger_headers).status_code == 403   # not a moderator
    assert _start(env, channelId=env.talk.id).status_code == 403   # not a video community
    assert _start(env, channelId=999999).status_code == 403
    assert _start(env, channelId='x').status_code == 403
    set_setting('allow_video_file_uploads', 'no')
    assert _start(env).status_code == 403


@pytest.mark.parametrize('fields,size', [({'name': ''}, '10'), ({'filename': ''}, '10'), ({}, '0'), ({}, 'big'),
                                         ({'name': 'x' * 300}, '10')])
def test_a_start_without_a_name_or_a_size_is_refused(env, fields, size):
    body = {'filename': 'clip.mp4', 'name': 'A name', 'channelId': env.chan.id, **fields}
    response = env.client.post(UPLOAD, json=body, headers={**env.headers, 'X-Upload-Content-Length': size})
    assert response.status_code == 400


def test_the_limits_are_the_webs_per_file_and_unfinished_ones(env):
    set_setting('max_video_upload_bytes', 1000)
    too_big = _start(env, b'x' * 1001)
    assert too_big.status_code == 413 and too_big.get_json()['code'] == 'max_file_size_reached'
    for _ in range(3):
        _upload_id(_start(env, b'x' * 600))
    assert _start(env, b'x' * 10).status_code == 429   # three unfinished already
    VideoUpload.query.filter_by(user_id=env.mod.id).delete()
    _upload_id(_start(env, b'x' * 1000))
    _upload_id(_start(env, b'x' * 1000))   # 2000 together: twice the limit, allowed
    together = _start(env, b'x' * 10)
    assert together.status_code == 413 and together.get_json()['code'] == 'quota_reached'   # past twice the limit


def test_a_file_that_is_no_video_is_refused_at_its_details(env):
    video = _uploaded(env, _clip('not_media.mp4'))
    response = _details(env, video['uuid'], privacy=1)
    assert response.status_code == 400 and _post_of(video['upload_id']) is None


def test_details_before_the_last_byte_are_refused(env):
    upload_id = _upload_id(_start(env, b'x' * 1000))
    upload = VideoUpload.query.filter_by(upload_id=upload_id).one()
    assert _details(env, video_uploads.pending_uuid(upload), privacy=1).status_code == 400


def test_an_upload_is_its_uploaders_alone(env):
    upload_id = _upload_id(_start(env, b'x' * 1000))
    assert _part(env, upload_id, b'x' * 10, 0, 1000, headers=env.stranger_headers).status_code == 404
    assert env.client.delete(f'{UPLOAD}?upload_id={upload_id}', headers=env.stranger_headers).status_code == 404
    upload = VideoUpload.query.filter_by(upload_id=upload_id).one()
    assert _details(env, video_uploads.pending_uuid(upload), headers=env.stranger_headers,
                    privacy=1).status_code == 404


def test_cancelling_removes_the_parts(env):
    upload_id = _upload_id(_start(env, b'x' * 1000))
    path = VideoUpload.query.filter_by(upload_id=upload_id).one().path
    assert env.client.delete(f'{UPLOAD}?upload_id={upload_id}', headers=env.headers).status_code == 204
    assert not os.path.exists(path) and VideoUpload.query.filter_by(upload_id=upload_id).first() is None


def test_a_finished_upload_asked_again_answers_its_video(env):
    video = _uploaded(env, _clip())
    again = _part(env, video['upload_id'], b'x', 0, 1)
    assert again.status_code == 200 and again.get_json()['video']['uuid'] == video['uuid']


def test_a_videos_privacy_may_change_while_it_processes_and_is_fixed_once_published(env):
    """The app sends the details twice: the defaults on its own as the upload ends, then the person's choice. The post
    is neither published nor federated while its media processes, so until then its privacy may change.
    """
    video = _uploaded(env, _clip(), privacy=1)
    post = _post_of(video['upload_id'])
    assert _details(env, video['uuid'], privacy=4).status_code == 204
    assert db.session.get(Post, post.id).local_only is True
    assert _details(env, video['uuid'], privacy=1).status_code == 204
    assert db.session.get(Post, post.id).local_only is False
    post = db.session.get(Post, post.id)
    post.status = POST_STATUS_PUBLISHED
    db.session.commit()
    refused = _details(env, video['uuid'], privacy=4)
    assert refused.status_code == 400 and 'published' in refused.get_json()['detail']


@pytest.mark.usefixtures('nsfw_shown')
def test_a_videos_details_are_edited_and_its_privacy_is_fixed(env):
    video = _uploaded(env, _clip(), privacy=1)
    post = _post_of(video['upload_id'])
    post.status = POST_STATUS_PUBLISHED
    db.session.commit()
    assert _details(env, video_uuid(post), name='Edited', nsfw=True, tags=['three']).status_code == 204
    post = db.session.get(Post, post.id)
    assert (post.title, post.nsfw, [tag.name for tag in post.tags]) == ('Edited', True, ['three'])
    assert _details(env, video_uuid(post), privacy=4).status_code == 400
    assert _details(env, video_uuid(post), privacy=1, description='Kept public').status_code == 204
    assert _details(env, video_uuid(post), headers=env.stranger_headers, name='Not yours').status_code == 404


def test_a_thumbnail_is_taken_and_not_kept(env):
    video = _uploaded(env, _clip(), privacy=1)
    response = env.client.put(f"/api/v1/videos/{video['uuid']}", headers=env.headers,
                              data={'thumbnailfile': (io.BytesIO(b'png'), 'image.png')},
                              content_type='multipart/form-data')
    assert response.status_code == 204
    other = env.client.put('/api/v1/videos/999999', headers=env.headers,
                           data={'thumbnailfile': (io.BytesIO(b'png'), 'image.png')}, content_type='multipart/form-data')
    assert other.status_code == 404


def test_deleting_a_video_or_an_upload_with_no_post(env):
    pending = _uploaded(env, _clip())
    assert env.client.delete(f"/api/v1/videos/{pending['uuid']}", headers=env.headers).status_code == 204
    assert VideoUpload.query.filter_by(upload_id=pending['upload_id']).first() is None
    posted = _uploaded(env, _clip(), privacy=1)
    post = _post_of(posted['upload_id'])
    assert env.client.delete(f"/api/v1/videos/{posted['uuid']}", headers=env.stranger_headers).status_code == 404
    assert env.client.delete(f"/api/v1/videos/{posted['uuid']}", headers=env.headers).status_code == 204
    assert db.session.get(Post, post.id).deleted
    assert env.client.delete(f"/api/v1/videos/{posted['uuid']}", headers=env.headers).status_code == 404


def test_the_hourly_sweep_removes_what_no_post_came_of(env):
    stale_id, kept_id = _upload_id(_start(env, b'x' * 1000)), _upload_id(_start(env, b'x' * 1000))
    posted = _uploaded(env, _clip(), privacy=1)
    stale = VideoUpload.query.filter_by(upload_id=stale_id).one()
    stale.updated_at = utcnow() - timedelta(hours=25)
    _post_of(posted['upload_id'])
    VideoUpload.query.filter_by(upload_id=posted['upload_id']).one().updated_at = utcnow() - timedelta(days=3)
    db.session.commit()
    assert video_uploads.sweep() == 1
    assert VideoUpload.query.filter_by(upload_id=stale_id).first() is None
    assert {row.upload_id for row in VideoUpload.query.all()} == {kept_id, posted['upload_id']}


def test_chapters_are_kept_and_read_back(env):
    """The app sends them with the details, and they are checked as the web form's are."""
    video = _uploaded(env, _clip(), privacy=1)
    chapters = [{'timecode': 0, 'title': 'Tools'}, {'timecode': 134, 'title': 'Marking out'}]
    sent = env.client.put(f"/api/v1/videos/{video['uuid']}/chapters", json={'chapters': chapters}, headers=env.headers)
    assert sent.status_code == 204
    from app.media_captions import chapters_of
    from app.models import Post
    post = Post.query.order_by(Post.id.desc()).first()   # still processing, so a GET does not show it yet
    db.session.refresh(post)
    assert chapters_of(post) == [{'start_s': 0, 'title': 'Tools'}, {'start_s': 134, 'title': 'Marking out'}]
    assert env.client.put(f"/api/v1/videos/{video['uuid']}/chapters", json={'chapters': []},
                          headers=env.headers).status_code == 204   # cleared
    db.session.refresh(post)
    assert chapters_of(post) == []
    for bad in ({'chapters': [{'timecode': 'x', 'title': 'a'}]}, {'chapters': 'x'}, ['a list']):
        refused = env.client.put(f"/api/v1/videos/{video['uuid']}/chapters", json=bad, headers=env.headers)
        assert refused.status_code == 400
    assert env.client.put('/api/v1/videos/999999/chapters', json={'chapters': []},
                          headers=env.headers).status_code == 404


def test_the_upload_forms_lists(env):
    assert env.client.get('/api/v1/videos/privacies', headers=env.headers).get_json() == {'1': 'Public',
                                                                                          '4': 'Internal'}
    for name in ('categories', 'licences', 'languages'):
        assert env.client.get(f'/api/v1/videos/{name}', headers=env.headers).get_json() == {}


def test_the_channels_offered_are_where_an_upload_goes(env):
    """The web takes no upload in a moderated discussion, so it is not offered."""
    me = env.client.get('/api/v1/users/me', headers=env.headers).get_json()
    assert [channel['name'] for channel in me['videoChannels']] == ['ptchan']
    assert env.client.get('/api/v1/users/me', headers=env.stranger_headers).get_json()['videoChannels'] == []


def test_an_internal_video_reads_back_as_internal(env):
    post = Post(user_id=env.mod.id, community_id=env.chan.id, instance_id=env.mod.instance_id, title='Internal one',
                type=POST_TYPE_VIDEO, ap_id='https://test.piefed.local/post/internal', local_only=True,
                url='https://test.piefed.local/static/media/posts/ab/cd/abcdefghijklmno.mp4', posted_at=utcnow())
    db.session.add(post)
    db.session.commit()
    with_media(post, status='ready', uuid='1', mime='video/mp4', bytes=1, duration_s=3, width=640, height=360, fps=30,
               codec='h264')
    db.session.commit()
    body = env.client.get(f'/api/v1/videos/{post.id}', headers=env.headers).get_json()
    assert body['privacy'] == {'id': 4, 'label': 'Internal'}
    assert env.client.get(f'/api/v1/videos/{post.id}').status_code == 404   # signed out: not there at all


def test_an_internal_upload_never_leaves_this_server(env):
    video = _uploaded(env, _clip(), privacy=4)
    post = _post_of(video['upload_id'])
    activity = {'type': 'Create', 'object': {'id': post.profile_id(), 'type': 'Page'}}
    assert outbound_refusal(activity) == 'it names a local-only post'


def test_finished_uploads_no_post_came_of_count_against_the_limits(env):
    """Their files are held until the sweep, as an unfinished upload's are. Finishing upload after upload without
    details must not get round the limits.
    """
    for _ in range(3):
        _uploaded(env, _clip())   # finished, no details: no post
    refused = _start(env, b'x' * 10)
    assert refused.status_code == 429


def test_choosing_public_never_unstamps_a_local_only_domains_video(env, monkeypatch):
    """On a local-only domain everything is stamped local-only, whatever is asked."""
    monkeypatch.setattr('app.shared.post.content_local_only', lambda *_args: True)
    monkeypatch.setattr('app.peertube.upload.content_local_only', lambda *_args: True)
    video = _uploaded(env, _clip(), privacy=4)
    post = _post_of(video['upload_id'])
    assert post.local_only
    assert _details(env, video['uuid'], privacy=1).status_code == 204
    assert db.session.get(Post, post.id).local_only is True


def test_a_refused_part_is_answered_in_peertubes_shape(env, monkeypatch):
    def refuse(*_args):
        raise video_uploads.Refused(400, 'invalid_request', 'The part was shorter than its Content-Range')
    monkeypatch.setattr(video_uploads, 'receive', refuse)
    upload_id = _upload_id(_start(env, b'x' * 1000))
    response = _part(env, upload_id, b'x' * 10, 0, 1000)
    assert response.status_code == 400 and response.get_json()['code'] == 'invalid_request'


def test_a_file_that_is_no_video_is_refused_at_its_last_byte_when_the_start_carried_the_details(env):
    data = _clip('not_media.mp4')
    upload_id = _upload_id(_start(env, data, privacy=1))
    response = _part(env, upload_id, data, 0, len(data))
    assert response.status_code == 400 and _post_of(upload_id) is None


def _refusing_post(*_args, **_kwargs):
    raise Exception('You are not permitted to make posts in this community')


def test_the_shared_posts_refusals_are_peertubes_400s(env, monkeypatch):
    monkeypatch.setattr('app.shared.video_uploads.shared_post.make_post', _refusing_post)
    data = _clip()
    upload_id = _upload_id(_start(env, data, privacy=1))
    at_last_byte = _part(env, upload_id, data, 0, len(data))
    assert at_last_byte.status_code == 400 and 'not permitted' in at_last_byte.get_json()['detail']
    pending = _uploaded(env, data)
    at_details = _details(env, pending['uuid'], privacy=1)
    assert at_details.status_code == 400 and 'not permitted' in at_details.get_json()['detail']


def test_a_refused_delete_is_peertubes_400(env, monkeypatch):
    posted = _uploaded(env, _clip(), privacy=1)
    monkeypatch.setattr('app.peertube.upload.shared_post.delete_post', _refusing_post)
    response = env.client.delete(f"/api/v1/videos/{posted['uuid']}", headers=env.headers)
    assert response.status_code == 400 and 'not permitted' in response.get_json()['detail']


def _whole(env, headers=None, clip=None, **form):
    """Upload the clip in PeerTube's older single request; clip=False leaves the file out."""
    fields = {'channelId': str(env.chan.id), 'name': 'In one go', **form}
    if clip is not False:
        fields['videofile'] = (io.BytesIO(clip if clip is not None else _clip()), 'clip.mp4', 'video/mp4')
    return env.client.post('/api/v1/videos/upload', data=fields, content_type='multipart/form-data',
                           headers=headers or env.headers)


@pytest.mark.usefixtures('nsfw_shown')
def test_a_whole_upload_makes_the_video_post_at_once(env):
    response = _whole(env, description='All of it', nsfw='true', **{'tags[]': ['one', 'two']})
    assert response.status_code == 200, response.get_data(as_text=True)
    video = response.get_json()['video']
    post = db.session.get(Post, video['id'])
    assert video['uuid'] == video_uuid(post) and post.type == POST_TYPE_VIDEO and post.title == 'In one go'
    assert post.body == 'All of it' and post.nsfw is True and post.community_id == env.chan.id
    assert VideoUpload.query.filter_by(user_id=env.mod.id).one().post_id == post.id


def test_a_whole_upload_takes_internal_and_refuses_private(env):
    internal = _whole(env, privacy='4')
    assert internal.status_code == 200 and db.session.get(Post, internal.get_json()['video']['id']).local_only
    refused = _whole(env, privacy='3')
    assert refused.status_code == 400
    assert VideoUpload.query.filter_by(user_id=env.mod.id).count() == 1   # the refused one is not kept


@pytest.mark.parametrize('form', [{'name': ''}, {'name': 'x' * 257}], ids=['no-name', 'long-name'])
def test_a_whole_upload_needs_a_file_and_a_name(env, form):
    assert _whole(env, **form).status_code == 400
    assert _whole(env, clip=False).status_code == 400
    assert _whole(env, clip=b'').status_code == 400


def test_a_whole_upload_goes_where_the_web_takes_one(env):
    assert _whole(env, channelId=str(env.talk.id)).status_code == 403
    assert _whole(env, channelId='nonsense').status_code == 403
    assert _whole(env, headers=env.stranger_headers).status_code == 403


def test_a_whole_upload_of_no_video_is_refused_and_removed(env):
    response = _whole(env, clip=b'not a video at all, just some text')
    assert response.status_code == 400
    assert VideoUpload.query.filter_by(user_id=env.mod.id).count() == 0


def test_a_whole_upload_past_the_limit_is_refused_before_a_byte(env, monkeypatch):
    monkeypatch.setattr('app.shared.video_uploads.upload_byte_limit', lambda kind: 10)
    response = _whole(env)
    assert response.status_code == 413 and response.get_json()['code'] == 'max_file_size_reached'


def test_a_whole_upload_make_post_refuses_is_removed(env, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception('You are banned from this community')
    monkeypatch.setattr('app.shared.video_uploads.shared_post.make_post', refuse)
    response = _whole(env)
    assert response.status_code == 400 and 'banned' in response.get_json()['detail']
    assert VideoUpload.query.filter_by(user_id=env.mod.id).count() == 0


def test_a_whole_upload_refused_as_its_post_is_made_is_removed(env, monkeypatch):
    def refuse(*args, **kwargs):
        raise video_uploads.Refused(429, 'too_many_requests', 'Slow down')
    monkeypatch.setattr('app.peertube.upload.video_uploads.make_post', refuse)
    response = _whole(env)
    assert response.status_code == 429 and response.get_json()['code'] == 'too_many_requests'
    assert VideoUpload.query.filter_by(user_id=env.mod.id).count() == 0


def test_someone_banned_from_posting_cannot_edit_chapters(env):
    """As on the web's captions page."""
    video = _uploaded(env, _clip(), privacy=1)
    env.mod.ban_posts = True
    db.session.commit()
    refused = env.client.put(f"/api/v1/videos/{video['uuid']}/chapters", json={'chapters': [{'timecode': 0, 'title': 'a'}]},
                             headers=env.headers)
    assert refused.status_code == 403


GOOGLE_UPLOAD = 'https://www.googleapis.com/upload/youtube/v3'


@pytest.fixture
def youtube_channel(env, redis_double, monkeypatch):
    """The uploader's YouTube channel, connected. The media pipeline runs for real, except for what it tells others."""
    for name, value in (('CONNECTIONS_SECRETS_KEY', generate_key()), ('YOUTUBE_OAUTH_CLIENT_ID', 'client-1'),
                        ('YOUTUBE_OAUTH_SECRET', 'secret-1'), ('YOUTUBE_DAILY_UPLOADS', 100),
                        ('MEDIA_IMAGE_FORMAT', 'WEBP')):
        monkeypatch.setitem(env.app.config, name, value)
    set_setting(setting_name('youtube'), True)
    connection = SocialConnection(user_id=env.mod.id, service='youtube', remote_id='UC1', remote_name='My channel',
                                  sealed_tokens=seal_tokens({'access_token': 'at-1', 'refresh_token': 'rt-1',
                                                             'expires_at': time.time() + 3600}))
    db.session.add(connection)
    db.session.commit()
    monkeypatch.setattr(media_tasks, 'task_selector', lambda *args, **kwargs: None)
    monkeypatch.setattr(media_tasks, 'notify_about_post', lambda post: None)
    monkeypatch.setattr(media_tasks, 'make_image_sizes', lambda *args: None)
    monkeypatch.setattr('app.connections.dispatch.run', perform)
    return connection


def test_a_video_from_a_peertube_app_goes_to_the_uploaders_youtube_channel_too(env, youtube_channel, http_mock):
    session_url = f'{GOOGLE_UPLOAD}/videos?uploadType=resumable&upload_id=abc'
    opened = http_mock.post(f'{GOOGLE_UPLOAD}/videos').respond(200, headers={'Location': session_url})
    sent = http_mock.put(session_url).respond(200, json={'id': 'vid-1'})
    poster = http_mock.post(f'{GOOGLE_UPLOAD}/thumbnails/set').respond(200, json={})
    video = _uploaded(env, _clip())
    assert _details(env, video['uuid'], name='Both places', description='About it', privacy=1,
                    tags=['one']).status_code == 204
    post = _post_of(video['upload_id'])
    row = SocialCrosspost.query.filter_by(post_id=post.id, connection_id=youtube_channel.id).one()
    assert row.state == 'waiting' and not opened.called   # the video is still processing

    media_tasks.probe_media(False, post.id)

    db.session.expire_all()
    assert db.session.get(Post, post.id).status == POST_STATUS_PUBLISHED
    row = SocialCrosspost.query.filter_by(post_id=post.id).one()
    assert (row.state, row.remote_url, row.last_error) == ('sent', 'https://www.youtube.com/watch?v=vid-1', None)
    snippet = json.loads(opened.calls.last.request.read())['snippet']
    assert snippet['title'] == 'Both places' and snippet['tags'] == ['one']
    with open(media_local_path(db.session.get(Post, post.id)), 'rb') as stored:
        assert sent.calls.last.request.read() == stored.read()   # the copy without metadata, not the upload
    assert poster.calls.last.request.read().startswith(b'\xff\xd8')   # our WebP poster, as a JPEG


def test_an_internal_video_does_not_go_to_youtube(env, youtube_channel):
    video = _uploaded(env, _clip())
    assert _details(env, video['uuid'], privacy=4).status_code == 204
    post = _post_of(video['upload_id'])
    media_tasks.probe_media(False, post.id)
    db.session.expire_all()
    assert db.session.get(Post, post.id).status == POST_STATUS_PUBLISHED
    assert SocialCrosspost.query.filter_by(post_id=post.id).count() == 0
