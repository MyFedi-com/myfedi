"""Finding and following hashtags and servers in the modern UI, through the routes: Microblog mode's side column,
Following's hashtag entries, the follow button and its route, the tag page, the hashtags directory, Servers to explore
and the rail.
"""
from unittest.mock import patch

import pytest

from app import db
from app.models import FollowedTag, Tag, User
from tests.discovery_fixtures import fresh_cache  # noqa: F401
from tests.factories import grant_permission, make_instance, make_user
from tests.test_modern_ui import configure
from tests import test_modern_ui_microblog
from tests.test_modern_ui_microblog import HOST, MODERN, signed_in, soup_of
from tests.test_modern_ui_pages import fetch, is_ported

world = test_modern_ui_microblog.world   # Microblog mode's world, as a fixture here

pytestmark = pytest.mark.usefixtures('site', 'fresh_cache')


def tag(name, banned=False):
    """A stored hashtag that no post carries yet."""
    row = Tag(name=name, display_as=name.capitalize(), banned=banned, post_count=0)
    db.session.add(row)
    db.session.commit()
    return row


def follows(user, row):
    """`user` follows the hashtag."""
    db.session.add(FollowedTag(user_id=user.id, tag_id=row.id))
    db.session.commit()


def carrying(post, *rows):
    """Put the hashtags on the post."""
    post.tags.extend(rows)
    db.session.commit()
    return post


@pytest.fixture
def stranger(world):
    """Someone on another server the member does not follow, whose notes trend."""
    return make_user(make_instance('far.example'), 'stranger')


def card(soup, card_id):
    """The side column's card with this id, or None."""
    return soup.find('section', id=card_id)


class TestSideColumn:
    """The cards beside a timeline."""
    def test_a_member_with_nothing_followed_is_told_how(self, app, world):
        _response, soup = fetch(app, '/timeline', world['member'])
        followed = card(soup, 'followed_tags')
        assert 'Follow a hashtag from its page' in followed.get_text()
        assert followed.find('a', string='All hashtags')['href'] == '/tags'
        assert not card(soup, 'trending_tags')

    def test_followed_trending_and_servers_to_explore(self, app, world, stranger):
        knit, art = tag('knit'), tag('art')
        follows(world['member'], knit)
        carrying(world['note'](stranger), knit, art)
        _response, soup = fetch(app, '/timeline', world['member'])
        assert [a.get_text() for a in card(soup, 'followed_tags').find('ul').find_all('a')] == ['#Knit']
        trending = card(soup, 'trending_tags')
        assert [li.find('a').get_text() for li in trending.find('ul').find_all('li')] == ['#Art']   # knit is followed
        form = trending.find('form')
        assert form['action'] == '/tag/art/follow' and form['hx-post'] == '/tag/art/follow'
        assert form.find('button').get_text(' ', strip=True) == 'Follow #Art'
        assert trending.find('a', href='/tags#trending')
        servers = card(soup, 'explore_servers')
        domains = [li.find('a').get_text() for li in servers.find('ul').find_all('li')]
        assert domains == ['remote.example', 'far.example']   # the friend's server first, then the week's
        assert servers.find('form')['action'] == '/community/microblogs@remote.example/subscribe'
        assert servers.find('button').get_text(' ', strip=True) == 'Follow microblogs@remote.example'
        assert servers.find('input', attrs={'name': 'wording'})['value'] == 'follow'
        assert servers.find('a', href='/timeline/servers')

    def test_a_visitor_sees_discovery_without_buttons(self, app, world, stranger):
        carrying(world['note'](stranger), tag('art'))
        _response, soup = fetch(app, '/timeline/local')
        assert not card(soup, 'followed_tags')
        trending = card(soup, 'trending_tags')
        assert trending.find('a', string='#Art') and not trending.find('form')
        assert trending.find('a', href='/auth/login')
        servers = card(soup, 'explore_servers')
        assert servers.find('a', string='far.example') and not servers.find('form')


class TestFollowingEntries:
    """Notes that are in Following because of a hashtag."""
    def test_a_followed_hashtags_note_says_why(self, app, world, stranger):
        world['member'].home_followed_tags = True
        knit = tag('knit')
        follows(world['member'], knit)
        post = carrying(world['note'](stranger), knit)
        _response, soup = fetch(app, '/timeline', world['member'])
        entry = soup.find('article', id=f'note-p{post.id}').find_parent('li')
        context = entry.find('p', class_='m-note-context')
        assert context.get_text(' ', strip=True) == 'From a hashtag you follow: #Knit'
        assert context.find('a')['href'] == '/tag/knit'

    def test_the_setting_names_following(self, app, world):
        _response, soup = fetch(app, '/user/settings', world['member'])
        assert soup.find(string=lambda text: text and 'in my home feed and Following timeline' in text)


class TestFollowRoute:
    """`/tag/<name>/follow` and its siblings: back to the page without scripts, the button with htmx."""
    def test_a_plain_post_follows_and_goes_back(self, app, world):
        knit = tag('knit')
        client, token = signed_in(app, world['member'])
        response = client.post('/tag/knit/follow', data={'csrf_token': token},
                               headers={'Referer': f'http://{HOST}/timeline'})
        assert response.status_code == 302 and response.location.endswith('/timeline')
        assert db.session.get(FollowedTag, (world['member'].id, knit.id))

    def test_an_unsafe_referrer_goes_to_the_tag_page(self, app, world):
        tag('knit')
        client, token = signed_in(app, world['member'])
        response = client.post('/tag/knit/follow', data={'csrf_token': token},
                               headers={'Referer': 'https://evil.example/x'})
        assert response.location.endswith('/tag/knit')

    @pytest.mark.parametrize('action, kind, on, text', [('follow', 'follow', True, 'Unfollow #Knit'),
                                                        ('unfollow', 'follow', False, 'Follow #Knit'),
                                                        ('feature', 'feature', True, 'Remove from my profile #Knit'),
                                                        ('unfeature', 'feature', False, 'Feature on my profile #Knit')])
    def test_htmx_swaps_the_button(self, app, world, action, kind, on, text):
        tag('knit')
        client, token = signed_in(app, world['member'])
        response = client.post(f'/tag/knit/{action}', data={'csrf_token': token}, headers=MODERN)
        assert response.status_code == 200
        form = soup_of(response).find('form')
        assert form.find('button').get_text(' ', strip=True) == text
        assert form['hx-post'] == f"/tag/knit/{('un' if on else '') + kind}"
        assert not form.find(attrs={'role': 'alert'})

    def test_the_limit_refuses_with_htmx_and_without(self, app, world):
        tag('knit')
        client, token = signed_in(app, world['member'])
        with patch('app.shared.featured.MAX_FOLLOWED_TAGS', 0):
            response = client.post('/tag/knit/follow', data={'csrf_token': token}, headers=MODERN)
            form = soup_of(response).find('form')
            assert form.find('button').get_text(' ', strip=True) == 'Follow #Knit'
            assert form.find(attrs={'role': 'alert'})
            response = client.post('/tag/knit/follow', data={'csrf_token': token})
            assert response.status_code == 302
        with client.session_transaction() as session:
            assert any('as many hashtags' in message for _category, message in session.get('_flashes', []))

    def test_htmx_from_a_classic_page_gets_the_redirect(self, app, world):
        tag('knit')
        client, token = signed_in(app, world['member'])
        response = client.post('/tag/knit/follow', data={'csrf_token': token}, headers={'HX-Request': 'true'})
        assert response.status_code == 302

    def test_a_banned_hashtag_is_not_followed(self, app, world):
        tag('knit', banned=True)
        client, token = signed_in(app, world['member'])
        assert client.post('/tag/knit/follow', data={'csrf_token': token}).status_code == 404


class TestTagPage:
    """A hashtag's page: its follow and feature buttons, its sorts, and what a visitor and an admin see."""
    def test_a_member_gets_follow_and_feature_up_front(self, app, world, stranger):
        knit = tag('knit')
        post = carrying(world['note'](stranger), knit)
        response, soup = fetch(app, '/tag/knit', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('h1').get_text() == '#Knit'
        buttons = [b.get_text(' ', strip=True) for b in soup.find('header', class_='m-tag-header').find_all('button')]
        assert buttons == ['Follow #Knit', 'Feature on my profile #Knit']
        assert soup.find('a', href='/user/settings')
        assert soup.find('div', class_='m-feed').find('article', id=f'note-p{post.id}')
        assert [a.get_text() for a in soup.find('nav', class_='m-sorts').find_all('a', class_='m-sort')][-1] == 'Live'
        assert card(soup, 'tag_rss').find('a')['href'].endswith('/tag/knit/feed')
        assert not card(soup, 'tag_moderation')

    def test_following_shows_unfollow(self, app, world):
        follows(world['member'], tag('knit'))
        _response, soup = fetch(app, '/tag/knit', world['member'])
        header = soup.find('header', class_='m-tag-header')
        assert header.find('button').get_text(' ', strip=True) == 'Unfollow #Knit'
        assert not header.find('a', href='/user/settings')

    def test_a_visitor_is_asked_to_log_in(self, app, world):
        tag('knit')
        _response, soup = fetch(app, '/tag/knit')
        header = soup.find('header', class_='m-tag-header')
        assert not header.find('form') and header.find('a', href='/auth/login')
        assert soup.find('p', class_='m-empty')
        assert 'Live' not in [a.get_text() for a in soup.find('nav', class_='m-sorts').find_all('a')]

    def test_an_admin_may_ban_and_a_banned_tag_offers_no_follow(self, app, world):
        grant_permission(world['member'], 'manage blocklists')
        tag('knit', banned=True)
        _response, soup = fetch(app, '/tag/knit', world['member'])
        assert not soup.find('header', class_='m-tag-header').find('form')
        moderation = card(soup, 'tag_moderation')
        assert moderation.find('form')['action'] == '/tag/knit/unban'

    def test_live_and_a_category_filter(self, app, world):
        tag('knit')
        _response, soup = fetch(app, '/tag/knit?sort=live', world['member'])
        assert soup.find(id='live_status') or soup.find('p', class_='m-empty')
        _response, soup = fetch(app, '/tag/knit?category=x&category_id=1', world['member'])
        assert soup.find('p', class_='m-notice').find('a')['href'] == '/tag/knit'


class TestDirectory:
    """The hashtags directory at /tags."""
    def test_followed_trending_and_every_hashtag(self, app, world, stranger):
        knit, art = tag('knit'), tag('art')
        follows(world['member'], knit)
        carrying(world['note'](stranger), knit, art)
        response, soup = fetch(app, '/tags', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        followed = soup.find('h2', id='followed-title').find_parent('section')
        assert followed.find('button').get_text(' ', strip=True) == 'Unfollow #Knit'
        trending = soup.find('section', id='trending')
        assert [li.find('a').get_text() for li in trending.find_all('li')] == ['#Art']
        assert [a.get_text() for a in soup.find('table', class_='m-tag-table').find_all('a')] == ['#Art', '#Knit']

    def test_a_search_shows_only_matches(self, app, world):
        tag('knit'), tag('art')
        _response, soup = fetch(app, '/tags?search=kn', world['member'])
        assert not soup.find('h2', id='followed-title') and not soup.find('section', id='trending')
        assert [a.get_text() for a in soup.find('table').find_all('a')] == ['#Knit']
        _response, soup = fetch(app, '/tags?search=zzz', world['member'])
        assert soup.find('p', class_='m-empty').get_text() == 'No hashtags match zzz.'

    def test_a_visitor_and_a_member_with_none(self, app, world, stranger):
        carrying(world['note'](stranger), tag('art'))
        _response, soup = fetch(app, '/tags')
        assert not soup.find('h2', id='followed-title')
        trending = soup.find('section', id='trending')
        assert not trending.find('form') and trending.find('a', href='/auth/login')
        _response, soup = fetch(app, '/tags', world['member'])
        assert 'You follow no hashtags yet' in soup.find('h2', id='followed-title').find_parent('section').get_text()

    def test_page_two_has_no_trending_and_no_tags_says_so(self, app, world):
        _response, soup = fetch(app, '/tags?page=2', world['member'])
        assert not soup.find('section', id='trending')
        assert soup.find('p', class_='m-empty').get_text() == 'No hashtags yet.'

    def test_a_trustworthy_member_gets_the_banned_list_tab(self, app, world):
        with patch.object(User, 'trustworthy', return_value=True):
            _response, soup = fetch(app, '/tags', world['member'])
        assert soup.find('nav', class_='m-tabs').find('a', href='/tags/banned')

    def test_classic_is_unchanged(self, app, world):
        configure(default_ui='classic')
        tag('knit')
        response, soup = fetch(app, '/tags')
        assert response.status_code == 200 and not soup.find('section', id='trending')
        assert soup.find('table', class_='table')


class TestServersPage:
    """`/timeline/servers`: servers to follow, their buttons and the paging."""
    def test_the_list_with_join_buttons(self, app, world, stranger):
        world['note'](stranger)
        response, soup = fetch(app, '/timeline/servers', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        items = soup.find('ul', class_='m-discover').find_all('li')
        assert [li.find('a').get_text() for li in items] == ['remote.example', 'far.example']
        assert items[0].find('form')['action'] == '/community/microblogs@remote.example/subscribe'
        assert items[0].find('button').get_text(' ', strip=True) == 'Follow microblogs@remote.example'

    def test_paging_and_a_visitor(self, app, world, stranger):
        world['note'](stranger)
        with patch('app.reads.discovery.SERVERS_PAGE', 1):
            _response, soup = fetch(app, '/timeline/servers')
            assert [li.find('a').get_text() for li in soup.find('ul', class_='m-discover').find_all('li')] == ['far.example']
            assert not soup.find('ul', class_='m-discover').find('form') and not soup.find('nav', class_='m-pager')
            _response, soup = fetch(app, '/timeline/servers', world['member'])
            assert soup.find('nav', class_='m-pager').find('a', rel='next nofollow')['href'] == '/timeline/servers?page=2'
            _response, soup = fetch(app, '/timeline/servers?page=2', world['member'])
            assert soup.find('nav', class_='m-pager').find('a')['href'] == '/timeline/servers?page=1'

    def test_none_to_suggest(self, app, world):
        _response, soup = fetch(app, '/timeline/servers?page=0')
        assert soup.find(string='No servers to suggest right now.')

    def test_classic_goes_to_the_timeline(self, app, world):
        configure(default_ui='classic')
        response, _soup = fetch(app, '/timeline/servers')
        assert response.status_code == 302 and response.location.endswith('/timeline')


class TestRail:
    """The rail links to the hashtags directory, and for a member to the five hashtags they followed last."""
    def test_everyone_gets_hashtags_and_a_member_their_newest_five(self, app, world):
        _response, soup = fetch(app, '/timeline/local')
        rail = soup.find('nav', id='m-rail')
        assert rail.find('a', href='/tags').get_text(strip=True) == 'Hashtags'
        assert not rail.find('a', class_='m-nav-tag')
        for number in range(6):
            follows(world['member'], tag(f'tag{number}'))
        _response, soup = fetch(app, '/tag/tag5', world['member'])
        listed = soup.find('nav', id='m-rail').find_all('a', class_='m-nav-tag')
        assert len(listed) == 5
        current = [a for a in listed if a.get('aria-current') == 'page']
        assert [a['href'] for a in current] == ['/tag/tag5']


class TestServerFollowWording:
    """Servers to explore says Follow and Unfollow; a server view's own page keeps Join and Leave. The wording rides
    with the form, so the button htmx swaps in says the same.
    """

    @pytest.fixture(autouse=True)
    def approved(self, site, world):
        """The member is approved, as they must be to subscribe."""
        world['member'].private_key = 'a key'   # approval_required on a closed site
        db.session.commit()

    def post(self, app, world, action, data):
        """Post the server view's subscribe or unsubscribe as a modern page does."""
        client, token = signed_in(app, world['member'])
        return client.post(f'/community/microblogs@remote.example/{action}', data={'csrf_token': token, **data},
                           headers=MODERN)

    @pytest.mark.parametrize('action, text', [('subscribe', 'Unfollow microblogs@remote.example'),
                                              ('unsubscribe', 'Follow microblogs@remote.example')])
    def test_the_swap_keeps_follow_wording(self, app, world, action, text):
        if action == 'unsubscribe':
            self.post(app, world, 'subscribe', {})
        form = soup_of(self.post(app, world, action, {'wording': 'follow'})).find('form')
        assert form.find('button').get_text(' ', strip=True) == text
        assert form.find('input', attrs={'name': 'wording'})['value'] == 'follow'

    @pytest.mark.parametrize('wording', [{}, {'wording': 'nonsense'}])
    def test_otherwise_join_and_leave(self, app, world, wording):
        form = soup_of(self.post(app, world, 'subscribe', wording)).find('form')
        assert form.find('button').get_text(' ', strip=True) == 'Leave microblogs@remote.example'
        assert not form.find('input', attrs={'name': 'wording'})

    def test_the_server_views_own_page_says_join(self, app, world):
        _response, soup = fetch(app, '/c/microblogs@remote.example', world['member'])
        button = soup.find('div', class_='m-front-actions').find('button')
        assert button.get_text(' ', strip=True) == 'Join microblogs@remote.example'
