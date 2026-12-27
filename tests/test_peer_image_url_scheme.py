"""The urls of a peer's `icon` and `image`, of a page's `og:image`, and of the API's `avatar` and `cover`.

Each becomes `File.source_url`, which templates put in a bare `href` with no check of their own, so a `javascript:` url
would be a clickable link on the sender's profile page. `image_url_from` and its siblings therefore keep only http and
https. An allowlist is safe here because this instance fetches images with httpx: a scheme httpx cannot fetch could
never have been shown.
"""
import pytest
from flask import g

from app import db
from app.models import File, Site, User
from app.ap_values import image_url_from
from app.shared.new_content import new_post
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.test'
HOST = 'test.piefed.local'
HOSTILE = 'javascript:alert(document.domain)'

NOT_FETCHABLE = [
    HOSTILE,
    'JavaScript:alert(1)',
    ' javascript:alert(1)',
    'data:image/svg+xml,<svg onload="alert(1)"/>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    # httpx fetches none of these either, so no legitimate picture is lost.
    'magnet:?xt=urn:btih:0123456789abcdef',
    'matrix:r/room:example.test',
    'mailto:someone@example.test',
    '//evil.example/x.png',
    '/relative/x.png',
    'example.test/x.png',
    '',
]

FETCHABLE = [
    'https://peer.test/media/a.png',
    'http://peer.test/media/a.png',
    'HTTPS://PEER.TEST/MEDIA/A.PNG',
]


def _icon(url):
    """The four shapes `image_url_from` reads, each carrying `url`."""
    return {'a bare string': url,
            'a dict': {'type': 'Image', 'url': url},
            'a list of dicts': [{'type': 'Image', 'url': url}],
            'a list of strings': [url]}


@pytest.fixture
def env(app, db_session):
    from types import SimpleNamespace
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    g.admin_ids = []
    local = make_instance(HOST, software='piefed')
    make_user(local, 'founder', local=True)
    peer = make_instance(PEER)
    db.session.commit()
    return SimpleNamespace(peer=peer)


@pytest.fixture(autouse=True)
def no_image_fetch(monkeypatch):
    """An image that is accepted, an actor's or a post's, is passed to `make_image_sizes`, which would fetch the url."""
    monkeypatch.setattr('app.activitypub.util.make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr('app.shared.new_content.make_image_sizes', lambda *a, **k: None)


class TestTheReader:
    @pytest.mark.parametrize('shape', list(_icon('x')))
    @pytest.mark.parametrize('url', NOT_FETCHABLE)
    def test_a_url_httpx_cannot_fetch_is_dropped_in_every_shape(self, shape, url):
        """Most software sends an icon as a list, which a guard on the dict shape alone would miss."""
        assert image_url_from(_icon(url)[shape]) is None

    @pytest.mark.parametrize('shape', list(_icon('x')))
    @pytest.mark.parametrize('url', FETCHABLE)
    def test_a_fetchable_url_is_kept_in_every_shape(self, shape, url):
        assert image_url_from(_icon(url)[shape]) == url

    def test_which_end_of_a_list_is_read_is_unchanged(self):
        """An icon and an image are read from opposite ends of a list. The scheme check must not turn that into a search
        for the first acceptable entry: an unusable entry gives None.
        """
        pair = [{'url': 'https://peer.test/first.png'},
                {'url': 'https://peer.test/last.png'}]

        assert image_url_from(pair) == 'https://peer.test/first.png'
        assert image_url_from(pair, prefer_last=True) == 'https://peer.test/last.png'
        assert image_url_from([{'url': HOSTILE}, {'url': 'https://peer.test/ok.png'}]) is None

    def test_the_column_width_is_applied(self):
        """`File.source_url` is String(1024). A longer url would be a DataError at commit, which loses the whole actor.
        """
        long_url = 'https://peer.test/' + 'a' * 5000

        assert len(image_url_from({'url': long_url})) == 1024

    @pytest.mark.parametrize('value', [None, 42, [], {}, [None], [{}], [{'url': 5}]])
    def test_a_shape_with_no_url_in_it_is_still_None(self, value):
        """An error here would lose the whole post or actor."""
        assert image_url_from(value) is None


def _actor(name, icon=None, image=None):
    actor = {'id': f'https://{PEER}/u/{name}', 'type': 'Person',
             'preferredUsername': name,
             'inbox': f'https://{PEER}/u/{name}/inbox',
             'outbox': f'https://{PEER}/u/{name}/outbox',
             'publicKey': {'id': f'https://{PEER}/u/{name}#main-key',
                           'owner': f'https://{PEER}/u/{name}',
                           'publicKeyPem': '-----BEGIN PUBLIC KEY-----\nx\n-----END PUBLIC KEY-----\n'}}
    if icon is not None:
        actor['icon'] = icon
    if image is not None:
        actor['image'] = image
    return actor


class TestAnActorsIconAndCover:
    def test_a_hostile_icon_and_image_are_not_stored(self, env):
        from app.activitypub.util import actor_json_to_model

        user = actor_json_to_model(_actor('hostile', icon={'url': HOSTILE},
                                         image={'url': 'javascript:alert(2)'}),
                                  'hostile', PEER)
        db.session.commit()

        assert user is not None
        assert user.avatar_id is None
        assert user.cover_id is None

    def test_the_rendered_urls_are_empty_rather_than_dangerous(self, env):
        """'' is also what an actor that sent no icon gets."""
        from app.activitypub.util import actor_json_to_model

        user = actor_json_to_model(_actor('hostile2', icon={'url': HOSTILE},
                                          image={'url': HOSTILE}),
                                   'hostile2', PEER)
        db.session.commit()

        assert user.avatar_image() == ''
        assert user.cover_image() == ''

    def test_a_real_icon_still_arrives_and_still_renders(self, env):
        """The control: a reader that dropped every icon would pass the other tests here."""
        from app.activitypub.util import actor_json_to_model

        user = actor_json_to_model(_actor('good', icon={'url': 'https://peer.test/a.png'},
                                          image={'url': 'https://peer.test/b.png'}),
                                   'good', PEER)
        db.session.commit()

        assert db.session.get(File, user.avatar_id).source_url == 'https://peer.test/a.png'
        assert user.avatar_image() == 'https://peer.test/a.png'
        assert user.cover_image() == 'https://peer.test/b.png'

    def test_the_actor_is_still_created(self, env):
        """A refused actor would also never have its rotated `publicKey` picked up, so its signatures would stop
        verifying.
        """
        from app.activitypub.util import actor_json_to_model

        user = actor_json_to_model(_actor('kept', icon={'url': HOSTILE}), 'kept', PEER)
        db.session.commit()

        assert isinstance(user, User)
        assert user.user_name == 'kept'
        assert user.public_key is not None


def test_the_templates_still_render_these_values_as_hrefs():
    """Why the reader is the boundary: nothing downstream checks. If these bare `href`s ever go, the boundary can be
    reconsidered.
    """
    from pathlib import Path

    templates = Path(__file__).resolve().parent.parent / 'app' / 'templates'
    text = '\n'.join(p.read_text() for p in templates.rglob('*.html'))

    assert text.count('href="{{ post.image.view_url()') >= 6
    assert text.count('href="{{ user.avatar_image() }}"') >= 5
    assert text.count('href="{{ user.cover_image() }}"') >= 2


def test_served_path_does_not_make_a_hostile_url_safe():
    """Despite its name, `served_path` is not a guard: it rewrites this instance's own `app/...` paths and returns
    everything else unchanged.
    """
    from app.media_paths import served_path

    assert served_path(HOSTILE) == HOSTILE
    assert served_path('app/media/x.png') == '/media/x.png'


class TestTheApiProducer:
    """`avatar` and `cover` in the API's save_user_settings.

    The schema's `metadata={"format": "url"}` documents a url and validates nothing, so the function checks for itself.
    It refuses a bad url rather than dropping it, because the caller can fix the value.
    """

    @pytest.mark.parametrize('field', ['avatar', 'cover'])
    @pytest.mark.parametrize('url', [HOSTILE, 'data:image/svg+xml,<svg/>', '/relative.png'])
    def test_a_url_that_is_not_http_is_refused(self, env, field, url, monkeypatch):
        from app.api.alpha.utils import user as user_utils

        user = make_user(env.peer, f'api_{field}_{abs(hash(url))}', local=True)
        db.session.commit()
        # With return_type='model' the real function returns a User, whose attributes are read further on, so a double
        # that returned an id would fail there.
        monkeypatch.setattr(user_utils, 'authorise_api_user', lambda *a, **k: user)

        with pytest.raises(Exception, match='must be an http:// or https:// url'):
            user_utils.put_user_save_user_settings('token', {field: url})

    @pytest.mark.parametrize('field', ['avatar', 'cover'])
    def test_an_http_url_is_accepted(self, env, field, monkeypatch):
        """The control for the refusals above."""
        from app.api.alpha.utils import user as user_utils

        user = make_user(env.peer, f'api_ok_{field}', local=True)
        db.session.commit()
        monkeypatch.setattr(user_utils, 'authorise_api_user', lambda *a, **k: user)
        monkeypatch.setattr(user_utils, 'make_image_sizes', lambda *a, **k: None)

        user_utils.put_user_save_user_settings('token', {field: 'https://peer.test/a.png'})

        stored = db.session.get(File, user.avatar_id if field == 'avatar' else user.cover_id)
        assert stored.source_url == 'https://peer.test/a.png'


class TestAnOpengraphImage:
    """`og:image`, chosen by whoever controls the page a post links to. Each code path has its own copy of the check, so
    each has its own tests. `opengraph_parse` is patched: these tests are about the value, not the fetch.
    """

    @pytest.fixture
    def og(self, monkeypatch):
        def _set(value):
            page = {'og:image': value, 'og:title': 'A page'}
            # Both modules import `opengraph_parse` at module level, so each binding has to be patched.
            monkeypatch.setattr('app.shared.new_content.opengraph_parse', lambda url: page)
            monkeypatch.setattr('app.activitypub.util.opengraph_parse', lambda url: page)
            # new_content looks these up as its own names, so they are patched there.
            monkeypatch.setattr('app.shared.new_content.is_image_url', lambda url: False)
            monkeypatch.setattr('app.shared.new_content.is_video_url', lambda url: False)
            monkeypatch.setattr('app.shared.new_content.is_video_hosting_site', lambda url: False)

        return _set

    def _link_post(self, env, url, slug):
        from app.models import Post
        author = make_user(env.peer, f'og_{slug}')
        author.ap_profile_id = f'https://{PEER}/u/og_{slug}'
        community = make_community(f'c_{slug}')
        db.session.commit()
        activity = {'id': f'https://{PEER}/activities/{slug}', 'type': 'Create',
                    'actor': author.ap_profile_id,
                    'object': {'id': f'https://{PEER}/p/{slug}', 'type': 'Page',
                               'name': 'A link post', 'attributedTo': author.ap_profile_id,
                               'audience': community.ap_profile_id,
                               'attachment': [{'type': 'Link', 'href': url}]}}
        post = new_post(author, community, activity)
        db.session.commit()
        return post

    @pytest.mark.parametrize('value', [HOSTILE, 'data:image/svg+xml,<svg/>', '/relative.png'])
    def test_an_ordinary_link_post_drops_a_hostile_og_image(self, env, og, value):
        og(value)

        post = self._link_post(env, 'https://example.test/article', f'a{abs(hash(value))}')

        assert post.image_id is None

    def test_an_ordinary_link_post_keeps_a_real_og_image(self, env, og):
        og('https://example.test/thumb.png')

        post = self._link_post(env, 'https://example.test/article', 'ok1')

        assert db.session.get(File, post.image_id).source_url == \
            'https://example.test/thumb.png'

    def test_the_pixelfed_branch_drops_a_hostile_og_image(self, env, og):
        """This branch, for urls on that host, has its own copy of the check."""
        og(HOSTILE)

        post = self._link_post(env, 'https://pixelfed.social/p/someone/1', 'px')

        assert post.image_id is None

    def test_the_loops_branch_drops_a_hostile_og_image(self, env, og):
        """This branch also rewrites `.jpg` to `.720p.mp4`, and does so after the check."""
        og(HOSTILE)

        post = self._link_post(env, 'https://loops.video/v/1', 'loops')

        assert post.image_id is None

    def test_the_update_path_drops_a_hostile_og_image(self, env, og, monkeypatch):
        """`update_post_from_activity` reads og:image when the Update names a new url and carries no usable `image`. The
        post is created without an image, because one it already had would hide whether the Update path ran.
        """
        import contextlib

        from app.activitypub.util import update_post_from_activity

        class _Lock:
            def lock(self, *a, **k):
                return contextlib.nullcontext()

            def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
                return True

            def get(self, *args, **kwargs):
                return None

        monkeypatch.setattr('app.redis_client', _Lock())
        monkeypatch.setattr('app.activitypub.util.is_image_url', lambda url: False)
        monkeypatch.setattr('app.activitypub.util.is_video_url', lambda url: False)
        monkeypatch.setattr('app.activitypub.util.is_video_hosting_site', lambda url: False)
        og('')
        post = self._link_post(env, 'https://example.test/one', 'upd')
        assert post.image_id is None
        og(HOSTILE)

        update_post_from_activity(post, {'object': {
            'id': post.ap_id, 'type': 'Page', 'name': 'A link post',
            'attachment': [{'type': 'Link', 'href': 'https://example.test/two'}]}})
        db.session.commit()

        assert post.image_id is None

    # Controls for the three narrow branches. `image_id is None` would also hold if a branch never ran, so each of these
    # checks for something only its own branch produces.

    def test_the_pixelfed_branch_ran_and_keeps_a_real_og_image(self, env, og):
        from app.constants import POST_TYPE_IMAGE
        og('https://pixelfed.social/storage/thumb.jpg')

        post = self._link_post(env, 'https://pixelfed.social/p/someone/2', 'pxok')

        assert post.type == POST_TYPE_IMAGE
        assert db.session.get(File, post.image_id).source_url == \
            'https://pixelfed.social/storage/thumb.jpg'

    def test_the_loops_branch_ran_and_rewrites_the_extension(self, env, og):
        """`.jpg` becomes `.720p.mp4` only in that branch."""
        from app.constants import POST_TYPE_VIDEO
        og('https://loops.video/storage/thumb.jpg')

        post = self._link_post(env, 'https://loops.video/v/2', 'loopsok')

        assert post.type == POST_TYPE_VIDEO
        assert db.session.get(File, post.image_id).source_url == \
            'https://loops.video/storage/thumb.720p.mp4'

    def test_the_update_path_ran_and_keeps_a_real_og_image(self, env, og, monkeypatch):
        """The same setup with a fetchable og:image, which shows that the Update path is reached."""
        import contextlib

        from app.activitypub.util import update_post_from_activity

        class _Lock:
            def lock(self, *a, **k):
                return contextlib.nullcontext()

            def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
                return True

            def get(self, *args, **kwargs):
                return None

        monkeypatch.setattr('app.redis_client', _Lock())
        monkeypatch.setattr('app.activitypub.util.is_image_url', lambda url: False)
        monkeypatch.setattr('app.activitypub.util.is_video_url', lambda url: False)
        monkeypatch.setattr('app.activitypub.util.is_video_hosting_site', lambda url: False)
        og('')
        post = self._link_post(env, 'https://example.test/three', 'updok')
        assert post.image_id is None
        og('https://example.test/thumb.png')

        update_post_from_activity(post, {'object': {
            'id': post.ap_id, 'type': 'Page', 'name': 'A link post',
            'attachment': [{'type': 'Link', 'href': 'https://example.test/four'}]}})
        db.session.commit()

        assert db.session.get(File, post.image_id).source_url == \
            'https://example.test/thumb.png'
