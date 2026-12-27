"""Words and controls members meet: a search with no results says so, text names the site and not the software, the
register page's buttons and terms box suit someone signing up, and a phone's bottom bar can create a post or register.
"""
import re
from unittest.mock import patch

import pytest

from app import db
from app.models import Site
from app.user.forms import SettingsForm
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def open_site(app, db_session):
    """A public site with open registration and no terms; the local instance and its founder."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.registration_mode = 'Open'
    site.tos_url = None
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    return local, founder


def _logged_in(app, user):
    forget_login()   # flask-login caches current_user in the app context
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def _bottom_bar(body):
    """The markup of the bar shown on phones."""
    start = body.index('<nav class="d-lg-none mobilenav')
    return body[start:body.index('</nav>', start)]


def test_a_comment_search_with_no_results_says_so(app, open_site):
    body = app.test_client().get('/search?q=nothingmatchesthis&search_for=comments').get_data(as_text=True)

    assert 'No comments match your search.' in body


def test_the_settings_time_limit_names_the_site_not_the_software(app):
    with app.test_request_context('/'):
        label = str(SettingsForm().max_hours_per_day.label.text)
    assert label == 'Stop me from using this site after this many hours per day'


def test_the_500_page_does_not_name_the_software(app, open_site, monkeypatch):
    monkeypatch.setitem(app.config, 'PROPAGATE_EXCEPTIONS', False)
    with patch('app.tag.routes.render_template', side_effect=RuntimeError('boom')):
        body = app.test_client().get('/tags').get_data(as_text=True)

    assert 'make this site better for everyone' in body
    assert 'make PieFed better' not in body


def test_the_chat_refusal_names_the_site(app, open_site):
    local, founder = open_site

    body = _logged_in(app, founder).get('/chat/denied').get_data(as_text=True)

    assert re.search(r'You have not been using \S.* long enough to be allowed to send messages to people\.', body)
    assert 'using PieFed long enough' not in body


def test_the_search_help_does_not_name_the_software(app, open_site):
    local, founder = open_site

    body = _logged_in(app, founder).get('/search').get_data(as_text=True)

    assert 'In PieFed the search is just for searching' not in body


def test_the_footer_timer_does_not_name_the_software(app, open_site):
    body = app.test_client().get('/').get_data(as_text=True)

    assert 'how long you have spent using this site during this month' in body


def test_the_register_page_offers_to_continue_with_a_provider(app, open_site, monkeypatch):
    """The view passes no Google client and the test config sets no other, so the template is rendered with every
    provider on.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    import app.auth.util as auth_util
    real = auth_util.render_template

    def with_providers(name, **context):
        return real(name, **{**context, 'google_oauth': True, 'mastodon_oauth': True, 'discord_oauth': True})

    with patch('app.auth.forms.captcha_enabled', return_value=False), \
            patch.object(auth_util, 'render_template', side_effect=with_providers):
        body = app.test_client().get('/auth/register').get_data(as_text=True)

    for provider in ('Google', 'Mastodon', 'Discord'):
        assert f'Continue with {provider}' in body
    assert 'Log in with' not in body


@pytest.fixture
def with_terms(app, open_site, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    db.session.get(Site, 1).tos_url = 'https://example.com/terms?a=1&b="2"'
    db.session.commit()


def test_the_terms_box_links_both_documents(app, with_terms):
    with patch('app.auth.forms.captcha_enabled', return_value=False):
        body = app.test_client().get('/auth/register').get_data(as_text=True)

    assert '(see links in footer)' not in body
    label = re.search(r'<label class="form-check-label" for="terms">(.*?)</label>', body, re.S).group(1)
    assert ('<a href="https://example.com/terms?a=1&amp;b=&#34;2&#34;" target="_blank" rel="noopener">terms of '
            'service</a>') in label, 'the admin-set URL is escaped'
    assert '<a href="/privacy" target="_blank" rel="noopener">privacy policy</a>' in label
    box = re.search(r'<input [^>]*id="terms"[^>]*>', body).group(0)
    assert 'aria-invalid' not in box


def test_an_unticked_terms_box_shows_its_error_beside_it(app, with_terms):
    with patch('app.auth.forms.captcha_enabled', return_value=False):
        body = app.test_client().post('/auth/register', data={
            'user_name': 'newperson', 'real_email': 'new@example.com', 'password': 'a-good-password',
            'password2': 'a-good-password'}).get_data(as_text=True)

    box = re.search(r'<input [^>]*id="terms"[^>]*>', body).group(0)
    assert 'is-invalid' in box
    assert 'aria-invalid="true"' in box and 'aria-describedby="terms_error"' in box
    assert re.search(r'<div class="invalid-feedback d-block" id="terms_error">[^<]+</div>', body)


def test_a_member_can_create_a_post_from_the_bottom_bar(app, open_site):
    local, founder = open_site

    bar = _bottom_bar(_logged_in(app, founder).get('/').get_data(as_text=True))

    assert re.search(r'<a class="nav-link py-2 small" href="/add_post" id="mobile-create-link">.*?Create</a>', bar, re.S)
    assert 'mobile-register-link' not in bar


def test_on_a_community_the_bottom_bar_creates_a_post_there(app, open_site):
    local, founder = open_site
    community = make_community('bottomland')
    community.show_all = True
    db.session.commit()

    bar = _bottom_bar(_logged_in(app, founder).get('/c/bottomland').get_data(as_text=True))

    assert re.search(r'href="/community/bottomland/submit[^"]*" id="mobile-create-link"', bar), bar


def test_a_visitor_can_register_from_the_bottom_bar(app, open_site):
    bar = _bottom_bar(app.test_client().get('/').get_data(as_text=True))

    assert 'mobile-create-link' not in bar
    assert '<br>Log in</a>' in bar and '<br>Login</a>' not in bar
    assert re.search(r'href="/auth/instance_chooser" id="mobile-register-link">.*?Register</a>', bar, re.S)


def test_the_top_bar_create_link_is_named(app, open_site):
    local, founder = open_site

    body = _logged_in(app, founder).get('/').get_data(as_text=True)

    assert re.search(r'<a class="nav-link" href="/add_post" aria-label="Create post" title="Create post">', body)


def test_the_colour_mode_icon_starts_as_a_moon(app, open_site):
    body = app.test_client().get('/').get_data(as_text=True)

    assert '<span id="color_mode_icon" class="fe fe-moon" aria-hidden="true"></span>' in body
    assert 'fe-eye' not in body
