"""The upload path, the processing state and its gating. A video or audio file is taken only from a moderator of a
`video_channel` or `podcast` community whom the upload switch admits. It is sniffed, stored under
`app/static/media/posts/` and served from `Post.url` with no `File` row, and its post waits in POST_STATUS_PROCESSING,
hidden like any unpublished post, until `probe_media` publishes it.

`queue_probe` is patched in every test that stores media but the end-to-end one, which runs the real probe eagerly.
"""
import io
import os
import re
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session
from flask import g, request, session as flask_session, url_for
from flask.testing import EnvironBuilder
from flask_wtf.csrf import generate_csrf
from werkzeug.datastructures import FileStorage

from app import db
from app.constants import (COMMUNITY_KIND_DISCUSSION, COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_VIDEO_CHANNEL,
                           POST_STATUS_PROCESSING, POST_STATUS_PUBLISHED, POST_TYPE_IMAGE, POST_TYPE_LINK,
                           POST_TYPE_VIDEO)
from app.models import Language, ModLog, Post, Site
from app.shared import media as media_module
from app.shared import post as post_module
from app.shared.media import media_local_path, media_of, queue_probe, store_uploaded_media, with_media
from app.shared.post import media_upload_kind
from app.shared.tasks.pages import send_post
from app.utils import set_setting
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site', 'private_static_tree')

FIX = os.path.join(os.path.dirname(__file__), 'fixtures', 'media')
BIG = 1024 * 1024 + 64 * 1024   # past the 1 MiB of form slack the request cap allows


def fixture_bytes(name):
    with open(os.path.join(FIX, name), 'rb') as f:
        return f.read()


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    with app.test_request_context():
        g.pop('csrf_token', None)   # the app context, and generate_csrf's cache with it, outlives one client
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def stored_files():
    """Every file under the media tree; private_static_tree makes it this test's own, so the walk is cheap."""
    return [os.path.join(d, f) for d, _, files in os.walk('app/static/media/posts') for f in files]


def remove_stored_media():
    """Remove the stored file of every post."""
    for post in Post.query.all():
        path = media_local_path(post)
        if path and os.path.exists(path):
            os.unlink(path)


def submit_url(app, community, kind):
    with app.test_request_context():
        return url_for('community.add_post', actor=community.name, type=kind)


def form_data(env, token, community, filename=None, payload=b'', **fields):
    """The submit form's fields, with the upload when a filename is given."""
    data = {'title': 'A clip', 'body': 'about it', 'communities': str(community.id),
            'language_id': str(env.english.id), 'notify_author': 'y', 'timezone': 'Europe/London',
            'submit': 'Publish', 'csrf_token': token}
    if filename is not None:
        data['image_file'] = (io.BytesIO(payload), filename)
    data.update(fields)
    return data


def submit(env, user, community, kind, filename=None, payload=b'', **fields):
    """Post the submit form as this user."""
    client, token = env.client_for(user)
    return client.post(submit_url(env.app, community, kind),
                       data=form_data(env, token, community, filename, payload, **fields),
                       content_type='multipart/form-data')


def stored_post(env, community, fixture='video_h264.mp4', kind='video', post_type=POST_TYPE_VIDEO, title='Processing'):
    """A post with a stored upload, still waiting for its probe."""
    post = make_post(community, env.mod, ap_id=f'https://test.piefed.local/post/{title}', title=title)
    post.type = post_type
    upload = FileStorage(stream=io.BytesIO(fixture_bytes(fixture)), filename='upload.bin')
    assert store_uploaded_media(post, upload, kind) is None
    db.session.commit()
    return post


def test_a_video_upload_is_stored_and_waits_in_processing(media_upload_env):
    data = fixture_bytes('video_h264.mp4')
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', data)

    post = Post.query.one()
    assert response.status_code == 302
    assert response.headers['Location'].endswith(post.slug)
    assert post.status == POST_STATUS_PROCESSING
    assert post.type == POST_TYPE_VIDEO
    media = media_of(post)
    assert media['status'] == 'processing'
    assert uuid.UUID(media['uuid']).version == 4
    assert media['mime'] == 'video/mp4' and media['bytes'] == len(data)
    assert post.url.startswith(media_upload_env.app.config['SERVER_URL'] + '/static/media/posts/')
    assert post.url.endswith('.mp4') and post.image_id is None
    with open(media_local_path(post), 'rb') as f:
        assert f.read() == data
    assert media_upload_env.probes == [post.id]


def test_an_audio_upload_is_a_link_post_with_the_audio_media_type(media_upload_env):
    data = fixture_bytes('audio.mp3')
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.cast, 'audio', 'episode.mp3', data)

    post = Post.query.one()
    assert response.status_code == 302
    assert post.type == POST_TYPE_LINK and post.status == POST_STATUS_PROCESSING
    assert post.extensions['media_type'] == 'audio'
    assert media_of(post)['mime'] == 'audio/mpeg'
    assert post.url.endswith('.mp3')
    with open(media_local_path(post), 'rb') as f:
        assert f.read() == data
    assert media_upload_env.probes == [post.id]


def test_the_upload_field_is_offered_to_a_permitted_moderator(media_upload_env):
    client, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'name="image_file"' in client.get(submit_url(media_upload_env.app, media_upload_env.chan, 'video')).data
    page = client.get(submit_url(media_upload_env.app, media_upload_env.cast, 'audio')).data
    assert b'name="image_file"' in page and b'name="audio_url"' in page


def test_the_video_upload_hint_names_the_codecs_processing_accepts(media_upload_env):
    client, _ = media_upload_env.client_for(media_upload_env.mod)
    page = client.get(submit_url(media_upload_env.app, media_upload_env.chan, 'video')).get_data(as_text=True)
    assert 'H.264, VP9 or AV1' in page and 'h.264 and mp3' not in page


def test_a_file_that_is_not_media_is_refused_with_a_form_error(media_upload_env):
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('not_media.mp4'))

    assert response.status_code == 200
    assert b'not a supported video file' in response.data
    assert Post.query.count() == 0
    assert stored_files() == []
    assert media_upload_env.probes == []


def test_an_mp3_sent_to_the_video_form_is_refused(media_upload_env):
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('audio.mp3'))

    assert response.status_code == 200
    assert b'not a supported video file' in response.data
    assert Post.query.count() == 0
    assert stored_files() == []


def test_a_file_over_the_limit_is_413(media_upload_env):
    set_setting('max_video_upload_bytes', 1000)
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 413
    assert Post.query.count() == 0
    assert stored_files() == []


def oversized_video():
    """A body past the request cap that still sniffs as MP4."""
    return fixture_bytes('video_h264.mp4')[:64] + b'\0' * BIG


def test_a_body_past_the_cap_is_413_before_the_view_reads_it(media_upload_env, monkeypatch):
    """Werkzeug refuses it on its honest Content-Length. The route's own exact check is disabled, so the 413 can only
    come from the request cap.
    """
    set_setting('max_video_upload_bytes', 1000)
    monkeypatch.setattr('app.community.routes.upload_byte_limit', lambda kind: 10 ** 12)
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', oversized_video())

    assert response.status_code == 413
    assert Post.query.count() == 0
    assert stored_files() == []


class ChunkedBuilder(EnvironBuilder):
    """A request with no Content-Length whose server terminates the stream, as for chunked encoding."""

    def get_environ(self):
        environ = super().get_environ()
        del environ['CONTENT_LENGTH']
        environ['wsgi.input_terminated'] = True
        return environ


def test_a_chunked_body_past_the_cap_is_413(media_upload_env, monkeypatch):
    """With no Content-Length (chunked, or a lying client) the cap must stop the stream itself."""
    set_setting('max_video_upload_bytes', 1000)
    monkeypatch.setattr('app.community.routes.upload_byte_limit', lambda kind: 10 ** 12)
    client, token = media_upload_env.client_for(media_upload_env.mod)
    builder = ChunkedBuilder(media_upload_env.app, path=submit_url(media_upload_env.app, media_upload_env.chan, 'video'), method='POST',
                             data=form_data(media_upload_env, token, media_upload_env.chan, 'clip.mp4', oversized_video()))

    response = client.open(builder)

    assert response.status_code == 413
    assert Post.query.count() == 0
    assert stored_files() == []


def test_a_file_exactly_at_the_limit_is_accepted_and_one_byte_more_is_413(media_upload_env):
    data = fixture_bytes('video_h264.mp4')
    set_setting('max_video_upload_bytes', len(data) - 1)
    assert submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', data).status_code == 413
    assert Post.query.count() == 0
    assert stored_files() == []

    set_setting('max_video_upload_bytes', len(data))
    assert submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', data).status_code == 302
    assert media_of(Post.query.one())['bytes'] == len(data)


def test_the_cap_applies_only_to_media_submissions(media_upload_env):
    with media_upload_env.app.test_request_context(submit_url(media_upload_env.app, media_upload_env.chan, 'image'), method='POST'):
        media_upload_env.app.preprocess_request()
        assert request.max_content_length == media_upload_env.app.config['MAX_CONTENT_LENGTH']
    with media_upload_env.app.test_request_context(submit_url(media_upload_env.app, media_upload_env.chan, 'video'), method='GET'):
        media_upload_env.app.preprocess_request()
        assert request.max_content_length == media_upload_env.app.config['MAX_CONTENT_LENGTH']
    with media_upload_env.app.test_request_context('/auth/login', method='POST'):
        media_upload_env.app.preprocess_request()
        assert request.max_content_length == media_upload_env.app.config['MAX_CONTENT_LENGTH']
    with media_upload_env.app.test_request_context('/community/nosuch/submit/video', method='POST'):
        media_upload_env.app.preprocess_request()   # an unknown community keeps the global cap
        assert request.max_content_length == media_upload_env.app.config['MAX_CONTENT_LENGTH']
    g.pop('_login_user', None)
    with media_upload_env.app.test_request_context(submit_url(media_upload_env.app, media_upload_env.cast, 'audio'), method='POST'):
        media_upload_env.app.preprocess_request()   # anonymous: never above the global cap
        assert request.max_content_length == min(media_upload_env.app.config['MAX_CONTENT_LENGTH'], 209715200 + 1024 * 1024)


SMALL_GLOBAL = 64 * 1024   # the global cap, made small so a body over it stays cheap


def padded_video(size=SMALL_GLOBAL + 32 * 1024):
    """A body that sniffs as MP4 and is over SMALL_GLOBAL."""
    return fixture_bytes('video_h264.mp4')[:64] + b'\0' * size


def test_the_cap_is_raised_only_for_a_permitted_moderator(media_upload_env, monkeypatch):
    """The media cap is above the global one, so only a user who may upload media to the community the URL names is
    given it.
    """
    monkeypatch.setitem(media_upload_env.app.config, 'MAX_CONTENT_LENGTH', SMALL_GLOBAL)

    response = submit(media_upload_env, media_upload_env.stranger, media_upload_env.chan, 'video', 'clip.mp4', padded_video())
    assert response.status_code == 413   # a member, not a moderator

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.talk, 'audio', 'episode.mp3', padded_video())
    assert response.status_code == 413   # a moderator, of a discussion community

    set_setting('allow_video_file_uploads', 'no')
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', padded_video())
    assert response.status_code == 413   # a moderator the switch does not admit
    set_setting('allow_video_file_uploads', 'users')
    assert Post.query.count() == 0 and stored_files() == []

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', padded_video())
    assert response.status_code == 302   # the permitted moderator still gets the raised cap
    assert media_of(Post.query.one())['bytes'] == SMALL_GLOBAL + 32 * 1024 + 64


def test_an_anonymous_upload_is_stopped_as_before(media_upload_env, monkeypatch):
    monkeypatch.setitem(media_upload_env.app.config, 'MAX_CONTENT_LENGTH', SMALL_GLOBAL)
    g.pop('_login_user', None)
    client = media_upload_env.app.test_client()
    response = client.post(submit_url(media_upload_env.app, media_upload_env.chan, 'video'), content_type='multipart/form-data',
                           data={'title': 'x', 'image_file': (io.BytesIO(padded_video()), 'clip.mp4')})
    assert response.status_code in (302, 413)   # login_required, or the global cap: never a stored upload
    assert Post.query.count() == 0 and stored_files() == []


@pytest.fixture
def linked_video(http_mock):
    """The URL of a video on another site, which answers HEAD and GET."""
    link = 'https://example.com/clip.mp4'
    http_mock.head(link).respond(200, headers={'Content-Type': 'video/mp4'})
    http_mock.get(link).respond(200, html='')
    return link


def assert_ignored_upload(env, response, link):
    """The post was made from the link alone, and the upload left nothing."""
    post = Post.query.one()
    assert response.status_code == 302
    assert media_of(post) is None and post.status == POST_STATUS_PUBLISHED
    assert post.url == link
    assert env.probes == []
    assert stored_files() == []


def test_a_member_who_is_not_a_moderator_cannot_upload(media_upload_env, linked_video):
    client, _ = media_upload_env.client_for(media_upload_env.stranger)
    assert b'name="image_file"' not in client.get(submit_url(media_upload_env.app, media_upload_env.chan, 'video')).data

    response = submit(media_upload_env, media_upload_env.stranger, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'),
                      video_url=linked_video)
    assert_ignored_upload(media_upload_env, response, linked_video)


def test_a_moderator_the_switch_does_not_admit_cannot_upload(media_upload_env, linked_video):
    set_setting('allow_video_file_uploads', 'no')
    client, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'name="image_file"' not in client.get(submit_url(media_upload_env.app, media_upload_env.chan, 'video')).data

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'),
                      video_url=linked_video)
    assert_ignored_upload(media_upload_env, response, linked_video)


def test_a_discussion_community_takes_no_upload(media_upload_env, linked_video):
    client, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'name="image_file"' not in client.get(submit_url(media_upload_env.app, media_upload_env.talk, 'video')).data

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.talk, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'),
                      video_url=linked_video)
    assert_ignored_upload(media_upload_env, response, linked_video)


def test_an_ignored_upload_without_a_link_is_the_forms_ordinary_error(media_upload_env):
    response = submit(media_upload_env, media_upload_env.stranger, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))
    assert response.status_code == 200
    assert b'Give a URL or upload a file.' in response.data
    assert Post.query.count() == 0
    assert stored_files() == []

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.cast, 'audio')
    assert response.status_code == 200
    assert b'Give a URL or upload a file.' in response.data
    assert Post.query.count() == 0
    assert stored_files() == []


def test_an_audio_link_is_an_ordinary_link_post(media_upload_env, http_mock):
    link = 'https://example.com/episode.mp3'
    http_mock.head(link).respond(200, headers={'Content-Type': 'audio/mpeg'})
    http_mock.get(link).respond(200, html='')
    response = submit(media_upload_env, media_upload_env.stranger, media_upload_env.cast, 'audio', audio_url=link)

    post = Post.query.one()
    assert response.status_code == 302
    assert post.type == POST_TYPE_LINK and post.url == link and media_of(post) is None


def ready_post(env):
    post = stored_post(env, env.chan)
    post.status = POST_STATUS_PUBLISHED
    with_media(post, status='ready')
    db.session.commit()
    return post


def edit(env, post, filename=None, payload=b'', **fields):
    client, token = env.client_for(env.mod)
    data = {'title': 'Renamed', 'body': 'about it', 'video_url': post.url, 'language_id': str(env.english.id),
            'notify_author': 'y', 'timezone': 'Europe/London', 'submit': 'Publish', 'csrf_token': token}
    if filename is not None:
        data['image_file'] = (io.BytesIO(payload), filename)
    data.update(fields)
    return client.post(f'/post/{post.id}/edit', data=data, content_type='multipart/form-data')


def test_editing_a_media_post_cannot_replace_its_file(media_upload_env):
    post = ready_post(media_upload_env)
    url, record = post.url, dict(media_of(post))
    with open(media_local_path(post), 'rb') as f:
        before = f.read()

    client, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'name="image_file"' not in client.get(f'/post/{post.id}/edit').data
    response = edit(media_upload_env, post, 'other.mp4', fixture_bytes('video_vp9.webm'))

    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert response.status_code == 200
    assert b'cannot be replaced' in response.data
    assert post.url == url and media_of(post) == record and post.title == 'Processing'
    with open(media_local_path(post), 'rb') as f:
        assert f.read() == before


def test_a_url_edit_of_a_media_post_is_refused_out_loud(media_upload_env):
    """The field is read-only on the form, so a changed URL is a forged or mistaken request. It must not be dropped
    silently under a success message.
    """
    post = ready_post(media_upload_env)
    url, record = post.url, dict(media_of(post))

    client, _ = media_upload_env.client_for(media_upload_env.mod)
    page = client.get(f'/post/{post.id}/edit').data
    assert re.search(rb'<input[^>]*name="video_url"[^>]*readonly', page)

    response = edit(media_upload_env, post, video_url='https://example.com/other.mp4')

    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert response.status_code == 200
    assert b'The media of this post cannot be changed.' in response.data
    assert post.title == 'Processing' and post.url == url and media_of(post) == record


def test_an_unchanged_url_edit_of_a_media_post_is_saved(media_upload_env):
    post = ready_post(media_upload_env)
    url, record = post.url, dict(media_of(post))

    response = edit(media_upload_env, post)

    db.session.expire_all()
    post = db.session.get(Post, post.id)
    assert response.status_code == 302
    assert post.title == 'Renamed' and post.url == url and media_of(post) == record


def test_a_failure_after_the_store_leaves_no_file(media_upload_env, monkeypatch):
    """make_post removes the post and its file when anything raises after store_uploaded_media."""
    def fail(post_id):
        raise RuntimeError('probe queue down')
    monkeypatch.setattr('app.shared.post.queue_probe', fail)

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 302 and '/submit' not in response.headers['Location']
    assert Post.query.count() == 0
    assert stored_files() == []


def test_a_failure_after_the_file_has_gone_still_undoes_the_create(media_upload_env, monkeypatch, caplog):
    """An eager probe_media can move the stored file to S3 before something after it raises. The cleanup's missing file
    must not replace the original error, nor skip the database undo.
    """
    def moved_then_fail(post_id):
        os.unlink(media_local_path(db.session.get(Post, post_id)))
        raise RuntimeError('notify broke after the probe')
    monkeypatch.setattr('app.shared.post.queue_probe', moved_then_fail)

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 302 and '/submit' not in response.headers['Location']
    assert Post.query.count() == 0 and stored_files() == []
    assert 'RuntimeError: notify broke after the probe' in caplog.text
    assert 'FileNotFoundError' not in caplog.text


def test_an_audio_media_post_edit_cannot_replace_its_file_either(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.cast, 'audio.mp3', 'audio', POST_TYPE_LINK)
    url = post.url
    client, token = media_upload_env.client_for(media_upload_env.mod)
    response = client.post(f'/post/{post.id}/edit', content_type='multipart/form-data', data={
        'title': 'Renamed', 'body': 'about it', 'link_url': url, 'language_id': str(media_upload_env.english.id),
        'timezone': 'Europe/London', 'csrf_token': token, 'image_file': (io.BytesIO(b'x'), 'a.mp3')})

    db.session.expire_all()
    assert response.status_code == 200 and b'cannot be replaced' in response.data
    assert db.session.get(Post, post.id).url == url


def page_for(env, user, path):
    if user is None:
        g.pop('_login_user', None)   # see client_for
        return env.app.test_client().get(path)
    return env.client_for(user)[0].get(path)


def test_a_processing_post_is_seen_only_by_its_author_moderators_and_admins(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    other_mod = make_user(media_upload_env.local, 'othermod', local=True)
    make_community_member(other_mod, media_upload_env.chan, is_moderator=True)
    db.session.commit()
    path = f'/post/{post.id}'

    assert page_for(media_upload_env, None, path).status_code == 404
    assert page_for(media_upload_env, media_upload_env.stranger, path).status_code == 404
    page = page_for(media_upload_env, media_upload_env.mod, path)   # the author, who is also the community's moderator
    assert page.status_code == 200 and b'is still being processed' in page.data
    assert page_for(media_upload_env, media_upload_env.founder, path).status_code == 200
    assert page_for(media_upload_env, other_mod, path).status_code == 200


def test_a_post_being_probed_shows_the_processing_notice(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    with_media(post, status='probing')   # probe_media has claimed it
    db.session.commit()

    author, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'is still being processed' in author.get(f'/post/{post.id}').data


def test_a_failed_post_shows_its_reason(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    with_media(post, status='failed', error='The video codec is not supported.')
    db.session.commit()

    author, _ = media_upload_env.client_for(media_upload_env.mod)
    assert b'The video codec is not supported.' in author.get(f'/post/{post.id}').data


def test_a_processing_post_is_not_listed_anywhere(media_upload_env, monkeypatch):
    post = stored_post(media_upload_env, media_upload_env.chan, title='HIDDENCLIP')
    make_post(media_upload_env.chan, media_upload_env.mod, ap_id='https://test.piefed.local/post/shown', title='SHOWNCLIP')
    db.session.commit()
    monkeypatch.setitem(media_upload_env.app.config, 'ENABLE_ALPHA_API', 'true')
    author, _ = media_upload_env.client_for(media_upload_env.mod)

    community_page = author.get('/c/chan').data
    assert b'SHOWNCLIP' in community_page and b'HIDDENCLIP' not in community_page

    titles = [p['post']['title'] for p in author.get('/api/alpha/post/list',
                                                     query_string={'community_id': media_upload_env.chan.id}).get_json()['posts']]
    assert 'SHOWNCLIP' in titles and 'HIDDENCLIP' not in titles

    home = author.get('/', query_string={'sort': 'new'}).data
    assert b'SHOWNCLIP' in home and b'HIDDENCLIP' not in home
    assert post.status == POST_STATUS_PROCESSING


def test_the_activitypub_representation_of_a_processing_post_is_403(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    response = media_upload_env.app.test_client().get(f'/post/{post.id}', headers={'Accept': 'application/activity+json'})
    assert response.status_code == 403


def test_send_post_delivers_nothing_until_the_media_is_ready(media_upload_env, monkeypatch):
    post = stored_post(media_upload_env, media_upload_env.chan)
    media_upload_env.chan.ap_profile_id = media_upload_env.chan.ap_public_url = 'https://peer.example/c/chan'
    media_upload_env.chan.ap_inbox_url = 'https://peer.example/inbox'
    media_upload_env.chan.ap_id = 'chan@peer.example'
    db.session.commit()
    sent = []
    monkeypatch.setattr('app.shared.tasks.pages.send_post_request', lambda inbox, *a, **k: sent.append(inbox))

    send_post(post.id, session=db.session)
    assert sent == []

    post.status = POST_STATUS_PUBLISHED
    with_media(post, status='ready')
    db.session.commit()
    send_post(post.id, session=db.session)
    assert 'https://peer.example/inbox' in sent


def test_store_uploaded_media_refuses_what_it_cannot_accept(media_upload_env):
    post = make_post(media_upload_env.chan, media_upload_env.mod, ap_id='https://test.piefed.local/post/x')
    bad = FileStorage(stream=io.BytesIO(fixture_bytes('not_media.mp4')), filename='x.mp4')
    assert store_uploaded_media(post, bad, 'video') == 'This is not a supported video file.'

    set_setting('max_audio_upload_bytes', 10)
    big = FileStorage(stream=io.BytesIO(fixture_bytes('audio.mp3')), filename='x.mp3')
    assert store_uploaded_media(post, big, 'audio') == 'This audio file is too large.'
    assert post.url is None and media_of(post) is None


def recorded_post(env, url, ap_id='https://test.piefed.local/post/crafted'):
    """A post carrying a media record and `url`, as no code path but store_uploaded_media makes one."""
    post = make_post(env.chan, env.mod, ap_id=ap_id)
    post.url = url
    with_media(post, status='ready')
    db.session.commit()
    return post


def media_url(env, rest):
    return env.app.config['SERVER_URL'] + '/static/media/posts/' + rest


def test_media_local_path_names_a_file_this_server_stored(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    path = media_local_path(post)
    assert re.fullmatch(r'app/static/media/posts/(\w\w)/(\w\w)/\1\2\w{11}\.mp4', path)
    assert os.path.exists(path) and post.url == media_url(media_upload_env, path[len('app/static/media/posts/'):])


@pytest.mark.parametrize('rest', [
    '../../../config.py',                       # traversal
    'ab/cd/../../../../config.py',
    '%2e%2e/%2e%2e/abcdEFGHIJKLMNO.mp4',        # percent-escaped traversal
    'ab/cd/abceEFGHIJKLMNO.mp4',               # directories that are not the name's first four characters
    'ab/cd/x/abcdEFGHIJKLMNO.mp4',             # an extra segment
    'ab/cd/abcdEFGHIJKLMN.mp4',                # a name one character short
    'ab/cd/abcdEFGHIJKLMNO.py',                # an extension we never write
    'ab/cd/abcdEFGHIJKLMNO.mp4\n',
])
def test_media_local_path_refuses_a_url_it_did_not_write(media_upload_env, rest):
    assert media_local_path(recorded_post(media_upload_env, media_url(media_upload_env, rest))) is None


def test_media_local_path_needs_a_media_record_and_a_local_post(media_upload_env):
    stored = stored_post(media_upload_env, media_upload_env.chan)
    link = make_post(media_upload_env.chan, media_upload_env.stranger, ap_id='https://test.piefed.local/post/link')
    link.url = stored.url                       # another post's media, on a post with no record
    assert media_local_path(link) is None
    remote = recorded_post(media_upload_env, stored.url, ap_id='https://peer.example/post/1')
    assert media_local_path(remote) is None     # a remote post, whatever record it carries
    assert media_local_path(recorded_post(media_upload_env, None, ap_id='https://test.piefed.local/post/n')) is None
    assert media_local_path(recorded_post(media_upload_env, 'https://example.com/static/media/posts/ab/cd/abcdEFGHIJKLMNO.mp4',
                                          ap_id='https://test.piefed.local/post/o')) is None


def test_media_local_path_refuses_a_path_that_resolves_outside_the_media_tree(media_upload_env, tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    os.makedirs('app/static/media/posts/ab', exist_ok=True)
    os.symlink(outside, 'app/static/media/posts/ab/cd')
    assert media_local_path(recorded_post(media_upload_env, media_url(media_upload_env, 'ab/cd/abcdEFGHIJKLMNO.mp4'))) is None


def test_a_failed_link_post_never_deletes_another_posts_media(media_upload_env, monkeypatch):
    stored = stored_post(media_upload_env, media_upload_env.chan)
    path = media_local_path(stored)

    def fail(*args, **kwargs):
        raise RuntimeError('a later step fails')
    monkeypatch.setattr('app.shared.post.is_image_url', lambda url: False)
    monkeypatch.setattr('app.shared.post.opengraph_parse', lambda url: None)
    monkeypatch.setattr(Post, 'calculate_cross_posts', fail)   # after post.url is set
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.talk, 'link', link_url=stored.url)

    assert response.status_code == 302 and Post.query.count() == 1
    assert os.path.exists(path)


def test_queue_probe_queues_the_probe_task(monkeypatch):
    calls = []
    monkeypatch.setattr(media_module, 'task_selector', lambda key, **kw: calls.append((key, kw)))
    queue_probe(42)
    assert calls == [('probe_media', {'post_id': 42})]


def test_media_upload_kind_needs_the_kind_the_type_and_the_permission(media_upload_env):
    upload = FileStorage(stream=io.BytesIO(b'x'), filename='x.mp4')
    assert media_upload_kind(media_upload_env.mod, media_upload_env.chan, POST_TYPE_VIDEO, upload) == 'video'
    assert media_upload_kind(media_upload_env.mod, media_upload_env.cast, POST_TYPE_LINK, upload) == 'audio'
    assert media_upload_kind(media_upload_env.stranger, media_upload_env.chan, POST_TYPE_VIDEO, upload) is None
    assert media_upload_kind(media_upload_env.mod, media_upload_env.talk, POST_TYPE_VIDEO, upload) is None
    assert media_upload_kind(media_upload_env.mod, media_upload_env.chan, POST_TYPE_IMAGE, upload) is None
    assert media_upload_kind(media_upload_env.mod, media_upload_env.chan, POST_TYPE_VIDEO, None) is None


def test_a_video_sent_to_the_image_form_of_a_video_channel_takes_the_image_path(media_upload_env):
    """The image form has its own list of extensions, so the video is refused, not stored as media."""
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'image', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 302 and '/submit' not in response.headers['Location']
    assert Post.query.count() == 0
    assert stored_files() == []


def test_an_edit_does_not_schedule_a_processing_post(media_upload_env):
    post = stored_post(media_upload_env, media_upload_env.chan)
    response = edit(media_upload_env, post, scheduled_for='2099-01-01T10:00')

    db.session.expire_all()
    assert response.status_code == 302
    assert db.session.get(Post, post.id).status == POST_STATUS_PROCESSING


def test_the_audio_form_prefills_its_own_link_field(media_upload_env):
    client, _ = media_upload_env.client_for(media_upload_env.mod)
    page = client.get(submit_url(media_upload_env.app, media_upload_env.cast, 'audio'), query_string={'link': 'https://example.com/e.mp3'})
    assert b'value="https://example.com/e.mp3"' in page.data

    source = make_post(media_upload_env.cast, media_upload_env.mod, ap_id='https://test.piefed.local/post/src', title='Source')
    source.url = 'https://example.com/source.mp3'
    db.session.commit()
    page = client.get(submit_url(media_upload_env.app, media_upload_env.cast, 'audio'), query_string={'source': source.id})
    assert b'value="https://example.com/source.mp3"' in page.data


def test_a_quicktime_upload_is_stored_as_mov(media_upload_env):
    post = make_post(media_upload_env.chan, media_upload_env.mod, ap_id='https://test.piefed.local/post/qt')
    upload = FileStorage(stream=io.BytesIO(b'\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  '), filename='clip.bin')
    assert store_uploaded_media(post, upload, 'video') is None
    db.session.commit()
    assert post.url.endswith('.mov') and media_of(post)['mime'] == 'video/quicktime'
    assert os.path.exists(media_local_path(post))


def test_an_audio_link_that_is_not_http_is_the_forms_ordinary_error(media_upload_env):
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.cast, 'audio', audio_url='ftp://example.com/e.mp3')
    assert response.status_code == 200
    assert b'Submitted links need to start with' in response.data
    assert Post.query.count() == 0


def test_an_upload_is_probed_and_published_in_one_eager_request(media_upload_env, monkeypatch):
    """The create queues the probe only after deciding not to federate or notify. So the published post is sent and
    announced once, by probe_media, and not again by the request that sees it come back published.
    """
    monkeypatch.setattr('app.shared.post.queue_probe', queue_probe)
    sent, notified = [], []
    for module in ('app.shared.post', 'app.shared.tasks.media'):
        monkeypatch.setattr(f'{module}.task_selector', lambda key, **kw: sent.append((key, kw)))
        monkeypatch.setattr(f'{module}.notify_about_post', lambda post: notified.append(post.id))
    monkeypatch.setattr('app.shared.tasks.media.make_image_sizes', lambda *args: None)

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 302
    db.session.expire_all()
    post = Post.query.one()
    assert post.status == POST_STATUS_PUBLISHED
    assert media_of(post)['status'] == 'ready' and media_of(post)['codec'] == 'h264'
    assert sent == [('make_post', {'post_id': post.id})]
    assert notified == [post.id]
    image = post.image
    os.unlink(image.local_path_for_url(image.source_url))


@pytest.mark.parametrize('repeat', ['daily', 'weekly', 'monthly'])
def test_an_upload_with_a_repeating_schedule_is_a_form_error(media_upload_env, repeat):
    """A repeat copies every column of the post, and the media record and its file with them."""
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'),
                      scheduled_for='2099-01-01T10:00', repeat=repeat)

    assert response.status_code == 200
    assert b'A post with an uploaded file cannot repeat.' in response.data
    assert Post.query.count() == 0 and stored_files() == [] and media_upload_env.probes == []


def test_an_upload_with_no_repeat_is_still_accepted(media_upload_env):
    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'), repeat='none')
    assert response.status_code == 302 and Post.query.one().status == POST_STATUS_PROCESSING


def test_an_edit_cannot_give_a_media_post_a_repeat(media_upload_env):
    post = ready_post(media_upload_env)
    response = edit(media_upload_env, post, scheduled_for='2099-01-01T10:00', repeat='weekly')

    db.session.expire_all()
    assert response.status_code == 302
    assert db.session.get(Post, post.id).repeat in (None, '', 'none')


def test_the_untyped_submit_url_raises_the_cap_by_the_communitys_default_type(media_upload_env, monkeypatch):
    """The main "Create post" buttons link to /community/<x>/submit, which add_post serves as the community's default
    post type. The cap must follow the same rule.
    """
    monkeypatch.setitem(media_upload_env.app.config, 'MAX_CONTENT_LENGTH', SMALL_GLOBAL)
    media_upload_env.chan.default_post_type = 'video'
    db.session.commit()
    with media_upload_env.app.test_request_context():
        url = url_for('community.add_post', actor=media_upload_env.chan.name)
    assert url.endswith('/submit')

    client, token = media_upload_env.client_for(media_upload_env.mod)
    response = client.post(url, data=form_data(media_upload_env, token, media_upload_env.chan, 'clip.mp4', padded_video()),
                           content_type='multipart/form-data')

    assert response.status_code == 302
    assert media_of(Post.query.one())['bytes'] == SMALL_GLOBAL + 32 * 1024 + 64


def test_the_untyped_submit_url_keeps_the_global_cap_for_a_member(media_upload_env, monkeypatch):
    monkeypatch.setitem(media_upload_env.app.config, 'MAX_CONTENT_LENGTH', SMALL_GLOBAL)
    media_upload_env.chan.default_post_type = 'video'
    db.session.commit()
    with media_upload_env.app.test_request_context():
        url = url_for('community.add_post', actor=media_upload_env.chan.name)

    client, token = media_upload_env.client_for(media_upload_env.stranger)
    response = client.post(url, data=form_data(media_upload_env, token, media_upload_env.chan, 'clip.mp4', padded_video()),
                           content_type='multipart/form-data')
    assert response.status_code == 413


def test_the_post_is_never_listable_while_its_file_is_copied(media_upload_env, monkeypatch):
    """make_post commits the post before the file is copied, which can take a while. The row is processing from the
    start, so no listing shows a stub meanwhile.
    """
    seen = []
    real_store = post_module.store_uploaded_media

    def store_watched(post, uploaded_file, kind):
        with Session(bind=db.engine) as other:   # what every other request sees while the file is copied
            seen.append(other.execute(text('SELECT status FROM post WHERE id = :id'), {'id': post.id}).scalar())
        return real_store(post, uploaded_file, kind)
    monkeypatch.setattr(post_module, 'store_uploaded_media', store_watched)

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'))

    assert response.status_code == 302
    assert seen == [POST_STATUS_PROCESSING]


def test_a_sticky_upload_is_not_featured_while_it_is_processing(media_upload_env, monkeypatch):
    """An Add to the featured collection and a modlog row would name a post nobody can fetch yet."""
    sent = []
    monkeypatch.setattr('app.shared.post.task_selector', lambda key, **kw: sent.append((key, kw)))

    response = submit(media_upload_env, media_upload_env.mod, media_upload_env.chan, 'video', 'clip.mp4', fixture_bytes('video_h264.mp4'), sticky='y')

    post = Post.query.one()
    assert response.status_code == 302 and post.status == POST_STATUS_PROCESSING
    assert post.sticky is True   # probe_media features it when it is published
    assert [key for key, _ in sent if key == 'sticky_post'] == []
    assert ModLog.query.count() == 0


def test_a_sticky_link_post_is_still_featured_at_once(media_upload_env, monkeypatch, http_mock):
    sent = []
    monkeypatch.setattr('app.shared.post.task_selector', lambda key, **kw: sent.append((key, kw)))
    client, token = media_upload_env.client_for(media_upload_env.mod)
    response = client.post(submit_url(media_upload_env.app, media_upload_env.talk, 'discussion'), content_type='multipart/form-data',
                           data={**form_data(media_upload_env, token, media_upload_env.talk), 'sticky': 'y'})

    post = Post.query.one()
    assert response.status_code == 302 and post.status == POST_STATUS_PUBLISHED
    assert ('sticky_post', {'user_id': media_upload_env.mod.id, 'post_id': post.id}) in sent
    assert ModLog.query.filter_by(action='featured_post').count() == 1
