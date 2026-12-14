"""app/page_meta.py -- the <title> and meta description search engines read.

Bing Webmaster Tools flagged a community page whose <title> was "Memes" (under its 15 characters) and whose
description was "You know what to do." (under its 25). The admin's ruling: every title ends with the site's name, and a
short or missing description starts with what the page is and where. These rows pin the helpers; the pages that use
them are pinned below and in each page's own tests.
"""
import re
from types import SimpleNamespace

import pytest

import app.page_meta as page_meta
from app import db
from app.models import Site
from app.page_meta import (DESCRIPTION_CUT, DESCRIPTION_MAX, DESCRIPTION_MIN, community_context, page_description,
                           page_title, post_context, profile_context, tag_context, topic_context)


@pytest.fixture
def named(monkeypatch):
    monkeypatch.setattr(page_meta, 'current_branding', lambda: SimpleNamespace(name='Example'))


# --------------------------------------------------------------------------
# titles
# --------------------------------------------------------------------------

def test_a_title_ends_with_the_sites_name(app, named):
    with app.test_request_context():
        assert page_title('Memes') == 'Memes – Example'


@pytest.mark.parametrize('title', [None, ''])
def test_a_page_with_no_title_is_the_sites_name(app, named, title):
    with app.test_request_context():
        assert page_title(title) == 'Example'


@pytest.mark.parametrize('title', ['Example - a forum', 'About Example', 'about example'])
def test_a_title_that_already_names_the_site_is_left_alone(app, named, title):
    """The home page's title is "<name> - <description>" and the about page's "About <name>": no second name."""
    with app.test_request_context():
        assert page_title(title) == title


def test_a_site_with_no_name_falls_back_to_piefed(app, monkeypatch):
    monkeypatch.setattr(page_meta, 'current_branding', lambda: SimpleNamespace(name=''))
    with app.test_request_context():
        assert page_title('Memes') == 'Memes – PieFed'


# --------------------------------------------------------------------------
# descriptions
# --------------------------------------------------------------------------

def test_a_long_enough_description_is_kept_as_written(app, named):
    text = 'A place for the funniest pictures on the fediverse.'
    with app.test_request_context():
        assert page_description(text, community_context('Memes')) == text


def test_a_short_description_starts_with_what_the_page_is(app, named):
    with app.test_request_context():
        assert page_description('You know what to do.', community_context('Memes')) == \
            'Memes, a community on Example. You know what to do.'


@pytest.mark.parametrize('text', [None, '', '   '])
def test_a_missing_description_is_what_the_page_is(app, named, text):
    with app.test_request_context():
        assert page_description(text, community_context('Memes')) == 'Memes, a community on Example.'


def test_the_boundary_is_bings_25_characters(app, named):
    with app.test_request_context():
        assert page_description('x' * DESCRIPTION_MIN, 'ctx') == 'x' * DESCRIPTION_MIN
        assert page_description('x' * (DESCRIPTION_MIN - 1), 'ctx') == 'ctx ' + 'x' * (DESCRIPTION_MIN - 1)


def test_every_description_keeps_the_150_character_cut(app, named):
    with app.test_request_context():
        long_text = page_description('y' * 400, 'ctx')
        long_context = page_description('short', community_context('z' * 300))
    for description in (long_text, long_context):
        assert len(description) <= DESCRIPTION_CUT <= DESCRIPTION_MAX
        assert description.endswith('…')


def test_each_kind_of_page_says_what_it_is(app, named):
    with app.test_request_context():
        assert profile_context('Alice') == "Alice's profile on Example."
        assert post_context('Hello', 'Memes') == 'Hello, a post in Memes on Example.'
        assert post_context('', 'Memes') == 'A post in Memes on Example.'
        assert tag_context('SolarStorm') == '#SolarStorm, a tag on Example.'
        assert topic_context('Fediverse') == 'Fediverse, a topic on Example.'


# --------------------------------------------------------------------------
# the pages: every base template writes the title through page_title
# --------------------------------------------------------------------------

def _head(html):
    title = re.search(r'<title>(.*?)</title>', html, re.S).group(1)
    match = re.search(r'<meta name="description" content="([^"]*)"', html)
    return title, match.group(1) if match else None


@pytest.fixture
def open_site(app):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()


@pytest.mark.parametrize('ui', ['classic', 'modern'])
def test_a_community_page_in_either_interface_gets_the_title_and_description(app, site, open_site, ui, monkeypatch):
    monkeypatch.setattr('app.ui.modern_offered', lambda domain=None: True)   # the domain offers the modern UI
    from tests.factories import make_community, make_instance, make_user
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'burnseat', local=True)
    community = make_community('memes')
    community.title = 'Memes'
    community.description = 'You know what to do.'
    db.session.commit()
    client = app.test_client()
    client.set_cookie('ui', ui, domain='test.piefed.local')   # the test config's SERVER_NAME

    html = client.get('/c/memes').data.decode()
    title, description = _head(html)

    assert ('class="m-ui"' in html) is (ui == 'modern')   # the interface asked for is the one that rendered
    assert title.startswith('Memes – ') and len(title) >= 15
    assert description.startswith('Memes, a community on ') and description.endswith('You know what to do.')
    assert len(description) >= DESCRIPTION_MIN
    assert '<meta property="og:title" content="Memes"' in html   # a link preview names the site separately


# --------------------------------------------------------------------------
# the other pages: each passes a description that says what it is
# --------------------------------------------------------------------------

def _world():
    from tests.factories import make_community, make_instance, make_user
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'burnseat', local=True)
    alice = make_user(instance, 'alice', local=True)
    community = make_community('memes')
    community.title = 'Memes'
    db.session.commit()
    return alice, community


def _description(render):
    return render.call_args.kwargs['description']


def test_a_post_with_a_short_body_says_what_it_is(app, site, open_site):
    from unittest.mock import patch
    from tests.factories import make_post
    alice, community = _world()
    post = make_post(community, alice, ap_id='https://test.piefed.local/post/p1', title='Hello')
    post.body = 'Short.'
    db.session.commit()

    with patch('app.post.routes.render_template', side_effect=lambda *a, **k: app.response_class('rendered')) as render:
        app.test_client().get(f'/post/{post.id}')

    assert _description(render).startswith('Hello, a post in Memes on ') and _description(render).endswith('Short.')


def test_a_post_with_no_title_and_no_body_still_gets_a_description(app, site, open_site):
    from unittest.mock import patch
    from tests.factories import make_post
    alice, community = _world()
    post = make_post(community, alice, ap_id='https://test.piefed.local/post/p2', title='')
    post.body = None
    db.session.commit()

    with patch('app.post.routes.render_template', side_effect=lambda *a, **k: app.response_class('rendered')) as render:
        app.test_client().get(f'/post/{post.id}')

    assert _description(render).startswith('A post in Memes on ')


def test_a_post_its_author_deleted_still_has_no_description(app, site, open_site):
    """D1085: the placeholder page tells nothing about the post, a generated description included."""
    from unittest.mock import patch
    from tests.factories import make_post
    alice, community = _world()
    post = make_post(community, alice, ap_id='https://test.piefed.local/post/p3', title='Secret')
    post.deleted = True
    post.deleted_by = alice.id
    db.session.commit()

    with patch('app.post.routes.render_template', side_effect=lambda *a, **k: app.response_class('rendered')) as render:
        app.test_client().get(f'/post/{post.id}')

    assert _description(render) is None


def test_a_profile_with_no_about_text_says_whose_it_is(app, site, open_site):
    from unittest.mock import patch
    alice, community = _world()

    with patch('app.user.routes.render_template', return_value='rendered') as render:
        app.test_client().get('/u/alice')

    assert _description(render).startswith(f"{alice.display_name()}'s profile on ")


def test_a_tag_page_has_a_description(app, site, open_site):
    from app.models import Tag
    _world()
    db.session.add(Tag(name='solarstorm', display_as='SolarStorm', banned=False, post_count=0))
    db.session.commit()

    title, description = _head(app.test_client().get('/tag/solarstorm').data.decode())

    assert title.startswith('solarstorm – ')
    assert description.startswith('#SolarStorm, a tag on ')


def test_a_topic_page_has_a_description(app, site, open_site):
    from app.models import Topic
    _world()
    db.session.add(Topic(name='Fediverse', machine_name='fediverse', num_communities=0))
    db.session.commit()

    title, description = _head(app.test_client().get('/topic/fediverse').data.decode())

    assert title.startswith('Fediverse – ')
    assert description.startswith('Fediverse, a topic on ')


# --------------------------------------------------------------------------
# a community's description is its text, not its Markdown
# --------------------------------------------------------------------------

def test_a_community_description_is_read_from_its_rendered_html(app):
    from app.page_meta import community_text
    community = SimpleNamespace(description='About *art* and [links](https://example.com)',
                                description_html='<p>About <em>art</em> and <a href="https://example.com">links</a></p>')
    with app.test_request_context():
        assert community_text(community) == 'About art and links'


def test_a_community_with_only_markdown_is_rendered_first(app):
    """A row whose description_html was never filled (an old or hand-made one) still reads as words."""
    from app.page_meta import community_text
    community = SimpleNamespace(description='**Bold** claims\n\n- one\n- two', description_html=None)
    with app.test_request_context():
        assert community_text(community) == 'Bold claims one two'


@pytest.mark.parametrize('description, html', [(None, None), ('', ''), (None, '<p> </p>')])
def test_a_community_with_no_description_has_no_text(app, description, html):
    from app.page_meta import community_text
    with app.test_request_context():
        assert community_text(SimpleNamespace(description=description, description_html=html)) == ''


def test_a_community_page_and_feed_carry_no_markdown(app, site, open_site):
    from tests.factories import make_community, make_instance, make_user
    from app.utils import markdown_to_html
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'burnseat', local=True)
    community = make_community('art')
    community.title = 'Art'
    community.description = 'A place for **original** *art*, [commissions](https://example.com) and critique.'
    community.description_html = markdown_to_html(community.description)
    db.session.commit()
    client = app.test_client()

    title, description = _head(client.get('/c/art').data.decode())
    feed = client.get('/community/art/feed').data.decode()

    assert description == 'A place for original art, commissions and critique.'
    assert '<description>A place for original art, commissions and critique.</description>' in feed
    assert '**' not in feed.split('<item>')[0] and '](' not in feed.split('<item>')[0]
