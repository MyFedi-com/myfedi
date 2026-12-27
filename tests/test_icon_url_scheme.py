"""An icon or banner URL with an unsafe scheme is never stored, as `icon_image()` and `header_image()` return it
unchanged and a template puts it in an href.

Two checks with two different lists:

* `is_image_url` blocks the unsafe schemes and does not demand http, because its callers also pass paths: `process_upload`
  returns `app/static/media/...` for a web upload when S3 is off. It blocks `data:` too, as the site could not fetch it.
* The API accepts only http(s) in `icon_url` and `banner_url`, because the site fetches what a client names there.

The extension check alone is no guard: everything after the colon in `javascript:alert(1)/x.png` is the path, so it can
end in `.png`, and as a link it still runs the alert.
"""
import pytest

from app import db
from app.constants import SRC_API
from app.models import File
from app.utils import is_image_url

HOSTILE = 'javascript:alert(1)/x.png'
PLAIN = 'javascript:alert(1)'

# Spellings that a check for the literal prefix 'javascript:' would let through, and the other unsafe schemes.
UNSAFE_IMAGE_URLS = [
    HOSTILE,
    'javascript:x//y.png',
    'JavaScript:alert(1)/x.png',
    ' javascript:alert(1)/x.png',
    'java\tscript:alert(1)/x.png',
    'vbscript:msgbox(1)/x.png',
    'livescript:alert(1)/x.png',
    'mocha:alert(1)/x.png',
    'data:image/svg+xml,<svg/>.png',
]

# The first two are what a web upload gives when S3 is off.
STILL_IMAGE_URLS = [
    'app/static/media/communities/ab/cd/abcdef.png',
    '/static/media/posts/ab/cd/abcdef.jpg',
    'https://example.test/pic.png',
    'http://example.test/pic.jpeg',
    'https://example.test/pic.svg+xml',
]


class TestIsImageUrl:
    @pytest.fixture(autouse=True)
    def no_head(self, monkeypatch):
        """'' is what `mime_type_using_head` returns when it finds no Content-Type, so each test turns on the extension
        check and not on the network.
        """
        monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')

    @pytest.mark.parametrize('url', UNSAFE_IMAGE_URLS)
    def test_a_url_naming_an_unsafe_scheme_is_not_an_image(self, app, url):
        assert is_image_url(url) is False

    @pytest.mark.parametrize('url', STILL_IMAGE_URLS)
    def test_the_values_the_callers_really_pass_are_still_images(self, app, url):
        assert is_image_url(url) is True

    def test_a_bare_javascript_url_was_already_refused(self, app):
        """It has no image extension, so a probe with it alone would make the check look complete."""
        assert is_image_url(PLAIN) is False

    def test_a_url_with_no_image_extension_is_still_not_an_image(self, app):
        assert is_image_url('https://example.test/page.html') is False

    def test_a_content_type_can_still_decide(self, app, monkeypatch):
        """Only for a URL whose scheme is allowed."""
        monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: 'image/png')

        assert is_image_url('https://example.test/no-extension') is True
        assert is_image_url('javascript:alert(1)/no-extension') is False


@pytest.fixture
def community_api(app, db_session, monkeypatch):
    from types import SimpleNamespace

    from app.shared import community as community_module
    from tests.test_shared_community_lifecycle import _seed

    s = _seed()
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')
    monkeypatch.setattr(community_module, 'make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr(community_module, 'task_selector', lambda *a, **k: None)
    monkeypatch.setattr(community_module, 'authorise_api_user', lambda *a, **k: s.user)
    return SimpleNamespace(module=community_module, user=s.user, community=s.community)


def _edit_community(community_api, **over):
    from tests.test_shared_community_lifecycle import _api_input

    return community_api.module.edit_community(
        _api_input(**over), community_api.community, SRC_API, auth='token',
        from_scratch=True)


class TestACommunityIcon:
    @pytest.mark.parametrize('url', [HOSTILE, 'data:image/svg+xml,<svg/>.png',
                                     '/relative.png', 'example.test/pic.png'])
    def test_an_icon_url_that_is_not_http_is_refused(self, community_api, url):
        with pytest.raises(Exception, match='icon_url must be an http:// or https:// url'):
            _edit_community(community_api, icon_url=url)

        assert community_api.community.icon_id is None

    def test_a_banner_url_that_is_not_http_is_refused(self, community_api):
        """The message names the bad field, for a client that sent one bad value and one good one."""
        with pytest.raises(Exception,
                           match='banner_url must be an http:// or https:// url'):
            _edit_community(community_api, icon_url='https://ok.example/i.png',
                            banner_url=HOSTILE)

        assert community_api.community.image_id is None

    def test_real_urls_are_accepted_and_stored(self, community_api):
        """Also shows that the fixture reaches the code that stores the images."""
        _edit_community(community_api, icon_url='https://ok.example/i.png',
                        banner_url='https://ok.example/b.png')
        db.session.commit()

        assert db.session.get(File, community_api.community.icon_id).source_url == \
            'https://ok.example/i.png'
        assert db.session.get(File, community_api.community.image_id).source_url == \
            'https://ok.example/b.png'

    def test_no_icon_at_all_is_not_a_refusal(self, community_api):
        _edit_community(community_api)

        assert community_api.community.icon_id is None

    def test_the_rendered_value_is_what_the_template_gets(self, community_api):
        """The stored URL reaches the template unchanged, so what is refused above would have been rendered."""
        _edit_community(community_api, icon_url='https://ok.example/i.png',
                        banner_url='https://ok.example/b.png')
        db.session.commit()

        assert community_api.community.icon_image() == 'https://ok.example/i.png'
        assert community_api.community.header_image() == 'https://ok.example/b.png'


@pytest.fixture
def feed_api(app, db_session, monkeypatch):
    from types import SimpleNamespace

    from app.shared import feed as feed_module
    from tests.test_shared_feed_edit import _seed

    s = _seed()
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')
    monkeypatch.setattr(feed_module, 'make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr(feed_module, 'task_selector', lambda *a, **k: None)
    monkeypatch.setattr(feed_module, 'authorise_api_user', lambda *a, **k: s.owner)
    return SimpleNamespace(module=feed_module, owner=s.owner, feed=s.feed)


class TestAFeedIcon:
    @pytest.mark.parametrize('field', ['icon_url', 'banner_url'])
    def test_an_edit_refuses_a_url_that_is_not_http(self, feed_api, field):
        from tests.test_shared_feed_edit import _api_payload

        with pytest.raises(Exception, match=f'{field} must be an http:// or https:// url'):
            feed_api.module.edit_feed(_api_payload(**{field: HOSTILE}), feed_api.feed,
                                      SRC_API, auth='token', from_scratch=True)

    def test_an_edit_still_accepts_a_real_url(self, app, feed_api):
        """`edit_feed` reads `g.site` after the check, and before_request does not fill it in a test context, so only
        this test needs `_site_ctx`.
        """
        from tests.test_shared_feed_edit import _api_payload, _site_ctx

        with _site_ctx(app, feed_api.owner):
            feed_api.module.edit_feed(_api_payload(icon_url='https://ok.example/i.png'),
                                      feed_api.feed, SRC_API, auth='token',
                                      from_scratch=True)
        db.session.commit()

        assert db.session.get(File, feed_api.feed.icon_id).source_url == \
            'https://ok.example/i.png'

    @pytest.mark.parametrize('field', ['icon_url', 'banner_url'])
    def test_creation_refuses_one_too(self, feed_api, field):
        """`make_feed` reads the API's fields itself, so it needs its own check."""
        from tests.test_shared_feed_edit import _api_payload

        payload = _api_payload(url='brandnewfeed', title='Brand new', **{field: HOSTILE})

        with pytest.raises(Exception, match=f'{field} must be an http:// or https:// url'):
            feed_api.module.make_feed(payload, SRC_API, auth='token')


def test_eight_more_schema_fields_still_only_document_the_format():
    """`metadata` is OpenAPI documentation, which marshmallow does not check. If a real `validate=` is added, this fails
    and the checks in the handlers can be reconsidered.
    """
    from app.api.alpha.schema import (CreateCommunityRequest, CreateFeedRequest,
                                      EditCommunityRequest, EditFeedRequest)

    for schema in [CreateCommunityRequest, EditCommunityRequest, CreateFeedRequest,
                   EditFeedRequest]:
        for field in ['icon_url', 'banner_url']:
            declared = schema().fields[field]
            assert declared.metadata.get('format') == 'url', (schema, field)
            assert declared.validators == [], (schema, field)
