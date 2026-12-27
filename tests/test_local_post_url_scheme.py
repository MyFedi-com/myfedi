"""The API accepts only http(s) links in a post's `url` and an event's three links. Its schema documents a url format
but does not check it, and templates put these values in an `href`, so a `javascript:` url would run in a reader's
browser.

A bad post `url` is refused, because the caller can correct it and a link post without its link is not what they asked
for. A bad event link is dropped, because the rest of the event is still worth having.
"""
import pytest
from flask import g

from app import db
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_LINK, SRC_API
from app.models import Event, Post
from tests.test_shared_post_edit import _api_input
from tests.test_shared_post_make import seed_make_context

HOSTILE = 'javascript:alert(document.domain)'

NOT_HTTP = [
    HOSTILE,
    'JavaScript:alert(1)',
    ' javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    '//evil.example/x',
    '/relative',
    'example.test/no-scheme',
    "javascript:fetch('https://evil.example/steal')",
]


@pytest.fixture
def api(db_session, monkeypatch):
    """A local author with keys, who may therefore post, and a community. The federation and image work that an
    accepted post would queue is stubbed.
    """
    from types import SimpleNamespace
    s = seed_make_context('apiposts')
    monkeypatch.setattr('app.shared.post.task_selector', lambda *a, **k: None)
    monkeypatch.setattr('app.shared.post.make_image_sizes', lambda *a, **k: None)
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')
    monkeypatch.setattr('app.shared.post.authorise_api_user', lambda *a, **k: s.author)
    return SimpleNamespace(author=s.author, community=s.community, site=s.site)


def _make(api, type_, **over):
    from app.shared.post import make_post

    result = make_post(_api_input(**over), api.community, type_, SRC_API, auth='token')
    # It returns `(user.id, post)` for the API and only the post for the web.
    return result[1] if isinstance(result, tuple) else result


def _event_input(**over):
    event = {'start': '2050-01-01T00:00:00Z', 'end': '2050-01-01T01:00:00Z',
             'timezone': 'UTC', 'online': True}
    event.update(over)
    return {'event': event}


class TestThePostUrl:
    @pytest.mark.parametrize('url', NOT_HTTP)
    def test_a_url_that_is_not_http_is_refused(self, api, url):
        with pytest.raises(Exception, match='http:// or https://'):
            _make(api, POST_TYPE_LINK, url=url)

        assert Post.query.count() == 0

    def test_the_refusal_happens_before_any_counter_moves(self, api):
        """make_post counts the post and then calls edit_post, which refuses the same url but does not undo the count.
        So only make_post's own early check keeps the counts right.
        """
        before_community = api.community.post_count
        before_user = api.author.post_count

        with pytest.raises(Exception, match='http:// or https://'):
            _make(api, POST_TYPE_LINK, url=HOSTILE)

        assert api.community.post_count == before_community
        assert api.author.post_count == before_user

    @pytest.mark.parametrize('url', NOT_HTTP)
    def test_an_edit_cannot_set_one_either(self, api, url):
        from app.shared.post import edit_post

        post = _make(api, POST_TYPE_LINK, url='https://ok.example/x')
        db.session.commit()

        with pytest.raises(Exception, match='http:// or https://'):
            edit_post(_api_input(url=url), post, POST_TYPE_LINK, SRC_API,
                      user=api.author)

        assert db.session.get(Post, post.id).url == 'https://ok.example/x'

    def test_a_real_url_is_accepted(self, api):
        post = _make(api, POST_TYPE_LINK, url='https://ok.example/article')

        assert post.url == 'https://ok.example/article'

    def test_a_post_with_no_url_is_untouched(self, api):
        post = _make(api, POST_TYPE_ARTICLE, url=None)

        assert post is not None
        assert post.url is None

    def test_a_hostless_http_url_still_reaches_the_domain_check(self, api):
        """The check is for the scheme only. Other tests use this shape to reach domain_from_url with no host."""
        post = _make(api, POST_TYPE_LINK, url='https:///x')

        assert post is not None
        assert post.url is not None


class TestTheEventLinks:
    @pytest.mark.parametrize('url', NOT_HTTP)
    def test_none_of_the_three_keeps_a_value_that_is_not_http(self, api, url):
        post = _make(api, POST_TYPE_EVENT,
                     **_event_input(online_link=url, external_participation_url=url,
                                    buy_tickets_link=url))
        db.session.commit()
        event = Event.query.filter_by(post_id=post.id).one()

        assert event.online_link is None
        assert event.external_participation_url is None
        assert event.buy_tickets_link is None

    def test_a_real_link_is_kept(self, api):
        post = _make(api, POST_TYPE_EVENT,
                     **_event_input(online_link='https://meet.example/room',
                                    external_participation_url='https://t.example/1',
                                    buy_tickets_link='http://shop.example/1'))
        db.session.commit()
        event = Event.query.filter_by(post_id=post.id).one()

        assert event.online_link == 'https://meet.example/room'
        assert event.external_participation_url == 'https://t.example/1'
        assert event.buy_tickets_link == 'http://shop.example/1'

    def test_the_rest_of_the_event_still_arrives(self, api):
        post = _make(api, POST_TYPE_EVENT,
                     **_event_input(online_link=HOSTILE, timezone='Europe/London'))
        db.session.commit()
        event = Event.query.filter_by(post_id=post.id).one()

        assert event.online_link is None
        assert event.timezone == 'Europe/London'
        assert event.online is True
        assert db.session.get(Post, post.id).type == POST_TYPE_EVENT

    def test_an_edit_cannot_set_one_either(self, api):
        from app.shared.post import edit_post

        post = _make(api, POST_TYPE_EVENT,
                     **_event_input(online_link='https://meet.example/room'))
        db.session.commit()

        edit_post(_api_input(**_event_input(online_link=HOSTILE)), post,
                  POST_TYPE_EVENT, SRC_API, user=api.author)
        db.session.commit()

        assert Event.query.filter_by(post_id=post.id).one().online_link is None

    def test_an_edit_can_still_change_a_link(self, api):
        from app.shared.post import edit_post

        post = _make(api, POST_TYPE_EVENT,
                     **_event_input(online_link='https://meet.example/room'))
        db.session.commit()

        edit_post(_api_input(**_event_input(online_link='https://meet.example/other')),
                  post, POST_TYPE_EVENT, SRC_API, user=api.author)
        db.session.commit()

        assert Event.query.filter_by(post_id=post.id).one().online_link == \
            'https://meet.example/other'


def test_the_schema_still_only_documents_the_format():
    """Marshmallow does not validate `metadata`, so the handlers must check. If a real `validate=` is ever added, this
    fails and those checks can be reconsidered.
    """
    from app.api.alpha.schema import CreatePostRequest, EditPostRequest, PostEvent

    for schema, field in [(CreatePostRequest, 'url'), (EditPostRequest, 'url'),
                          (PostEvent, 'online_link'),
                          (PostEvent, 'external_participation_url'),
                          (PostEvent, 'buy_tickets_link')]:
        declared = schema().fields[field]
        assert declared.metadata.get('format') == 'url', (schema, field)
        assert declared.validators == [], (schema, field)


def test_the_web_form_requires_what_the_api_now_requires():
    from app.community.forms import CreateLinkForm, CreateVideoForm

    for field in [CreateLinkForm.link_url, CreateVideoForm.video_url]:
        patterns = [v.regex.pattern for v in field.kwargs['validators']
                    if hasattr(v, 'regex')]
        assert any('https?://' in pattern for pattern in patterns), field
