"""Actions and boxes classic pages have that are easy to leave out of their modern pages: featuring a person, choosing
an answer, hiding a post from the site, retrying a crosspost, and others.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

import app.post.routes as post_routes
from app import db
from app.clock import utcnow
from app.models import Endorsement, Event, UserFollower
from app.tables.connections import SocialCrosspost
from tests.factories import make_admin, make_instance, make_post, make_post_reply, make_user
from tests.test_modern_ui import configure
from tests.test_modern_ui_closeout import MODERN, signed_in, soup_of
from tests.test_modern_ui_pages import build_world, fetch, is_ported

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world` with a friend, an admin and the friend's reply to the post."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    world = build_world()
    local = world['community'].instance
    friend = make_user(local, 'friend', local=True, with_keys=True)
    admin = make_admin(make_user(local, 'boss', local=True, with_keys=True))
    friend.verified = admin.verified = True
    for person in (world['member'], friend, admin):   # as the sign-up form leaves them, so /u/<name> finds them
        person.ap_profile_id = f"{app.config['SERVER_URL']}/u/{person.user_name}"
    world.update(friend=friend, admin=admin,
                 reply=make_post_reply(world['post'], friend, 'https://test.piefed.local/comment/1'))
    db.session.commit()
    return world


def form_to(soup, ending):
    """The first form whose action ends so, or None."""
    return next((form for form in soup.find_all('form') if (form.get('action') or '').endswith(ending)), None)


def link_to(soup, ending):
    """The first link whose address ends so, or None."""
    return next((a for a in soup.find_all('a') if (a.get('href') or '').endswith(ending)), None)


def press(app, user, form, page):
    """The form sent as a browser without scripts sends it from `page`."""
    client, token = signed_in(app, user)
    data = {field['name']: field.get('value', '') for field in form.find_all('input') if field.get('name')}
    return client.post(form['action'], data=data | {'csrf_token': token},
                       headers={'Referer': f"http://{app.config['SERVER_NAME']}{page}"})


def follows(follower, followed, accepted=True):
    """Record that `follower` follows `followed`, both local."""
    db.session.add(UserFollower(local_user_id=follower.id, remote_user_id=followed.id, is_accepted=accepted,
                                is_inward=False))
    db.session.commit()


class TestProfile:
    """A profile's actions on its followers and on a followed person."""
    def test_its_owner_removes_a_follower_after_being_asked(self, app, world):
        asker = make_user(make_instance('far.example'), 'asker')
        db.session.flush()
        db.session.add(UserFollower(local_user_id=world['member'].id, remote_user_id=asker.id, is_accepted=True,
                                    is_inward=True))
        db.session.commit()
        ending = f'/user/follower/{asker.id}/remove'
        response, soup = fetch(app, '/u/member', world['member'])
        form = form_to(soup, ending)
        assert response.status_code == 200 and is_ported(soup)
        assert form.find_parent('details', class_='m-confirm') and form.find_parent(id='followers')
        assert form_to(fetch(app, '/u/member', world['friend'])[1], ending) is None
        assert press(app, world['member'], form, '/u/member').status_code == 302
        assert UserFollower.query.filter_by(remote_user_id=asker.id).count() == 0

    def test_a_followed_person_is_featured_and_no_longer(self, app, world):
        member, friend = world['member'], world['friend']
        assert form_to(fetch(app, '/u/friend', member)[1], '/endorse') is None
        follows(member, friend)
        form = form_to(fetch(app, '/u/friend', member)[1], f'/user/{friend.id}/endorse')
        assert form.get_text(strip=True) == 'Feature on my profile'
        assert press(app, member, form, '/u/friend').status_code == 302
        assert Endorsement.query.count() == 1
        card = fetch(app, '/u/member')[1].find(id='featured_card')
        assert link_to(card, '/u/friend') is not None
        form = form_to(fetch(app, '/u/friend', member)[1], f'/user/{friend.id}/unendorse')
        assert form.get_text(strip=True) == 'Remove from my profile'
        press(app, member, form, '/u/friend')
        assert Endorsement.query.count() == 0
        assert fetch(app, '/u/member')[1].find(id='featured_card') is None


class TestAnswers:
    """The author of a question chooses a reply as its answer, or takes that back, from the reply's menu."""
    def menu(self, app, world, who):
        """The menu of the reply as `who` gets it."""
        client, _token = signed_in(app, world[who])
        return soup_of(client.get(f"/post/{world['post'].id}/comment/{world['reply'].id}/options_menu", headers=MODERN))

    def test_the_questions_author_chooses_an_answer_and_takes_it_back(self, app, world):
        reply, post = world['reply'], world['post']
        assert form_to(self.menu(app, world, 'member'), '/choose_answer') is None   # not a Q&A community
        world['community'].question_answer = True
        db.session.commit()
        page = f'/post/{post.id}'
        for action, chosen in (('choose_answer', True), ('unchoose_answer', False)):
            form = form_to(self.menu(app, world, 'member'), f'/post_reply/{reply.id}/{action}')
            response = press(app, world['member'], form, page)
            assert (response.status_code, response.headers['Location'].endswith(page)) == (302, True)
            db.session.expire_all()
            assert bool(reply.answer) is chosen

    def test_only_those_who_may_choose_are_offered_it(self, app, world):
        world['community'].question_answer = True
        db.session.commit()
        assert form_to(self.menu(app, world, 'friend'), '/choose_answer') is None   # the reply's author
        assert form_to(self.menu(app, world, 'admin'), '/choose_answer') is not None


class TestPost:
    """A post's page: hiding it from the site, the offer of a Bluesky account, and where its author crossposted it."""
    def test_staff_can_hide_it_from_the_whole_site(self, app, world):
        path, ending = f"/post/{world['post'].id}/options_menu", f"/post/{world['post'].id}/site_hide"
        for who, offered in (('admin', True), ('friend', False)):
            client, _token = signed_in(app, world[who])
            assert (link_to(soup_of(client.get(path, headers=MODERN)), ending) is not None) is offered
        assert is_ported(fetch(app, ending, world['admin'])[1])

    @pytest.mark.parametrize('offer, expected', [
        ({'create': {'label': 'me', 'handle': 'me.example'}, 'connect': True, 'at_home': True, 'settings': 'x'},
         ['/user/bluesky/create', '/user/connections/bluesky/connect']),
        ({'create': None, 'connect': True, 'at_home': False, 'settings': 'https://home.example/set-up'}, []),
    ])
    def test_a_bluesky_post_offers_an_account(self, app, world, monkeypatch, offer, expected):
        monkeypatch.setattr(post_routes.atproto_identity, 'offer', lambda user, post: offer)
        _response, soup = fetch(app, f"/post/{world['post'].id}", world['member'])
        box = soup.find(class_='bluesky_offer')
        actions = [form['action'] for form in box.find_all('form')]
        assert len(actions) == len(expected) and all('bluesky' in action for action in actions)
        assert (link_to(box, '/set-up') is not None) is not offer['at_home']
        assert all(form.find('input', attrs={'name': 'csrf_token'}) for form in box.find_all('form'))

    def test_no_offer_no_box(self, app, world):
        soup = fetch(app, f"/post/{world['post'].id}", world['member'])[1]
        assert soup.find(class_='bluesky_offer') is None and soup.find(id='crossposts') is None

    def test_its_author_sees_where_it_was_crossposted(self, app, world):
        post = world['post']
        states = {'sent': 'Posted', 'waiting': 'Waiting for this post to be published', 'queued': 'Working on it',
                  'failed': 'Failed: no luck', 'unconfirmed': 'Maybe posted: no luck', 'skipped': 'no luck',
                  'manual': 'Open it', 'deleted': 'Deleted'}
        for number, state in enumerate(states):
            db.session.add(SocialCrosspost(post_id=post.id, connection_id=None, service='bluesky', variant=str(number),
                                           state=state, last_error='no luck',
                                           remote_url='https://bsky.example/1' if state == 'manual' else None))
        db.session.commit()
        rows = fetch(app, f'/post/{post.id}', world['member'])[1].find(id='crossposts').find_all('li')
        assert len(rows) == len(states)
        assert all(any(text in row.get_text(' ', strip=True) for row in rows) for text in states.values())
        assert fetch(app, f'/post/{post.id}', world['friend'])[1].find(id='crossposts') is None

    def test_a_failed_crosspost_with_its_connection_can_be_retried(self, app, world):
        connection = SimpleNamespace(remote_name='me@bsky')
        row = SimpleNamespace(id=7, service='bluesky', variant=None, connection=connection, state='failed',
                              last_error='no luck', remote_url=None)
        sent = SimpleNamespace(**{**vars(row), 'state': 'sent', 'remote_url': 'https://bsky.example/1'})
        with app.test_request_context('/'):
            page = app.jinja_env.get_template('ui/modern/post/_crossposts.html').render(
                post=SimpleNamespace(social_crossposts=[row, sent]))
        assert 'me@bsky' in page and 'https://bsky.example/1' in page and '/7/retry' in page


class TestCommunity:
    """A community's page: turning its theme off and on, and the calendar feed of its events."""
    def test_a_member_turns_its_theme_off_and_on(self, app, world, monkeypatch):
        member, community = world['member'], world['community']
        member.allow_community_themes = True
        db.session.commit()
        ending = f'/community/{community.id}/{member.id}/flip_community_theme_allowed'
        assert form_to(fetch(app, '/c/woodworking', member)[1], ending) is None   # it has no look of its own
        community.theme = 'high_contrast'
        db.session.commit()
        for label in ('Disable theme', 'Enable theme', 'Disable theme'):
            form = form_to(fetch(app, '/c/woodworking', member)[1], ending)
            assert form.get_text(strip=True) == label
            response = press(app, member, form, '/c/woodworking')
            assert response.status_code == 302 and response.headers['Location'].endswith('/c/woodworking')
        member.allow_community_themes = False
        db.session.commit()
        assert form_to(fetch(app, '/c/woodworking', member)[1], ending) is None
        assert form_to(fetch(app, '/c/woodworking')[1], '/flip_community_theme_allowed') is None

    def test_its_events_have_a_calendar_feed(self, app, world):
        event = make_post(world['community'], world['member'], 'https://test.piefed.local/post/fair', title='FAIR')
        db.session.flush()
        db.session.add(Event(post_id=event.id, start=utcnow() + timedelta(days=2), end=utcnow() + timedelta(days=3),
                             timezone='UTC'))
        db.session.commit()
        card = fetch(app, '/c/woodworking', world['member'])[1].find(id='upcoming_events')
        feed = next(a for a in card.find_all('a') if a.get_text(strip=True) == 'iCal feed')
        assert app.test_client().get(feed['href']).status_code == 200


class TestLiveFeedBox:
    """The sidebar's live feed box, which a member asks for or a domain turns on; a visitor never gets it."""
    def test_a_member_who_asked_for_it_gets_it(self, app, world):
        member = world['member']
        pages = (('/', 'home_sidebar'), ('/c/woodworking', 'community_sidebar'))
        for path, column in pages:
            assert fetch(app, path, member)[1].find(id='live_feed_card') is None   # off until asked for
            setattr(member, column, 'live_feed')
            db.session.commit()
            _response, soup = fetch(app, path, member)
            box = soup.find(id='live_feed_card').find(id='sidebar_live_feed')
            assert box['data-posts-url'] == '/sidebar/live_posts' and soup.find(id='sidebar_live_status')
            assert fetch(app, path)[1].find(id='live_feed_card') is None
        client, _token = signed_in(app, member)
        posts = soup_of(client.get('/sidebar/live_posts?after=0', headers=MODERN))
        assert 'THE BENCH' in posts.find('li', class_='live_item').get_text()

    def test_a_domain_can_show_it_to_every_member(self, app, world):
        configure(community_sidebar='live_feed')
        assert fetch(app, '/c/woodworking', world['member'])[1].find(id='live_feed_card')
        assert fetch(app, '/c/woodworking')[1].find(id='live_feed_card') is None
