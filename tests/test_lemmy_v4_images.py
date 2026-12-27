"""Images in Lemmy 1.0's API: an upload, the admin media page's list and deletion, and the health check, each answered
in lemmy-js-client 1.0's type.
"""
from unittest.mock import patch

from app import db
from app.lemmy import pictrs
from app.models import File, user_file
from tests.factories import grant_permission, make_admin, make_user
from tests.lemmy_v4_client import bearer, call, refused


def _upload(person, name='cat.png'):
    """A stored image that belongs to `person`."""
    stored = File(file_name=name, source_url=f'https://test.piefed.local/static/media/{name}')
    db.session.add(stored)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=person.id, file_id=stored.id))
    db.session.commit()
    return stored


def test_an_image_is_uploaded_and_named_by_its_signed_name(lemmy_v4, monkeypatch):
    url = 'https://test.piefed.local/static/media/up.png'
    monkeypatch.setattr('app.lemmy.pictrs.post_upload_image', lambda auth, image: {'url': url})
    response = lemmy_v4['client'].post('/api/v4/image', headers=lemmy_v4['headers'],
                                       data={'images[]': (open(__file__, 'rb'), 'up.png')},
                                       content_type='multipart/form-data')
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json() == {'image_url': url, 'filename': pictrs.signed(url)}
    assert refused(lemmy_v4, 'post', '/image', {}) == 'invalid_request'


def test_the_health_check(lemmy_v4):
    call(lemmy_v4, 'get', '/image/health')


def test_an_admin_lists_every_upload(lemmy_v4):
    _upload(lemmy_v4['person'])
    _upload(lemmy_v4['person'], 'dog.png')
    manager = make_user(None, 'lemmyfourmedia', local=True)
    grant_permission(manager, 'manage media')
    model = 'PagedResponse<LocalImageView>'
    body = call(lemmy_v4, 'get', '/image/list', {'limit': '1'}, model, headers=bearer(manager))
    assert len(body['items']) == 1 and body['next_page'] == '2'
    second = call(lemmy_v4, 'get', '/image/list', {'limit': '1', 'page_cursor': '2'}, model, headers=bearer(manager))
    assert len(second['items']) == 1 and 'next_page' not in second
    assert refused(lemmy_v4, 'get', '/image/list') == 'not_an_admin'


def test_an_admin_deletes_an_upload(lemmy_v4):
    stored = _upload(lemmy_v4['person'])
    admin = make_admin(make_user(None, 'lemmyfourimageadmin', local=True))
    assert refused(lemmy_v4, 'delete', '/image', {'filename': pictrs.signed(stored.source_url)}) == 'not_an_admin'
    assert refused(lemmy_v4, 'delete', '/image', {'filename': 'forged'}, headers=bearer(admin), status=404) == \
        'not_found'
    assert refused(lemmy_v4, 'delete', '/image', {}, headers=bearer(admin), status=404) == 'not_found'
    with patch('app.lemmy.v4.images.process_file_delete', return_value=False):
        assert refused(lemmy_v4, 'delete', '/image', {'filename': pictrs.signed(stored.source_url)},
                       headers=bearer(admin), status=404) == 'not_found'
    with patch('app.models.File.delete_from_disk'):
        call(lemmy_v4, 'delete', '/image', {'filename': pictrs.signed(stored.source_url)}, headers=bearer(admin))
    assert db.session.get(File, stored.id) is None
    assert refused(lemmy_v4, 'delete', '/image', {'filename': pictrs.signed(stored.source_url)},
                   headers=bearer(admin), status=404) == 'not_found'


def test_a_token_is_needed(lemmy_v4):
    assert refused(lemmy_v4, 'get', '/image/list', headers={}, status=401) == 'incorrect_login'
    assert refused(lemmy_v4, 'delete', '/image', {}, headers={}, status=401) == 'incorrect_login'
