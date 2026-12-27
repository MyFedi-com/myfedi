"""Finding things in the modern UI: the directories of communities, topics, feeds, servers, linked sites and
hashtags, and the pages under them. Each is a modern page; most are compared with classic's actions, fields and
links."""
from urllib.parse import parse_qs, urlsplit

import pytest

from app import db
from app.models import Domain, Tag, Topic
from tests.conftest import forget_login
from tests.factories import make_admin, make_feed_item, make_instance, make_local_feed, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui_pages import build_world, fetch, is_ported
from tests.test_modern_ui_settings import actions, both, fields, links

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world` with a topic, feed, remote server, linked site and hashtag to find, and a reader and an admin to
    look.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    world = build_world()
    community, post = world['community'], world['post']
    crafts = Topic(name='Crafts', machine_name='crafts', num_communities=1)
    db.session.add(crafts)
    db.session.flush()
    db.session.add(Topic(name='Joinery', machine_name='joinery', parent_id=crafts.id))
    community.topic_id, community.total_subscriptions_count = crafts.id, 1
    feed = make_local_feed('makers', public=True)
    feed.user_id, feed.title = world['member'].id, 'Makers'
    make_feed_item(feed, community)
    domain = Domain(name='benches.example', post_count=1)
    tag, banned = Tag(name='oak', display_as='Oak', post_count=1), Tag(name='spam', display_as='Spam', banned=True)
    db.session.add_all([domain, tag, banned, Domain(name='bad.example', banned=True)])
    db.session.flush()
    post.domain_id = domain.id
    post.tags.append(tag)
    remote = make_instance('far.example', software='lemmy')
    person = make_user(remote, 'faraway')
    reader = make_user(community.instance, 'reader', local=True, with_keys=True)
    reader.verified = True
    admin = make_admin(make_user(community.instance, 'boss', local=True, with_keys=True))
    admin.verified = True
    db.session.commit()
    return {**world, 'topic': crafts, 'feed': feed, 'domain': domain, 'remote': remote, 'person': person,
            'reader': reader, 'admin': admin}


# name -> address, formatted with the world
PAGES = {
    'communities': '/communities', 'topics': '/topics', 'explore': '/explore', 'topic': '/topic/crafts',
    'topic comments': '/topic/crafts?content_type=comments', 'topic post': '/topic/crafts/submit',
    'suggest a topic': '/topics/new', 'topic refused': '/topic/suggestion-denied',
    'feeds': '/feeds', 'feed': '/f/makers', 'new feed': '/feed/new', 'edit feed': '/feed/{feed.id}/edit',
    'copy feed': '/feed/{feed.id}/copy', 'add feed': '/feed/add_remote', 'feed post': '/f/makers/submit',
    'servers': '/instances', 'server': '/instance/far.example', 'server people': '/instance/far.example/people',
    'server posts': '/instance/far.example/posts', 'add people': '/instance/add_people', 'statistics': '/statistics',
    'sites': '/domains', 'site': '/d/{domain.id}', 'banned sites': '/domains/banned', 'banned tags': '/tags/banned',
    'tag cloud': '/tags/cloud', 'topic tags': '/tags/cloud/topic/{topic.id}',
}


def address(world, name):
    """The address of a page in PAGES."""
    return PAGES[name].format(**world)


def lists(links_found):
    """Links but the sorts' and layouts' own (`?…`), which each UI words in its own way, and in-page ones."""
    return {link for link in links_found if not link.startswith(('?', '#'))}


def posting(soup):
    """The addresses the page posts to, without the hidden fields each UI adds to come back."""
    main = soup.find('main', class_='main_pane') or soup.find('main', id='m-main') or soup.find('main')
    found = {urlsplit(f.get('action') or '').path for f in main.find_all('form') if (f.get('method') or '').lower() == 'post'}
    return found | {urlsplit(a.get('data-url') or a['hx-post']).path for a in main.select('a[data-url], a[hx-post]')}


@pytest.mark.parametrize('who', ['reader', 'admin'])
@pytest.mark.parametrize('name', PAGES)
def test_every_page_is_modern(app, world, name, who):
    response, soup = fetch(app, address(world, name), world[who])
    if response.status_code in (302, 404):
        assert who == 'reader' or name in ('edit feed', 'topic refused')
        return
    assert response.status_code == 200 and is_ported(soup), name
    assert len(soup.find_all('h1')) == 1 and soup.h1.get_text(strip=True)
    ids = [tag['id'] for tag in soup.find_all(id=True)]
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]


@pytest.mark.parametrize('name', ['communities', 'topics', 'explore', 'topic', 'feeds', 'feed', 'servers', 'server',
                                  'server people', 'statistics', 'sites', 'site', 'tag cloud'])
def test_a_visitor_has_them_too(app, world, name):
    response, soup = fetch(app, address(world, name))
    assert response.status_code == 200 and is_ported(soup), name


class TestParity:
    """Modern pages have the fields of classic's forms, and post and link to where classic's do."""

    @pytest.mark.parametrize('name', ['new feed', 'copy feed', 'add feed', 'suggest a topic', 'add people'])
    def test_a_form_has_every_field(self, app, world, name):
        world['admin'].reputation = 1000
        db.session.commit()
        classic, modern = both(app, address(world, name), world['admin'])

        def named(soup, scope):
            form = next(f for f in soup.find_all('form', method='post') if f.find(attrs={'name': 'submit'}) and scope(f))
            return {c['name'] for c in form.find_all(['input', 'select', 'textarea', 'button']) if c.get('name')}
        assert named(classic, lambda f: True) == named(modern, lambda f: True)

    def test_the_owner_edits_a_feed_with_every_field(self, app, world):
        response, soup = fetch(app, address(world, 'edit feed'), world['member'])
        assert response.status_code == 200 and is_ported(soup)
        form = soup.find('form', id='new_feed_form')
        assert form['enctype'] == 'multipart/form-data'
        assert {'title', 'url', 'description', 'communities', 'parent_feed_id', 'show_child_posts', 'icon_file',
                'banner_file', 'nsfw', 'nsfl', 'public', 'submit'} <= {c['name'] for c in form.find_all(attrs={'name': True})}

    @pytest.mark.parametrize('name', ['topic', 'feed', 'server', 'server people', 'site', 'banned sites', 'servers', 'sites'])
    @pytest.mark.parametrize('who', ['reader', 'admin'])
    def test_it_posts_where_classic_does(self, app, world, name, who):
        world['reader'].reputation = 1000
        db.session.commit()
        classic, modern = both(app, address(world, name), world[who])
        missing = {a for a in posting(classic) if not a.startswith(('/post/', '/comment/'))} - posting(modern)
        assert not missing

    @pytest.mark.parametrize('name', ['server', 'server people', 'servers', 'sites', 'site'])
    def test_it_links_where_classic_does(self, app, world, name):
        classic, modern = both(app, address(world, name), world['admin'])
        gone = {a for a in lists(links(classic)) if not a.startswith(('/post/', '/u/', '/c/', '/community/', '/instances?'))}
        assert gone <= lists(links(modern)) | {a['href'] for a in modern.find_all('a', href=True)}


class TestCommunities:
    """The directory of communities: filters, sorting, joining."""
    def test_every_filter_is_there(self, app, world):
        pages = both(app, '/communities', world['reader'])
        classic, modern = ({c['name'] for c in soup.find('form', id='searchCommunities').find_all(['input', 'select'])}
                           for soup in pages)
        assert classic == modern and {'search', 'subscribe_select', 'topic_id', 'feed_id', 'instance', 'platform', 'faves'} <= modern

    def test_a_heading_sorts_and_the_second_press_turns_it_round(self, app, world):
        _response, soup = fetch(app, '/communities?sort_by=post_count desc', world['reader'])
        buttons = {b['value'] for b in soup.select('button[name=sort_by]')}
        assert buttons == {'title desc', 'active_weekly desc', 'post_count asc', 'post_reply_count desc',
                           'last_active desc', 'created_at desc'}
        assert soup.find('th', attrs={'aria-sort': 'descending'}).button['value'] == 'post_count asc'
        assert all(b['form'] == 'searchCommunities' for b in soup.select('button[name=sort_by]'))

    def test_joining_and_leaving(self, app, world):
        def button(who):
            _response, soup = fetch(app, '/communities', world[who])
            row = soup.find('a', href='/c/woodworking').find_parent('tr')
            return urlsplit(row.find('form')['action']).path
        assert button('member') == '/community/woodworking/unsubscribe'
        assert button('reader') == '/community/woodworking/subscribe'

    def test_a_narrowed_search_keeps_its_filters_in_sight(self, app, world):
        _response, soup = fetch(app, f"/communities?topic_id={world['topic'].id}", world['reader'])
        assert soup.find('details', class_='m-more-options').has_attr('open')
        assert soup.find('select', id='topic_id').find('option', selected=True)['value'] == str(world['topic'].id)

    def test_nothing_found_says_so(self, app, world):
        _response, soup = fetch(app, '/communities?search=zzz', world['reader'])
        assert soup.find(class_='m-empty').get_text(strip=True) == 'No communities match your search.'


class TestTopicsAndFeeds:
    """The pages of a topic and of a feed."""
    def test_a_topic_shows_its_posts_and_where_it_sits(self, app, world):
        _response, soup = fetch(app, '/topic/crafts', world['reader'])
        assert soup.find('article', id=f"post_{world['post'].id}")
        assert soup.find('a', href='/topic/crafts/joinery')
        assert soup.find(id='topic_communities').find('a', href='/c/woodworking')
        week = soup.find('nav', attrs={'aria-label': 'Sort posts by'}).find('a', string='Week')
        assert parse_qs(urlsplit(week['href']).query)['sort'] == ['top_1w']

    @pytest.mark.parametrize('kind', ['topic', 'feed'])
    def test_notifications_toggle_with_and_without_scripts(self, app, world, kind):
        forget_login()
        client = app.test_client()
        login(client, world['reader'])
        token = csrf(app, client)
        forget_login()
        url = f'/{kind}/{world[kind].id}/notification'
        plain = client.post(url, data={'csrf_token': token, 'back': '1'})
        assert plain.status_code == 302
        forget_login()
        swapped = client.post(url, data={'csrf_token': token, 'back': '1'}, headers={'HX-Request': 'true', 'X-PF-UI': 'modern'})
        assert swapped.status_code == 200 and 'aria-pressed="false"' in swapped.get_data(as_text=True)

    def test_subscribing_to_a_feed(self, app, world):
        _response, soup = fetch(app, '/f/makers', world['reader'])
        assert soup.find('form', action='/feed/makers/subscribe') and not soup.find('a', string='Edit Feed')
        _response, soup = fetch(app, '/f/makers', world['member'])
        assert soup.find('a', string='Edit Feed') and not soup.find('form', action='/feed/makers/subscribe')

    def test_picking_where_to_post(self, app, world):
        for path in ('/topic/crafts/submit', '/f/makers/submit'):
            _response, soup = fetch(app, path, world['reader'])
            assert soup.find('main').find('a', href='/community/woodworking/submit'), path


class TestServersAndSites:
    """The directories of servers and linked sites, and what may be done to one."""
    def test_blocking_a_server_asks_first_and_comes_back(self, app, world):
        _response, soup = fetch(app, '/instance/far.example', world['reader'])
        form = soup.find('details', class_='m-confirm').form
        assert form['action'].startswith(f"/instance/{world['remote'].id}/block?redirect=")

    def test_following_someone_on_a_server(self, app, world):
        _response, soup = fetch(app, '/instance/far.example/people', world['reader'])
        action = soup.find('li', class_='m-person').form['action']
        assert 'follow' in action and 'return_to=' in action and 'http' not in action

    def test_a_filtered_search_of_servers_keeps_its_filters(self, app, world):
        _response, soup = fetch(app, '/instances?filters=online', world['reader'])
        assert soup.find('main').find('input', attrs={'name': 'filters', 'type': 'hidden'})['value'] == 'online'

    def test_only_an_admin_bans_a_site(self, app, world):
        ban = f"/d/{world['domain'].id}/ban"
        _response, soup = fetch(app, address(world, 'site'), world['reader'])
        assert ban not in posting(soup)
        _response, soup = fetch(app, address(world, 'site'), world['admin'])
        assert soup.find('form', action=ban).find_parent('details', class_='m-confirm')


class TestHashtags:
    """The hashtag cloud of a topic, whose links keep to that topic."""
    def test_a_cloud_links_each_tag_within_its_topic(self, app, world):
        _response, soup = fetch(app, address(world, 'topic tags'), world['reader'])
        link = soup.find(class_='m-tag-cloud-sized').find('a', string='#oak')
        assert parse_qs(urlsplit(link['href']).query) == {'category': ['topic'], 'category_id': [str(world['topic'].id)]}
