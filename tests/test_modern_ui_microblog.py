"""Microblog mode's pages, through their routes: modes and the mode pill, the timelines and their entries, the composer,
boosts, likes, conversations, profiles, filters and translation.
"""
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from flask import g

from app import db, ui
from app.activitypub.util import find_microblogging_community
from app.constants import VISIBILITY_FOLLOWERS
from app.models import Post, PostBoost, utcnow
from tests.conftest import forget_login
from tests.factories import make_community_member, make_follow, make_instance, make_post, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'
MODERN = {'HX-Request': 'true', 'X-PF-UI': 'modern'}


@pytest.fixture
def world(app, db_session):
    """`build_world` with the microblogs community, a remote friend the member follows, and `note(author, minutes_ago,
    **columns)` to post one.
    """
    world = build_world()
    world['member'].microblogs_private = False
    microblogs = find_microblogging_community()
    remote = make_instance('remote.example', software='mastodon')
    friend = make_user(remote, 'friend')
    make_follow(world['member'], friend)
    make_community_member(world['member'], microblogs)
    db.session.commit()
    counter = iter(range(100, 1000))

    def note(author, minutes_ago=1, **columns):
        post = make_post(microblogs, author, f'https://{author.ap_domain or HOST}/p/{next(counter)}', title='',
                         microblog=True)
        post.body_html = f'<p>note {post.id}</p>'
        post.posted_at = utcnow() - timedelta(minutes=minutes_ago)
        for name, value in columns.items():
            setattr(post, name, value)
        db.session.commit()
        return post

    world.update(microblogs=microblogs, friend=friend, note=note)
    return world


def signed_in(app, user):
    """A client for `user` and its CSRF token."""
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)
    return client, csrf(app, client)


def soup_of(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestModes:
    """Which mode a page is in, and how the last one is remembered."""
    @pytest.mark.parametrize('path, mode', [('/timeline', 'microblog'), ('/timeline/local', 'microblog'),
                                            ('/c/microblogs', 'microblog'), ('/c/microblogs@remote.example', 'microblog'),
                                            ('/c/microblogs/x', 'microblog'), ('/c/woodworking', 'community'),
                                            ('/', 'community'), ('/home/new', 'community'), ('/timelines', 'community')])
    def test_a_surface_is_its_mode(self, app, path, mode):
        with app.test_request_context(path):
            assert ui.current_mode() == mode

    @pytest.mark.parametrize('cookie, mode', [('microblog', 'microblog'), ('community', 'community'),
                                              ('tube', 'tube'), ('video', 'community'), ('<x>', 'community'), (None, 'community')])
    def test_elsewhere_it_is_a_members_last_mode(self, app, world, cookie, mode):
        from flask_login import login_user
        headers = {'Cookie': f'{ui.MODE_COOKIE}={cookie}'} if cookie else {}
        with app.test_request_context('/u/someone', headers=headers):
            assert ui.current_mode() == 'community'   # a visitor's page never depends on the cookie
        with app.test_request_context('/u/someone', headers=headers):
            login_user(world['member'])
            assert ui.current_mode() == mode

    def test_a_page_can_claim_its_mode(self, app):
        with app.test_request_context('/post/1'):
            assert ui.claim_mode('microblog') == '' and ui.current_mode() == 'microblog'
        with app.test_request_context('/post/1'):
            ui.claim_mode('nonsense')
            assert ui.current_mode() == 'community'
        assert ui.claim_mode('microblog') == '' and ui.current_mode() == 'community'

    def test_a_surface_remembers_its_mode_once(self, app, world):
        client, _token = signed_in(app, world['member'])
        response = client.get('/timeline/local')
        assert f'{ui.MODE_COOKIE}=microblog' in response.headers.get('Set-Cookie', '')
        assert 'HttpOnly' in response.headers['Set-Cookie'] and 'SameSite=Lax' in response.headers['Set-Cookie']
        again = client.get('/timeline/local')
        assert ui.MODE_COOKIE + '=' not in (again.headers.get('Set-Cookie') or '')
        profile = soup_of(client.get(f"/u/{world['member'].link()}"))
        assert profile.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Microblog'
        assert client.get('/').headers.get('Set-Cookie', '').startswith(f'{ui.MODE_COOKIE}=community')

    def test_a_page_belonging_to_no_mode_sets_nothing(self, app, world):
        client, _token = signed_in(app, world['member'])
        assert ui.MODE_COOKIE + '=' not in (client.get(f"/u/{world['member'].link()}").headers.get('Set-Cookie') or '')

    def test_the_pill_and_rail_in_microblog_mode(self, app, world):
        _response, soup = fetch(app, '/timeline/local', world['member'])
        modes = soup.find('nav', class_='m-modes')
        assert modes.find('a', string='Microblog')['href'] == '/timeline'
        assert modes.find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Microblog'
        rail = soup.find('nav', class_='m-rail')
        assert rail.find('a', class_='m-nav-write')['href'] == '/timeline/write'
        assert rail.find('a', class_='m-nav')['href'] == '/timeline'
        assert soup.find(class_='m-app')['data-mode'] == 'microblog'
        assert 'm-page-timeline' in soup.find(id='m-timeline').find_parent(class_='m-page')['class']
        _response, soup = fetch(app, '/', world['member'])
        assert soup.find('nav', class_='m-rail').find('a', class_='m-nav-write').get_text(strip=True) == 'Create post'
        assert soup.find(class_='m-app')['data-mode'] == 'community'
        assert 'm-page-feed' in soup.find(class_='m-feed').find_parent(class_='m-page')['class']


class TestTimelines:
    """The three tabs (Following, This server, Federated): order, paging, the divider and the side lists."""
    def test_a_visitor_asking_for_following_gets_this_server(self, app, world):
        forget_login()
        response = app.test_client().get('/timeline')
        assert response.status_code == 302 and response.headers['Location'].endswith('/timeline/local')

    @pytest.mark.parametrize('path, classic', [('/timeline', '/home/subscribed'), ('/timeline/local', '/c/microblogs'),
                                               ('/timeline/federated', '/c/microblogs'), ('/timeline/write', '/add_post')])
    def test_a_classic_viewer_goes_to_the_classic_page(self, app, world, path, classic):
        configure(default_ui='classic')
        client, _token = signed_in(app, world['member'])
        response = client.get(path)
        assert response.status_code == 302 and response.headers['Location'].endswith(classic)

    @pytest.mark.parametrize('path, classic', [('/timeline', '/home/subscribed'), ('/timeline/local', '/c/microblogs'),
                                               ('/timeline/federated', '/c/microblogs'), ('/timeline/write', '/add_post'),
                                               ('/timeline/servers', '/timeline')])
    @pytest.mark.parametrize('headers', [{'HX-Request': 'true'}, {'Sec-Fetch-Dest': 'empty'}])
    def test_a_script_not_on_a_modern_page_goes_to_the_classic_page(self, app, world, path, classic, headers):
        client, _token = signed_in(app, world['member'])
        response = client.get(path, headers=headers)
        assert response.status_code == 302 and response.headers['Location'].endswith(classic)

    def test_following_shows_the_people_followed_and_the_composer(self, app, world):
        mine = world['note'](world['member'], 2)
        theirs = world['note'](world['friend'], 5)
        response, soup = fetch(app, '/timeline', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        tabs = soup.find('nav', class_='m-tabs')
        assert [a.get_text() for a in tabs.find_all('a')] == ['Following', 'This server', 'Federated']
        assert tabs.find(attrs={'aria-current': 'page'}).get_text() == 'Following'
        notes = [article['id'] for article in soup.find('ol', id='m-timeline').find_all('article', class_='m-note')]
        assert notes == [f'note-p{mine.id}', f'note-p{theirs.id}']
        composer = soup.find('form', id='m-composer')
        assert composer['action'] == '/timeline/post' and composer.find('textarea', attrs={'data-count': True})
        assert soup.find('script', src=lambda v: v and 'compose_count.js' in v)
        assert soup.find(class_='m-timeline-end')
        box = soup.find('details', id='m-composer-box')   # folds away; open on a plain timeline
        assert box.has_attr('open')
        # the toggle names what a click does in each state (CSS shows one of the two)
        summary = box.find('summary')
        assert summary.find('span', class_='m-when-closed').get_text() == 'Show the post box'
        assert summary.find('span', class_='m-when-open').get_text() == 'Hide the post box'
        assert box.find('form', id='m-composer')
        assert soup.find('script', src=lambda v: v and 'composer_box.js' in v)

    @pytest.mark.parametrize('path', ['/timeline', '/timeline/local', '/timeline/federated'])
    def test_a_hidden_post_box_stays_hidden_on_every_tab(self, app, world, path):
        # The tabs are whole pages: the member's last choice (composer_box.js's cookie) holds across them
        client, _token = signed_in(app, world['member'])
        client.set_cookie('m_composer_box', 'closed', domain=HOST)
        box = soup_of(client.get(path)).find('details', id='m-composer-box')
        assert not box.has_attr('open') and box.find('form', id='m-composer')

    @pytest.mark.parametrize('choice', ['open', 'sideways', ''])
    def test_a_shown_or_unknown_choice_shows_the_box(self, app, world, choice):
        client, _token = signed_in(app, world['member'])
        client.set_cookie('m_composer_box', choice, domain=HOST)
        assert soup_of(client.get('/timeline/local')).find('details', id='m-composer-box').has_attr('open')

    def test_caught_up_marks_what_was_seen_last_time(self, app, world):
        world['note'](world['friend'], 30)
        client, _token = signed_in(app, world['member'])
        assert not soup_of(client.get('/timeline')).find(class_='m-caught-up')
        world['note'](world['friend'], 0)
        soup = soup_of(client.get('/timeline'))
        items = soup.find('ol', id='m-timeline').find_all('li', recursive=False)
        assert 'm-caught-up' in items[1]['class'] and "You're caught up" in items[1].get_text()

    def test_caught_up_says_since_the_last_visit_not_this_one(self, app, world):
        """The divider must be read before `timeline_seen_at` is set to now, or it marks everything as seen the moment
        the page is made.
        """
        world['note'](world['friend'], 30)
        client, _token = signed_in(app, world['member'])
        client.get('/timeline')
        db.session.refresh(world['member'])
        first_visit = world['member'].timeline_seen_at
        world['note'](world['friend'], 0)
        divider = soup_of(client.get('/timeline')).find('li', class_='m-caught-up')
        assert divider.find('time')['datetime'] == first_visit.isoformat()
        db.session.refresh(world['member'])
        assert world['member'].timeline_seen_at > first_visit

    def test_older_posts_are_a_link_and_a_fragment(self, app, world):
        for minutes in range(25):
            world['note'](world['friend'], minutes + 1)
        client, _token = signed_in(app, world['member'])
        soup = soup_of(client.get('/timeline/federated'))
        more = soup.find('li', class_='m-timeline-more').find('a')
        assert more['href'].startswith('/timeline/federated?before=') and more['hx-target'] == 'closest li'
        fragment = soup_of(client.get(more['href'], headers=MODERN))
        assert not fragment.find('html') and len(fragment.find_all('article', class_='m-note')) == 5
        assert fragment.find('li', class_='m-timeline-end')

    def test_a_bad_cursor_is_the_newest_page(self, app, world):
        world['note'](world['friend'])
        _response, soup = fetch(app, '/timeline/federated?before=../etc', world['member'])
        assert soup.find('article', class_='m-note')

    def test_an_empty_following_points_at_this_server(self, app, world):
        _response, soup = fetch(app, '/timeline', world['member'])
        assert soup.find('li', class_='m-timeline-end').find('a')['href'] == '/timeline/local'

    def test_a_visitor_reads_this_server_without_a_composer(self, app, world):
        world['note'](world['member'])
        response, soup = fetch(app, '/timeline/local')
        assert response.status_code == 200 and soup.find('article', class_='m-note')
        assert not soup.find('form', id='m-composer') and not soup.find('details', id='m-composer-box')
        assert [a.get_text() for a in soup.find('nav', class_='m-tabs').find_all('a')] == ['This server', 'Federated']
        assert not soup.find('form', class_='m-like')

    def test_the_side_lists_quiet_friends_and_joined_servers(self, app, world):
        from app.community.live import join_server_view
        world['note'](world['friend'], 60 * 24 * 3)
        join_server_view(world['member'].id, world['friend'].instance)
        _response, soup = fetch(app, '/timeline', world['member'])
        assert soup.find('section', id='quiet_friends').find('a', class_='m-name-link')
        assert soup.find('section', id='server_views').find('a')['href'] == '/c/microblogs@remote.example'


class TestEntries:
    """What one entry of a timeline is made of."""
    def test_a_boosted_discussion_and_a_folded_conversation(self, app, world):
        group_post = make_post(world['community'], world['member'], f'https://{HOST}/p/9', title='A DISCUSSION')
        db.session.add(PostBoost(user_id=world['friend'].id, post_id=group_post.id))
        root = world['note'](world['member'], 60)
        reply = __import__('tests.factories', fromlist=['make_post_reply']).make_post_reply(root, world['friend'], 'hi')
        reply.body_html = '<p>hi</p>'
        db.session.commit()
        _response, soup = fetch(app, '/timeline', world['member'])
        entries = soup.find('ol', id='m-timeline').find_all('li', class_='m-timeline-entry')
        texts = [entry.find(class_='m-note-context').get_text(' ', strip=True) if entry.find(class_='m-note-context') else ''
                 for entry in entries]
        assert any(t.startswith('friend boosted a discussion from') for t in texts)
        discussion = soup.find('article', class_='m-note-discussion')
        assert discussion.find('a', string='A DISCUSSION') and discussion.find('a', string='Join the discussion')
        root_card = soup.find('article', id=f'note-p{root.id}')
        assert root_card.find_parent('li').find('p', class_='m-note-more').find('a').get_text() == '1 reply from people you follow'

    def test_a_note_has_its_actions(self, app, world):
        post = world['note'](world['member'], 2, content_warning='spoilers', visibility=VISIBILITY_FOLLOWERS)
        _response, soup = fetch(app, '/timeline', world['member'])
        card = soup.find('article', id=f'note-p{post.id}')
        assert card.find('details', class_='m-cw').find('summary').get_text() == 'spoilers'
        assert card.find('span', class_='m-mark', string='Followers only')
        assert card.find('form', action=f'/post/{post.id}/upvote/default').find('input', attrs={'name': 'style'})['value'] == 'like'
        assert card.find('a', class_='m-action').get_text(strip=True).startswith('Reply')
        assert not card.find('div', class_='m-boost').find('form')   # followers-only: a boost could not reach anyone


class TestComposer:
    """`/timeline/post`: what it stores, what it refuses, and its answers with and without scripts."""
    def post(self, app, world, data, headers=None):
        """Post to the composer as the member."""
        client, token = signed_in(app, world['member'])
        return client.post('/timeline/post', data=dict(data, csrf_token=token), headers=headers or {})

    def test_a_note_with_its_warning_and_audience(self, app, world):
        response = self.post(app, world, {'body': ' hello there ', 'content_warning': ' cw ', 'visibility': 'followers',
                                          'private_microblog': 'private'})
        assert response.status_code == 302 and response.headers['Location'].endswith('/timeline')
        post = Post.query.filter_by(user_id=world['member'].id, community_id=world['microblogs'].id).one()
        assert post.body == 'hello there' and post.content_warning == 'cw' and post.microblog
        assert post.visibility == 'followers' and post.local_only

    def test_htmx_gets_the_note_and_a_fresh_composer(self, app, world):
        soup = soup_of(self.post(app, world, {'body': 'from htmx', 'visibility': 'public'}, MODERN))
        assert soup.find('form', id='m-composer').find('textarea').get_text().strip() == ''
        assert not soup.find('details', id='m-composer-box')   # only the form is swapped: the box keeps its state
        oob = soup.find('ol', attrs={'hx-swap-oob': 'afterbegin:#m-timeline'})
        assert 'from htmx' in oob.get_text()
        assert soup.find(id='m-posted-status').get_text() == 'Posted.'
        post = Post.query.filter_by(user_id=world['member'].id).order_by(Post.id.desc()).first()
        assert post.content_warning is None and not post.local_only   # nothing chosen: the member's setting, public

    def test_too_long_or_empty_comes_back_with_errors(self, app, world):
        response = self.post(app, world, {'body': 'x' * 5001, 'visibility': 'public'})
        assert response.status_code == 422 and soup_of(response).find('h1').get_text() == 'Write a post'
        soup = soup_of(self.post(app, world, {'body': '', 'visibility': 'public'}, MODERN))
        assert soup.find('textarea', attrs={'aria-invalid': 'true'})

    @pytest.mark.parametrize('body', ['from a script', ''])
    @pytest.mark.parametrize('headers', [{'HX-Request': 'true'}, {'Sec-Fetch-Dest': 'empty'}])
    def test_a_script_not_on_a_modern_page_is_refused_and_posts_nothing(self, app, world, body, headers):
        # the answers are modern templates only, so such a script is refused before the note is made
        response = self.post(app, world, {'body': body, 'visibility': 'public'}, headers)
        assert response.status_code == 400
        assert not Post.query.filter_by(user_id=world['member'].id, community_id=world['microblogs'].id).count()

    def test_a_classic_viewer_is_refused(self, app, world):
        configure(default_ui='classic')
        assert self.post(app, world, {'body': 'hi', 'visibility': 'public'}).status_code == 400
        assert not Post.query.filter_by(user_id=world['member'].id, community_id=world['microblogs'].id).count()

    def test_someone_who_may_not_post_there_is_refused(self, app, world):
        from app.models import CommunityBan
        db.session.add(CommunityBan(community_id=world['microblogs'].id, user_id=world['member'].id))
        db.session.commit()
        assert self.post(app, world, {'body': 'hi', 'visibility': 'public'}).status_code == 403
        client, _token = signed_in(app, world['member'])
        assert client.get('/timeline/write').status_code == 403

    def test_the_write_page(self, app, world):
        world['member'].microblogs_private = True
        db.session.commit()
        response, soup = fetch(app, '/timeline/write', world['member'])
        assert response.status_code == 200 and soup.find('h1').get_text() == 'Write a post'
        assert soup.find('input', attrs={'name': 'private_microblog', 'value': 'private'}).has_attr('checked')

    def test_the_quick_post_box_says_quick_post_once(self, app, world):
        response, soup = fetch(app, '/add_post', world['member'])
        box = soup.find('section', id='quick_post')
        assert response.status_code == 200 and box.find('h2').get_text() == 'Quick post'
        assert box.get_text().count('Quick post') == 1
        textarea = box.find('textarea', attrs={'name': 'body'})
        assert box.find('label', attrs={'for': textarea['id']}).get_text() == 'What do you want to say? *'

    def test_a_failure_in_the_shared_path_is_a_message(self, app, world, monkeypatch):
        import app.timeline_routes as routes
        monkeypatch.setattr(routes.shared_post, 'make_post', lambda *a, **k: (_ for _ in ()).throw(ValueError('x')))
        before = Post.query.filter_by(user_id=world['member'].id).count()
        client, token = signed_in(app, world['member'])
        response = client.post('/timeline/post', data={'body': 'hi', 'visibility': 'public', 'csrf_token': token})
        assert response.status_code == 302 and response.headers['Location'].endswith('/timeline')
        assert Post.query.filter_by(user_id=world['member'].id).count() == before
        with client.session_transaction() as session:
            assert session['_flashes'] == [
                ('error', 'Your post was not accepted. Please check the server log for details.')]


class TestBoosts:
    """`/post/<id>/boost` and `/unboost`: the answers with and without scripts, and which posts are refused."""
    def test_boost_and_take_it_back(self, app, world):
        post = world['note'](world['friend'])
        client, token = signed_in(app, world['member'])
        soup = soup_of(client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers=MODERN))
        button = soup.find('div', id=f'm-boost-{post.id}').find('button')
        assert button['aria-pressed'] == 'true'
        assert PostBoost.query.filter_by(user_id=world['member'].id, post_id=post.id).count() == 1
        soup = soup_of(client.post(f'/post/{post.id}/unboost', data={'csrf_token': token}, headers=MODERN))
        assert soup.find('button')['aria-pressed'] == 'false'
        assert PostBoost.query.filter_by(user_id=world['member'].id).count() == 0

    def test_a_plain_form_goes_back(self, app, world):
        post = world['note'](world['friend'])
        client, token = signed_in(app, world['member'])
        response = client.post(f'/post/{post.id}/boost', data={'csrf_token': token, 'back': '1'},
                               headers={'Referer': f'http://{HOST}/timeline'})
        assert response.status_code == 302 and response.headers['Location'].endswith('/timeline')

    def test_one_that_cannot_reach_anyone_is_refused(self, app, world):
        post = world['note'](world['member'], local_only=True)
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers=MODERN).status_code == 403

    def test_an_unseen_or_unknown_post_is_404(self, app, world):
        post = world['note'](world['friend'], visibility=VISIBILITY_FOLLOWERS)
        stranger = make_user(world['member'].instance, 'stranger', local=True, with_keys=True)
        stranger.verified = True
        db.session.commit()
        client, token = signed_in(app, stranger)
        assert client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers=MODERN).status_code == 404
        assert client.post('/post/99999999/boost', data={'csrf_token': token}, headers=MODERN).status_code == 404

    def test_classic_gets_the_count(self, app, world):
        post = world['note'](world['friend'])
        client, token = signed_in(app, world['member'])
        html = client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers={'HX-Request': 'true'})
        assert '<span class="boost_count">1</span>' in html.get_data(as_text=True)


class TestLikes:
    """The like button, which casts the vote the arrows do."""
    def test_a_like_answers_with_the_like_control(self, app, world):
        post = world['note'](world['friend'])
        client, token = signed_in(app, world['member'])
        soup = soup_of(client.post(f'/post/{post.id}/upvote/default', data={'csrf_token': token, 'style': 'like'},
                                   headers=MODERN))
        assert soup.find('div', class_='m-like').find('button')['aria-pressed'] == 'true'
        soup = soup_of(client.post(f'/post/{post.id}/upvote/default', data={'csrf_token': token}, headers=MODERN))
        assert soup.find('div', class_='m-vote')

    def test_a_comment_like(self, app, world):
        from tests.factories import make_post_reply
        reply = make_post_reply(world['note'](world['friend']), world['friend'], 'hi')
        client, token = signed_in(app, world['member'])
        soup = soup_of(client.post(f'/comment/{reply.id}/upvote/default', data={'csrf_token': token, 'style': 'like'},
                                   headers=MODERN))
        assert soup.find('div', id=f'm-vote-comment-{reply.id}', class_='m-like')


class TestConversations:
    """A microblog post's page reads as a conversation."""
    def test_a_microblog_post_opens_as_a_conversation_in_microblog_mode(self, app, world):
        post = world['note'](world['friend'])
        response, soup = fetch(app, f'/post/{post.id}', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Microblog'
        assert len(soup.find_all('h1')) == 1 and soup.find('h1')['id'] == 'post_heading'
        assert soup.find('div', class_='m-conversation-focus').find('article', id=f'note-p{post.id}')
        assert soup.find('section', id='about_author').find('a', string='View profile')
        assert soup.find('section', class_='m-reply-box') and not soup.find('section', id='about_community')
        assert 'mode=microblog' in response.headers.get('Set-Cookie', '')

    def test_a_group_post_stays_in_community_mode(self, app, world):
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Community'
        assert not soup.find(class_='m-conversation-focus')

    def test_a_focused_reply_has_what_came_before_above_it(self, app, world):
        from tests.factories import make_post_reply
        post = world['note'](world['member'])
        top = make_post_reply(post, world['friend'], 'top')
        focused = make_post_reply(post, world['member'], 'focused')
        top.body_html, focused.body_html = '<p>top</p>', '<p>focused</p>'
        top.path = [0, top.id]
        focused.parent_id, focused.depth, focused.path = top.id, 1, [0, top.id, focused.id]
        db.session.commit()
        _response, soup = fetch(app, f'/post/{post.id}/comment/{focused.id}', world['member'])
        above = soup.find('ol', class_='m-ancestors')
        assert [a['id'] for a in above.find_all('article')] == [f'note-p{post.id}', f'note-r{top.id}']
        assert all('m-note-compact' in a['class'] for a in above.find_all('article'))
        assert soup.find('ol', id='replies').find('li', id=f'comment_{focused.id}')
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Microblog'


class TestNoteMenu:
    """A note's More menu leaves out what would empty Microblog mode."""
    def test_a_note_card_does_not_offer_to_block_the_microblogs_community(self, app, world):
        """Blocking it would empty Microblog mode of every note; a teaser elsewhere still offers it."""
        note = world['note'](world['friend'])
        hx = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
        _response, card = fetch(app, f'/post/{note.id}/options_menu?card=note', world['member'], headers=hx)
        items = [i.get_text(' ', strip=True) for i in card.find('ul', class_='m-menu-list').find_all(['a', 'button'])]
        assert not any(i.startswith('Block community') for i in items)
        assert any(i.startswith('Block post author') for i in items)
        _response, teaser = fetch(app, f'/post/{note.id}/options_menu', world['member'], headers=hx)
        assert teaser.find('button', string=lambda s: s and s.startswith('Block community'))


class TestMicroblogsCommunity:
    """The microblogs community's page is a timeline of notes, and a server view of it lists that server's notes."""
    def test_it_is_a_timeline_of_notes_with_a_way_to_write(self, app, world):
        post = world['note'](world['friend'])
        response, soup = fetch(app, '/c/microblogs', world['member'])
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('ol', class_='m-timeline').find('article', id=f'note-p{post.id}')
        assert soup.find('a', string='Write a post')['href'] == '/timeline/write'
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Microblog'

    def test_a_server_view_lists_that_servers_notes_without_writing(self, app, world):
        post = world['note'](world['friend'])
        world['note'](world['member'])
        _response, soup = fetch(app, '/c/microblogs@remote.example', world['member'])
        assert [a['id'] for a in soup.find('ol', class_='m-timeline').find_all('article')] == [f'note-p{post.id}']
        assert not soup.find('a', string='Write a post')

    def test_a_group_community_keeps_its_cards(self, app, world):
        _response, soup = fetch(app, f"/c/{world['community'].link()}", world['member'])
        assert soup.find('div', class_='m-feed') and not soup.find('ol', class_='m-timeline')


class TestProfiles:
    """Profiles in each mode."""
    def test_in_microblog_mode_a_profile_leads_with_notes(self, app, world):
        note = world['note'](world['member'])
        client, _token = signed_in(app, world['member'])
        client.get('/timeline/local')   # Microblog mode is remembered
        soup = soup_of(client.get(f"/u/{world['member'].link()}"))
        tabs = [a.get_text() for a in soup.find('nav', class_='m-tabs', attrs={'aria-label': 'On this profile'}).find_all('a')]
        assert tabs[:2] == ['Posts', 'Replies'] and 'Discussions' in tabs and 'Overview' not in tabs
        assert soup.find('section', id='posts').find('article', id=f'note-p{note.id}')
        assert 'm-panel-first' in soup.find('section', id='posts')['class']
        discussions = soup.find('section', id='discussions')
        assert discussions.find('article', id=f"post_{world['post'].id}")

    def test_in_community_mode_it_is_the_p1_profile(self, app, world):
        world['note'](world['member'])
        client, _token = signed_in(app, world['member'])
        client.get('/')
        soup = soup_of(client.get(f"/u/{world['member'].link()}"))
        assert not soup.find('section', id='discussions') and not soup.find('ol', class_='m-timeline')


class TestFilters:
    """Notes apply the viewer's filters as the Community cards do."""

    def filter(self, world, hide_type):
        """A home filter of the member's on the word 'finale'."""
        from app.models import Filter
        db.session.add(Filter(title='spoilers', user_id=world['member'].id, filter_home=True, hide_type=hide_type,
                              keywords='finale'))
        db.session.commit()

    def test_a_keyword_that_hides_completely_leaves_the_note_out(self, app, world):
        post = world['note'](world['friend'], title='the finale was great')
        self.filter(world, 1)
        for path in ('/timeline', '/timeline/federated', '/c/microblogs'):
            _response, soup = fetch(app, path, world['member'])
            assert not soup.find('article', id=f'note-p{post.id}'), path
            assert not soup.find('li', class_='m-timeline-entry', string=lambda s: s is not None and not s.strip())

    def test_a_keyword_that_warns_folds_it(self, app, world):
        post = world['note'](world['friend'], title='the finale was great')
        self.filter(world, 0)
        _response, soup = fetch(app, '/timeline', world['member'])
        fold = soup.find('article', id=f'note-p{post.id}').find('details', class_='m-filtered')
        assert fold.find('summary').get_text() == 'Hidden by your filters: spoilers'

    @pytest.mark.usefixtures('nsfw_shown')
    def test_settings_collapse_or_blur(self, app, world):
        post = world['note'](world['friend'], nsfw=True)
        world['member'].hide_nsfw = 3
        db.session.commit()
        _response, soup = fetch(app, '/timeline', world['member'])
        assert soup.find('article', id=f'note-p{post.id}').find('details', class_='m-filtered')
        world['member'].hide_nsfw = 2
        db.session.commit()
        _response, soup = fetch(app, '/timeline', world['member'])
        card = soup.find('article', id=f'note-p{post.id}')
        assert card.find('details', class_='m-blur') and not card.find('details', class_='m-filtered')

    def test_ones_own_notes_are_never_filtered(self, app, world):
        post = world['note'](world['member'], title='the finale was great')
        self.filter(world, 1)
        _response, soup = fetch(app, '/timeline', world['member'])
        assert soup.find('article', id=f'note-p{post.id}')


class TestConversationReplies:
    """Comment cards under a conversation."""
    def test_replies_in_a_conversation_are_liked_not_voted(self, app, world):
        from tests.factories import make_post_reply
        post = world['note'](world['friend'])
        reply = make_post_reply(post, world['friend'], 'hi')
        post.reply_count = 1
        db.session.commit()
        _response, soup = fetch(app, f'/post/{post.id}', world['member'])
        comment = soup.find('li', id=f'comment_{reply.id}')
        assert comment.find('div', class_='m-like') and not comment.find('div', class_='m-vote')
        assert soup.find('section', id='post_replies').find('h2').get_text() == '1 reply'
        make_post_reply(world['post'], world['friend'], 'in a Group')
        world['post'].reply_count = 1
        db.session.commit()
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        assert soup.find('section', id='post_replies').find('h2').get_text() == '1 comment'


class TestSecurityReview:
    """What a timeline or conversation must not give away or allow."""

    def test_a_deleted_note_names_nobody_but_to_staff(self, app, world):
        post = world['note'](world['friend'], deleted=True, deleted_by=world['friend'].id)
        world['friend'].about_html = '<p>my bio</p>'
        db.session.commit()
        response, soup = fetch(app, f'/post/{post.id}', world['member'])
        assert response.status_code == 200   # the page stays, with a placeholder
        card = soup.find('article', id=f'note-p{post.id}')
        assert card.find(string='[deleted]') and not card.find('a', class_='m-name-link')
        assert not soup.find('section', id='about_author') and 'my bio' not in soup.get_text()

    def test_the_author_card_keeps_the_profiles_bio_rules(self, app, world):
        local = make_user(world['member'].instance, 'spammer', local=True)
        local.about_html = '<p>BUY NOW</p>'
        local.ban_posts = True
        db.session.commit()
        post = world['note'](local)
        _response, soup = fetch(app, f'/post/{post.id}', world['member'])
        assert soup.find('section', id='about_author') and 'BUY NOW' not in soup.get_text()
        _response, soup = fetch(app, f'/user/{local.id}/preview', world['member'], headers=MODERN)
        assert 'BUY NOW' not in soup.get_text()

    def test_an_unpublished_post_cannot_be_boosted(self, app, world):
        post = world['note'](world['friend'], status=0)
        client, token = signed_in(app, world['member'])
        assert client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers=MODERN).status_code == 404
        assert PostBoost.query.count() == 0
        from app.shared.tasks.boosts import boostable
        assert not boostable(post)

    def test_a_boost_of_a_post_gone_meanwhile_is_404(self, app, world, monkeypatch):
        """Deleted for good between the page's own check and the boost."""
        from flask import abort
        post = world['note'](world['friend'])
        client, token = signed_in(app, world['member'])
        monkeypatch.setattr('app.shared.post.boost_post', lambda *args: abort(404))
        assert client.post(f'/post/{post.id}/boost', data={'csrf_token': token}, headers=MODERN).status_code == 404

    def test_a_visitor_never_gets_a_mode_cookie_or_a_page_shaped_by_one(self, app, world):
        forget_login()
        client = app.test_client()
        response = client.get('/timeline/local')
        assert 'mode=' not in (response.headers.get('Set-Cookie') or '')
        client.set_cookie(ui.MODE_COOKIE, 'microblog', domain=HOST)
        soup = soup_of(client.get(f"/u/{world['member'].link()}"))
        assert soup.find('nav', class_='m-modes').find(attrs={'aria-current': 'page'}).get_text(strip=True) == 'Community'

    def test_a_public_answer_never_sets_the_cookie(self, app, world):
        from flask import Response
        with app.test_request_context('/timeline'):
            ui.claim_mode('microblog')
            response = Response('<p>', mimetype='text/html', headers={'Cache-Control': 'public, max-age=30'})
            assert 'Set-Cookie' not in ui.remember_mode(response).headers


class TestTranslateOnTheCard:
    """A note in another language than the viewer's carries its own Translate, which puts the translation into the
    note's body. The More menu's own would target a Community card's title, which a note does not have.
    """

    @pytest.fixture
    def foreign(self, app, world, monkeypatch):
        """A translation service is configured, the member reads English and the friend's note is in French."""
        from app.models import Language
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://lt.test')
        english = Language.query.filter_by(code='en').first() or Language(code='en', name='English')
        french = Language.query.filter_by(code='fr').first() or Language(code='fr', name='French')
        db.session.add_all([english, french])
        db.session.commit()
        world['member'].language_id = english.id
        post = world['note'](world['friend'], 2, language_id=french.id)
        world.update(english=english, french=french, foreign_post=post)
        return world

    @staticmethod
    def card(app, world, path='/timeline'):
        """The French note's card on the page at `path`."""
        _response, soup = fetch(app, path, world['member'])
        return soup.find('article', id=f"note-p{world['foreign_post'].id}")

    def test_a_note_in_another_language_offers_translate_on_the_card(self, app, foreign):
        post = foreign['foreign_post']
        button = self.card(app, foreign).find('button', class_='m-note-translate')
        assert button.get_text(strip=True) == 'Translate' and 'm-needs-script' in button['class']
        assert button['hx-post'] == f'/post/{post.id}/translate?card=note'
        assert button['hx-target'] == 'closest .m-note-text' and button['hx-swap'] == 'innerHTML'
        text = button.find_parent(class_='m-note-text')   # inside what it replaces: the translation takes its place
        assert text.find('p').get_text() == f'note {post.id}' and text.find_parent(class_='m-note-body')

    def test_a_note_in_the_viewers_language_has_none(self, app, foreign):
        foreign['foreign_post'].language_id = foreign['english'].id
        db.session.commit()
        assert not self.card(app, foreign).find('button', class_='m-note-translate')

    def test_a_community_that_always_translates_offers_it_in_the_viewers_language_too(self, app, foreign):
        foreign['foreign_post'].language_id = foreign['english'].id
        foreign['microblogs'].always_translate = True
        db.session.commit()
        assert self.card(app, foreign).find('button', class_='m-note-translate')

    def test_no_translator_no_language_or_no_viewer_language_has_none(self, app, foreign, monkeypatch):
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', '')
        assert not self.card(app, foreign).find('button', class_='m-note-translate')
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://lt.test')
        foreign['member'].language_id = None
        db.session.commit()
        assert not self.card(app, foreign).find('button', class_='m-note-translate')
        foreign['member'].language_id = foreign['english'].id
        foreign['foreign_post'].language_id = None
        db.session.commit()
        assert not self.card(app, foreign).find('button', class_='m-note-translate')

    def test_a_visitor_is_not_offered_it(self, app, foreign):
        forget_login()
        response = app.test_client().get('/timeline/federated')
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        card = soup.find('article', id=f"note-p{foreign['foreign_post'].id}")
        assert card is not None and not card.find('button', class_='m-note-translate')

    def test_a_reply_in_a_conversation_translates_through_the_comment_route(self, app, foreign):
        from tests.factories import make_post_reply
        root = foreign['note'](foreign['member'], 60)
        reply = make_post_reply(root, foreign['friend'], 'salut')
        reply.body_html = '<p>salut</p>'
        reply.language_id = foreign['french'].id
        db.session.commit()
        _response, soup = fetch(app, f'/post/{root.id}', foreign['member'])   # the conversation: comment cards
        button = soup.find('button', class_='m-note-translate')   # the root is in the viewer's language: one button
        assert len(soup.find_all('button', class_='m-note-translate')) == 1
        assert button['hx-post'] == f'/post_reply/{reply.id}/translate'
        assert button['hx-target'] == f'#m-comment-body-{reply.id}'
        assert button.find_parent(id=f'm-comment-body-{reply.id}')

    def test_a_compact_note_has_no_button(self, app, foreign):
        """The root above a folded conversation is compact: no actions, and no Translate."""
        from tests.factories import make_post_reply
        from flask import render_template_string
        from flask_login import login_user
        post = foreign['foreign_post']
        macro = "{% from 'ui/modern/_components/note.html' import note with context %}{{ note(p, compact=c) }}"
        with app.test_request_context('/timeline'):
            app.preprocess_request()
            login_user(foreign['member'])
            full = BeautifulSoup(render_template_string(macro, p=post, c=False, content_filters={}), 'html.parser')
            compact = BeautifulSoup(render_template_string(macro, p=post, c=True, content_filters={}), 'html.parser')
        assert full.find('button', class_='m-note-translate') and not compact.find('button', class_='m-note-translate')

    def test_the_variant_shown_decides(self, app, foreign):
        """A post with a variant in the viewer's language shows that variant, and needs no translation."""
        post = foreign['foreign_post']
        post.language_variants = {'en': {'title': '', 'body_html': '<p>in english</p>'}}
        db.session.commit()
        assert not self.card(app, foreign).find('button', class_='m-note-translate')

    def test_the_menu_on_a_note_leaves_translate_to_the_card(self, app, foreign):
        post = foreign['foreign_post']
        card = self.card(app, foreign)
        menu_url = card.find('div', class_='m-menu-panel')['hx-get']
        assert menu_url == f'/post/{post.id}/options_menu?card=note'
        client, _token = signed_in(app, foreign['member'])
        forget_login()
        headers = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
        soup = soup_of(client.get(menu_url, headers=headers))
        assert soup.find('li') and not soup.find('button', string='Translate')
        soup = soup_of(client.get(f'/post/{post.id}/options_menu', headers=headers))   # a Community card's menu
        assert soup.find('button', string='Translate')['hx-target'] == f'#post_title_{post.id}'

    def test_the_comment_menu_on_a_note_leaves_translate_to_the_card(self, app, foreign):
        from tests.factories import make_post_reply
        post = foreign['foreign_post']
        reply = make_post_reply(post, foreign['friend'], 'salut')
        reply.language_id = foreign['french'].id
        db.session.commit()
        client, _token = signed_in(app, foreign['member'])
        forget_login()
        headers = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
        path = f'/post/{post.id}/comment/{reply.id}/options_menu'
        assert not soup_of(client.get(path + '?card=note', headers=headers)).find('button', string='Translate')
        assert soup_of(client.get(path, headers=headers)).find('button', string='Translate')

    def test_the_translation_for_a_note_replaces_no_page_heading(self, app, foreign):
        from unittest.mock import patch
        post = foreign['foreign_post']
        client, token = signed_in(app, foreign['member'])
        headers = {'HX-Request': 'true', 'X-PF-UI': 'modern'}
        with patch('app.post.routes.libretranslate_string', side_effect=lambda text, source, target: f'[{target}]{text}'):
            note = soup_of(client.post(f'/post/{post.id}/translate?card=note', data={'csrf_token': token}, headers=headers))
            page = soup_of(client.post(f'/post/{post.id}/translate', data={'csrf_token': token}, headers=headers))
        assert note.find('div', lang='en').get_text() == f'[en]note {post.id}' and note.find('p', string='Machine translated')
        assert not note.find('h1')
        assert page.find('h1', id='post_heading')['hx-swap-oob'] == 'true'

    def test_a_deleted_item_is_not_offered_it(self, app, foreign):
        from types import SimpleNamespace
        post = foreign['foreign_post']
        shown = SimpleNamespace(language_id=foreign['french'].id)
        client, _token = signed_in(app, foreign['member'])
        with app.test_request_context('/timeline'):
            from flask_login import login_user
            login_user(foreign['member'])
            assert ui.translatable(post, shown, post) is True
            post.deleted = True
            assert ui.translatable(post, shown, post) is False

    def test_a_reply_as_a_note_translates_through_the_comment_route(self, app, foreign):
        """A timeline's reply entries show the reply as a note: its button goes to the comment's translation."""
        from flask import render_template_string
        from flask_login import login_user
        from tests.factories import make_post_reply
        post = foreign['foreign_post']
        reply = make_post_reply(post, foreign['friend'], 'salut')
        reply.body_html = '<p>salut</p>'
        reply.language_id = foreign['french'].id
        db.session.commit()
        macro = "{% from 'ui/modern/_components/note.html' import note with context %}{{ note(p, r) }}"
        with app.test_request_context('/timeline'):
            app.preprocess_request()
            login_user(foreign['member'])
            soup = BeautifulSoup(render_template_string(macro, p=post, r=reply, content_filters={}), 'html.parser')
        button = soup.find('button', class_='m-note-translate')
        assert button['hx-post'] == f'/post_reply/{reply.id}/translate?card=note'
        assert button['hx-target'] == 'closest .m-note-text'


class TestComposerConnectedAccounts:
    """The composer offers the author's connected accounts, ticked as the full compose form ticks them, and sends the
    note to those ticked.
    """

    @staticmethod
    def connect(member, default_on, name='@me@fake'):
        """A connection of the member's to the fake service."""
        from app.connections.tokens import seal_tokens
        from app.tables.connections import SocialConnection
        connection = SocialConnection(user_id=member.id, service='fake', remote_id=name, remote_name=name,
                                      default_on=default_on,
                                      sealed_tokens=seal_tokens({'access': 'tok-1', 'expires_at': None}))
        db.session.add(connection)
        db.session.commit()
        return connection

    @staticmethod
    def copies(member):
        """The ids of the connections the member's newest post was sent to."""
        from app.tables.connections import SocialCrosspost
        post = Post.query.filter_by(user_id=member.id).order_by(Post.id.desc()).first()
        return sorted(row.connection_id for row in SocialCrosspost.query.filter_by(post_id=post.id))

    @staticmethod
    def post(app, world, **data):
        """Post a public note as the member, with `data` added to the form."""
        client, token = signed_in(app, world['member'])
        return client.post('/timeline/post', data={'body': 'hello', 'visibility': 'public', 'csrf_token': token, **data})

    def test_the_composer_offers_them_ticked_as_the_compose_form_would(self, app, world, fake_service):
        on = self.connect(world['member'], default_on=True, name='@on@fake')
        off = self.connect(world['member'], default_on=False, name='@off@fake')
        _response, soup = fetch(app, '/timeline', world['member'])
        boxes = {box['value']: box.has_attr('checked')
                 for box in soup.find('form', id='m-composer').find('fieldset', id='crosspost_to').find_all('input')}
        assert boxes == {str(on.id): True, str(off.id): False}
        assert soup.find('fieldset', id='crosspost_to').find('legend').get_text() == 'Also post to'

    def test_a_microblog_service_is_always_ticked(self, app, world, fake_service, monkeypatch):
        """As Bluesky: ticked on every local microblog post whatever the connection's default."""
        monkeypatch.setattr(fake_service, 'ticks_microblog', True, raising=False)
        connection = self.connect(world['member'], default_on=False)
        _response, soup = fetch(app, '/timeline/write', world['member'])
        assert soup.find('input', attrs={'name': 'crosspost_to', 'value': str(connection.id)}).has_attr('checked')

    def test_no_connections_no_fieldset(self, app, world, fake_service):
        _response, soup = fetch(app, '/timeline', world['member'])
        assert soup.find('form', id='m-composer') and not soup.find('fieldset', id='crosspost_to')

    def test_a_note_goes_to_the_ticked_accounts(self, app, world, fake_service):
        on = self.connect(world['member'], default_on=True, name='@on@fake')
        off = self.connect(world['member'], default_on=False, name='@off@fake')
        assert self.post(app, world, crosspost_to=[str(on.id), str(off.id)]).status_code == 302
        assert self.copies(world['member']) == sorted([on.id, off.id])

    def test_none_ticked_is_none(self, app, world, fake_service):
        self.connect(world['member'], default_on=True)
        assert self.post(app, world).status_code == 302
        assert self.copies(world['member']) == []

    def test_someone_elses_account_is_not_used(self, app, world, fake_service):
        mine = self.connect(world['member'], default_on=True)
        theirs = self.connect(world['friend'], default_on=True, name='@friend@fake')
        self.post(app, world, crosspost_to=[str(mine.id), str(theirs.id)])
        assert self.copies(world['member']) == [mine.id]

    def test_a_refused_note_keeps_the_ticks(self, app, world, fake_service):
        on = self.connect(world['member'], default_on=True, name='@on@fake')
        off = self.connect(world['member'], default_on=False, name='@off@fake')
        client, token = signed_in(app, world['member'])
        response = client.post('/timeline/post', data={'body': '', 'visibility': 'public', 'csrf_token': token,
                                                       'crosspost_to': [str(off.id)]}, headers=MODERN)
        boxes = {box['value']: box.has_attr('checked') for box in soup_of(response).find('fieldset', id='crosspost_to').find_all('input')}
        assert boxes == {str(on.id): False, str(off.id): True}
