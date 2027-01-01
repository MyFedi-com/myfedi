"""Uploads through the C2S API: `uploadMedia` and its limits, an upload and reading it back, posts and replies that name
uploads, and the owner's profile picture. A direct message takes none.
"""
import io
import json
from itertools import count

import httpx
import pytest
import respx
from PIL import Image

import app.activitypub.actor as activitypub_actor
import app.activitypub.c2s as c2s
import app.request_hooks as request_hooks
from app import db
from app.activitypub import c2s_media, reader_media
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_ENDPOINT_NAMES
from app.community.forms import MAX_IMAGE_UPLOAD_BYTES
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_GALLERY, POST_TYPE_IMAGE, VISIBILITY_FOLLOWERS
from app.models import ALT_TEXT_MAX, File, Post, PostReply, User
from app.oauth_server import tokens
from app.shared.upload import UPLOAD_IMAGE_EXTENSIONS
from app.utils import set_setting
from tests.factories import make_community, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
BASE = 'https://test.piefed.local'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
pytestmark = pytest.mark.usefixtures('private_static_tree')  # uploads land in a scratch app/static


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """Two local people, two communities and one token per scope. `federated` records whose profile change would be sent
    to other servers. Fetching an actor fails the test.
    """
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched an actor')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    federated = []
    monkeypatch.setattr(c2s, 'federate_profile', lambda user: federated.append(user.id))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'mediame', local=True, with_keys=True)
    other = make_user(None, 'mediaother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
    microblogs = make_community('microblogs')
    microblogs.kind = COMMUNITY_KIND_MICROBLOGS
    db.session.commit()
    media, _refresh = tokens.issue_token(registered, me, 'write:media')
    writes, _refresh = tokens.issue_token(registered, me, 'write:statuses')
    accounts, _refresh = tokens.issue_token(registered, me, 'write:accounts')
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    theirs, _refresh = tokens.issue_token(registered, other, 'write:media write:statuses')
    return {'me': me, 'other': other, 'media': media, 'writes': writes, 'accounts': accounts, 'statuses': statuses,
            'theirs': theirs, 'client': app.test_client(), 'federated': federated,
            'community': make_community('mediacooking')}


def _png(width=40, height=20) -> io.BytesIO:
    data = io.BytesIO()
    Image.new('RGB', (width, height), 'orange').save(data, format='PNG')
    data.seek(0)
    return data


def _upload(world, token=None, actor=None, content=None, name='pie.png', kind='image/png', part=None, **parts):
    """POST a picture to the owner's `uploadMedia`, with `part` as the form's `object`."""
    data = {'file': (content or _png(), name, kind), **parts}
    if part is not None:
        data['object'] = part if isinstance(part, str) else json.dumps(part)
    return world['client'].post(f"/u/{actor or world['me'].user_name}/media", content_type='multipart/form-data',
                                headers={'Authorization': f"Bearer {token or world['media']}"}, data=data)


def _uploaded(world, alt=None) -> dict:
    """The Image an accepted upload is answered with."""
    response = _upload(world, part={'type': 'Image', 'name': alt} if alt else None)
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _get(world, path, token=None):
    headers = {'Accept': AS}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['writes']}"})


def _note(world, attachment, text='Two pies.', **fields):
    """Post a public Note with `attachment`."""
    return _send(world, {'type': 'Create', 'to': [PUBLIC],
                         'object': {'type': 'Note', 'content': text, 'attachment': attachment, **fields}})


def _our_picture_is_an_image(http_mock):
    """A one-picture post is a link to the upload, and the link check asks that address for its type."""
    http_mock.head(url__startswith=f'{BASE}/static/media/').respond(200, headers={'Content-Type': 'image/png'})


def _created_post(response) -> Post:
    assert response.status_code == 201, response.get_data(as_text=True)
    return Post.query.filter(Post.ap_create_id == response.get_json()['id']).one()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def test_the_actor_names_its_upload_media_endpoint_in_full_and_minimal_documents(world):
    """Secure mode serves a minimal actor document, which must keep the endpoint too."""
    response = _get(world, f"/u/{world['me'].user_name}")
    assert response.get_json()['endpoints']['uploadMedia'] == f"{world['me'].public_url()}/media"
    assert 'uploadMedia' in MINIMAL_ACTOR_ENDPOINT_NAMES


def test_the_limits_are_the_sites_own(world, app):
    """An app reads its limits here, so they must be the ones the server enforces."""
    set_setting('max_album_images', 6)
    response = _get(world, f"/u/{world['me'].user_name}/media", world['media'])
    assert response.status_code == 200
    assert response.get_json() == {'maxAttachments': 6, 'maxBytes': MAX_IMAGE_UPLOAD_BYTES,
                                   'maxDimension': app.config['MEDIA_IMAGE_MAX_DIMENSION'],
                                   'maxDescription': ALT_TEXT_MAX, 'mediaTypes': sorted(c2s_media.MEDIA_TYPE_EXTENSIONS)}
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Vary'].startswith('Accept, Authorization')


def test_every_type_offered_is_one_the_shared_upload_takes(world):
    assert set(c2s_media.MEDIA_TYPE_EXTENSIONS.values()) <= set(UPLOAD_IMAGE_EXTENSIONS)


def test_an_upload_is_stored_published_nowhere_and_answered_with_its_image(world):
    posts = Post.query.count()
    response = _upload(world, part={'type': 'Image', 'name': '  an orange pie  '})
    assert response.status_code == 201, response.get_data(as_text=True)
    image = response.get_json()
    file_id = int(image['id'].rsplit('/', 1)[1])
    assert image['id'] == f"{world['me'].public_url()}/media/{file_id}" == response.headers['Location']
    assert (image['type'], image['name']) == ('Image', 'an orange pie')
    assert image['url'].startswith(f'{BASE}/static/media/') and image['mediaType'].startswith('image/')
    assert db.session.get(File, file_id).alt_text == 'an orange pie'
    assert Post.query.count() == posts
    assert response.headers['Cache-Control'] == 'private, no-store'


@pytest.mark.parametrize('shell', [{'type': 'Create', 'object': {'type': 'Image', 'name': 'pie'}},
                                   {'type': 'Document', 'mediaType': 'image/png', 'name': 'pie'}],
                         ids=['create', 'document'])
def test_a_create_or_an_image_document_is_a_shell_too(world, shell):
    response = _upload(world, part=shell)
    assert response.status_code == 201 and response.get_json()['name'] == 'pie'


def test_an_upload_without_a_shell_has_no_alt_text(world):
    assert 'name' not in _uploaded(world)


def test_an_upload_whose_type_names_it_is_stored_by_that_type(world):
    """The shared upload knows a picture by its name, but a phone's photo may come without an extension."""
    response = _upload(world, name='1731380000000')
    assert response.status_code == 201, response.get_data(as_text=True)


def test_an_upload_strips_the_pictures_metadata(world):
    """A phone writes its location in a photo's EXIF."""
    photo = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = 'PhoneMaker'
    Image.new('RGB', (30, 30), 'orange').save(photo, format='JPEG', exif=exif)
    photo.seek(0)
    image = _upload(world, content=photo, name='pie.jpg', kind='image/jpeg').get_json()
    path = File.local_path_for_url(image['url'])
    assert path is not None and not Image.open(path).getexif()


@pytest.mark.parametrize('content_type, data, status, error', [
    ('application/json', None, 415, 'Send multipart/form-data'),
    ('multipart/form-data', {}, 400, 'Validation failed: File is missing'),
], ids=['not-multipart', 'no-file'])
def test_a_body_that_is_no_upload_is_refused(world, content_type, data, status, error):
    response = world['client'].post(f"/u/{world['me'].user_name}/media", content_type=content_type,
                                    headers={'Authorization': f"Bearer {world['media']}"}, data=data or '{}')
    _refused(response, status, error)


@pytest.mark.parametrize('shell, error', [
    ('not json', 'The object part is not JSON'),
    ({'type': 'Note'}, 'The object part is not a picture'),
    ({'type': 'Document', 'mediaType': 'video/mp4'}, 'The object part is not a picture'),
    ({'type': 'Create', 'object': 'https://elsewhere.example/x'}, 'The object part is not a picture'),
    ({'type': 'Image', 'name': 'x' * (ALT_TEXT_MAX + 1)},
     f'Validation failed: Description is longer than {ALT_TEXT_MAX} characters'),
], ids=['not-json', 'a-note', 'a-video', 'a-create-of-nothing', 'alt-too-long'])
def test_a_shell_that_is_not_a_picture_is_refused_and_nothing_stored(world, shell, error):
    files = File.query.count()
    _refused(_upload(world, part=shell), 400, error)
    assert File.query.count() == files


def test_a_shell_sent_as_a_file_part_is_read_too(world):
    shell = (io.BytesIO(json.dumps({'type': 'Image', 'name': 'pie'}).encode()), 'object.json', AS)
    response = _upload(world, object=shell)
    assert response.status_code == 201 and response.get_json()['name'] == 'pie'


def test_a_picture_over_the_cap_is_refused(world, monkeypatch):
    monkeypatch.setattr(c2s_media, 'MAX_IMAGE_UPLOAD_BYTES', 10)
    _refused(_upload(world), 413, 'Validation failed: a picture is at most 10 bytes')


def test_a_picture_over_the_cap_is_taken_where_it_can_be_shrunk(world, app, monkeypatch):
    """Over the cap and the request limit that goes with it, but within what a site with an image shrinker takes."""
    monkeypatch.setitem(app.config, 'IMAGE_SHRINKER_URL', 'http://shrinker.test:8080')
    limits = world['client'].get(f"/u/{world['me'].user_name}/media",
                                 headers={'Authorization': f"Bearer {world['media']}"}).get_json()
    assert limits['maxBytes'] == 100 * 1024 * 1024
    smaller = io.BytesIO()
    Image.new('RGB', (20, 10), 'orange').save(smaller, format='JPEG')
    big = io.BytesIO(_png().getvalue().ljust(MAX_IMAGE_UPLOAD_BYTES + 2 * 1024 * 1024, b'\0'))
    with respx.mock:
        respx.post('http://shrinker.test:8080/v1/shrink').mock(return_value=httpx.Response(
            200, content=smaller.getvalue(), headers={'Content-Type': 'image/jpeg'}))
        response = _upload(world, content=big)
    assert response.status_code == 201, response.get_data(as_text=True)
    assert response.get_json()['url'].endswith('.jpg')


def test_a_body_larger_than_a_picture_is_refused_before_it_is_read(world, monkeypatch):
    """The body is capped at a picture's limit plus its form fields, not at the global limit. A larger one is refused by
    its length, before any of it is parsed or stored.
    """
    monkeypatch.setattr(request_hooks, 'image_intake_limit', lambda: 10)
    monkeypatch.setattr(request_hooks, 'MEDIA_UPLOAD_SLACK', 100)
    stored = File.query.count()
    big = io.BytesIO(b'x' * 2000)
    assert _upload(world, content=big).status_code == 413
    assert File.query.count() == stored


def test_a_picture_with_damaged_exif_is_taken(world):
    content = io.BytesIO()
    Image.new('RGB', (20, 10), 'orange').save(content, format='PNG', exif=b'Exif\0\0' + bytes(16))
    content.seek(0)
    response = _upload(world, content=content)
    assert response.status_code == 201, response.get_data(as_text=True)


def test_a_lower_limit_for_every_request_holds_here_too(world, app, monkeypatch):
    monkeypatch.setitem(app.config, 'IMAGE_SHRINKER_URL', 'http://shrinker.test:8080')
    monkeypatch.setitem(app.config, 'MAX_CONTENT_LENGTH', 1000)
    assert _upload(world, content=io.BytesIO(b'x' * 2000)).status_code == 413


def test_an_owner_over_their_quota_gets_no_picture_shrunk(world, app, monkeypatch):
    assert _upload(world).status_code == 201
    monkeypatch.setitem(app.config, 'FILE_UPLOAD_QUOTA', 1)
    monkeypatch.setattr(c2s_media, 'too_large_to_store', lambda *args: pytest.fail('the picture was shrunk'))
    _refused(_upload(world), 422, 'Validation failed: your storage quota is used up')


def test_nothing_is_taken_from_an_owner_over_their_storage_quota(world, app, monkeypatch):
    """The website's media library has the same quota. The Mastodon API's media endpoint is checked beside this one."""
    assert _upload(world).status_code == 201
    monkeypatch.setitem(app.config, 'FILE_UPLOAD_QUOTA', 1)  # the one upload now passes it
    stored = File.query.count()
    _refused(_upload(world), 422, 'Validation failed: your storage quota is used up')
    mastodon = world['client'].post('/api/v1/media', content_type='multipart/form-data',
                                    headers={'Authorization': f"Bearer {world['media']}"},
                                    data={'file': (_png(), 'pie.png', 'image/png')})
    assert (mastodon.status_code, mastodon.get_json()) == (422, {'error': 'Validation failed: your storage quota is used up'})
    assert File.query.count() == stored
    assert _upload(world, token=world['theirs'], actor=world['other'].user_name).status_code == 201, 'theirs, within'


@pytest.mark.parametrize('kind', ['video/mp4', 'image/tiff', 'text/plain'])
def test_a_type_the_shared_upload_does_not_take_is_refused(world, kind):
    _refused(_upload(world, kind=kind), 422, 'Validation failed: that type of picture is not taken')


def test_bytes_that_are_not_the_picture_their_type_says_are_refused(world):
    response = _upload(world, content=io.BytesIO(b'not a picture at all'))
    assert response.status_code == 422 and response.get_json()['error']
    assert response.headers['Cache-Control'] == 'private, no-store'


def test_an_upload_is_read_back_by_its_uploader_alone(world):
    """"""
    image = _uploaded(world, 'pie')
    path = image['id'].removeprefix(BASE)
    response = _get(world, path, world['media'])
    assert (response.status_code, response.get_json()) == (200, image)
    theirs = _upload(world, token=world['theirs'], actor=world['other'].user_name).get_json()
    assert _get(world, f"/u/{world['me'].user_name}/media/{theirs['id'].rsplit('/', 1)[1]}",
                world['media']).status_code == 404
    assert _get(world, f"/u/{world['me'].user_name}/media/999999", world['media']).status_code == 404


def test_an_uploads_image_gives_its_size_when_known_and_a_type_only_when_its_address_shows_one(world):
    file = File(source_url=f'{BASE}/static/media/posts/ab/cd/pie.png', width=40, height=20)
    db.session.add(file)
    db.session.commit()
    assert c2s_media.image_of(world['me'], file) == {
        'id': c2s_media.upload_url(world['me'], file), 'type': 'Image', 'url': file.source_url,
        'mediaType': 'image/png', 'width': 40, 'height': 20}
    file.source_url, file.height = f'{BASE}/static/media/posts/ab/cd/pie', None
    assert c2s_media.image_of(world['me'], file) == {
        'id': c2s_media.upload_url(world['me'], file), 'type': 'Image', 'url': file.source_url}


def test_who_may_upload_and_read(world):
    me = world['me'].user_name
    assert _upload(world, token='nonsense').status_code == 401   # noqa: S106 -- no token, the one refused
    assert _upload(world, token=world['writes']).status_code == 403  # without write:media
    _refused(_upload(world, token=world['theirs']), 403, 'This is not your uploadMedia')
    for path in (f'/u/{me}/media', f'/u/{me}/media/1'):
        assert _get(world, path).status_code == 401
        assert _get(world, path, 'nonsense').status_code == 401
        assert _get(world, path, world['writes']).status_code == 403
        assert _get(world, path, world['theirs']).status_code == 403


def test_secure_mode_lets_the_owners_bearer_through_to_the_reads():
    assert {'activitypub.user_media', 'activitypub.user_upload'} <= set(BEARER_READ_ENDPOINTS)


def test_one_picture_makes_an_image_post_with_its_alt_text(world, http_mock):
    _our_picture_is_an_image(http_mock)
    image = _uploaded(world, 'a pie')
    post = _created_post(_note(world, [{'type': 'Image', 'id': image['id']}], text='A pie.'))
    assert post.type == POST_TYPE_IMAGE and post.image.alt_text == 'a pie'


def test_pictures_make_a_gallery_post_in_the_order_given(world):
    first, second = _uploaded(world, 'one'), _uploaded(world, 'two')
    post = _created_post(_note(world, [second['id'], {'type': 'Image', 'id': first['id']}]))
    assert post.type == POST_TYPE_GALLERY
    assert [file.alt_text for file in post.album_images()] == ['two', 'one']


def test_an_attachments_own_name_replaces_its_alt_text(world):
    first, second = _uploaded(world, 'old'), _uploaded(world)
    post = _created_post(_note(world, [{'type': 'Image', 'id': first['id'], 'name': '  new  '},
                                       {'type': 'Image', 'id': second['id'], 'name': ''}]))
    assert [file.alt_text for file in post.album_images()] == ['new', None]


def test_pictures_alone_need_no_text_and_followers_only_keeps_them(world, http_mock):
    _our_picture_is_an_image(http_mock)
    image = _uploaded(world)
    response = _send(world, {'type': 'Create', 'to': [world['me'].followers_url()],
                             'object': {'type': 'Note', 'content': '', 'attachment': image['id']}})
    post = _created_post(response)
    assert post.type == POST_TYPE_IMAGE and post.visibility == VISIBILITY_FOLLOWERS


def test_too_many_pictures_are_refused(world):
    set_setting('max_album_images', 2)
    ids = [_uploaded(world)['id'] for _ in range(3)]
    posts = Post.query.count()
    _refused(_note(world, ids), 400, 'Validation failed: at most 2 pictures')
    assert Post.query.count() == posts


def test_a_picture_that_is_not_ones_own_upload_is_refused(world):
    theirs = _upload(world, token=world['theirs'], actor=world['other'].user_name).get_json()
    mine = _uploaded(world)
    their_id_under_mine = f"{world['me'].public_url()}/media/{theirs['id'].rsplit('/', 1)[1]}"
    for attachment in ([theirs['id']], [their_id_under_mine], [f"{world['me'].public_url()}/media/999999"],
                       ['https://elsewhere.example/a.png'],
                       [mine['url']], [5]):
        _refused(_note(world, attachment), 400, 'Validation failed: a picture is not yours or not there')


def _typed_url(world, url) -> str:
    """The upload id of a media-library row whose URL the owner typed on the website."""
    file = File(source_url=url)
    db.session.add(file)
    db.session.commit()
    db.session.execute(db.text('INSERT INTO "user_file" (file_id, user_id, size) VALUES (:file_id, :user_id, 0)'),
                       {'file_id': file.id, 'user_id': world['me'].id})
    db.session.commit()
    return f"{world['me'].public_url()}/media/{file.id}"


@pytest.mark.parametrize('url', ['javascript:alert(document.domain)', 'https://elsewhere.example/track.png'])
def test_a_typed_url_in_the_media_library_is_no_upload(world, monkeypatch, url):
    """A typed URL is linked to its owner, but no upload wrote it. It is not a picture to post or to read back, and
    nothing is fetched for it.
    """
    monkeypatch.setattr(c2s_media, 'get_request', lambda *args, **kwargs: pytest.fail('fetched a typed URL'))
    typed = _typed_url(world, url)
    mine = _uploaded(world)
    for attachment in ([typed], [mine['id'], typed]):
        _refused(_note(world, attachment), 400, 'Validation failed: a picture is not yours or not there')
    assert _get(world, typed, world['media']).status_code == 404
    _refused(_profile(world, icon=typed), 400, 'Validation failed: a picture is not yours or not there')
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_link_attachment_is_the_posts_link_not_a_picture(world, monkeypatch):
    """A `Link` names a link post's link. A separate upload beside it is refused, as a post has a link or pictures."""
    image = _uploaded(world)
    _refused(_note(world, [{'type': 'Link', 'href': 'https://example.com/pies'}, image['id']]), 400,
             'Validation failed: a post has a link or pictures, not both')
    monkeypatch.setattr('app.shared.post.opengraph_parse', lambda url: None)  # no preview is fetched
    monkeypatch.setattr('app.shared.post.is_image_url', lambda url: False)
    post = _created_post(_note(world, [{'type': 'Link', 'href': 'https://example.com/pies', 'id': image['id']}]))
    assert post.url == 'https://example.com/pies'


def test_a_picture_named_twice_is_refused(world):
    image = _uploaded(world)
    _refused(_note(world, [image['id'], image['id']]), 400, 'Validation failed: a picture is named twice')


def test_pictures_with_a_link_are_refused(world):
    image = _uploaded(world)
    _refused(_note(world, [image['id']], url='https://example.com/pies'), 400,
             'Validation failed: a post has a link or pictures, not both')


def test_a_refused_post_keeps_the_uploads_alt_text(world):
    image = _uploaded(world, 'kept')
    _refused(_note(world, [{'id': image['id'], 'name': 'changed'}], url='https://example.com/x'), 400,
             'Validation failed: a post has a link or pictures, not both')
    db.session.expire_all()
    assert db.session.get(File, int(image['id'].rsplit('/', 1)[1])).alt_text == 'kept'


def test_a_replys_pictures_go_in_its_body_and_its_text_may_be_blank(world):
    post = make_post(world['community'], world['other'], ap_id=f'{BASE}/post/media{next(_SERIAL)}')
    image = _uploaded(world, 'a crumb')
    response = _send(world, {'type': 'Create', 'object': {'type': 'Note', 'content': '', 'inReplyTo': post.ap_id,
                                                          'attachment': [image['id']]}})
    assert response.status_code == 201, response.get_data(as_text=True)
    reply = PostReply.query.filter(PostReply.ap_create_id == response.get_json()['id']).one()
    assert reply.body == f"![a crumb]({image['url']})"


def test_a_direct_message_with_pictures_is_refused(world):
    image = _uploaded(world)
    response = _send(world, {'type': 'Create', 'to': [world['other'].public_url()],
                             'object': {'type': 'Note', 'content': 'hi', 'attachment': [image['id']]}})
    _refused(response, 400, 'Validation failed: a direct message has no pictures')


def test_a_comments_own_pictures_are_read_as_its_attachments(world):
    post = make_post(world['community'], world['other'], ap_id=f'{BASE}/post/media{next(_SERIAL)}')
    image = _uploaded(world, 'a crumb')
    _send(world, {'type': 'Create', 'object': {'type': 'Note', 'content': 'Look', 'inReplyTo': post.ap_id,
                                               'attachment': [image['id']]}})
    response = _get(world, f"/u/{world['me'].user_name}/outbox", world['statuses'])
    comment = next(item['object'] for item in response.get_json()['orderedItems']
                   if item['object'].get('inReplyTo') == post.ap_id)
    assert comment['attachment'] == [{'type': 'Image', 'url': image['url'], 'mediaType': image['mediaType'],
                                      'name': 'a crumb'}]


def test_only_this_servers_pictures_in_a_comment_are_listed_each_once(world):
    post = make_post(world['community'], world['other'], ap_id=f'{BASE}/post/media{next(_SERIAL)}')
    ours = f'{BASE}/static/media/posts/ab/cd/pie.webp'
    reply = make_post_reply(post, world['other'])
    reply.body_html = (f'<p>x</p><img src="https://elsewhere.example/a.png" alt="far"><img src="{ours}" alt=" ">'
                       f'<img src="{ours}" alt="again"><img alt="no address">')
    assert reader_media.comment_pictures(reply, BASE) == [{'type': 'Image', 'url': ours, 'mediaType': 'image/webp'}]
    reply.body_html = f'<img src="{ours}?x=1"><img src="{BASE}/static/media/../secret.png">'  # never a query or ..
    assert reader_media.comment_pictures(reply, BASE) == []
    reply.body_html = '<p>no pictures</p>'
    assert reader_media.comment_pictures(reply, BASE) == []
    reply.body_html = f'<img src="{BASE}/static/media/posts/ab/cd/pie">'  # no type in its name, so none is claimed
    assert reader_media.comment_pictures(reply, BASE) == [{'type': 'Image', 'url': f'{BASE}/static/media/posts/ab/cd/pie'}]


def test_a_posts_pictures_are_not_taken_from_its_body(world):
    post = make_post(world['community'], world['other'], ap_id=f'{BASE}/post/media{next(_SERIAL)}')
    post.body_html = f'<img src="{BASE}/static/media/posts/ab/cd/pie.webp">'
    db.session.commit()
    from app.activitypub.util import create_activity_of
    activity = reader_media.for_reader(create_activity_of(post), post, world['me'])
    assert 'attachment' not in activity['object'] or all(
        entry.get('url') != f'{BASE}/static/media/posts/ab/cd/pie.webp' for entry in activity['object']['attachment'])


def _profile(world, **fields):
    """Update the owner's profile with `fields`."""
    return _send(world, {'type': 'Update', 'object': {'type': 'Person', 'id': world['me'].public_url(), **fields}},
                 world['accounts'])


def test_an_upload_becomes_the_owners_profile_picture_and_is_then_gone(world):
    image = _uploaded(world)
    file_id = int(image['id'].rsplit('/', 1)[1])
    response = _profile(world, name='Pie Person', icon={'type': 'Image', 'id': image['id']})
    assert response.status_code == 201, response.get_data(as_text=True)
    db.session.expire_all()
    me = db.session.get(User, world['me'].id)
    assert me.avatar_id is not None and me.avatar_id != file_id and me.title == 'Pie Person'
    assert db.session.get(File, file_id) is None
    assert world['federated'] == [me.id]
    assert response.get_json()['object']['icon']['url'] == reader_media.copy_url(me.avatar, BASE)


def test_a_new_profile_picture_replaces_the_old(world):
    _profile(world, icon={'type': 'Image', 'id': _uploaded(world)['id']})
    db.session.expire_all()
    old = db.session.get(User, world['me'].id).avatar_id
    _profile(world, icon=_uploaded(world)['id'])  # the bare id names it too
    db.session.expire_all()
    assert db.session.get(User, world['me'].id).avatar_id not in (None, old)
    assert db.session.get(File, old) is None


@pytest.mark.parametrize('icon, error', [
    (None, 'Validation failed: icon must be a picture'),
    ({'type': 'Link', 'href': 'https://elsewhere.example/a.png'}, 'Validation failed: icon must be an Image'),
    ({'type': 'Image', 'url': 'https://elsewhere.example/a.png'},
     'Validation failed: a picture is not yours or not there'),
    ('https://test.piefed.local/u/mediame/media/999999', 'Validation failed: a picture is not yours or not there'),
], ids=['null', 'a-link', 'a-url', 'not-there'])
def test_an_icon_that_names_no_upload_of_the_owners_is_refused_and_nothing_changes(world, icon, error):
    _refused(_profile(world, name='Changed', icon=icon), 400, error)
    db.session.expire_all()
    me = db.session.get(User, world['me'].id)
    assert me.title != 'Changed' and me.avatar_id is None and world['federated'] == []


def test_a_picture_unreadable_where_it_is_stored_changes_nothing(world, monkeypatch):
    image = _uploaded(world)
    monkeypatch.setattr(File, 'local_path_for_url', staticmethod(lambda url: None))
    monkeypatch.setattr(c2s_media, 'get_request', lambda *args, **kwargs: type('R', (), {'status_code': 404})())
    _refused(_profile(world, name='Changed', icon=image['id']), 422, 'Validation failed: the picture could not be read')
    db.session.expire_all()
    assert db.session.get(User, world['me'].id).title != 'Changed'


def test_a_picture_stored_elsewhere_is_fetched_from_its_address(world, monkeypatch):
    image = _uploaded(world)
    path = File.local_path_for_url(image['url'])
    with open(path, 'rb') as stored:
        content = stored.read()
    monkeypatch.setattr(File, 'local_path_for_url', staticmethod(lambda url: None))
    asked = []

    def fetched(url, **kwargs):
        asked.append(url)
        return type('R', (), {'status_code': 200, 'content': content})()
    monkeypatch.setattr(c2s_media, 'get_request', fetched)
    assert _profile(world, icon=image['id']).status_code == 201
    assert asked == [image['url']]


def test_an_icon_the_avatar_upload_cannot_save_is_refused(world, monkeypatch):
    image = _uploaded(world)
    monkeypatch.setattr(c2s, 'replace_avatar', lambda user, upload: False)
    _refused(_profile(world, name='Changed', icon=image['id']), 422,
             'Validation failed: the picture could not be made a profile picture')
    db.session.expire_all()
    assert db.session.get(User, world['me'].id).title != 'Changed'
    assert db.session.get(File, int(image['id'].rsplit('/', 1)[1])) is not None
