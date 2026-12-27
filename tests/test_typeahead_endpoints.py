"""Typeahead suggestions built as HTML with an f-string rather than through Jinja: the endpoints
`modlog_search_suggestions` and `post_search_community_suggestions`, and the helper
`_make_community_results_datalist_html`.

Two rules. They escape the names they offer, because a remote actor's `preferredUsername` is stored unfiltered and may
carry markup. And the modlog endpoint has the same private-instance gate as the page whose search box calls it, because
it names accounts.
"""
import pytest
from flask import g

from app import db
from app.models import Community, Site, User
from tests.factories import make_community, make_instance, make_user

PAYLOADS = [
    "x'><img src=x onerror=alert(1)>",
    'x" onfocus=alert(1) autofocus="',
    "x'/><script>alert(1)</script>",
    "x'>",
    'x<b>bold</b>',
]


@pytest.fixture
def env(app, api_baseline):
    """A public instance; the gate tests turn `private_instance` on themselves."""
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    return site


def named(user_name, local=True):
    """A user whose name carries whatever a peer published. The name is set after creation because the factory also
    builds `ap_profile_id` and other values from it.
    """
    instance = make_instance('peer.typeahead.test')
    user = make_user(instance, 'placeholder')
    user.user_name = user_name
    user.ap_id = None if local else f'{user_name}@peer.typeahead.test'
    db.session.commit()
    return user


class TestTheModlogSuggestionsGate:
    """Who may use the modlog's search box: the same visitors who may open the modlog itself."""

    def _both(self, app, private):
        """The suggestions and the modlog page, asked for by an anonymous visitor."""
        g.site.private_instance = private
        db.session.commit()
        make_user(make_instance('peer.typeahead.test'), 'secretperson')
        db.session.commit()
        client = app.test_client()
        suggestions = client.post('/modlog/search_suggestions',
                                  data={'user_name': 'secret'})
        page = client.get('/modlog')
        return suggestions, page

    def test_a_private_instance_refuses_an_anonymous_visitor(self, app, env):
        suggestions, page = self._both(app, private=True)

        assert page.status_code == 302
        assert suggestions.status_code == 302

    def test_the_names_do_not_reach_an_anonymous_visitor(self, app, env):
        """The status alone does not prove that no account is named."""
        suggestions, _ = self._both(app, private=True)

        assert b'secretperson' not in suggestions.data

    def test_the_endpoint_answers_on_a_public_instance(self, app, env):
        """The modlog is public on a public instance, so the gate is `login_required_if_private_instance`, not
        `login_required`.
        """
        suggestions, page = self._both(app, private=False)

        assert page.status_code == 200
        assert suggestions.status_code == 200
        assert b'secretperson' in suggestions.data

    def test_a_signed_in_user_is_served_on_a_private_instance(self, app, env):
        g.site.private_instance = True
        alice = make_user(make_instance('peer.typeahead.test'), 'alice')
        make_user(db.session.get(User, alice.id).instance, 'secretperson')
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(alice.id)
            sess['_fresh'] = True

        response = client.post('/modlog/search_suggestions',
                               data={'user_name': 'secret'})

        assert response.status_code == 200
        assert b'secretperson' in response.data


class TestTheModlogEndpointEscapesTheName:
    """The modlog box's options: which name each account is offered by, always escaped."""

    @pytest.mark.parametrize('payload', PAYLOADS)
    def test_the_name_is_not_echoed_raw(self, app, env, payload):
        named(payload)
        client = app.test_client()

        response = client.post('/modlog/search_suggestions',
                               data={'user_name': 'x'})

        assert payload.encode() not in response.data

    @pytest.mark.parametrize('payload', PAYLOADS)
    def test_no_tag_escapes_the_attribute(self, app, env, payload):
        """The general property: no `<` or `>` may appear between an option's opening quote and its closing one."""
        named(payload)
        client = app.test_client()

        body = client.post('/modlog/search_suggestions',
                           data={'user_name': 'x'}).data.decode()

        for element in [e for e in body.split('<option ') if e]:
            value = element[element.index("'") + 1:element.rindex("'")]
            assert '<' not in value and '>' not in value, value

    def test_an_ordinary_name_is_still_offered(self, app, env):
        """The box fills in this value, so escaping must leave a plain name unchanged."""
        named('ordinaryperson')
        client = app.test_client()

        body = client.post('/modlog/search_suggestions',
                           data={'user_name': 'ordinary'}).data

        assert b"<option value='ordinaryperson'>" in body

    def test_a_remote_name_is_offered_by_its_ap_id(self, app, env):
        """A remote user is offered by `ap_id`, which the peer controls entirely."""
        named("evil'><img src=x>", local=False)
        client = app.test_client()

        body = client.post('/modlog/search_suggestions',
                           data={'user_name': 'evil'}).data

        assert b'<img' not in body
        assert b'&lt;img' in body

    def test_a_remote_user_is_offered_as_name_at_domain(self, app, env):
        """`alice` and `alice@peer.example` are different accounts: the bare name would put the wrong one in a
        moderator's form.
        """
        instance = make_instance('peer.typeahead.test')
        remote = make_user(instance, 'placeholder')
        remote.user_name = 'aliceremote'
        remote.ap_id = 'aliceremote@peer.typeahead.test'
        db.session.commit()
        client = app.test_client()

        body = client.post('/modlog/search_suggestions',
                           data={'user_name': 'aliceremote'}).data

        assert b"<option value='aliceremote@peer.typeahead.test'>" in body
        assert b"<option value='aliceremote'>" not in body

    def test_a_local_user_is_offered_by_bare_name(self, app, env):
        """A local user has no `ap_id`."""
        named('alicelocal')
        client = app.test_client()

        body = client.post('/modlog/search_suggestions',
                           data={'user_name': 'alicelocal'}).data

        assert b"<option value='alicelocal'>" in body

    def test_the_suspect_field_is_escaped_too(self, app, env):
        """The endpoint reads `suspect_user_name` first and `user_name` only when that is empty."""
        named("x'><img src=x onerror=alert(1)>")
        client = app.test_client()

        response = client.post('/modlog/search_suggestions',
                               data={'suspect_user_name': 'x'})

        assert b'<img' not in response.data


class TestTheCommunitySuggestionEndpoints:
    """The two community boxes: the post form's and the add-remote form's."""

    def _post_suggestions(self, app, user, term):
        """Asks with a CSRF token: without one the route answers 400, and an assertion about what is not in the body
        would pass on the error page.
        """
        from flask import session as flask_session
        from flask_wtf.csrf import generate_csrf

        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['_fresh'] = True
        with app.test_request_context():
            token = generate_csrf()
            raw = flask_session['csrf_token']
        with client.session_transaction() as sess:
            sess['csrf_token'] = raw
        response = client.post('/post/search_community_suggestions',
                               data={'which_community': term,
                                     'csrf_token': token})
        assert response.status_code == 200, response.data
        return response

    @pytest.mark.parametrize('payload', ["evil'><img src=x onerror=alert(1)>",
                                         'evil" onfocus=alert(1) autofocus="',
                                         "evil'/><script>alert(1)</script>"])
    def test_the_post_form_endpoint_escapes_a_community_name(self, app, env,
                                                            payload):
        """The option is `community.lemmy_link()`, built from a name that a peer chose for a remote community."""
        alice = make_user(make_instance('peer.typeahead.test'), 'alice')
        community = make_community(name=payload)
        community.ap_id = f'{payload}@peer.typeahead.test'
        db.session.commit()

        response = self._post_suggestions(app, alice, 'evil')

        # The community must be in the answer, or the three negative assertions below would pass on an empty body.
        assert b'evil' in response.data, response.data
        assert b'<img' not in response.data
        assert b'<script' not in response.data
        assert payload.encode() not in response.data

    def test_an_ordinary_community_is_still_offered(self, app, env):
        alice = make_user(make_instance('peer.typeahead.test'), 'alice')
        make_community(name='ordinarycommunity')
        db.session.commit()

        response = self._post_suggestions(app, alice, 'ordinarycommunity')

        assert b'ordinarycommunity' in response.data

    @pytest.mark.parametrize('payload', ["evil'><img src=x onerror=alert(1)>",
                                         'evil" onfocus=alert(1) autofocus="',
                                         'evil<b>x</b>'])
    def test_the_add_remote_datalist_escapes_a_name(self, app, env, payload):
        """Called directly, because the route around it reads its names from the fetched
        `app/static/tmp/all_communities.json`, which may not exist here.
        """
        from app.community.routes import _make_community_results_datalist_html

        html = _make_community_results_datalist_html(payload)

        assert '<img' not in html
        assert '<b>' not in html
        assert '<script' not in html
        assert html.startswith('<option value="') and html.endswith('"></option>')

    def test_the_add_remote_datalist_keeps_an_ordinary_name(self, app, env):
        from app.community.routes import _make_community_results_datalist_html

        assert _make_community_results_datalist_html('memes@peer.example') == \
            '<option value="memes@peer.example"></option>'
