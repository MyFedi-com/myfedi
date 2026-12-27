"""Accessibility of the rendered pages' markup: labels, names and roles, the status announcements around votes, and the
words and scripts only a member's page carries."""
import re

import pytest
from flask_wtf import FlaskForm
from unittest.mock import patch

from app import db
from app.models import Site
from app.utils import CaptchaField
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def open_site(app, db_session):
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
    forget_login()   # flask-login caches current_user in the session-wide app context
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def _tags(html, pattern):
    return re.findall(pattern, html)


def test_the_skip_links_are_plain_links(app, open_site):
    body = app.test_client().get('/').get_data(as_text=True)

    links = _tags(body, r'<a [^>]*class="skip-link"[^>]*>')
    assert len(links) == 2
    for link in links:
        assert 'role=' not in link
        assert 'tabindex' not in link
    assert 'id="skip_to_side_pane"' in links[1]


def test_the_home_sort_menu_is_labelled(app, open_site):
    body = app.test_client().get('/').get_data(as_text=True)

    select = _tags(body, r'<select [^>]*name="sort_by"[^>]*>')
    assert select and 'aria-label="Sort posts by"' in select[0]


def test_the_sprite_group_has_no_label(app, open_site):
    body = app.test_client().get('/').get_data(as_text=True)

    assert 'id="text113"' in body
    assert '<g aria-label' not in body


def test_the_comment_tree_separator_is_presentational(app, open_site):
    local, founder = open_site
    community = make_community('treehouse')
    post = make_post(community, founder, 'https://test.piefed.local/p/tree')
    make_post_reply(post, founder, 'first')
    make_post_reply(post, founder, 'second')

    body = app.test_client().get(f'/post/{post.id}').get_data(as_text=True)

    separators = _tags(body, r'<hr class="visually-hidden"[^>]*>')
    assert len(separators) == 2
    assert all('role="none"' in hr for hr in separators)


def test_the_registration_question_has_a_label_and_the_servers_limit(app, open_site, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    db.session.get(Site, 1).application_question = 'What brings you here?'
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    db.session.commit()

    with patch('app.auth.forms.captcha_enabled', return_value=False):
        body = app.test_client().get('/auth/register').get_data(as_text=True)

    assert re.search(r'<div class="form-label" id="question_label"><p>What brings you here\?</p>', body)
    textarea = _tags(body, r'<textarea [^>]*id="question"[^>]*>')
    assert textarea
    assert 'maxlength="512"' in textarea[0]
    assert 'aria-labelledby="question_label"' in textarea[0]


def test_the_captcha_image_and_audio_are_named(app):
    class Form(FlaskForm):
        class Meta:
            csrf = False
        captcha = CaptchaField('Captcha')

    fake = {'uuid': 'u-1', 'image': 'data:image/png;base64,AAAA', 'audio': 'data:audio/wav;base64,AAAA'}
    with app.test_request_context('/auth/register'), patch('app.utils.create_captcha', return_value=fake):
        html = str(Form().captcha())

    image = _tags(html, r'<img [^>]*id="captcha-image"[^>]*>')[0]
    assert 'alt="Captcha: distorted characters to type in the box below. The audio player reads them out."' in image
    audio = _tags(html, r'<audio [^>]*>')[0]
    assert 'aria-label="Captcha, read aloud"' in audio


def test_the_communities_list_icon_link_is_out_of_the_tab_order(app, open_site):
    community = make_community('listed')
    community.show_all = True
    db.session.commit()

    body = app.test_client().get('/communities').get_data(as_text=True)

    icon_links = _tags(body, r'<a href="/c/listed"[^>]*>\s*<img [^>]*class="community_icon')
    assert icon_links, 'the icon link is rendered'
    for link in icon_links:
        assert 'tabindex="-1"' in link and 'aria-hidden="true"' in link
    assert re.search(r'<a href="/c/listed" aria-label="Browse [^"]+">', body), 'the named link stays'


def test_the_mobile_settings_menu_announces_its_own_names(app, open_site, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token
    local, founder = open_site

    body = _logged_in(app, founder).get('/user/settings').get_data(as_text=True)

    menu = body[body.index('id="user_nav"'):]
    menu = menu[:menu.index('</select>')]
    for wrong in ('Trending now', 'Latest posts', 'Recently commented on', 'Trending in niche communities'):
        assert wrong not in menu
    assert '>Settings</option>' in menu


def test_the_drafts_script_loads_for_members_only(app, open_site):
    """compose_drafts.js keeps unsent posts and comments, and carries the composer across a post-type switch; a
    visitor writes nothing, so it is not sent to one."""
    local, founder = open_site
    script = re.compile(r'<script type="module" src="/static/js/compose_drafts\.js\?changed=[^"]+" nonce="[^"]+"></script>')

    assert not script.search(app.test_client().get('/').get_data(as_text=True))
    forget_login()   # the session-wide app context would answer the next client as the first
    assert script.search(_logged_in(app, founder).get('/').get_data(as_text=True))


@pytest.fixture
def a_feed(app, open_site, monkeypatch):
    """A verified member, and a post in a community listing they may vote on."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the post page renders form.csrf_token
    local, founder = open_site
    founder.verified = True
    community = make_community('voteland')
    community.show_all = True
    db.session.commit()
    post = make_post(community, founder, 'https://test.piefed.local/p/vote')
    return founder, community, post


def _vote_controls(body):
    return re.findall(r'<(?:div|button)[^>]*class="(?:up|down)vote_button[^"]*"[^>]*>', body)


def test_a_members_vote_arrows_are_buttons_with_their_state(app, a_feed):
    """Real <button>s, so Enter and Space work."""
    founder, community, post = a_feed

    for path in ('/c/voteland', f'/post/{post.id}'):
        controls = _vote_controls(_logged_in(app, founder).get(path).get_data(as_text=True))
        assert controls, path
        for control in controls:
            assert control.startswith('<button type="button"'), control
            assert 'role="button"' not in control and 'tabindex' not in control
            assert re.search(r'aria-pressed="(true|false)"', control), control
            assert re.search(r'aria-label="(Upvote|Downvote)', control), control


def test_an_upvoted_post_says_so(app, a_feed):
    from tests.factories import make_post_vote
    founder, community, post = a_feed
    make_post_vote(founder, post, 1)

    body = _logged_in(app, founder).get(f'/post/{post.id}').get_data(as_text=True)

    up = next(c for c in _vote_controls(body) if 'upvote_button' in c)
    down = next(c for c in _vote_controls(body) if 'downvote_button' in c)
    assert 'aria-pressed="true"' in up and 'aria-pressed="false"' in down


def test_a_visitors_vote_arrows_are_named_buttons(app, a_feed):
    founder, community, post = a_feed
    forget_login()

    controls = _vote_controls(app.test_client().get('/c/voteland').get_data(as_text=True))

    assert controls
    assert any('aria-label="Log in to upvote"' in c for c in controls)
    assert any('aria-label="Log in to downvote"' in c for c in controls)
    assert all(c.startswith('<button type="button"') for c in controls)


def test_a_feed_has_no_assertive_regions_around_votes(app, a_feed):
    """A page holds dozens of vote controls: assertive regions on each would interrupt a screen reader all the time."""
    founder, community, post = a_feed

    for path in ('/', f'/post/{post.id}', '/c/voteland'):
        body = _logged_in(app, founder).get(path).get_data(as_text=True)
        assert not re.search(r'<[^>]*(?:vote_button|class="score"|voting_buttons_new)[^>]*aria-live="assertive"', body)
        assert not re.search(r'<h1[^>]*aria-live', body), path


def test_members_get_one_polite_status_region_and_the_vote_script(app, a_feed):
    founder, community, post = a_feed

    member = _logged_in(app, founder).get('/').get_data(as_text=True)
    forget_login()
    visitor = app.test_client().get('/').get_data(as_text=True)

    region = re.findall(r'<div id="sr_status"[^>]*>', member)
    assert len(region) == 1
    assert 'role="status"' in region[0] and 'aria-live="polite"' in region[0]
    assert 'data-upvoted="Upvoted"' in region[0] and 'data-cleared="Vote removed"' in region[0]
    assert re.search(r'<script type="module" src="/static/js/vote_feedback\.js\?changed=[^"]+" nonce=', member)
    assert 'sr_status' not in visitor and 'vote_feedback.js' not in visitor


def test_members_get_the_alt_text_question_in_the_pages_words(app, a_feed):
    founder, community, post = a_feed

    member = _logged_in(app, founder).get('/c/voteland').get_data(as_text=True)
    forget_login()
    visitor = app.test_client().get('/c/voteland').get_data(as_text=True)

    words = re.search(r'<template id="alt_text_words"\s+data-one="([^"]+)"\s+data-many="([^"]+)"></template>', member)
    assert words
    assert words.group(1).startswith('An image has no description')
    assert words.group(2).startswith('{num} images have no description')
    assert re.search(r'<script type="module" src="/static/js/alt_text\.js\?changed=[^"]+" nonce=', member)
    assert 'alt_text_words' not in visitor and 'alt_text.js' not in visitor


def test_the_insert_image_dialog_asks_for_a_description(app, a_feed):
    founder, community, post = a_feed

    body = _logged_in(app, founder).get('/c/voteland').get_data(as_text=True)

    dialog = body[body.index('<dialog id="insertImageDialog">'):]
    dialog = dialog[:dialog.index('</dialog>')]
    assert '<label for="imageAltInput" class="form-label">Image description (alt text)</label>' in dialog
    assert 'id="imageAltInput"' in dialog
    assert '<label for="imageUploadInput" class="visually-hidden">Image file</label>' in dialog
