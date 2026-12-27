"""The member's own pages in the modern UI: bookmarks, alerts, files, private messages, blocklists and the one-off forms.
Each is a modern page that offers every action, field and link classic's does."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from flask import g
from sqlalchemy import text

import app.payments.routes as payments_routes
import app.user.routes as user_routes
from app import db
from app.constants import (NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_POST, NOTIF_REPLY, NOTIF_TOPIC, NOTIF_USER,
                           POST_STATUS_SCHEDULED)
from app.clock import utcnow
from app.models import (Blocklist, BlocklistItem, BlocklistMember, ChatMessage, CommunityBan, ModLog,
                        NotificationSubscription, PostBookmark, PostReplyBookmark, Topic, UserFollower)
from tests.conftest import forget_login
from tests.factories import (make_admin, make_conversation, make_feed_item, make_file, make_instance, make_local_feed,
                             make_post, make_post_reply, make_user)
from tests.test_admin_site_profile import csrf, login
from tests.test_modern_ui import configure
from tests.test_modern_ui_pages import build_world, fetch, is_ported
from tests.test_modern_ui_settings import both

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`build_world` with one of everything the member's own pages list: a friend, an admin, files, chats, feeds and
    blocklists.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    world = build_world()
    member, community, post = world['member'], world['community'], world['post']
    local = community.instance
    friend = make_user(local, 'friend', local=True, with_keys=True)
    stranger = make_user(make_instance('far.example', software='lemmy'), 'stranger')
    admin = make_admin(make_user(local, 'boss', local=True, with_keys=True))
    friend.verified = admin.verified = True
    for person in (member, friend, admin):   # as the sign-up form leaves them, so /u/<name> finds them
        person.ap_profile_id = f"{app.config['SERVER_URL']}/u/{person.user_name}"
    member.created = utcnow() - timedelta(days=90)
    member.reputation = 1000
    reply = make_post_reply(post, friend, 'https://test.piefed.local/comment/1')
    later = make_post(community, member, 'https://test.piefed.local/post/later', title='NEXT WEEK')
    later.status, later.scheduled_for, later.timezone, later.repeat = POST_STATUS_SCHEDULED, datetime(2030, 1, 2, 9), 'UTC', 'weekly'
    topic = Topic(name='Crafts', machine_name='crafts', num_communities=1)
    feed = make_local_feed('makers', public=True)
    feed.user_id, feed.title = member.id, 'Makers'
    make_feed_item(feed, community)
    picture = make_file(source_url='https://test.piefed.local/static/media/bench.png')
    db.session.add(topic)
    db.session.flush()
    db.session.execute(text('INSERT INTO user_file (file_id, user_id, size) VALUES (:f, :u, 2048)'),
                       {'f': picture.id, 'u': member.id})
    db.session.execute(text('INSERT INTO read_posts (user_id, read_post_id, interacted_at) VALUES (:u, :p, now())'),
                       {'u': member.id, 'p': post.id})
    db.session.execute(text('INSERT INTO hidden_posts (user_id, hidden_post_id) VALUES (:u, :p)'),
                       {'u': member.id, 'p': post.id})
    db.session.add_all([PostBookmark(post_id=post.id, user_id=member.id),
                        PostReplyBookmark(post_reply_id=reply.id, user_id=member.id),
                        UserFollower(local_user_id=member.id, remote_user_id=stranger.id, is_accepted=None, is_inward=True)])
    for kind, item in ((NOTIF_POST, post), (NOTIF_REPLY, reply), (NOTIF_COMMUNITY, community), (NOTIF_TOPIC, topic),
                       (NOTIF_FEED, feed), (NOTIF_USER, friend)):
        db.session.add(NotificationSubscription(name='x', user_id=member.id, entity_id=item.id, type=kind))
    conversation = make_conversation(friend, member)
    db.session.add_all([ChatMessage(sender_id=friend.id, recipient_id=member.id, conversation_id=conversation.id,
                                    body='HELLO THERE', body_html='<p>HELLO THERE</p>'),
                        ChatMessage(sender_id=member.id, recipient_id=friend.id, conversation_id=conversation.id,
                                    body='gone', body_html='<p>GONE</p>', deleted=True)])
    mine = Blocklist(title='Spammers', machine_name='spammers', user_id=member.id, instance_id=local.id)
    theirs = Blocklist(title='Trolls', machine_name='trolls', user_id=friend.id, instance_id=local.id)
    db.session.add_all([mine, theirs])
    db.session.flush()
    db.session.add_all([BlocklistMember(blocklist_id=mine.id, user_id=member.id, is_owner=True),
                        BlocklistMember(blocklist_id=theirs.id, user_id=friend.id, is_owner=True),
                        BlocklistItem(blocklist_id=theirs.id, user_id=stranger.id)])
    db.session.commit()
    return {**world, 'friend': friend, 'stranger': stranger, 'admin': admin, 'reply': reply, 'later': later,
            'topic': topic, 'feed': feed, 'picture': picture, 'conversation': conversation, 'mine': mine, 'theirs': theirs}


# name -> (who, address, formatted with the world)
PAGES = {
    'bookmarks': ('member', '/bookmarks'), 'bookmarked comments': ('member', '/bookmarks/comments'),
    'read posts': ('member', '/read-posts/new'), 'hidden posts': ('member', '/hidden_posts'),
    'scheduled posts': ('member', '/scheduled_posts'), 'files': ('member', '/user/files'),
    'upload': ('member', '/user/files/upload'), 'delete a file': ('member', '/user/files/delete/{picture.id}'),
    'follow requests': ('member', '/user/follow_requests'), 'delete account': ('member', '/delete_account'),
    'note': ('member', '/u/friend/note'), 'report a person': ('member', '/u/friend/report'),
    'warnings': ('member', '/user/warnings'), 'my feeds': ('member', '/u/member/myfeeds'),
    'public feeds': ('friend', '/u/member/feeds'), 'follow from elsewhere': (None, '/u/member/fediverse_redirect'),
    'ban': ('admin', '/u/friend/ban'), 'upvoted': ('admin', '/u/member/upvotes'),
    'votes': ('admin', '/u/member/voting_patterns'), 'downvotes': ('admin', '/u/member/voting_patterns_down'),
    'timing': ('admin', '/u/member/post_timing'),
    'stop the newsletter': (None, '/user/newsletter/{member.id}/abc/unsubscribe'),
    'stop the emails': (None, '/user/email_notifs/{member.id}/abc/unsubscribe'),
    'payment made': ('member', '/donations/return/success'), 'payment failed': (None, '/donations/return/failure'),
    'chat': ('member', '/chat/{conversation.id}'), 'first message': ('member', '/chat/{admin.id}/new'),
    'chat options': ('member', '/chat/{conversation.id}/options'), 'report a chat': ('member', '/chat/{conversation.id}/report'),
    'chat denied': ('member', '/chat/denied'), 'chat blocked': ('member', '/chat/blocked'),
    'no chats': ('member', '/chat/empty'), 'community bans': ('admin', '/chat/ban_from_mod/{friend.id}/{community.id}'),
    'blocklists': ('member', '/blocklists'), 'blocklist': ('member', '/b/trolls'), 'own blocklist': ('member', '/b/spammers'),
    'new blocklist': ('member', '/blocklist/new'), 'copy blocklist': ('member', '/blocklist/{theirs.id}/copy'),
    'edit blocklist': ('member', '/blocklist/{mine.id}/edit'), 'add blocklist': ('member', '/blocklist/add_remote'),
    **{f'{kind} alerts': ('member', f'/alerts/{kind}/all') for kind in user_routes.ALERT_KINDS},
}
# classic's own htmx fragment
FRAGMENTS = {'chat options'}


def page(app, world, name, **kwargs):
    """(response, parsed page) for a page in PAGES."""
    who, path = PAGES[name]
    return fetch(app, path.format(**world), world.get(who), **kwargs)


def compared(app, world, name):
    """(classic, modern) parsed pages for a page in PAGES."""
    who, path = PAGES[name]
    return both(app, path.format(**world), world.get(who))


def body(soup):
    """The page's own content, whichever UI drew it."""
    return soup.find('main', class_='main_pane') or soup.find(id='outer_container') or soup.find('main', id='m-main')


def posting(soup):
    """Where the page posts, with where to come back to left out."""
    main = body(soup)
    found = {urlsplit(f.get('action') or '').path for f in main.find_all('form') if (f.get('method') or '').lower() == 'post'}
    return found | {urlsplit(a.get('data-url') or a['hx-post']).path for a in main.select('a[data-url], a[hx-post]')}


def named(soup):
    """The names of the page's fields, without those only one UI needs."""
    return {c['name'] for c in body(soup).find_all(['input', 'select', 'textarea'])
            if c.get('name') and c.get('type') != 'submit'} - {'csrf_token', 'back', 'alert_type', 'filter_by', 'search', 'q'}


def press(app, user, url, **data):
    """Post as `user` with a valid token."""
    forget_login()
    client = app.test_client()
    login(client, user)
    g.pop('csrf_token', None)   # an earlier page's, whose session is not this client's
    token = csrf(app, client)
    forget_login()
    return client.post(url, data={'csrf_token': token, **data})


@pytest.mark.parametrize('name', PAGES)
def test_every_page_is_modern(app, world, name):
    response, soup = page(app, world, name)
    assert response.status_code == 200 and is_ported(soup), response.location
    assert len(soup.find_all('h1')) == 1 and soup.h1.get_text(strip=True)
    ids = [tag['id'] for tag in soup.find_all(id=True)]
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]
    main = soup.find('main', id='m-main')
    assert not [i for i in main.select('img') if not i.has_attr('alt')]


@pytest.mark.parametrize('name', [n for n in PAGES if n not in FRAGMENTS])
def test_it_has_classics_fields_and_actions(app, world, name):
    classic, modern = compared(app, world, name)
    # a post's own card has its actions tested with the feeds; the chat's options are in the page, not fetched
    cards = ('/post/', '/comment/')
    assert {a for a in posting(classic) if not a.startswith(cards)} <= posting(modern)
    assert named(classic) == named(modern)


class TestAlerts:
    """The alerts page: what the member is told about, and its switches."""
    @pytest.mark.parametrize('kind, text_shown', [('posts', 'THE BENCH'), ('communities', 'woodworking'), ('topics', 'Crafts'),
                                                  ('feeds', 'Makers'), ('users', 'friend')])
    def test_each_thing_has_its_link_and_its_switch(self, app, world, kind, text_shown):
        _response, soup = page(app, world, f'{kind} alerts')
        row = soup.find('ul', attrs={'aria-labelledby': 'alerts-heading'}).li
        assert text_shown.lower() in row.a.get_text().lower()
        assert row.find('button', attrs={'aria-pressed': 'true'}) and row.form['action'].endswith('/notification')

    def test_the_kinds_and_the_filters_are_links(self, app, world):
        _response, soup = page(app, world, 'posts alerts')
        kinds = soup.find('nav', attrs={'aria-label': 'Alert types'})
        assert [a['href'] for a in kinds.find_all('a')] == [f'/alerts/{k}/all' for k in user_routes.ALERT_KINDS]
        assert soup.find('a', href='/alerts/posts/mine')
        _response, topics = page(app, world, 'topics alerts')
        assert not topics.find('a', href='/alerts/topics/mine')   # the route ignores a filter there

    def test_with_none_it_says_how_to(self, app, world):
        response, soup = fetch(app, '/alerts/users/all', world['friend'])
        assert response.status_code == 200 and soup.find(class_='m-empty')


class TestFollowRequests:
    """Requests to follow the member."""
    @pytest.mark.parametrize('answer, follows', [('accept', True), ('reject', False)])
    def test_answering_comes_back_to_the_list(self, app, world, monkeypatch, answer, follows):
        said = []
        monkeypatch.setattr(user_routes.shared_user, 'answer_follow_request',
                            lambda user, person, accepted: said.append((user.id, person, accepted)))
        _response, soup = page(app, world, 'follow requests')
        form = next(f for f in soup.find('li', id=f"request_{world['stranger'].id}").find_all('form') if answer in f['action'])
        response = press(app, world['member'], form['action'], back='1')
        assert response.status_code == 302 and urlsplit(response.location).path == '/user/follow_requests'
        assert said == [(world['member'].id, world['stranger'].id, follows)]


class TestPrivateMessages:
    """The chat pages and their options."""
    def test_the_messages_and_who_said_them(self, app, world):
        _response, soup = page(app, world, 'chat')
        theirs, mine = soup.find('ol', id='conversation').find_all('li', recursive=False)
        assert 'HELLO THERE' in theirs.get_text() and 'm-message-mine' not in theirs['class']
        assert 'm-message-mine' in mine['class'] and 'GONE' not in mine.get_text()
        assert soup.find(id='chat_people').find('a', attrs={'aria-current': 'page'})

    def test_every_option_is_in_the_menu(self, app, world):
        _response, soup = page(app, world, 'chat')
        number = world['conversation'].id
        assert {f'/chat/{number}/mute', f'/chat/{number}/leave', f'/chat/{number}/delete', '/u/friend/block'} <= posting(soup)
        assert soup.find('a', href=f'/chat/{number}/report')
        for ending in ('leave', 'delete'):
            assert soup.find('form', action=f'/chat/{number}/{ending}').find_parent('details', class_='m-confirm')

    def test_sending_a_message(self, app, world, monkeypatch):
        import app.chat.routes as chat_routes
        sent = []
        monkeypatch.setattr(chat_routes, 'send_message', lambda message, number: sent.append((message, number)))
        world['member'].accept_private_messages = 3
        db.session.commit()
        response = press(app, world['member'], f"/chat/{world['conversation'].id}", message='and you')
        assert response.status_code == 302 and 'denied' not in response.location
        assert sent == [('and you', world['conversation'].id)]

    def test_new_messages_come_as_the_modern_list(self, app, world):
        url = f"/chat/refresh-conversation/{world['conversation'].id}"
        response, soup = fetch(app, url, world['member'], headers={'X-PF-UI': 'modern'})
        assert response.status_code == 200 and soup.find('li', class_='m-message') and not soup.find('html')

    def test_the_stream_is_used_only_where_there_is_one(self, app, world, monkeypatch):
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', '')
        _response, soup = page(app, world, 'chat')
        assert not soup.find(attrs={'data-stream': True}) and not soup.find('script', src=lambda s: s and 'chat_live' in s)
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://push.example')
        _response, soup = page(app, world, 'chat')
        assert f"/notifications/stream?user_id={world['member'].id}" in soup.find(id='conversation')['data-stream']
        assert soup.find('script', src=lambda s: s and 'chat_live' in s)

    def test_a_community_ban_and_the_ones_before(self, app, world):
        friend, community = world['friend'], world['community']
        db.session.add_all([CommunityBan(user_id=friend.id, community_id=community.id, banned_by=world['admin'].id, reason='NOW'),
                            *(ModLog(user_id=world['admin'].id, community_id=community.id, type='mod', action='ban_user',
                                     link='u/friend', link_text='friend', reason=f'BEFORE {n}', public=True) for n in (1, 2))])
        db.session.commit()
        _response, soup = page(app, world, 'community bans')
        assert 'NOW' in soup.find(id='active_ban').get_text() and 'BEFORE' in soup.find(id='past_bans').get_text()


class TestBlocklists:
    """Blocklists: subscribing asks first, a subscriber can leave, and a visitor is sent to log in."""
    def test_subscribing_says_what_it_does_first(self, app, world):
        _response, soup = page(app, world, 'blocklist')
        form = soup.find('form', action='/blocklist/trolls/subscribe')
        assert form.find_parent('details', class_='m-confirm') and 'Everyone on it will be blocked' in form.parent.get_text()

    def test_a_subscriber_can_leave(self, app, world):
        db.session.add(BlocklistMember(blocklist_id=world['theirs'].id, user_id=world['member'].id, is_owner=False))
        db.session.commit()
        for name in ('blocklist', 'blocklists'):
            _response, soup = page(app, world, name)
            assert soup.find('form', action='/blocklist/trolls/unsubscribe'), name

    def test_a_visitor_is_sent_to_log_in(self, app, world):
        response, soup = fetch(app, '/blocklists')
        assert response.status_code == 200 and is_ported(soup)
        assert soup.find('a', href=lambda h: h and h.startswith('/auth/login?next='), string=lambda s: True) or \
            soup.select('td a[href^="/auth/login"]')


class TestOtherPages:
    """Reading history, feeds, the page that sends a visitor to their own server, vote statistics and notes on people.
    """
    def test_the_reading_history_is_forgotten_after_asking(self, app, world):
        _response, soup = page(app, world, 'read posts')
        assert soup.find('form', action='/read-posts/delete').find_parent('details', class_='m-confirm')

    def test_a_feed_can_be_edited_and_deleted_by_its_owner_only(self, app, world):
        _response, soup = page(app, world, 'my feeds')
        number = world['feed'].id
        assert soup.find('form', action=f"/feed/{number}/delete?user_id={world['member'].id}")
        assert soup.find('a', href=lambda h: h and h.startswith(f'/feed/{number}/edit'))
        _response, soup = page(app, world, 'public feeds')
        assert soup.find('a', href=f'/feed/{number}/copy') and not soup.find('form', action=lambda a: a and '/delete' in a)

    def test_nobody_is_moved_on_by_a_timer(self, app, world):
        client = app.test_client()
        client.set_cookie('remote_instance_url', 'elsewhere.example', domain=app.config['SERVER_NAME'])
        page_text = client.get('/u/member/fediverse_redirect').get_data(as_text=True)
        assert 'href="https://elsewhere.example/@member@' in page_text and 'setTimeout' not in page_text

    def test_votes_are_a_table_with_bars(self, app, world, monkeypatch):
        real = user_routes.render_template
        row = SimpleNamespace(label='friend', user_id=1, sort_order=0, ups=3, downs=1, votes=4, pct=80, post_count=0, post_reply_count=0)
        rest = SimpleNamespace(label='Others', user_id=None, sort_order=1, ups=1, downs=0, votes=1, pct=20, post_count=0, post_reply_count=0)
        monkeypatch.setattr(user_routes, 'render_template', lambda name, **given: real(name, **{**given, 'votes_received': [row, rest]}))
        _response, soup = page(app, world, 'votes')
        first, second = soup.find(id='votes_received').tbody.find_all('tr')
        assert [td.get_text(strip=True) for td in first.find_all('td')[1:]] == ['3', '1', '80%']
        assert first.find(class_='m-votes-up')['style'] == '--m-bar: 75.0%' and first.find('a', href='/u/friend/voting_patterns')
        assert second.th.em and not second.th.a

    def test_the_note_has_its_emoji_and_its_script(self, app, world):
        _response, soup = page(app, world, 'note')
        assert len(soup.find(id='note_emoji').find_all('button', type='button')) == 24
        assert soup.find('script', src=lambda s: s and 'note_emoji' in s)


class TestPagesOfAService:
    """Pages a payment or another service leads to, given what their routes give them."""

    @pytest.fixture
    def shown(self, app, world, monkeypatch):
        """A function that renders `template` with `given` in both UIs and answers (classic, modern)."""
        def show(template, who='member', **given):
            real = user_routes.render_template
            monkeypatch.setattr(user_routes, 'render_template', lambda _name, **_given: real(template, **given))
            answer = []
            for ui in ('classic', 'modern'):
                configure(default_ui=ui, offer_modern_ui=True)
                response, soup = fetch(app, '/user/newsletter/1/x/unsubscribe', world.get(who))
                assert response.status_code == 200
                answer.append(soup)
            assert is_ported(answer[1])
            return answer
        return show

    def test_donating(self, shown):
        def offer(number, kind, **more):
            return SimpleNamespace(**{'id': number, 'kind': kind, 'title': f'Plan {number}', 'url': 'https://give.example',
                                      'amount_minor': 500, 'currency': 'usd', 'interval': 'month', **more})
        held = SimpleNamespace(id=9, offer_id=1, ends_at=None, current_period_end=datetime(2030, 1, 2))
        ended = SimpleNamespace(id=8, offer_id=2, ends_at=datetime(2030, 2, 3), current_period_end=None)
        given = dict(title='Donate', plans=[offer(1, 'subscription'), offer(2, 'link'), offer(3, 'payment', interval=None)],
                     subscriptions=[held, ended], titles={1: 'Plan 1'}, member=True, prepaid={1}, complimentary=False,
                     currency_name='US dollars')
        classic, modern = shown('user/choose_plan.html', **given)
        assert posting(classic) == posting(modern) and len(posting(modern)) == 3   # cancel one, and pay for either
        assert modern.find('a', href='https://give.example')
        for said in ('Paid until 2030-01-02', 'It runs until 2030-02-03', 'Pay for one month', 'US dollars'):
            assert said in modern.get_text()

    def test_a_visitor_logs_in_to_donate_regularly(self, shown):
        plan = SimpleNamespace(id=1, kind='subscription', title='Plan', amount_minor=None, currency='usd', interval='month')
        classic, modern = shown('user/choose_plan.html', who=None, title='Donate', plans=[plan], subscriptions=[], titles={},
                                member=False, prepaid=set(), complimentary=False, currency_name=None)
        assert modern.select('.m-person a[href^="/auth/login"]') and posting(classic) == posting(modern) == set()

    def test_choosing_an_account_and_the_password_shown_once(self, shown, world):
        service = SimpleNamespace(name='bluesky', variant_label=lambda variant: 'Bluesky')
        classic, modern = shown('user/connection_choose.html', title='Connected accounts', service=service, variant='', names=['ana', 'bo'])
        assert posting(classic) == posting(modern) and named(classic) == named(modern) == {'account'}
        assert [i['value'] for i in modern.find_all('input', attrs={'name': 'account'})] == ['0', '1']

    def test_an_app_password(self, shown, world):
        _classic, modern = shown('user/bluesky_app_password.html', title='App password', user=world['member'],
                                 handle='ana.example', password='abcd-efgh')  # noqa: S106 -- made up
        assert modern.find(id='app_password').get_text() == 'abcd-efgh'
