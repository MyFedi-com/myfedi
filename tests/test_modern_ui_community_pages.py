"""Running a community, and a post's own pages, in the modern UI: each offers every action, field and link classic's does.
Actions a slip should not do ask first, and every one of them is a plain form."""
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from flask import g

from app import db
from app.clock import utcnow
from app.community import routes as community_routes
from app.models import CommunityWikiPage, CommunityWikiPageRevision, Emoji, ModLog, Report, RssFeed, ThreadMute
from tests.conftest import forget_login
from tests.factories import (make_admin, make_community, make_community_ban, make_community_member, make_file, make_instance,
                             make_community_flair, make_post, make_post_reply, make_post_reply_vote, make_post_vote, make_user)
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui_pages import build_world, fetch, is_ported
from tests.test_modern_ui_settings import both

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world` with people in every role (owner, moderator, banned, admin), and one of everything a community's
    moderation pages list.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    monkeypatch.setitem(app.config, 'RSS_FEEDS', True)
    world = build_world()
    community, member, post = world['community'], world['member'], world['post']
    local = community.instance
    people = {name: make_user(local, name, local=True, with_keys=True) for name in ('owner', 'helper', 'rowdy', 'boss')}
    for person in people.values():
        person.verified = True
    db.session.flush()
    make_admin(people['boss'])
    make_community_member(people['owner'], community, is_moderator=True).is_owner = True
    make_community_member(people['helper'], community, is_moderator=True)
    community.user_id = people['owner'].id
    make_community_ban(people['rowdy'], community, banned_by=people['owner'])
    community.icon_id, community.image_id = make_file('icon.png').id, make_file('banner.png').id
    reply = make_post_reply(post, member, 'SAND IT FIRST')
    make_post_vote(people['helper'], post, 1.0)
    make_post_reply_vote(people['helper'], reply, -1.0)
    flair = make_community_flair(community, 'Finished')
    wiki = CommunityWikiPage(community_id=community.id, slug='glue', title='Glue', body='x', body_html='<p>HIDE GLUE</p>')
    db.session.add(wiki)
    db.session.flush()
    revisions = [CommunityWikiPageRevision(wiki_page_id=wiki.id, community_id=community.id, user_id=people['owner'].id,
                                           title=f'Glue {n}', body='x', body_html=f'<p>VERSION {n}</p>') for n in (1, 2)]
    feed = RssFeed(community_id=community.id, title='Benches daily', url='https://news.example/rss', check_frequency=60)
    report = Report(reasons='Spam', description='SOLD ME A BENCH', type=1, reporter_id=member.id, suspect_post_id=post.id,
                    suspect_community_id=community.id, in_community_id=community.id, source_instance_id=local.id)
    far = make_instance('far.example', software='lemmy')
    away = make_community('carving', host='far.example')
    away.ap_id, away.instance_id = 'carving@far.example', far.id
    community.invitations = 0
    for person in people.values():
        person.created = utcnow() - timedelta(days=90)
    make_community_member(member, away)
    make_community_member(people['owner'], away)
    db.session.add_all([*revisions, feed, report,
                        ModLog(user_id=people['owner'].id, community_id=community.id, type='mod', action='delete_post',
                               reason='OFF TOPIC', link='post/1', link_text='A POST', public=True)])
    db.session.commit()
    return {**world, **people, 'reply': reply, 'flair': flair, 'wiki': wiki, 'old': revisions[0], 'rss': feed,
            'report': report, 'far': far, 'away': away}


# name -> (who, address, formatted with the world)
MODERATION = {
    'settings': '/community/{community.id}/edit', 'reports': '/community/woodworking/moderate',
    'moderators': '/community/community/{community.id}/moderators',
    'subscribers': '/community/woodworking/moderate/subscribers', 'comments': '/community/woodworking/moderate/comments',
    'wiki': '/community/woodworking/moderate/wiki', 'feeds': '/community/woodworking/rss_feeds',
    'flair': '/community/woodworking/moderate/flair', 'log': '/community/woodworking/moderate/modlog',
    'revisions': '/community/woodworking/moderate/wiki/{wiki.id}/revisions',
}
PAGES = {
    **{name: ('owner', path) for name, path in MODERATION.items()},
    'no feeds': ('boss', '/community/woodworking/rss_feeds'),
    'escalate': ('owner', '/community/community/{community.id}/moderate_report/{report.id}/escalate'),
    'resolve': ('owner', '/community/community/{community.id}/moderate_report/{report.id}/resolve'),
    'find a moderator': ('owner', '/community/community/{community.id}/moderators/find'),
    'ban': ('owner', '/community/community/{community.id}/{member.id}/ban_user_community'),
    'delete': ('owner', '/community/community/{community.id}/delete'),
    'new feed': ('owner', '/community/community/{community.id}/feed/new'),
    'edit feed': ('owner', '/community/community/{community.id}/feed/{rss.id}'),
    'delete feed': ('owner', '/community/community/{community.id}/feed/{rss.id}/delete'),
    'edit flair': ('owner', '/community/community/{community.id}/flair/{flair.id}'),
    'new wiki page': ('owner', '/community/woodworking/moderate/wiki/add'),
    'edit wiki page': ('owner', '/community/woodworking/moderate/wiki/{wiki.id}/edit'),
    'wiki page': ('owner', '/community/woodworking/wiki/glue'),
    'old wiki page': ('owner', '/community/woodworking/wiki/glue/{old.id}'),
    'new community': ('boss', '/community/add_local'), 'add a community': ('member', '/community/add_remote'),
    'invite': ('owner', '/community/woodworking/invite'), 'membership': ('member', '/community/{community.id}/membership'),
    'report a community': ('member', '/community/community/{community.id}/report'),
    'move here': ('member', '/community/carving@far.example/move'), 'fetch a post': ('member', '/retrieve_remote_post'),
    'report a post': ('helper', '/post/{post.id}/report'), 'report a comment': ('helper', '/post/{post.id}/comment/{reply.id}/report'),
    'move a post': ('member', '/post/{post.id}/move'), 'cross-post': ('helper', '/post/{post.id}/cross-post'),
    'changed my mind': ('member', '/post/{post.id}/mea_culpa'), 'edit a comment': ('member', '/post/{post.id}/comment/{reply.id}/edit'),
    'embed': (None, '/post/{post.id}/embed_code'), 'post votes': ('boss', '/post/{post.id}/voting_activity'),
    'comment votes': ('boss', '/comment/{reply.id}/voting_activity'),
    'react': ('helper', '/comment/{reply.id}/upvote/default/emoji'),
}


def body(soup):
    """The page's own content, whichever UI drew it."""
    return soup.find('main', class_='main_pane') or soup.find('main', id='m-main') or soup.find(id='outer_container')


def posting(soup):
    """The paths the page posts to, by a form or by htmx."""
    main = body(soup)
    found = {urlsplit(f.get('action') or '').path for f in main.find_all('form') if (f.get('method') or '').lower() == 'post'}
    found |= {urlsplit(a.get('data-url') or a['hx-post']).path for a in main.select('a[data-url], a[hx-post]')}
    return found - {'/post_preview'}


def named(soup):
    """The names of the page's fields, without those only one UI needs."""
    return {c['name'] for c in body(soup).find_all(['input', 'select', 'textarea'])
            if c.get('name') and c.get('type') != 'submit'} - {'csrf_token', 'back', 'select_all', 'theme', 'local_remote'}   # a theme is the Appearance page's; the last does nothing


def going(soup):
    """Where the page's own links go, without menus, breadcrumbs and links that act through htmx."""
    main = body(soup)
    menus = main.find_all('aside') + main.find_all(class_='breadcrumb') + main.find_all(class_='post_reply')
    return {a['href'] for a in main.find_all('a', href=True)
            if not a['href'].startswith(('#', 'https://codeberg.org/', 'icon.png', 'banner.png')) and not a.has_attr('hx-post') and not any(a in menu.descendants for menu in menus)}


def address(world, name):
    """(user or None, address) of a page in PAGES."""
    who, path = PAGES[name]
    return world.get(who), path.format(**world)


@pytest.mark.parametrize('name', PAGES)
def test_every_page_is_modern(app, world, name):
    user, path = address(world, name)
    response, soup = fetch(app, path, user)
    assert response.status_code == 200 and is_ported(soup)
    main = soup.find('main', id='m-main')
    assert len(main.find_all('h1')) == 1 and main.h1.get_text(strip=True)
    ids = [tag['id'] for tag in soup.find_all(id=True)]
    assert len(ids) == len(set(ids))
    assert not main.select('[onclick], [data-bs-toggle], form form')


@pytest.mark.parametrize('name', PAGES)
def test_nothing_classic_offers_is_missing(app, world, name):
    user, path = address(world, name)
    classic, modern = both(app, path, user)
    assert posting(classic) <= posting(modern) | {path, ''}
    assert named(classic) <= named(modern) | {'emoji'}
    assert going(classic) <= going(modern)


@pytest.mark.parametrize('name', MODERATION)
def test_every_moderation_page_has_the_same_tabs(app, world, name):
    user, path = address(world, name)
    tabs = fetch(app, path, user)[1].find('nav', class_='m-tabs')
    assert [tab.get_text() for tab in tabs.find_all('a')] == \
        ['Settings', 'Reports', 'Moderators', 'Subscribers', 'Comments', 'Wiki', 'RSS feeds', 'Flair', 'Mod log']
    assert len(tabs.find_all(attrs={'aria-current': 'page'})) == 1


def test_a_moderator_who_is_not_an_owner_has_no_settings_tab(app, world):
    tabs = fetch(app, '/community/woodworking/moderate', world['helper'])[1].find('nav', class_='m-tabs')
    assert tabs.a.get_text() == 'Reports'


def press(app, user, url, **data):
    """Post as `user` with a valid token, coming from the page /here."""
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)   # an earlier page's, whose session is not this client's
    token = csrf(app, client)
    forget_login()
    return client.post(url, data={'csrf_token': token, **data}, headers={'Referer': f"http://{app.config['SERVER_NAME']}/here"})


@pytest.mark.parametrize('name', ['moderators', 'flair', 'wiki', 'revisions', 'reports', 'subscribers', 'settings'])
def test_what_cannot_be_undone_by_a_slip_asks_first(app, world, name):
    """Every button on a moderation page that ends something is in a disclosure with its question."""
    user, path = address(world, name)
    main = fetch(app, path, user)[1].find('main', id='m-main')
    dangerous = main.find_all('button', class_='m-button-danger')
    assert dangerous and all(button.find_parent('details', class_='m-confirm') for button in dangerous)


@pytest.mark.parametrize('what, column', [('remove_icon', 'icon_id'), ('remove_header', 'image_id')])
def test_removing_a_picture_comes_back_without_scripts(app, world, what, column):
    response = press(app, world['owner'], f"/community/community/{world['community'].id}/{what}", back=1)
    assert response.status_code == 302 and response.location.endswith('/here')
    db.session.refresh(world['community'])
    assert getattr(world['community'], column) is None


def test_subscribers_are_sorted_from_their_headings(app, world):
    soup = fetch(app, '/community/woodworking/moderate/subscribers?sort_by=joined+ASC', world['owner'])[1]
    heading = soup.find('th', attrs={'aria-sort': 'ascending'})
    assert heading.button['value'] == 'joined DESC'


def test_reports_that_match_nothing_can_be_cleared(app, world):
    soup = fetch(app, '/community/woodworking/moderate?search=zebra', world['owner'])[1]
    assert soup.find(class_='m-empty').a['href'].endswith('/moderate') and soup.find('input', id='report_search')['value'] == 'zebra'


def test_people_found_can_be_made_moderators(app, world, monkeypatch):
    real = community_routes.render_template
    monkeypatch.setattr(community_routes, 'render_template', lambda name, **given: real(name, **{
        **given, 'potential_moderators': [world['member'], world['helper']]}))
    soup = fetch(app, f"/community/community/{world['community'].id}/moderators/find", world['owner'])[1]
    found = soup.find(id='found_people')
    assert [f['action'].rsplit('/', 1)[1] for f in found.find_all('form')] == [str(world['member'].id)]


@pytest.mark.parametrize('subscribed, way', [(True, 'unsubscribe'), (False, 'subscribe')])
def test_a_community_found_elsewhere_is_joined_from_there(app, world, monkeypatch, subscribed, way):
    real = community_routes.render_template
    monkeypatch.setattr(community_routes, 'render_template', lambda name, **given: real(name, **{
        **given, 'new_community': world['away'], 'subscribed': subscribed}))
    soup = fetch(app, '/community/add_remote', world['member'])[1]
    assert soup.find(id='found_community').form['action'].endswith(f'/{way}')


@pytest.mark.parametrize('modern', [True, False])
def test_a_link_shared_before_is_said_to_be(app, world, monkeypatch, modern):
    post = world['post']
    post.url = 'https://news.example/a'
    db.session.commit()
    monkeypatch.setattr(community_routes, 'retrieve_metadata_of_url', lambda url: ('A "bench"', 'Of oak', None))
    headers = {'HX-Request': 'true', **({'X-PF-UI': 'modern'} if modern else {})}
    response, soup = fetch(app, '/community/check_url_already_posted?link_url=https://news.example/a', world['member'], headers=headers)
    assert response.status_code == 200 and 'THE BENCH' in soup.get_text()
    if modern:
        assert soup.find(attrs={'data-link-title': 'A "bench"'})['data-link-image'] == ''
    else:
        assert soup.find(id='retrieved_title')['value'] == 'A "bench"'


def test_the_form_for_a_link_has_the_place_for_it(app, world):
    soup = fetch(app, '/community/woodworking/submit/link', world['member'])[1]
    assert soup.find(id='link_url')['hx-target'] == '#urlUsed' and soup.find(id='urlUsed')
    assert soup.find('script', src=lambda src: src and 'link_details.js' in src)


def test_a_thread_is_muted_from_the_posts_menu(app, world):
    post, member = world['post'], world['member']
    path = f'/post/{post.id}/options_menu'
    form = fetch(app, path, member)[1].find('form', action=f'/post/{post.id}/mute')
    assert form.button.get_text() == 'Mute thread'
    assert press(app, member, form['action']).status_code == 302
    assert ThreadMute.muted(member.id, post.id)
    assert fetch(app, path, member)[1].find('form', action=f'/post/{post.id}/mute').button.get_text() == 'Unmute thread'


@pytest.mark.parametrize('headers, modern', [({'X-PF-UI': 'modern'}, True), ({'Sec-Fetch-Dest': 'empty'}, False)])
def test_live_posts_look_like_the_page_they_join(app, world, headers, modern):
    response, soup = fetch(app, '/home/live_posts/all?after=0', world['helper'], headers=headers)
    assert response.status_code == 200 and 'THE BENCH' in soup.get_text()
    assert bool(soup.find(class_='m-post')) == modern and bool(soup.find(class_='post_teaser')) == (not modern)


def test_votes_are_told_apart_and_empty_accounts_marked(app, world):
    soup = fetch(app, f"/post/{world['post'].id}/voting_activity", world['boss'])[1]
    assert soup.find(id='upvoters').find('a', href='/u/helper/voting_patterns')
    assert 'Only votes' in soup.find(id='upvoters').get_text() and soup.find(id='downvoters').find(class_='m-empty')


def test_an_emoji_is_a_button_of_its_own(app, world):
    db.session.add(Emoji(token=':oak:', url='https://test.piefed.local/oak.png', aliases='oak',  # noqa: S106 -- an emoji's name
                         instance_id=world['community'].instance_id))
    db.session.commit()
    soup = fetch(app, f"/comment/{world['reply'].id}/upvote/default/emoji", world['helper'])[1]
    assert soup.find('button', attrs={'name': 'emoji', 'value': ':oak:'})


def test_only_the_posts_ticked_are_deleted(app, world):
    post, hidden = world['post'], make_post(world['community'], world['member'], 'https://test.piefed.local/post/2', title='SECRET')
    hidden.visibility = 'followers'
    db.session.commit()
    with patch('app.post.routes.posts_with_blocked_images', return_value=[post.id, hidden.id]):
        soup = fetch(app, f'/post/{post.id}/block_image_purge_posts', world['boss'])[1]
    assert is_ported(soup)
    boxes = soup.find_all('input', attrs={'name': 'post_ids'})
    assert {box['value'] for box in boxes} == {str(post.id), str(hidden.id)}
    assert all(box['form'] == 'purge_posts' for box in boxes)
    assert 'SECRET' not in soup.get_text()
