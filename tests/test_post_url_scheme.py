"""Which url schemes a peer may put in `Post.url`.

Templates render `Post.url` as a bare `href`, and `post_to_page` federates it on, so `url_is_storable` is the only thing
between a peer's `javascript:` attachment and a reader's click. It must hold for every attachment shape and for Updates.

It is a blocklist on purpose. Remote software links to `magnet:`, `matrix:`, `gemini:`, `ipfs:` and more, and an http(s)
allowlist would silently drop those links. Both halves are tested, so a change to an allowlist can't happen by accident.
"""
import contextlib

import pytest

from app import db
from app.activitypub.util import post_to_page, update_post_from_activity
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_LINK
from app.models import Post
from app.url_checks import url_is_storable
from app.shared.new_content import new_post

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.test'
HOST = 'test.piefed.local'
HOSTILE = 'javascript:alert(document.domain)'

# Schemes from UNSAFE_URL_SCHEMES, in spellings that a browser still reads as the scheme.
UNSAFE = [
    'javascript:alert(1)',
    'JavaScript:alert(1)',
    ' javascript:alert(1)',
    'java\tscript:alert(1)',
    'java\nscript:alert(1)',
    'vbscript:msgbox(1)',
    'livescript:alert(1)',
    'mocha:alert(1)',
    'data:text/html,<script>alert(1)</script>',
]

# Schemes the blocklist deliberately keeps. An http(s) allowlist would break these.
STORABLE = [
    'https://example.test/article',
    'http://example.test/article',
    'magnet:?xt=urn:btih:0123456789abcdef',
    'matrix:r/room:example.test',
    'xmpp:someone@example.test',
    'gemini://example.test/page',
    'ipfs://bafyexample',
    'mailto:someone@example.test',
    'tel:+15550100',
    'ftp://example.test/file',
]


@pytest.fixture(autouse=True)
def no_head(monkeypatch):
    """`is_image_url` sends a real HEAD request for any url that reaches it. '' is the answer for "no Content-Type
    found", which makes it look at the extension instead.
    """
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    """A redis client whose locks are always free and which stores nothing."""
    class _Lock:
        def lock(self, *args, **kwargs):
            return contextlib.nullcontext()

        def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
            return True

        def get(self, *args, **kwargs):
            return None

    monkeypatch.setattr('app.redis_client', _Lock())


def _created(env, attachment, slug='1'):
    """Ingest a Create of a link post carrying `attachment`; `slug` keeps its ids apart from other posts'."""
    activity = {'id': f'https://{PEER}/activities/{slug}', 'type': 'Create',
                'actor': env.author.ap_profile_id,
                'object': {'id': f'https://{PEER}/p/{slug}', 'type': 'Page',
                           'name': 'A link post', 'attributedTo': env.author.ap_profile_id,
                           'audience': env.community.ap_profile_id,
                           'attachment': attachment}}
    post = new_post(env.author, env.community, activity)
    db.session.commit()
    return post


# Every attachment shape `new_post` reads, named for the software that sends it. Each has its own branch, so a check can
# be missing from one of them alone.
SHAPES = {
    'Link/href, Lemmy < 0.19.4': lambda url: [{'type': 'Link', 'href': url}],
    'Link/url, NodeBB': lambda url: [{'type': 'Link', 'url': url}],
    'Document/url, Mastodon': lambda url: [{'type': 'Document', 'url': url}],
    'Audio/url, WordPress': lambda url: [{'type': 'Audio', 'url': url}],
    'Image/url, PixelFed and Lemmy >= 0.19.4': lambda url: [{'type': 'Image', 'url': url}],
    'a dict rather than a list, a.gup.pe': lambda url: {'url': url},
}


class TestTheRule:
    @pytest.mark.parametrize('url', UNSAFE)
    def test_a_scheme_an_href_may_not_carry_is_not_storable(self, url):
        assert url_is_storable(url) is False

    @pytest.mark.parametrize('url', STORABLE)
    def test_every_other_scheme_is_storable(self, url):
        assert url_is_storable(url) is True

    def test_a_url_urlparse_refuses_is_still_not_storable(self):
        assert url_is_storable('https://[::1/x') is False

    @pytest.mark.parametrize('value', [None, 42, ['https://example.test'], b'https://x'])
    def test_a_value_that_is_not_a_string_is_not_storable(self, value):
        """A non-string has to be refused before the scheme is read, because `url_scheme` calls `.strip()` on it."""
        assert url_is_storable(value) is False

    def test_the_scheme_is_matched_whole_and_not_as_a_prefix(self):
        assert url_is_storable('javascriptic:x') is True
        assert url_is_storable('https://example.test/javascript:alert(1)') is True


class TestIngestingANewPost:
    @pytest.mark.parametrize('shape', list(SHAPES))
    def test_no_attachment_shape_stores_an_unsafe_url(self, podcast_env, shape):
        post = _created(podcast_env, SHAPES[shape](HOSTILE), slug=shape[:8])

        assert post.url is None

    @pytest.mark.parametrize('shape', list(SHAPES))
    def test_every_attachment_shape_still_stores_a_real_url(self, podcast_env, shape):
        """The control: dropping every url would pass the test above."""
        post = _created(podcast_env, SHAPES[shape]('https://example.test/article'),
                        slug='ok' + shape[:6])

        assert post.url == 'https://example.test/article'

    def test_the_post_still_arrives_as_a_discussion(self, podcast_env):
        """Refusing the whole post would give peers a way to make this instance discard content. Its type follows its
        data: a post with no url is an article, not a link post with nothing to link to.
        """
        post = _created(podcast_env, SHAPES['Link/href, Lemmy < 0.19.4'](HOSTILE), slug='kept')

        assert post is not None
        assert post.title == 'A link post'
        assert post.url is None
        assert post.type == POST_TYPE_ARTICLE

    def test_a_real_link_post_is_still_typed_as_one(self, podcast_env):
        post = _created(podcast_env, SHAPES['Link/href, Lemmy < 0.19.4']('https://example.test/a'),
                        slug='link')

        assert post.type == POST_TYPE_LINK

    def test_an_events_link_attachment_uses_the_same_rule(self, podcast_env):
        """`new_post` has a separate branch for Events, with a url write and a check of its own."""
        activity = {'id': f'https://{PEER}/activities/ev', 'type': 'Create',
                    'actor': podcast_env.author.ap_profile_id,
                    'object': {'id': f'https://{PEER}/events/ev', 'type': 'Event',
                               'name': 'An event',
                               'attributedTo': podcast_env.author.ap_profile_id,
                               'audience': podcast_env.community.ap_profile_id,
                               'startTime': '2050-01-01T00:00:00Z',
                               'attachment': [{'type': 'Link', 'href': HOSTILE}]}}
        post = new_post(podcast_env.author, podcast_env.community, activity)
        db.session.commit()

        assert post.url is None


class TestUpdatingAPost:
    @pytest.fixture
    def existing(self, podcast_env, redis_lock_only_double):
        """A post that already holds a good url, which an Update could overwrite."""
        return _created(podcast_env, SHAPES['Link/href, Lemmy < 0.19.4']('https://ok.example/x'),
                        slug='upd')

    def test_an_update_with_an_unsafe_url_keeps_the_stored_one(self, podcast_env, existing):
        """Clearing the url instead would let a peer wipe a post's link by naming a scheme that is not stored."""
        update_post_from_activity(existing, {'object': {
            'id': existing.ap_id, 'type': 'Page', 'name': 'A link post',
            'attachment': [{'type': 'Link', 'href': HOSTILE}]}})
        db.session.commit()

        assert existing.url == 'https://ok.example/x'
        assert existing.type != POST_TYPE_ARTICLE

    def test_an_update_can_still_change_a_url(self, podcast_env, existing):
        update_post_from_activity(existing, {'object': {
            'id': existing.ap_id, 'type': 'Page', 'name': 'A link post',
            'attachment': [{'type': 'Link', 'href': 'https://ok.example/other'}]}})
        db.session.commit()

        assert existing.url == 'https://ok.example/other'


def test_the_templates_still_link_post_url_with_no_guard_of_their_own():
    """Why ingest has to be the boundary: the templates don't check the scheme. If they start to, revisit this file."""
    from pathlib import Path

    templates = Path(__file__).resolve().parent.parent / 'app' / 'templates' / 'post'
    found = sum(t.read_text().count('href="{{ post.url }}"')
                for t in [templates / '_post_full.html',
                          templates / 'post_teaser' / '_macros.html',
                          templates / '_post_teaser_masonry.html'])

    assert found >= 9


def test_a_dropped_url_is_not_federated_back_out(podcast_env):
    """The attachment's contents are checked, not its presence: `post_to_page` always sets the key, and fills it for
    other reasons too. A stored `''` instead of None would federate an empty href.
    """
    post = _created(podcast_env, SHAPES['Link/href, Lemmy < 0.19.4'](HOSTILE), slug='fed')

    page = post_to_page(post)

    assert page['attachment'] == []
    assert HOSTILE not in repr(page)


def test_a_kept_url_still_federates_as_a_link_attachment(podcast_env):
    """The control for the test above."""
    post = _created(podcast_env, SHAPES['Link/href, Lemmy < 0.19.4']('https://ok.example/x'),
                    slug='fedok')

    assert post_to_page(post)['attachment'] == [{'href': 'https://ok.example/x',
                                                 'type': 'Link'}]


def test_every_local_producer_of_post_url_requires_an_http_scheme():
    """A local post's url can't be `javascript:` either, because the forms require http(s)."""
    from app.community.forms import CreateEventForm, CreateLinkForm, CreateVideoForm

    fields = [CreateLinkForm.link_url, CreateVideoForm.video_url,
              CreateEventForm.online_link, CreateEventForm.more_info_url]
    for field in fields:
        patterns = [v.regex.pattern for v in field.kwargs['validators']
                    if hasattr(v, 'regex')]
        assert any('https?://' in pattern for pattern in patterns), field
