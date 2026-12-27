"""Multi-image posts (Pixelfed albums, Mastodon): a post with two or more pictures is a gallery post whose
`Post.gallery` holds every picture, the first being also its image (spec 2026-11-01 G-1, G-2); shown on the post
page, and offered to API clients under `extensions`."""
import io
import re
from pathlib import Path

import pytest
import respx
from flask import render_template
from PIL import Image

from app import db
from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE
from app.models import File, Language, Post, Site
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_site, make_user)

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FIRST = 'https://pix.example/storage/one.jpg'
SECOND = 'https://pix.example/storage/two.jpg'
THIRD = 'https://pix.example/storage/three.png'
FOURTH = 'https://pix.example/storage/four.jpg'

# Ingesting an image post downloads the primary image and writes its sizes
# under the checkout's static media tree, by relative path; the rows are rolled back but
# the bytes were not, and every run left two files per test behind.
pytestmark = pytest.mark.usefixtures('private_static_tree')


def a_jpeg():
    buffer = io.BytesIO()
    Image.new('RGB', (4, 4), 'red').save(buffer, 'JPEG')
    return buffer.getvalue()


def image(url, name, **extra):
    return {'type': 'Document', 'mediaType': 'image/jpeg', 'url': url, 'name': name, **extra}


def album(*attachments):
    return {
        'id': 'https://pix.example/p/alice/1/activity',
        'type': 'Create',
        'object': {
            'id': 'https://pix.example/p/alice/1',
            'type': 'Note',
            'content': '<p>my album</p>',
            'attributedTo': 'https://pix.example/users/alice',
            'to': [PUBLIC],
            'cc': [],
            'attachment': list(attachments),
        },
    }


@pytest.fixture
def author(db_session):
    return make_user(make_instance('pix.example', software='pixelfed'), 'alice')


@pytest.fixture
def pixelfed():
    """The peer answers every HEAD (is_image_url) and GET (make_image_sizes) as a
    1x1 jpeg."""
    with respx.mock(assert_all_called=False) as router:
        router.route(host='pix.example').respond(200, headers={'Content-Type': 'image/jpeg'}, content=a_jpeg())
        yield router


@pytest.fixture
def ingest(db_session, author, pixelfed):
    from app.activitypub.util import create_post
    make_site()
    community = make_community()
    make_community_member(author, community)

    def _ingest(activity):
        return create_post(False, community, activity, author)
    return _ingest


def gallery_of(post):
    """The gallery's pictures, without the rows that only remember a blocked image."""
    return post.gallery_pictures()


def test_second_attachment_is_stored_in_the_gallery(ingest):
    post = ingest(album(image(FIRST, 'first alt'),
                        image(SECOND, 'second alt', width=640, height=480)))

    assert post.type == POST_TYPE_GALLERY
    assert post.image.source_url == FIRST and post.url == FIRST   # the thumbnail, and the url (G-3)
    pictures = gallery_of(post)
    assert [f.source_url for f in pictures] == [FIRST, SECOND]
    assert pictures[0].id != post.image.id   # the thumbnail is never also a gallery row (G-2)
    assert pictures[1].alt_text == 'second alt'
    assert (pictures[1].width, pictures[1].height) == (640, 480)


def test_gallery_keeps_attachment_order(ingest):
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))

    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND, THIRD]


def test_single_image_has_no_gallery(ingest):
    post = ingest(album(image(FIRST, 'a')))

    assert post.type == POST_TYPE_IMAGE
    assert gallery_of(post) == []


def test_unsafe_scheme_attachment_is_not_stored(ingest):
    post = ingest(album(image(FIRST, 'a'), image('javascript:alert(1)', 'bad'),
                        image(SECOND, 'b')))

    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND]


def test_update_replaces_the_gallery(ingest):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))
    assert len(gallery_of(post)) == 2

    update = album(image(FIRST, 'a'), image(THIRD, 'c'))
    update['type'] = 'Update'
    update_post_from_activity(post, update)
    db.session.refresh(post)
    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD]

    update = album(image(FIRST, 'a'))
    update['type'] = 'Update'
    update_post_from_activity(post, update)
    db.session.refresh(post)
    assert gallery_of(post) == [] and post.type == POST_TYPE_IMAGE   # one picture: an image post again


def test_post_page_shows_every_image_and_alt_text(app, ingest):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(image(FIRST, 'first alt'), image(SECOND, 'second alt')))

    html = app.test_client().get(f'/post/{post.id}', follow_redirects=True).get_data(as_text=True)

    assert FIRST in html and SECOND in html
    assert 'first alt' in html and 'second alt' in html


def test_api_post_view_offers_the_gallery_under_extensions(app, ingest):
    from app.api.alpha.views import post_view
    post = ingest(album(image(FIRST, 'first alt'),
                        image(SECOND, 'second alt', width=640, height=480)))

    view = post_view(post=post, variant=1)

    assert view['extensions']['gallery'] == [   # every picture (G-5)
        {'url': FIRST, 'alt_text': 'first alt', 'width': None, 'height': None},
        {'url': SECOND, 'alt_text': 'second alt', 'width': 640, 'height': 480}]


def test_api_post_view_has_no_extensions_without_a_gallery(app, ingest):
    from app.api.alpha.views import post_view
    post = ingest(album(image(FIRST, 'a')))

    assert 'extensions' not in post_view(post=post, variant=1)


def test_teaser_badge_counts_the_images(app, ingest):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))

    html = app.test_client().get(f'/c/{post.community.link()}').get_data(as_text=True)

    assert 'post_gallery_badge' in html
    assert '3 images' in html


BLOCKED_HASH = '1' * 256
CLEAN_HASH = '0' * 256


@pytest.fixture
def hashing(app, pixelfed, monkeypatch):
    """A hashing endpoint that answers SECOND (and only SECOND) with a blocked
    image's hash, and a BlockedImage row holding that hash."""
    import httpx
    from app.models import BlockedImage
    monkeypatch.setitem(app.config, 'IMAGE_HASHING_ENDPOINT', 'https://hash.example/pdq')
    db.session.add(BlockedImage(hash=BLOCKED_HASH, file_name='blocked.jpg'))
    db.session.commit()
    asked = []

    def answer(request):
        image_url = request.url.params['image_url']
        asked.append(image_url)
        pdq = BLOCKED_HASH if image_url == hashing.blocked else CLEAN_HASH
        return httpx.Response(200, json={'quality': 100, 'pdq_hash_binary': pdq})
    hashing.blocked = None
    hashing.asked = asked
    pixelfed.route(host='hash.example').mock(side_effect=answer)
    return hashing


def test_gallery_images_are_hashed(ingest, hashing):
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))

    assert SECOND in hashing.asked
    assert gallery_of(post)[0].hash == CLEAN_HASH


def test_a_blocked_gallery_image_refuses_the_post_as_a_blocked_primary_does(ingest, hashing):
    hashing.blocked = SECOND

    assert ingest(album(image(FIRST, 'a'), image(SECOND, 'b'))) is None
    assert Post.query.count() == 0
    assert File.query.filter_by(source_url=SECOND).count() == 0


def test_an_update_drops_a_blocked_gallery_image(ingest, hashing):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND

    update = album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c'))
    update['type'] = 'Update'
    update_post_from_activity(post, update)
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD]


def test_deleting_the_post_deletes_its_gallery(ingest, tmp_path, monkeypatch):
    """Its rows go and the CDN is purged. A peer post's album never unlinks a path from our disk: until 397a91156 a
    peer could name one, and a path is no proof we wrote it (final fix wave)."""
    from app.models import post_file
    monkeypatch.setattr('app.models.MEDIA_ROOT', str(tmp_path))   # the album's media folder: only it is unlinked from
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    on_disk = []
    for number, file in enumerate(gallery_of(post)):
        path = tmp_path / f'{number}.jpg'
        path.write_bytes(b'x')
        file.file_path = str(path)
        on_disk.append(path)
    db.session.commit()
    gallery_ids = [file.id for file in gallery_of(post)]

    cache_urls = []
    post.delete_dependencies(cache_urls=cache_urls)
    db.session.commit()

    assert all(path.exists() for path in on_disk)   # a peer's: kept (the disk leak the ruling accepts)
    assert all(str(path) in cache_urls for path in on_disk)
    assert db.session.execute(post_file.select().where(post_file.c.post_id == post.id)).all() == []
    assert File.query.filter(File.id.in_(gallery_ids)).count() == 0


def test_image_type_attachments_keep_the_first_as_the_primary(ingest):
    """PieFed, Lemmy and Pixelfed send `type: Image`: the first is the post's own image, all of them the gallery."""
    post = ingest(album({'type': 'Image', 'url': FIRST, 'name': 'a'},
                        {'type': 'Image', 'url': SECOND, 'name': 'b'},
                        {'type': 'Image', 'url': THIRD, 'name': 'c'}))

    assert post.image.source_url == FIRST
    assert post.image.alt_text == 'a'
    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND, THIRD]


@pytest.fixture
def post_file_queries():
    """The SQL statements that read post_file, recorded while the test runs."""
    from sqlalchemy import event
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if 'post_file' in statement:
            seen.append(statement)
    engine = db.engine
    event.listen(engine, 'before_cursor_execute', record)
    yield seen
    event.remove(engine, 'before_cursor_execute', record)


def test_the_gallery_count_follows_the_gallery(ingest):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    assert post.gallery_count == 3

    update = album(image(FIRST, 'a'))
    update['type'] = 'Update'
    update_post_from_activity(post, update)
    db.session.refresh(post)
    assert post.gallery_count == 0


def test_the_teaser_badge_reads_no_post_file_rows(app, ingest, post_file_queries):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    post_file_queries.clear()

    html = app.test_client().get(f'/c/{post.community.link()}').get_data(as_text=True)

    assert '3 images' in html
    assert post_file_queries == []


def test_the_gallery_teaser_opens_the_post_rather_than_a_lightbox_of_its_rows(app, ingest):
    """v1.9.3's teaser put the gallery in a lightbox, reading `post.gallery` four times a teaser (`[0]` three times,
    then every row). The teaser keeps the post's own image and opens the post, whose page shows the whole gallery."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    assert post.type == POST_TYPE_GALLERY
    assert post.image.preview_available()

    html = app.test_client().get(f'/c/{post.community.link()}').get_data(as_text=True)

    preview = re.search(r'<div class="post_teaser_image_preview">\s*<a href="([^"]+)"', html)
    assert preview is not None
    assert preview.group(1) == (post.slug or f'/post/{post.id}')
    assert 'hidden_gallery_image' not in html
    assert 'class="post_gallery"' not in html


def test_the_api_reads_no_post_file_rows_for_a_post_without_a_gallery(app, ingest, post_file_queries):
    from app.api.alpha.views import post_view
    post = ingest(album(image(FIRST, 'a')))
    post_file_queries.clear()

    post_view(post=post, variant=1)

    assert post_file_queries == []


def an_update(*attachments):
    update = album(*attachments)
    update['type'] = 'Update'
    return update


def test_an_update_with_the_same_images_changes_alt_text_in_place(ingest):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    ids = [f.id for f in gallery_of(post)]

    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'new b'), image(THIRD, 'c')))
    db.session.refresh(post)

    assert [f.id for f in gallery_of(post)] == ids
    assert [f.alt_text for f in gallery_of(post)] == ['a', 'new b', 'c']


def test_an_update_that_reorders_the_images_rewrites_the_gallery(ingest):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))

    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(THIRD, 'c'), image(SECOND, 'b')))
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD, SECOND]
    assert post.gallery_count == 3


def test_an_update_without_attachment_keeps_the_gallery(ingest):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))
    update = an_update()
    del update['object']['attachment']
    update['object']['content'] = '<p>edited text</p>'

    update_post_from_activity(post, update)
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND]
    assert post.gallery_count == 2


def numbered_album(number, *attachments):
    activity = album(*attachments)
    activity['id'] = f'https://pix.example/p/alice/{number}/activity'
    activity['object']['id'] = f'https://pix.example/p/alice/{number}'
    return activity


def test_a_listing_reads_post_file_once_for_the_whole_page(app, ingest, post_file_queries):
    from flask import g
    from app.api.alpha.utils.post import get_post_list2
    posts = [ingest(numbered_album(number,
                                   image(f'https://pix.example/storage/{number}a.jpg', 'a'),
                                   image(f'https://pix.example/storage/{number}b.jpg', 'b'),
                                   image(f'https://pix.example/storage/{number}c.jpg', 'c')))
             for number in (1, 2, 3)]
    post_file_queries.clear()
    g.admin_ids = set()

    listing = get_post_list2(None, {'community_id': posts[0].community_id}, user_id=None)

    assert len(listing['posts']) == 3
    for entry in listing['posts']:
        assert [image['alt_text'] for image in entry['post']['extensions']['gallery']] == ['a', 'b', 'c']
    assert len(post_file_queries) == 1


def test_the_blocked_images_purge_list_considers_gallery_images(ingest):
    from app.models import BlockedImage
    from app.utils import posts_with_blocked_images
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))
    gallery_of(post)[0].hash = BLOCKED_HASH
    db.session.add(BlockedImage(hash=BLOCKED_HASH, file_name='blocked.jpg'))
    db.session.commit()

    assert posts_with_blocked_images() == [post.id]


def test_the_blocked_images_purge_list_still_considers_the_primary_image(ingest):
    from app.models import BlockedImage
    from app.utils import posts_with_blocked_images
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))
    post.image.hash = BLOCKED_HASH
    db.session.add(BlockedImage(hash=BLOCKED_HASH, file_name='blocked.jpg'))
    db.session.commit()

    assert posts_with_blocked_images() == [post.id]


def test_an_album_with_a_remembered_blocked_image_is_not_on_the_purge_list(ingest, hashing):
    """The weight -1 row only remembers an image that was dropped; the album no longer shows it, so the
    blocked hash it carries does not make the post purgeable."""
    from app.activitypub.util import update_post_from_activity
    from app.models import GALLERY_BLOCKED_WEIGHT, post_file
    from app.utils import posts_with_blocked_images
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND
    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    remembered = db.session.execute(post_file.select().where(post_file.c.post_id == post.id,
                                                             post_file.c.weight == GALLERY_BLOCKED_WEIGHT)).all()
    assert len(remembered) == 1 and db.session.get(File, remembered[0].file_id).hash == BLOCKED_HASH

    assert posts_with_blocked_images() == []


def test_an_unchanged_album_with_a_dropped_blocked_image_is_a_no_op(ingest, hashing):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND
    update = an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c'))
    update_post_from_activity(post, update)
    db.session.refresh(post)
    ids = [f.id for f in gallery_of(post)]
    hashing.asked.clear()

    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD]
    assert [f.id for f in gallery_of(post)] == ids
    assert hashing.asked == []
    assert post.gallery_count == 2


def test_a_known_blocked_image_does_not_count_in_the_gallery_or_the_api(app, ingest, hashing):
    from app.activitypub.util import update_post_from_activity
    from app.api.alpha.views import post_view
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND
    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    db.session.refresh(post)

    gallery = post_view(post=post, variant=1)['extensions']['gallery']

    assert [image['alt_text'] for image in gallery] == ['a', 'c']


def test_a_known_blocked_image_stays_known_when_the_rest_of_the_album_changes(ingest, hashing):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND
    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))
    remembered = File.query.filter_by(source_url=SECOND).one().id
    hashing.asked.clear()

    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(THIRD, 'c'), image(SECOND, 'b'),
                                              image(FOURTH, 'd')))
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD, FOURTH]
    assert File.query.filter_by(source_url=SECOND).one().id == remembered
    assert SECOND not in hashing.asked   # not hashed again


def test_the_blocked_image_is_forgotten_when_an_update_no_longer_carries_it(ingest, hashing):
    from app.activitypub.util import update_post_from_activity
    post = ingest(album(image(FIRST, 'a'), image(THIRD, 'c')))
    hashing.blocked = SECOND
    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(SECOND, 'b'), image(THIRD, 'c')))

    update_post_from_activity(post, an_update(image(FIRST, 'a'), image(THIRD, 'c')))
    db.session.refresh(post)

    assert File.query.filter_by(source_url=SECOND).count() == 0
    assert [f.source_url for f in gallery_of(post)] == [FIRST, THIRD]



LINK = 'https://blog.example/an-article'


def link(url=LINK):
    return {'type': 'Link', 'href': url}


@pytest.fixture(autouse=True)
def article_site(request):
    """The linked site, for the tests that ingest a link post (the post page fetches its opengraph)."""
    if 'pixelfed' not in request.fixturenames:
        yield
        return
    pixelfed = request.getfixturevalue('pixelfed')
    pixelfed.route(host='blog.example').respond(200, headers={'Content-Type': 'text/html'}, content='<html><head></head></html>')
    yield


def test_a_link_with_several_images_is_a_link_post_with_a_gallery(ingest):
    from app.constants import POST_TYPE_LINK
    post = ingest(album(link(), image(FIRST, 'a'), image(SECOND, 'b')))

    assert post.type == POST_TYPE_LINK
    assert post.url == LINK
    assert post.image_id is None
    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND]
    assert post.gallery_count == 2


def test_a_link_posts_gallery_holds_the_pictures_the_caller_already_read(ingest):
    """`images`, when given, is used as it is: the activity is not read again."""
    from app.activitypub.galleries import set_post_gallery
    post = ingest(album(link(), image(FIRST, 'a')))
    given = [{'url': url, 'alt_text': '', 'width': None, 'height': None} for url in (SECOND, THIRD)]

    set_post_gallery(post, album(link(), image(FIRST, 'a')), images=given)
    db.session.refresh(post)

    assert [f.source_url for f in gallery_of(post)] == [SECOND, THIRD]
    assert post.gallery_count == 2


def test_gallery_pictures_are_not_fetched_when_remote_images_are_not_kept_here(ingest, monkeypatch):
    from app.activitypub import galleries
    from app.utils import set_setting
    sized = []
    monkeypatch.setattr(galleries, 'make_image_sizes', lambda file_id, *args: sized.append(file_id))
    set_setting('cache_remote_images_locally', False)

    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))

    assert [f.source_url for f in gallery_of(post)] == [FIRST, SECOND]
    assert sized == []


def test_a_link_with_one_image_keeps_its_preview_out_of_the_gallery(ingest):
    post = ingest(album(link(), image(FIRST, 'a')))

    assert post.url == LINK
    assert gallery_of(post) == []
    assert post.gallery_count == 0


def test_a_link_post_gallery_is_shown_on_the_post_page_the_api_and_the_badge(app, ingest):
    from app.api.alpha.views import post_view
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(link(), image(FIRST, 'a'), image(SECOND, 'b')))
    client = app.test_client()

    page = client.get(f'/post/{post.id}', follow_redirects=True).get_data(as_text=True)
    listing = client.get(f'/c/{post.community.link()}').get_data(as_text=True)

    assert 'post_gallery_image' in page and SECOND in page and FIRST in page and LINK in page
    assert '2 images' in listing
    assert [i['alt_text'] for i in post_view(post=post, variant=1)['extensions']['gallery']] == ['a', 'b']


def _link_gallery_markup(app, ingest, sensitive):
    """The gallery partial the post page includes under a link post, as a logged-in viewer who blurs sensitive posts sees it."""
    db.session.add(Language(code='und', name='Undetermined'))
    post = ingest(album(link(), image(FIRST, 'a'), image(SECOND, 'b')))
    post.nsfw = sensitive
    viewer = make_user(make_instance('viewer.example'), 'viewer', local=True)
    db.session.commit()
    with app.test_request_context():
        return render_template('post/_post_gallery.html', post=post, current_user=viewer, low_bandwidth=False)


def test_a_sensitive_link_posts_gallery_images_are_blurred(app, ingest):
    markup = _link_gallery_markup(app, ingest, True)
    assert markup.count('class="blur"') == 2


def test_a_normal_link_posts_gallery_images_are_not_blurred(app, ingest):
    markup = _link_gallery_markup(app, ingest, False)
    assert markup.count('post_gallery_image') == 2 and 'blur' not in markup


def test_the_link_gallery_blur_has_a_style_rule_and_a_reveal_click_handler():
    """A blurred gallery image under a link post is outside .post_image: the style and the script must name it too."""
    static = Path(__file__).resolve().parent.parent / 'app' / 'static'
    for name in ('styles.scss', 'styles.css'):
        text = (static / name).read_text()
        rule = re.search(r'\.post_link_gallery img\.blur\s*\{([^}]*)\}', text)
        assert rule and 'filter: blur(' in rule.group(1), name
    assert ".post_link_gallery a" in (static / 'js' / 'scripts.js').read_text()


def picture(n):
    return image(f'https://pix.example/storage/{n}.jpg', f'picture {n}')


def test_only_the_first_twenty_attachments_are_read():
    """Each attachment costs a url_is_storable check, and a peer chooses how many it sends: like media_url_from,
    gallery_attachments reads only the first MAX_MEDIA_URL_ENTRIES."""
    from app.activitypub.galleries import gallery_attachments
    from app.activitypub.content_fields import MAX_MEDIA_URL_ENTRIES
    assert MAX_MEDIA_URL_ENTRIES == 20
    attachments = [{'type': 'Note'}] * 20 + [picture(n) for n in range(5)]

    assert gallery_attachments({'object': {'attachment': attachments}}, [None]) == []


def test_a_link_past_the_first_twenty_attachments_is_not_read():
    from app.activitypub.galleries import gallery_attachments
    attachments = [picture(0)] + [{'type': 'Note'}] * 19 + [{'type': 'Link', 'href': 'https://news.example/a'}]

    assert [found['url'] for found in gallery_attachments({'object': {'attachment': attachments}}, [None])] == \
        ['https://pix.example/storage/0.jpg']


def test_twenty_images_of_more_are_kept_in_order():
    from app.activitypub.galleries import MAX_GALLERY_IMAGES, gallery_attachments
    attachments = [picture(n) for n in range(30)]

    found = gallery_attachments({'object': {'attachment': attachments}}, [None])

    assert [image['url'] for image in found] == [f'https://pix.example/storage/{n}.jpg' for n in range(20)]
    assert len(found) == MAX_GALLERY_IMAGES


def test_a_gallery_teaser_shows_its_content_warning_not_its_body(app, ingest):
    """The gallery teaser printed the post's body under its warning; every other teaser shows the warning in its place
    (and a reader's language variant, through shown())."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    post = ingest(album(image(FIRST, 'a'), image(SECOND, 'b')))
    post.body_html = '<p>WARNEDBODY</p>'
    post.content_warning = 'Spoilers ahead'
    db.session.commit()

    html = app.test_client().get(f'/c/{post.community.link()}').get_data(as_text=True)

    assert 'Spoilers ahead' in html
    assert 'WARNEDBODY' not in html
