"""Sort and filter choices in words (usability M10, heuristics H6 and H2).

The view filters were icons with their meaning in hover text, and the sorts' meanings lived in title or in an option's
aria-label: touch readers never saw them, and an aria-label that replaces an option's visible word breaks WCAG 2.5.3
(label in name). Now the current icon choice shows its name beside the icon from the sm breakpoint up, a caption
under the home and tag navs says the current choices in words on every screen ("Showing: Local (Posts on this
instance) · Hot (Trending now)"), the options are named by their own words, and "Scaled" is called "Niche".
The community, topic and feed pages get the caption too, their desktop icons say what each sort shows rather than
"Sort by hot", and the "Subscribed" view filter is "Joined", the word the Join button uses (M9).
"""
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from flask import render_template_string

from app import db
from tests.conftest import forget_login
from tests.test_tag_sort import tagged  # noqa: F401 (fixture)

pytestmark = pytest.mark.usefixtures('site')

ROOT = Path(__file__).resolve().parent.parent
SORTS = ['hot', 'new', 'live', 'old', 'active', 'scaled', 'top_1h', 'top_6h', 'top_12h', 'top', 'top_1w', 'top_1m',
         'top_1y', 'top_all']
VIEWS = ['moderating', 'subscribed', 'quiet', 'local', 'popular', 'media', 'all']


def tables(app):
    with app.test_request_context():
        rendered = render_template_string(
            "{% from '_home_sorts.html' import home_sorts, home_views with context %}"
            "{{ home_sorts|tojson }}|{{ home_views|tojson }}")
    import json
    sorts, views = rendered.split('|')
    return json.loads(sorts), json.loads(views)


def page(client, path):
    return BeautifulSoup(client.get(path).get_data(as_text=True), 'html.parser')


# --- the macros ---

def render_nav(app, choices):
    with app.test_request_context():
        macro = app.jinja_env.get_template('_filter_nav.html').module.filter_nav
        return BeautifulSoup(str(macro(choices, 'Filter')), 'html.parser')


def test_the_current_choice_shows_its_name_and_the_others_keep_it_hidden(app):
    nav = render_nav(app, [('/a', 'home', 'Local', 'Posts on this instance', False), ('/b', 'all', 'All', '', True)])
    first, second = nav.find_all('a')
    assert first.find(class_='visually-hidden').text == 'Local' and first.find(class_='filter_label') is None
    assert second.find(class_='filter_label').text == 'All' and second.find(class_='visually-hidden') is None


def test_the_current_top_menu_shows_its_name_too(app):
    with app.test_request_context():
        menu = app.jinja_env.get_template('_filter_nav.html').module.filter_menu
        on = BeautifulSoup(str(menu('star', 'Top', '', True, [])), 'html.parser')
        off = BeautifulSoup(str(menu('star', 'Top', '', False, [])), 'html.parser')
    assert on.summary.find(class_='filter_label').text == 'Top'
    assert off.summary.find(class_='visually-hidden').text == 'Top'


def test_the_caption_says_each_part_in_words(app):
    with app.test_request_context():
        caption = app.jinja_env.get_template('_filter_nav.html').module.filter_caption
        html = str(caption([('Local', 'Posts on this instance'), ('Hot', 'Trending now')], 'feed_caption'))
        bare = str(caption([('Hot', 'Trending now')]))
    assert html == ('<p class="filter_caption small text-body-secondary mb-2" id="feed_caption">Showing: '
                    '<strong>Local</strong> (Posts on this instance) · <strong>Hot</strong> (Trending now)</p>')
    assert 'id=' not in bare and bare.endswith('Showing: <strong>Hot</strong> (Trending now)</p>')


def test_the_label_is_hidden_only_where_there_is_no_room():
    for name in ('styles.scss', 'styles.css'):
        css = (ROOT / 'app' / 'static' / name).read_text()
        assert re.search(r'\n\.filter_label \{\n  margin-left: 0\.25rem;', css), name
    compiled = (ROOT / 'app' / 'static' / 'styles.css').read_text()
    assert re.search(r'@media \(max-width: 576px\) \{\n  \.filter_label \{\n    position: absolute !important;'
                     r'[^}]*clip: rect\(0, 0, 0, 0\) !important;', compiled)


# --- the word tables ---

def test_every_sort_and_view_has_a_name_and_a_meaning(app):
    sorts, views = tables(app)
    assert set(sorts) == set(SORTS) and set(views) == set(VIEWS)
    assert all(name and meaning and name != meaning for name, meaning in [*sorts.values(), *views.values()])
    assert sorts['scaled'] == ['Niche', 'Trending in niche communities']


def test_the_words_follow_the_readers_language(app):
    """Imported with context, so each page gets the words in its reader's language, not those of whichever page
    imported the table first (an import without context is cached). A stand-in gettext shows which one answered."""
    source = "{% from '_home_sorts.html' import home_views with context %}{{ home_views['all'][1] }}"
    with app.test_request_context():
        shouted = render_template_string(source, _=lambda text: text.upper())
        plain = render_template_string(source)
    assert (shouted, plain) == ('NO FILTER', 'No filter')


# --- the home page ---

@pytest.fixture
def home(front_page_view_filters_env):
    forget_login()
    return front_page_view_filters_env.app.test_client()


@pytest.mark.parametrize('sort', ['hot', 'new', 'active', 'scaled', 'top_1w', 'top_all'])
def test_the_home_caption_names_the_current_sort_and_view(app, home, sort):
    sorts, views = tables(app)
    caption = page(home, f'/home/{sort}/local').find('p', id='feed_caption')
    assert caption.get_text() == f'Showing: {views["local"][0]} ({views["local"][1]}) · ' \
                                 f'{sorts[sort][0]} ({sorts[sort][1]})'


def test_the_caption_agrees_with_the_view_nav(home):
    soup = page(home, '/home/hot/popular')
    current = soup.find('nav', class_='view_filter').find('a', attrs={'aria-current': 'page'})
    assert current.find(class_='filter_label').text == 'Popular'
    assert soup.find('p', id='feed_caption').strong.text == 'Popular'
    assert current['title'] == 'Posts from popular communities'


def test_a_signed_in_reader_sees_subscribed_in_words(front_page_view_filters_env):
    forget_login()
    client = front_page_view_filters_env.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(front_page_view_filters_env.reader.id)
        session['_fresh'] = True
    caption = page(client, '/home/new/subscribed').find('p', id='feed_caption')
    assert caption.get_text() == 'Showing: Joined (Posts from joined communities) · New (Latest posts)'


def test_the_sort_options_are_named_by_their_own_words(home):
    soup = page(home, '/home/scaled/all')
    select = soup.find('select', attrs={'name': 'sort_by'})
    options = select.find_all('option')
    assert all('aria-label' not in option.attrs for option in options)
    assert [option.get_text(strip=True) for option in options if option.has_attr('selected')] == ['Niche']
    desktop = soup.find('div', class_='sort_methods')
    assert desktop.find('a', href='/home/scaled/all').get_text(strip=True) == 'Niche'
    assert 'Scaled' not in str(soup)


def test_the_tag_page_says_its_sort_in_words(tagged):  # noqa: F811
    forget_login()
    soup = page(tagged.client, '/tag/solarstorm?sort=active')
    assert soup.find('p', id='feed_caption').get_text() == 'Showing: Active (Recently commented on)'
    options = soup.find('select', attrs={'name': 'sort_by'}).find_all('option')
    assert options and all('aria-label' not in option.attrs for option in options)
    assert 'Scaled' not in str(soup)


def test_the_tag_page_without_a_known_sort_has_no_caption(app):
    with app.test_request_context():
        html = render_template_string("{% include '_home_caption.html' %}", sort='relevance')
    assert html == ''


def test_the_default_sort_setting_says_niche_too(app):
    from app.user.forms import SettingsForm
    with app.test_request_context():
        choices = {choice.value: str(choice.label) for choice in SettingsForm(meta={'csrf': False}).default_sort.choices}
    assert choices['scaled'] == 'Niche'


# --- the community, topic and feed pages (M10, M9) ---

from tests.test_community_show import url  # noqa: E402


def community_soup(app, client, community, query=''):
    path = url(app, 'activitypub.community_profile', actor=community.name) + query
    return BeautifulSoup(client.get(path).get_data(as_text=True), 'html.parser')


@pytest.mark.parametrize('query, caption', [('', 'Showing: Hot (Trending now)'),
                                            ('?sort=new', 'Showing: New (Latest posts)'),
                                            ('?sort=top_1w', 'Showing: Top (Most upvotes in the last week)')])
def test_a_community_says_its_sort_in_words(app, community_show_env, query, caption):
    client, community, _author = community_show_env
    forget_login()
    assert community_soup(app, client, community, query).find('p', id='feed_caption').get_text() == caption


def test_a_communitys_comment_list_has_no_post_sort_caption(app, community_show_env):
    client, community, _author = community_show_env
    forget_login()
    assert community_soup(app, client, community, '?content_type=comments').find('p', id='feed_caption') is None


def test_the_community_icons_say_what_each_sort_shows(app, community_show_env):
    client, community, _author = community_show_env
    forget_login()
    soup = community_soup(app, client, community)
    nav = soup.find('nav', attrs={'aria-label': 'Sort posts'})
    titles = [a['title'] for a in nav.find_all('a', recursive=False)]
    assert titles == ['Trending now', 'Latest posts', 'Oldest posts', 'Recently commented on']
    assert nav.find('details').summary['title'] == 'Most upvotes, over a time you choose'
    assert 'Sort by ' not in str(soup)   # the aria-labels that only repeated "Hot" as "Sort by hot" are gone


def test_a_topic_says_its_sort_in_words(app, db_session, site):
    from tests.factories import make_community, make_community_member, make_instance, make_post, make_user
    from tests.test_feed_cache import login, make_topic
    site.private_instance = False
    db.session.commit()
    make_instance('topicwords.example')
    viewer = make_user(None, 'topicwordsviewer', local=True)
    viewer.default_sort = 'active'
    community = make_community('topicwordscomm')
    make_community_member(viewer, community)
    make_post(community, viewer, 'https://topicwords.example/posts/1')
    topic = make_topic(community, name='topicwords')
    forget_login()
    client = app.test_client()
    login(client, viewer)
    soup = BeautifulSoup(client.get(f'/topic/{topic.machine_name}').get_data(as_text=True), 'html.parser')
    assert soup.find('p', id='feed_caption').get_text() == 'Showing: Active (Recently commented on)'


def test_a_feed_says_its_sort_in_words(app, db_session, site):
    from app.models import Feed
    from tests.factories import make_instance, make_user
    site.private_instance = False
    db.session.commit()
    make_instance('test.piefed.local', software='piefed')
    viewer = make_user(None, 'feedwordsviewer', local=True)
    feed = Feed(user_id=viewer.id, title='news', name='news', machine_name='news', instance_id=1, public=True,
                ap_profile_id='https://test.piefed.local/f/news', ap_public_url='https://test.piefed.local/f/news')
    db.session.add(feed)
    db.session.commit()
    forget_login()
    soup = page(app.test_client(), '/f/news?sort=old')
    assert soup.find('p', id='feed_caption').get_text() == 'Showing: Old (Oldest posts)'
    assert 'Sort by ' not in str(soup.find('main') or soup)


def test_the_view_filter_says_joined(app):
    from app.user.forms import SettingsForm
    with app.test_request_context():
        choices = {choice.value: str(choice.label) for choice in SettingsForm(meta={'csrf': False}).default_filter.choices}
    assert choices['subscribed'] == 'Joined'
    dillo = (ROOT / 'app' / 'templates' / 'themes' / 'dillo' / '_view_filter_nav.html').read_text()
    assert "_('Subscribed')" not in dillo and "_('Joined')" in dillo


def test_on_a_phone_the_sort_and_the_filters_take_a_line_each(home):
    """Side by side below md, a signed-in reader's five or six filter buttons ran off a phone's screen."""
    soup = page(home, '/home/hot/local')
    row = soup.find('div', class_='home_navs')
    sort_col, filter_col = row.find_all('div', recursive=False)
    assert sort_col['class'] == ['col-12', 'col-md-6', 'col-xl-auto', 'pe-md-1']
    assert filter_col['class'] == ['col-12', 'col-md-6', 'col-xl-auto', 'ms-xl-auto', 'ps-md-1']
    assert filter_col.find('nav', class_='view_filter') is not None
