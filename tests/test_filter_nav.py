"""The icon filter nav: each choice an icon link with hover text and a text alternative, the current one marked, and
nothing that needs JavaScript. Covers the macro, the home page's view filter and the community page's navs.
"""
import re

import pytest
from bs4 import BeautifulSoup

pytestmark = pytest.mark.usefixtures('site')

# A choice's name: hidden text, or the current choice's visible label.
NAME = re.compile(r'^(visually-hidden|filter_label)$')


def render(app, choices, label='Filter'):
    """The nav the macro draws, as soup. Each choice is (url, icon, name, description, is current)."""
    with app.test_request_context():
        macro = app.jinja_env.get_template('_filter_nav.html').module.filter_nav
        return BeautifulSoup(str(macro(choices, label)), 'html.parser')


def test_each_choice_is_an_icon_link_with_hover_text_and_a_text_alternative(app):
    nav = render(app, [('/a', 'home', 'Local', 'Posts on this instance', False),
                       ('/b', 'image', 'Galleries', None, True)])

    assert nav.nav['aria-label'] == 'Filter'
    links = nav.find_all('a')
    assert [a['href'] for a in links] == ['/a', '/b']
    assert [a['title'] for a in links] == ['Posts on this instance', 'Galleries']  # the name, when no description
    assert [a.find(class_=NAME).text for a in links] == ['Local', 'Galleries']
    assert [a.find('span', class_='fe')['class'][1] for a in links] == ['fe-home', 'fe-image']
    assert all(a.find('span', class_='fe')['aria-hidden'] == 'true' for a in links)


def test_only_the_current_choice_is_marked(app):
    nav = render(app, [('/a', 'home', 'Local', '', False), ('/b', 'all', 'All', '', True)])

    first, second = nav.find_all('a')
    assert 'aria-current' not in first.attrs and 'btn-outline-secondary' in first['class']
    assert second['aria-current'] == 'page' and 'btn-primary' in second['class']


def test_nothing_in_it_needs_javascript(app):
    html = str(render(app, [('/a', 'home', 'Local', '', True)]))
    assert '<select' not in html and 'onclick' not in html and 'data-bs-toggle' not in html
    assert not re.search(r'hx-[a-z]+=', html)


def home_nav(client, path):
    page = BeautifulSoup(client.get(path).get_data(as_text=True), 'html.parser')
    return page, page.find('nav', class_='view_filter')


def test_the_home_filter_is_one_icon_nav_for_every_screen(front_page_view_filters_env):
    page, nav = home_nav(front_page_view_filters_env.app.test_client(), '/home/new/media')

    assert [a['href'] for a in nav.find_all('a')] == ['/home/new/local', '/home/new/popular', '/home/new/media',
                                                     '/home/new/all']
    assert [a.find(class_=NAME).text for a in nav.find_all('a')] == ['Local', 'Popular', 'Media', 'All']
    assert nav.find('a', attrs={'aria-current': 'page'})['href'] == '/home/new/media'
    assert 'd-none' not in nav['class'] and 'd-xl-block' not in nav['class']   # shown on phones too
    assert page.find('select', attrs={'name': 'filter_by'}) is None           # the select that needed JavaScript


def test_a_signed_in_reader_also_gets_subscribed(front_page_view_filters_env):
    client = front_page_view_filters_env.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(front_page_view_filters_env.reader.id)
        session['_fresh'] = True

    _, nav = home_nav(client, '/home/new/subscribed')

    assert nav.find('a')['href'] == '/home/new/subscribed'
    assert nav.find('a', attrs={'aria-current': 'page'}).find(class_='fe')['class'][1] == 'fe-subscription'


from tests.test_community_show import url


def community_page(app, client, community, query=''):
    html = client.get(url(app, 'activitypub.community_profile', actor=community.name) + query).get_data(as_text=True)
    return BeautifulSoup(html, 'html.parser')


def test_the_community_sort_nav_is_icons_with_top_as_a_details_menu(app, community_show_env):
    client, community, _author = community_show_env
    page = community_page(app, client, community, '?sort=top_1w')

    sort = page.find('nav', attrs={'aria-label': 'Sort posts'})
    assert [a.find(class_=NAME).text for a in sort.find_all('a', recursive=False)] == \
        ['Hot', 'New', 'Old', 'Active']
    top = sort.find('details', class_='filter_menu')
    assert top.summary.find(class_=NAME).text == 'Top' and 'btn-primary' in top.summary['class']
    assert [a.text for a in top.find_all('a')] == ['12 hours', 'Day', 'Week', 'Month', 'Year', 'All Time']
    assert top.find('a', attrs={'aria-current': 'page'}).text == 'Week'
    assert sort.find(attrs={'data-bs-toggle': True}) is None   # the Top dropdown that needed JavaScript


def test_the_community_content_nav_is_icons_and_events_only_where_there_are_events(app, community_show_env):
    client, community, _author = community_show_env
    page = community_page(app, client, community, '?content_type=comments')

    show = page.find('nav', attrs={'aria-label': 'Show'})
    assert [a.find(class_=NAME).text for a in show.find_all('a')] == ['Posts', 'Comments']
    assert show.find('a', attrs={'aria-current': 'page'})['href'].startswith('?content_type=comments&sort=new')


def test_the_top_menu_sits_level_with_the_other_buttons():
    """Every `details` gets a bottom margin in styles.scss, which would lift Top above its row."""
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / 'app' / 'static'
    for name in ('styles.scss', 'styles.css'):
        rule = re.search(r'\n\.filter_menu\s*\{([^}]*)\}', (static / name).read_text())
        assert rule and 'margin-bottom: 0;' in rule.group(1), name


def test_tops_icon_sits_in_its_button_in_every_browser():
    """Top's summary is a centred flex row, as Firefox would draw the list-item marker before the icon. Its star drops
    the nudge that the favourite star beside a community's name has.
    """
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / 'app' / 'static'
    for name in ('styles.scss', 'styles.css'):
        css = (static / name).read_text()
        summary = re.search(r'\n\.filter_menu > summary\s*\{([^}]*)\}', css).group(1)
        assert 'display: flex;' in summary and 'align-items: center;' in summary and 'min-height: calc(' in summary
        assert re.search(r'\n\.filter_menu > summary::marker\s*\{\s*content: "";\s*\}', css), name
        star = re.search(r'\n\.filter_nav \.fe-star, \.filter_menu \.fe-star\s*\{([^}]*)\}', css).group(1)
        assert 'top: 0;' in star and 'left: 0;' in star and 'font-size: inherit;' in star, name
