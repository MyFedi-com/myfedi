"""HTML that a function or route builds as a string never meets Jinja's autoescaping, so values it does not control must
be made safe where it is built. Covered here: `first_paragraph`, the translation routes and the AI check route.

A title, a slug and a detector's verdict are text, so they are escaped. A translated body is HTML, so it goes through
`allowlist_html`.
"""
import pytest
from unittest.mock import patch

from app.utils import allowlist_html, first_paragraph

PAYLOAD_TEXT = '&lt;img src=x onerror=alert(1)&gt;'
PAYLOAD_LIVE = '<img src=x onerror=alert(1)>'

pytestmark = pytest.mark.usefixtures('site')

TRIGGERS = ['Summary', '*Summary*', 'Comments',
            'cross-posted from: https://elsewhere.example/post/1']


class TestFirstParagraphsSecondParagraphBranch:
    """`first_paragraph` skips a boilerplate opening such as 'Summary' and shows the second paragraph. Post teasers
    render its result with `| safe`, and `.text` decodes entities, so an author's `&lt;img ...&gt;` would come back as
    live markup if this branch were not sanitised.
    """

    @pytest.mark.parametrize('trigger', TRIGGERS)
    def test_an_escaped_tag_does_not_come_back_live(self, app, trigger):
        html = f'<p>{trigger}</p><p>{PAYLOAD_TEXT}</p>'

        result = first_paragraph(html)

        assert 'onerror' not in result
        assert PAYLOAD_LIVE not in result

    @pytest.mark.parametrize('payload', [
        '&lt;script&gt;alert(1)&lt;/script&gt;',
        '&lt;iframe src="https://evil.test"&gt;&lt;/iframe&gt;',
        '&lt;svg onload=alert(1)&gt;',
        '&lt;a href="javascript:alert(1)"&gt;x&lt;/a&gt;',
    ])
    def test_nothing_that_executes_survives(self, app, payload):
        result = first_paragraph(f'<p>Summary</p><p>{payload}</p>')

        assert '<script' not in result
        assert '<iframe' not in result
        assert 'onload' not in result
        assert 'javascript:' not in result

    def test_the_second_paragraph_is_still_shown(self, app):
        """A branch that returned nothing would pass the tests above."""
        result = first_paragraph('<p>Summary</p><p>The actual summary text.</p>')

        assert 'The actual summary text.' in result

    def test_the_two_branches_agree(self, app):
        """Both branches build a paragraph from the same kind of text and must treat it the same way."""
        body = PAYLOAD_TEXT

        via_second = first_paragraph(f'<p>Summary</p><p>{body}</p>')
        via_first = first_paragraph(f'<p>{body}</p>')

        assert via_second == via_first

    def test_an_ordinary_post_is_unchanged(self, app):
        result = first_paragraph('<p>Just a normal opening line.</p>')

        assert 'Just a normal opening line.' in result

    def test_a_body_with_no_paragraph_is_empty(self, app):
        assert first_paragraph('<div>no p here</div>') == ''

    def test_a_trigger_with_no_second_paragraph_falls_through(self, app):
        assert 'Summary' in first_paragraph('<p>Summary</p>')


def _translated(app, env, url, answer):
    """The answer of one translate route, given by its url, with the translation service doubled. The status is checked
    because an error page would pass every "the payload is absent" assertion.
    """
    from tests.test_post_fragments import as_user, csrf

    anon, community, post, mod, author, outsider = env
    client = as_user(app, author)
    token = csrf(app, client)
    with patch.dict(app.config, {'TRANSLATE_ENDPOINT': 'https://tr.example',
                                 'TRANSLATE_KEY': ''}):
        with patch('app.post.routes.libretranslate_string', return_value=answer):
            response = client.post(url.format(id=post.id),
                                   data={'csrf_token': token})
    assert response.status_code == 200, response.data
    return response


@pytest.fixture
def post_env(app, db_session):
    """The same six values as the seed of tests/test_post_fragments.py, for the same routes. It is built here because a
    fixture imported from another test module is not registered.
    """
    from app import db
    from app.models import Language, Site
    from tests.factories import (make_community, make_community_member,
                                 make_instance, make_post, make_user)

    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1  # User id 1 is an admin whatever its roles, so the founder takes it
    mod = make_user(local, 'mod', local=True, with_keys=True)
    mod.verified = True
    author = make_user(local, 'author', local=True, with_keys=True)
    author.verified = True
    outsider = make_user(local, 'outsider', local=True, with_keys=True)
    outsider.verified = True
    community = make_community('general')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    make_community_member(mod, community, is_moderator=True)
    make_community_member(author, community)
    post = make_post(community, author, 'https://test.piefed.local/p/1',
                     title='THETITLE')
    post.body = 'the body in markdown'
    post.body_html = '<p>THEBODY</p>'
    db.session.commit()
    return app.test_client(), community, post, mod, author, outsider


class TestTheTranslationServicesAnswer:
    """`libretranslate_string` returns whatever the configured endpoint said, so its answer is not trusted."""

    ANSWERS = ['<img src=x onerror=alert(1)>',
               '<script>alert(1)</script>',
               '" onmouseover="alert(1)',
               '</a><svg onload=alert(1)>']

    @staticmethod
    def _no_live_markup(fragment: bytes):
        """No payload tag is left unescaped. A word such as `onerror` is no use as a check: it is still there,
        harmlessly, after escaping.
        """
        # The heading's own `</a></h3>` is the route's markup, so `</a` is not in this list.
        for tag in (b'<img', b'<script', b'<svg', b'<iframe'):
            assert tag not in fragment, fragment

    @pytest.mark.parametrize('answer', ANSWERS)
    def test_a_teaser_title_is_escaped(self, app, post_env, answer):
        response = _translated(app, post_env, '/post_teaser/{id}/translate', answer)

        # Up to the title's own `</h3>`: the out-of-band preview after it is body HTML, sanitised rather than escaped.
        title = response.data.split(b'post_teaser_title_a">')[1].split(b'</h3>')[0]
        self._no_live_markup(title)
        assert b'&lt;' in title or b'&quot;' in title or b'&#34;' in title

    @pytest.mark.parametrize('answer', ANSWERS)
    def test_a_full_post_title_is_escaped(self, app, post_env, answer):
        response = _translated(app, post_env, '/post/{id}/translate', answer)

        title = response.data.split(b'h1.post_title">')[1]
        self._no_live_markup(title)

    def test_a_translated_body_keeps_its_formatting(self, app, post_env):
        """The body is HTML, so escaping it would show readers raw tags. Only the body div is checked: the title beside
        it gets the same doubled answer and is escaped.
        """
        response = _translated(app, post_env, '/post/{id}/translate',
                               '<p>Bonjour <strong>le monde</strong></p>')

        body = response.data.split(b'</div>')[0]
        assert b'<strong>le monde</strong>' in body
        assert b'&lt;strong&gt;' not in body

    def test_a_dangerous_translated_body_is_sanitised_not_escaped(self, app,
                                                                 post_env):
        """`allowlist_html` drops the handler and keeps the rest of the markup."""
        response = _translated(app, post_env, '/post/{id}/translate',
                               '<p>hi</p><img src=x onerror=alert(1)>')

        body = response.data.split(b'</div>')[0]
        assert b'onerror' not in body
        assert b'<p>hi</p>' in body

    def test_a_translated_title_is_still_shown(self, app, post_env):
        response = _translated(app, post_env, '/post_teaser/{id}/translate', 'Bonjour')

        assert b'Bonjour' in response.data


class TestThePostSlugInTheHref:
    """The teaser route puts `post.slug` inside an href."""

    def test_a_remote_community_name_cannot_leave_the_attribute(self, app,
                                                                post_env):
        """A slug contains the community's name, which a peer chose for a remote community and which nothing filters."""
        from app import db

        anon, community, post, mod, author, outsider = post_env
        post.slug = '/c/evil"onmouseover="alert(1)@peer.example/p/1/x'
        db.session.commit()

        response = _translated(app, post_env, '/post_teaser/{id}/translate', 'Bonjour')

        assert b'onmouseover="alert' not in response.data
        assert b'&quot;' in response.data or b'&#34;' in response.data


class TestTheDetectorsAnswer:
    """The AI detector is an outside service, and its verdict is shown in HTML."""

    def _checked(self, app, post_env, payload):
        """The answer of the check_ai route when the detector returns `payload`."""
        from tests.test_post_fragments import as_user, csrf

        anon, community, post, mod, author, outsider = post_env
        client = as_user(app, author)
        token = csrf(app, client)
        with patch.dict(app.config, {'DETECT_AI_ENDPOINT': 'https://ai.example/x'}):
            with patch('app.post.routes.get_request') as fetched:
                fetched.return_value.status_code = 200
                fetched.return_value.json.return_value = payload
                return client.post(f'/post/{post.id}/check_ai',
                                   data={'csrf_token': token})

    def test_the_verdict_string_is_escaped(self, app, post_env):
        """The route upper-cases the verdict, and `<IMG ONERROR=...>` runs as well as the lower-case form, so the
        assertions ignore case.
        """
        response = self._checked(app, post_env,
                                 {'detection_result': '<img src=x onerror=alert(1)>',
                                  'confidence': 0.5})

        lowered = response.data.lower()
        # `<img` and not `onerror`, which is still there after escaping but does nothing.
        assert b'<img' not in lowered
        assert b'&lt;img' in lowered

    def test_an_attachment_verdict_is_escaped_too(self, app, post_env):
        """The attachment's verdict is put into the HTML separately."""
        response = self._checked(app, post_env, {
            'detection_result': 'ai', 'confidence': 0.9,
            'attachment': {'detection_result': '<script>alert(1)</script>',
                           'confidence': 0.8}})

        lowered = response.data.lower()
        assert b'<script' not in lowered
        assert b'&lt;script' in lowered

    def test_an_ordinary_verdict_is_still_reported(self, app, post_env):
        response = self._checked(app, post_env,
                                 {'detection_result': 'ai', 'confidence': 0.93})

        assert b'AI' in response.data
        assert b'93% confident' in response.data
