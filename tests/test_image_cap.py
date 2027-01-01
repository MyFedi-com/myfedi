"""The size cap of an uploaded picture (app/image_cap.py): every way a picture can be uploaded refuses one over it before
anything is stored, takes one exactly at it, and the client APIs tell apps the same number.

The pictures are real PNGs padded after their last chunk, which Pillow ignores, so the size is all that can refuse one.
"""
import io
import os

import pytest
from flask import current_app
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import HTTPException

from app import db
from app.admin.logos import save_logo_upload
from app.community.util import save_banner_file, save_icon_file
from app.image_cap import MAX_IMAGE_UPLOAD_BYTES, advertised_image_cap, over_image_cap
from app.models import File
from app.shared.upload import UPLOAD_TOO_LARGE, is_refused_upload, is_too_large_upload, process_upload

pytestmark = pytest.mark.usefixtures('private_static_tree')


def padded_png(size: int) -> bytes:
    """A PNG Pillow decodes, `size` bytes long."""
    buffer = io.BytesIO()
    Image.new('RGB', (30, 20), (10, 20, 30)).save(buffer, format='PNG')
    return buffer.getvalue().ljust(size, b'\0')


def upload(size: int) -> FileStorage:
    return FileStorage(stream=io.BytesIO(padded_png(size)), filename='photo.png', content_type='image/png')


def media_files() -> set[str]:
    return {os.path.join(folder, name) for root in ('app/static/media', 'app/static/tmp')
            for folder, _folders, names in os.walk(root) for name in names}


def test_the_cap_is_10_mib():
    assert MAX_IMAGE_UPLOAD_BYTES == 10 * 1024 * 1024


def test_the_cap_itself_is_allowed_and_the_stream_is_left_rewound():
    at, over = io.BytesIO(b'x' * 10), io.BytesIO(b'x' * 11)
    over.seek(5)
    assert over_image_cap(at, 10) is False and over_image_cap(over, 10) is True
    assert at.tell() == 0 and over.tell() == 0


def test_the_shared_upload_refuses_a_picture_over_the_cap_and_stores_nothing(app, db_session):
    before = media_files()
    with pytest.raises(Exception) as caught:
        process_upload(upload(MAX_IMAGE_UPLOAD_BYTES + 1))
    assert str(caught.value) == UPLOAD_TOO_LARGE
    assert is_refused_upload(caught.value) and is_too_large_upload(caught.value)
    assert media_files() == before and File.query.count() == 0


def test_the_shared_upload_takes_a_picture_at_the_cap(app, db_session):
    assert process_upload(upload(MAX_IMAGE_UPLOAD_BYTES)).endswith('.png')


@pytest.mark.parametrize('save', [save_icon_file, save_banner_file,
                                  lambda file: save_logo_upload(file, 'app/static/media')],
                         ids=['icon', 'banner', 'logo'])
def test_an_icon_banner_or_logo_over_the_cap_is_a_413_and_stores_nothing(app, db_session, save):
    before = media_files()
    with pytest.raises(HTTPException) as caught:
        save(upload(MAX_IMAGE_UPLOAD_BYTES + 1))
    assert caught.value.code == 413
    assert media_files() == before
    assert save(upload(MAX_IMAGE_UPLOAD_BYTES))
    db.session.rollback()


def test_apps_are_told_the_cap_or_a_lower_request_limit(app, monkeypatch):
    assert advertised_image_cap() == MAX_IMAGE_UPLOAD_BYTES
    monkeypatch.setitem(current_app.config, 'MAX_CONTENT_LENGTH', 5000)
    assert advertised_image_cap() == 5000
