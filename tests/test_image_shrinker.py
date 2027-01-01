"""The client of the optional image shrinker (app/image_shrinker.py): with one configured, an uploaded picture over the
size cap is replaced by the service's smaller copy and stored; without one, or when it fails, the picture is refused.

The service is a stub that answers with a real picture (docs/image-shrinker.md is its contract).
"""
import io
import logging

import httpx
import pytest
import respx
from flask import current_app
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import HTTPException

from app import db
from app.admin.logos import save_logo_upload
from app.community.util import save_banner_file, save_icon_file
from app.image_cap import MAX_IMAGE_UPLOAD_BYTES, advertised_image_cap, image_intake_limit
from app.image_shrinker import too_large_to_store, was_ai_generated
from app.shared.post import store_post_image
from app.shared.upload import process_upload
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('private_static_tree')

URL = 'http://shrinker.test:8080/v1/shrink'
BIG = MAX_IMAGE_UPLOAD_BYTES + 1


def a_picture(fmt='JPEG', size=(40, 30)) -> bytes:
    out = io.BytesIO()
    Image.new('RGB', size, (200, 30, 40)).save(out, fmt)
    return out.getvalue()


def big_upload(name='photo.png', mimetype='image/png') -> FileStorage:
    return FileStorage(stream=io.BytesIO(a_picture('PNG').ljust(BIG, b'\0')), filename=name, content_type=mimetype)


@pytest.fixture
def configured(app, db_session, monkeypatch):
    monkeypatch.setitem(current_app.config, 'IMAGE_SHRINKER_URL', 'http://shrinker.test:8080/')
    monkeypatch.setitem(current_app.config, 'IMAGE_SHRINKER_TOKEN', 'the-token')
    monkeypatch.setitem(current_app.config, 'MEDIA_IMAGE_MAX_DIMENSION', 2000)
    for key in ('MEDIA_IMAGE_FORMAT', 'IMAGE_HASHING_ENDPOINT', 'S3_ACCESS_KEY', 'S3_ACCESS_SECRET', 'S3_ENDPOINT'):
        monkeypatch.setitem(current_app.config, key, '')


@pytest.fixture
def shrinker(configured):
    """The service, answering a small JPEG."""
    with respx.mock:
        yield respx.post(URL).mock(return_value=httpx.Response(200, content=a_picture(),
                                                               headers={'Content-Type': 'image/jpeg'}))


def test_a_picture_over_the_cap_becomes_the_smaller_copy(shrinker):
    upload = big_upload()
    assert upload.mimetype == 'image/png'   # parsed, and kept by werkzeug, before the change

    assert too_large_to_store(upload) is False

    assert (upload.filename, upload.mimetype) == ('photo.jpg', 'image/jpeg')
    assert upload.read() == a_picture() and was_ai_generated(upload) is False
    request = shrinker.calls.last.request
    assert dict(request.url.params) == {'max_bytes': str(MAX_IMAGE_UPLOAD_BYTES), 'max_side': '2000'}
    assert request.headers['Authorization'] == 'Bearer the-token'
    assert request.headers['Content-Length'] == str(BIG) == str(len(request.content))
    assert 'Transfer-Encoding' not in request.headers


def test_a_picture_within_the_cap_is_not_sent(shrinker):
    upload = FileStorage(stream=io.BytesIO(a_picture('PNG')), filename='small.png')
    assert too_large_to_store(upload) is False
    assert upload.filename == 'small.png' and not shrinker.called


@pytest.mark.parametrize('name', ['moving.GIF', 'drawing.svg'])
def test_a_gif_or_svg_over_the_cap_is_refused_unsent(shrinker, name):
    assert too_large_to_store(big_upload(name)) is True
    assert not shrinker.called


def test_a_picture_over_the_intake_limit_is_refused_unsent(shrinker, monkeypatch):
    """A site may allow larger requests than that, for video."""
    monkeypatch.setattr('app.image_cap.MAX_IMAGE_INTAKE_BYTES', BIG - 1)
    assert too_large_to_store(big_upload()) is True
    assert not shrinker.called


def test_without_a_shrinker_it_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(current_app.config, 'IMAGE_SHRINKER_URL', '')
    with respx.mock:
        assert too_large_to_store(big_upload()) is True


@pytest.mark.parametrize('answer, problem', [
    ({'side_effect': httpx.ConnectError('down')}, 'ConnectError'),
    ({'side_effect': httpx.ReadTimeout('slow')}, 'ReadTimeout'),
    ({'return_value': httpx.Response(503, content=b'{}')}, 'status 503'),
    ({'return_value': httpx.Response(200, content=b'<html>', headers={'Content-Type': 'text/html'})}, 'status 200'),
    ({'return_value': httpx.Response(200, content=b'', headers={'Content-Type': 'image/jpeg'})}, 'status 200'),
    ({'return_value': httpx.Response(200, content=b'x' * BIG, headers={'Content-Type': 'image/jpeg'})}, 'status 200'),
], ids=['down', 'slow', 'busy', 'not a picture', 'empty', 'still too large'])
def test_a_failure_refuses_the_picture_and_leaves_it_whole(shrinker, caplog, answer, problem):
    shrinker.mock(**answer)
    upload = big_upload()
    with caplog.at_level(logging.WARNING):
        assert too_large_to_store(upload) is True
    assert f'image shrinker: {problem}' in caplog.text
    assert upload.filename == 'photo.png' and len(upload.read()) == BIG


def test_the_shared_upload_stores_the_copy_under_its_own_type(shrinker):
    url = process_upload(big_upload())
    assert url.endswith('.jpg')
    with Image.open('app/static' + url.split('/static', 1)[1]) as stored:
        assert stored.format == 'JPEG' and stored.size == (40, 30)


@pytest.mark.parametrize('save', [save_icon_file, save_banner_file], ids=['icon', 'banner'])
def test_an_icon_or_banner_is_shrunk(shrinker, save):
    assert save(big_upload()).file_name.endswith('.jpg')
    db.session.rollback()


def test_a_logo_is_shrunk(shrinker):
    assert save_logo_upload(big_upload(), 'app/static/media')['logo'].endswith('.png')


def test_an_icon_the_shrinker_fails_is_a_413(shrinker):
    shrinker.mock(return_value=httpx.Response(415))
    with pytest.raises(HTTPException) as caught:
        save_icon_file(big_upload())
    assert caught.value.code == 413


@pytest.mark.parametrize('by_ai', [True, False])
def test_a_post_is_marked_by_what_the_original_said(shrinker, monkeypatch, by_ai):
    """The copy has no C2PA data, so only the original can say that AI made it."""
    seen = []

    def inspect(data, mimetype):
        seen.append((len(data), mimetype))
        return {'c2pa': {'ai_generated': by_ai and len(data) == BIG}}
    monkeypatch.setattr('app.image_shrinker.inspect_image_c2pa', inspect)
    monkeypatch.setattr('app.shared.post.inspect_image_c2pa', inspect)
    author = make_user(make_instance('test.piefed.local', software='piefed'), 'alice', local=True)
    post = make_post(make_community('pictures'), author, None)

    url, name, _hash = store_post_image(post, big_upload())

    assert url.endswith('.jpg') and name.endswith('.jpg')
    assert seen == [(BIG, 'image/png'), (len(a_picture()), 'image/jpeg')]
    assert bool(post.ai_generated) is by_ai


def test_apps_are_told_the_larger_limit_only_with_a_shrinker(configured, monkeypatch):
    assert image_intake_limit() == 100 * 1024 * 1024
    monkeypatch.setitem(current_app.config, 'MAX_CONTENT_LENGTH', 50 * 1024 * 1024)
    assert advertised_image_cap() == 50 * 1024 * 1024
    monkeypatch.setitem(current_app.config, 'IMAGE_SHRINKER_URL', '')
    assert image_intake_limit() == advertised_image_cap() == MAX_IMAGE_UPLOAD_BYTES
