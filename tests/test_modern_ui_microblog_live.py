"""Live in Microblog mode's timelines: the Live option on Following, This server and Federated, and the classic Live
fragments answering the modern page with timeline entries.

The timelines reuse classic Live: the same availability rules (live_available, home_live_available), the same fragment
routes, cursor and SSE feed keys, and live_feed.js. The markup differs, only for a modern page, and so does Following's
cursor, which counts replies too.
"""
import pytest

from app import db
from app.constants import POST_STATUS_REVIEWING
from app.models import Post, PostBoost, PostReply, User, utcnow
from tests.factories import make_post, make_post_reply, make_user, make_user_block
from tests.test_modern_ui import configure
from tests.test_modern_ui_microblog import HOST, signed_in, soup_of
from tests.test_modern_ui_microblog import world as microblog_world   # noqa: F401 (a fixture, asked for below)
from tests.test_modern_ui_pages import fetch

pytestmark = pytest.mark.usefixtures('site')
PAGE = {'X-PF-UI': 'modern'}   # what live_feed.js sends from a modern page
TABS = {'following': '/timeline', 'local': '/timeline/local', 'federated': '/timeline/federated'}


@pytest.fixture
def world(request):
    """tests/test_modern_ui_microblog.py's world: a member who follows a remote friend, and `note` to post."""
    return request.getfixturevalue('microblog_world')


def live_list(soup):
    """The timeline's list when it is live, else None."""
    return soup.find('ol', id='m-timeline', attrs={'data-live-feed': True})


class TestTheOption:
    """Who is offered the Live link, and where."""
    @pytest.mark.parametrize('tab', list(TABS))
    def test_a_member_is_offered_live(self, app, world, tab):
        _response, soup = fetch(app, TABS[tab], world['member'])
        link = soup.find('a', id='live_link')
        assert link['href'] == TABS[tab] + '?live=1' and link.get_text(strip=True) == 'Live'
        assert link['aria-label'].startswith('Live')   # the visible word starts the name (WCAG 2.5.3)
        assert not live_list(soup) and not soup.find(id='live_status')
        assert not soup.find('script', src=lambda v: v and 'live_feed.js' in v)

    @pytest.mark.parametrize('tab', ['local', 'federated'])
    def test_a_visitor_is_not(self, app, world, tab):
        world['note'](world['member'])
        response, soup = fetch(app, TABS[tab] + '?live=1')
        assert response.status_code == 200 and soup.find('article', class_='m-note')
        assert not soup.find('a', id='live_link') and not live_list(soup) and not soup.find(id='live_status')

    @pytest.mark.parametrize('tab', list(TABS))
    def test_a_later_page_is_the_plain_page_with_the_option(self, app, world, tab):
        for minutes in range(25):
            world['note'](world['member'], minutes + 1)   # this server's, so on every tab
        client, _token = signed_in(app, world['member'])
        older = soup_of(client.get(TABS[tab])).find('li', class_='m-timeline-more').find('a')['href']
        soup = soup_of(client.get(older + '&live=1'))
        assert soup.find('article', class_='m-note') and not live_list(soup) and not soup.find(id='live_status')
        assert soup.find('a', id='live_link')['href'] == TABS[tab] + '?live=1'

    def test_a_private_microblogs_community_offers_its_non_members_nothing(self, app, world):
        world['microblogs'].private = True
        db.session.commit()
        founder = User.query.filter_by(user_name='founder').one()
        for tab in ('local', 'federated'):
            _response, soup = fetch(app, TABS[tab] + '?live=1', founder)
            assert not soup.find('a', id='live_link') and not live_list(soup), tab
        _response, soup = fetch(app, TABS['following'] + '?live=1', founder)
        assert live_list(soup)   # Following is the home page's Subscribed tab, which has no such rule

    def test_no_microblogs_community_offers_nothing(self, app, world):
        world['microblogs'].kind = 'normal'
        db.session.commit()
        _response, soup = fetch(app, TABS['federated'] + '?live=1', world['member'])
        assert not soup.find('a', id='live_link') and not live_list(soup)


class TestTheLivePage:
    """A timeline with `?live=1`: what live_feed.js reads from it, and what stays as it was."""
    @pytest.mark.parametrize('tab, posts_url, key', [
        ('following', '/home/live_posts/subscribed?timeline=following', 'microblog'),
        ('local', '/community/microblogs/live/posts?timeline=local', 'microblog'),
        ('federated', '/community/microblogs/live/posts?timeline=federated', 'microblog')])
    def test_the_list_is_live(self, app, world, monkeypatch, tab, posts_url, key):
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notifs.example')
        older = world['note'](world['member'], 3)
        newest = world['note'](world['member'], 1)
        _response, soup = fetch(app, TABS[tab] + '?live=1', world['member'])
        feed = live_list(soup)
        assert feed['data-posts-url'] == posts_url and feed['data-live-item'] == 'm-timeline-entry'
        assert feed['data-cursor'] == str(max(older.id, newest.id)) + ('.0' if tab == 'following' else '')
        assert feed['data-sse-url'] == 'https://notifs.example/live/stream?feed=' + key.format(id=world['microblogs'].id)
        assert (feed['data-str-live'], feed['data-str-paused'], feed['data-str-new-posts']) == \
            ('Live', 'Paused', 'New posts: %d')
        assert [li['id'] for li in feed.find_all('li', class_='m-timeline-entry')] == \
            [f'entry-post-{newest.id}', f'entry-post-{older.id}']
        status = soup.find(id='live_status')
        assert status['role'] == 'status' and status.get_text() == 'Live'   # announced politely, as classic's
        pill = soup.find('button', id='live_pill')
        assert pill.has_attr('hidden') and pill['type'] == 'button'
        stop = soup.find('a', id='live_stop')
        assert stop['href'] == TABS[tab] and stop.get_text(strip=True) == 'Stop live updates'
        assert not soup.find('a', id='live_link')
        assert soup.find('script', src=lambda v: v and 'live_feed.js' in v)
        box = soup.find('details', id='m-composer-box')   # folded, so the arriving notes show
        assert not box.has_attr('open') and box.find('form', id='m-composer')

    def test_without_a_notification_server_it_polls(self, app, world, monkeypatch):
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', '')
        _response, soup = fetch(app, TABS['federated'] + '?live=1', world['member'])
        feed = live_list(soup)
        assert feed['data-sse-url'] == '' and feed['data-cursor'] == '0'   # an empty timeline starts at the beginning

    def test_the_cursor_is_the_newest_post_on_the_page(self, app, world):
        group_post = make_post(world['community'], world['member'], f'https://{HOST}/p/boosted', title='A DISCUSSION')
        note = world['note'](world['friend'], 30)
        db.session.add(PostBoost(user_id=world['friend'].id, post_id=group_post.id, created_at=utcnow()))
        db.session.commit()
        _response, soup = fetch(app, TABS['following'] + '?live=1', world['member'])
        feed = live_list(soup)
        assert feed['data-cursor'] == f'{note.id}.0'   # Following's own newest post: a boosted Group post is none
        assert [li['id'] for li in feed.find_all('li', class_='m-timeline-entry')][0].startswith('entry-boost-')

    def test_older_posts_and_the_composer_stay(self, app, world):
        for minutes in range(25):
            world['note'](world['friend'], minutes + 1)
        _response, soup = fetch(app, TABS['following'] + '?live=1', world['member'])
        assert live_list(soup).find('li', class_='m-timeline-more')   # live_feed.js trims entries, never this
        assert soup.find('form', id='m-composer')

    @pytest.mark.parametrize('choice, shown', [('open', True), ('closed', False), ('sideways', False)])
    def test_the_post_box_follows_the_members_last_choice(self, app, world, choice, shown):
        # opened to post on one live tab, it stays open on the next; an unknown value keeps live's folded default
        client, _token = signed_in(app, world['member'])
        client.set_cookie('m_composer_box', choice, domain=HOST)
        soup = soup_of(client.get(TABS['federated'] + '?live=1'))
        live_list(soup)
        assert soup.find('details', id='m-composer-box').has_attr('open') is shown


class TestTheFragment:
    """The Live routes' answers to a modern page: entries, cursor and what is left out."""
    def get(self, app, user, url, headers=PAGE):
        """Get the fragment as `user`, by default as a modern page's script asks."""
        client, _token = signed_in(app, user)
        return client.get(url, headers=headers)

    def test_federated_answers_with_timeline_entries(self, app, world):
        mine = world['note'](world['member'], 2)
        theirs = world['note'](world['friend'], 1)
        response = self.get(app, world['member'], '/community/microblogs/live/posts?after=0&timeline=federated')
        assert response.status_code == 200 and response.headers['X-Live-Cursor'] == str(max(mine.id, theirs.id))
        soup = soup_of(response)
        assert not soup.find('html') and not soup.find(class_='post_teaser') and not soup.find(class_='m-post')
        assert [li['id'] for li in soup.find_all('li', class_='m-timeline-entry', recursive=False)] == \
            [f'entry-post-{theirs.id}', f'entry-post-{mine.id}']
        card = soup.find('article', id=f'note-p{theirs.id}')
        assert card['class'] == ['m-note'] and card.find('form', action=f'/post/{theirs.id}/upvote/default')

    def test_local_leaves_other_servers_out_but_moves_past_them(self, app, world):
        mine = world['note'](world['member'], 2)
        theirs = world['note'](world['friend'], 1)
        response = self.get(app, world['member'], '/community/microblogs/live/posts?after=0&timeline=local')
        assert response.headers['X-Live-Cursor'] == str(theirs.id)
        assert [li['id'] for li in soup_of(response).find_all('li')] == [f'entry-post-{mine.id}']

    def test_following_is_the_people_followed_not_the_subscribed_tab(self, app, world):
        theirs = world['note'](world['friend'], 1)
        group_post = make_post(world['community'], world['member'], f'https://{HOST}/p/group', title='A GROUP POST')
        response = self.get(app, world['member'], '/home/live_posts/subscribed?after=0.0&timeline=following')
        assert response.status_code == 200 and response.headers['X-Live-Cursor'] == f'{theirs.id}.0'
        assert [li['id'] for li in soup_of(response).find_all('li')] == [f'entry-post-{theirs.id}']
        classic = self.get(app, world['member'], '/home/live_posts/subscribed?after=0', headers={})
        assert f'id="post_{group_post.id}"' in classic.get_data(as_text=True)   # the Subscribed tab has it

    def test_nothing_the_page_would_hide_arrives(self, app, world):
        world['note'](world['friend'], 1, site_hidden_at=utcnow())
        world['note'](world['friend'], 1, status=POST_STATUS_REVIEWING)
        blocked = world['note'](world['friend'], 1)
        make_user_block(world['member'], world['friend'])
        for url in ('/community/microblogs/live/posts?after=0&timeline=federated',
                    '/home/live_posts/subscribed?after=0.0&timeline=following'):
            response = self.get(app, world['member'], url)
            assert response.status_code in (200, 204), url
            assert f'note-p{blocked.id}' not in response.get_data(as_text=True), url
            assert not soup_of(response).find('li'), url

    def test_all_filtered_out_still_moves_the_cursor(self, app, world):
        theirs = world['note'](world['friend'], 1)
        response = self.get(app, world['member'], '/community/microblogs/live/posts?after=0&timeline=local')
        assert response.status_code == 200 and response.get_data(as_text=True).strip() == ''
        assert response.headers['X-Live-Cursor'] == str(theirs.id)

    def test_nothing_new_is_204(self, app, world):
        theirs = world['note'](world['friend'], 1)
        for url in (f'/community/microblogs/live/posts?after={theirs.id}&timeline=federated',
                    f'/home/live_posts/subscribed?after={theirs.id}.0&timeline=following'):
            assert self.get(app, world['member'], url).status_code == 204, url

    @pytest.mark.parametrize('url, headers, ui', [
        ('/community/microblogs/live/posts?after=0&timeline=federated', {}, 'modern'),             # no modern page asked
        ('/community/microblogs/live/posts?after=0&timeline=federated', {'HX-Request': 'true'}, 'modern'),
        ('/community/microblogs/live/posts?after=0&timeline=federated', PAGE, 'classic'),          # a classic viewer
        ('/community/microblogs/live/posts?after=0&timeline=following', PAGE, 'modern'),           # not this route's tab
        ('/community/microblogs/live/posts?after=0&timeline=nonsense', PAGE, 'modern'),
        ('/community/microblogs/live/posts?after=0', PAGE, 'modern'),
        ('/home/live_posts/subscribed?after=0&timeline=following', {}, 'modern'),
        ('/home/live_posts/subscribed?after=0&timeline=following', PAGE, 'classic'),
        ('/home/live_posts/subscribed?after=0&timeline=local', PAGE, 'modern'),
        ('/home/live_posts/all?after=0&timeline=following', PAGE, 'modern')])              # not the Subscribed tab
    def test_otherwise_the_fragment_is_unchanged(self, app, world, url, headers, ui):
        """The Live view's own cards, never timeline entries, whatever `timeline` says, unless a modern page asks for one of
        the route's own tabs."""
        theirs = world['note'](world['friend'], 1)
        configure(default_ui=ui)
        response = self.get(app, world['member'], url, headers=headers)
        html = response.get_data(as_text=True)
        assert 'm-timeline-entry' not in html
        shown = f'post_{theirs.id}' in html or f'id="note-p{theirs.id}"' in html   # a classic teaser, or a modern note card
        if url.startswith('/home/live_posts/all'):   # All leaves microblogs out
            assert response.status_code in (200, 204) and not shown
        else:
            assert response.status_code == 200 and shown


class TestTheAnnouncer:
    """The pill's count is announced through its own polite status region, in every Live view: classic (its live bar,
    shared by home, community and tag pages), modern Community mode and Microblog mode.
    """

    @pytest.mark.parametrize('ui, path, hidden', [
        ('classic', '/home/live/subscribed', 'visually-hidden'),
        ('classic', '/c/microblogs?sort=live', 'visually-hidden'),
        ('modern', '/home/live/subscribed', 'm-visually-hidden'),
        ('modern', '/c/microblogs?sort=live', 'm-visually-hidden'),
        ('modern', '/timeline/local?live=1', 'm-visually-hidden'),
        ('modern', '/timeline?live=1', 'm-visually-hidden')])
    def test_every_live_view_has_one(self, app, world, ui, path, hidden):
        configure(default_ui=ui)
        response, soup = fetch(app, path, world['member'])
        assert response.status_code == 200
        announcer = soup.find(id='live_announce')
        assert announcer['role'] == 'status' and hidden in announcer['class'] and announcer.get_text() == ''
        assert soup.find(id='live_pill') and announcer.find_parent() is not soup.find(id='live_pill')
        assert not soup.find(id='live_pill').has_attr('aria-live')

    def test_a_page_that_is_not_live_has_none(self, app, world):
        _response, soup = fetch(app, '/timeline/local', world['member'])
        assert not soup.find(id='live_announce')


class TestTheMicroblogsCommunity:
    """The microblogs community in the modern UI lists its posts as notes, and its Live (classic's, `?sort=live`) feeds
    that list. Its fragment answers with notes, as Federated's (a server view's posts are a part of Federated).
    """

    @pytest.mark.parametrize('path, actor', [('/c/microblogs?sort=live', 'microblogs'),
                                             ('/c/microblogs@remote.example?sort=live', 'microblogs@remote.example')])
    def test_its_notes_are_the_live_list(self, app, world, path, actor):
        theirs = world['note'](world['friend'], 2)
        _response, soup = fetch(app, path, world['member'])
        feed = soup.find('ol', class_='m-timeline', attrs={'data-live-feed': True})
        assert feed['data-live-item'] == 'm-timeline-entry'
        assert feed['data-posts-url'] == f'/community/{actor}/live/posts?timeline=federated'
        assert feed['data-cursor'] == str(theirs.id)
        assert [li['id'] for li in feed.find_all('li', class_='m-timeline-entry')] == [f'entry-post-{theirs.id}']
        assert soup.find(id='live_status') and soup.find('script', src=lambda v: v and 'live_feed.js' in v)

    def test_not_live_it_is_a_plain_list(self, app, world):
        world['note'](world['friend'], 2)
        _response, soup = fetch(app, '/c/microblogs', world['member'])
        assert soup.find('ol', class_='m-timeline') and not soup.find(attrs={'data-live-feed': True})

    def test_a_server_views_fragment_is_that_servers_notes(self, app, world):
        theirs = world['note'](world['friend'], 2)
        world['note'](world['member'], 1)
        client, _token = signed_in(app, world['member'])
        response = client.get('/community/microblogs@remote.example/live/posts?after=0&timeline=federated', headers=PAGE)
        assert response.status_code == 200 and response.headers['X-Live-Cursor'] == str(theirs.id)
        assert [li['id'] for li in soup_of(response).find_all('li')] == [f'entry-post-{theirs.id}']



class TestFollowingReplies:
    """Following's Live brings replies too: its own fragment answer, with a cursor of the newest post and reply the
    viewer was shown, `<post id>.<reply id>`, past only rows they may see.
    """
    URL = '/home/live_posts/subscribed?timeline=following&after='

    def get(self, app, user, after):
        """Following's fragment after this cursor, as `user`'s modern page asks for it."""
        client, _token = signed_in(app, user)
        return client.get(self.URL + after, headers=PAGE)

    def test_the_page_starts_at_the_newest_post_and_reply(self, app, world, monkeypatch):
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notifs.example')
        root = world['note'](world['friend'], 5)
        reply = make_post_reply(root, world['friend'], 'a reply')
        _response, soup = fetch(app, '/timeline?live=1', world['member'])
        feed = live_list(soup)
        assert feed['data-cursor'] == f'{root.id}.{reply.id}'
        assert feed['data-sse-url'] == 'https://notifs.example/live/stream?feed=microblog'

    def test_a_new_reply_arrives_as_a_conversation(self, app, world):
        root = world['note'](world['friend'], 5)
        response = self.get(app, world['member'], f'{root.id}.0')
        assert response.status_code == 204
        reply = make_post_reply(root, world['friend'], 'a reply')
        reply.body_html = '<p>a reply</p>'
        db.session.commit()
        response = self.get(app, world['member'], f'{root.id}.0')
        assert response.status_code == 200 and response.headers['X-Live-Cursor'] == f'{root.id}.{reply.id}'
        item = soup_of(response).find('li', class_='m-timeline-entry')
        assert item['id'] == f'entry-reply-{reply.id}'
        assert item.find('article', id=f'note-r{reply.id}') and item.find('article', id=f'note-p{root.id}')
        assert self.get(app, world['member'], f'{root.id}.{reply.id}').status_code == 204

    def test_posts_of_the_tab_arrive_and_the_viewers_own_too(self, app, world):
        theirs = world['note'](world['friend'], 2)
        mine = world['note'](world['member'], 1)
        make_post(world['community'], world['member'], f'https://{HOST}/p/group', title='A GROUP POST')
        response = self.get(app, world['member'], '0.0')
        assert response.headers['X-Live-Cursor'] == f'{max(theirs.id, mine.id)}.0'   # never the Group post's id
        assert [li['id'] for li in soup_of(response).find_all('li')] == [f'entry-post-{mine.id}', f'entry-post-{theirs.id}']

    def test_a_reply_outside_the_tab_tells_nothing(self, app, world):
        root = world['note'](world['friend'], 5)
        stranger = make_user(world['friend'].instance, 'stranger')
        for visibility in ('public', 'followers'):
            outside = make_post_reply(root, stranger, 'not from anyone followed')
            outside.visibility = visibility
            db.session.commit()
        response = self.get(app, world['member'], f'{root.id}.0')
        assert response.status_code == 204 and 'X-Live-Cursor' not in response.headers

    @pytest.mark.parametrize('after', ['', '5', '1.2.3', 'a.b', '1.', '.1', '-1.2', '1.-2', '\u0663.1', '1 .2',
                                       '99999999999.1', '1.99999999999', '2147483648.0'])
    def test_any_other_cursor_is_refused(self, app, world, after):
        assert self.get(app, world['member'], after).status_code == 400

    def test_the_classic_fragment_keeps_its_own_cursor(self, app, world):
        client, _token = signed_in(app, world['member'])
        assert client.get('/home/live_posts/subscribed?after=1.2').status_code == 400   # classic: an id only
        assert client.get('/home/live_posts/subscribed?after=0&timeline=following').status_code in (200, 204)


class TestReplyWakeUps:
    """A new public reply in a microblogs conversation wakes Following's Live views (feed `microblog`) once its
    transaction commits; the message is a wake-up and nothing more (app.community.live)."""

    @pytest.fixture
    def published(self, app, monkeypatch):
        """The list of what was published to Redis, with a pipeline that records instead of sending."""
        calls = []

        class Pipeline:
            def publish(self, channel, data):
                calls.append((channel, data))

            def execute(self):
                calls.append('execute')

        class Connection:
            def pipeline(self):
                return Pipeline()

        monkeypatch.setattr('app.utils.get_redis_connection', Connection)
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notifs.example')
        return calls

    def reply(self, post, author, **columns):
        """Add a reply without committing; `columns` sets any of its columns."""
        row = PostReply(user_id=author.id, post_id=post.id, community_id=post.community_id,
                        instance_id=author.instance_id, body='hi', body_html='<p>hi</p>', posted_at=utcnow(),
                        deleted=False)
        for name, value in columns.items():
            setattr(row, name, value)
        db.session.add(row)
        return row

    def test_a_public_reply_wakes_microblog_after_the_commit(self, app, world, published):
        root = world['note'](world['friend'], 5)
        published.clear()
        self.reply(root, world['friend'])
        db.session.flush()
        assert published == []                          # not before the commit
        db.session.commit()
        assert published == [('live:microblog', '{}'), 'execute']
        db.session.commit()                             # told once
        assert published == [('live:microblog', '{}'), 'execute']

    @pytest.mark.parametrize('columns', [{'visibility': 'followers'}, {'deleted': True}])
    def test_a_reply_the_feed_would_not_list_does_not(self, app, world, published, columns):
        root = world['note'](world['friend'], 5)
        published.clear()
        self.reply(root, world['friend'], **columns)
        db.session.commit()
        assert published == []

    def test_a_reply_in_a_group_does_not(self, app, world, published):
        published.clear()
        self.reply(world['post'], world['member'])
        db.session.commit()
        assert published == []

    def test_a_rolled_back_reply_is_forgotten(self, app, world, published):
        root = world['note'](world['friend'], 5)
        published.clear()
        self.reply(root, world['friend'])
        db.session.flush()
        db.session.rollback()
        db.session.commit()
        assert published == []

    def test_a_savepoint_is_not_the_commit(self, app, world, published):
        root = world['note'](world['friend'], 5)
        published.clear()
        with db.session.begin_nested():
            self.reply(root, world['friend'])
        assert published == []
        db.session.commit()
        assert published == [('live:microblog', '{}'), 'execute']

    def test_without_a_notification_server_nothing_is_noted(self, app, world, published, monkeypatch):
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', '')
        root = world['note'](world['friend'], 5)
        published.clear()
        self.reply(root, world['friend'])
        db.session.commit()
        assert published == []

    def test_a_redis_failure_is_logged_not_raised(self, app, world, published, monkeypatch, caplog):
        def broken():
            raise ConnectionError('redis is down')
        monkeypatch.setattr('app.utils.get_redis_connection', broken)
        root = world['note'](world['friend'], 5)
        self.reply(root, world['friend'])
        db.session.commit()
        assert 'Live feed wake-up not sent' in caplog.text

    def test_a_microblog_post_wakes_microblog_too(self, app, world, published):
        from app.community.live import live_feed_keys
        root = world['note'](world['friend'], 5)
        assert 'microblog' in live_feed_keys(root, world['microblogs'], backfill=False)
        assert 'microblog' not in live_feed_keys(world['post'], world['community'], backfill=False)


class TestLiveEntriesTranslate:
    """What arrives live is the page's own markup, so a note in another language than the viewer's carries its
    Translate (an htmx button, which live_feed.js hands to htmx.process with the rest of the entry)."""

    @pytest.fixture
    def foreign(self, app, world, monkeypatch):
        """A translation service is configured and the member reads English; `french` is another language to post in."""
        from app.models import Language
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://lt.test')
        english = Language.query.filter_by(code='en').first() or Language(code='en', name='English')
        french = Language.query.filter_by(code='fr').first() or Language(code='fr', name='French')
        db.session.add_all([english, french])
        db.session.commit()
        world['member'].language_id = english.id
        db.session.commit()
        world.update(french=french)
        return world

    @pytest.mark.parametrize('url', ['/community/microblogs/live/posts?after=0&timeline=federated',
                                     '/home/live_posts/subscribed?after=0.0&timeline=following'])
    def test_a_live_post_offers_translate(self, app, foreign, url):
        post = foreign['note'](foreign['friend'], 2, language_id=foreign['french'].id)
        client, _token = signed_in(app, foreign['member'])
        card = soup_of(client.get(url, headers=PAGE)).find('article', id=f'note-p{post.id}')
        button = card.find('button', class_='m-note-translate')
        assert button['hx-post'] == f'/post/{post.id}/translate?card=note'

    def test_a_live_reply_offers_translate(self, app, foreign):
        root = foreign['note'](foreign['friend'], 5)
        reply = make_post_reply(root, foreign['friend'], 'une réponse')
        reply.language_id = foreign['french'].id
        db.session.commit()
        client, _token = signed_in(app, foreign['member'])
        response = client.get(f'/home/live_posts/subscribed?after={root.id}.0&timeline=following', headers=PAGE)
        button = soup_of(response).find('article', id=f'note-r{reply.id}').find('button', class_='m-note-translate')
        assert button['hx-post'].startswith(f'/post_reply/{reply.id}/translate?') and \
            button['hx-post'].endswith('card=note')


def test_the_composers_new_note_carries_its_entry_id(app, world):
    """The note the composer puts at the top of the timeline is named as Live names it, so Live never adds it twice."""
    client, token = signed_in(app, world['member'])
    response = client.post('/timeline/post', data={'body': 'from the composer', 'visibility': 'public',
                                                   'csrf_token': token}, headers={'HX-Request': 'true', **PAGE})
    post = Post.query.filter_by(user_id=world['member'].id).order_by(Post.id.desc()).first()
    item = soup_of(response).find('ol', attrs={'hx-swap-oob': 'afterbegin:#m-timeline'}).find('li')
    assert item['id'] == f'entry-post-{post.id}' and 'm-timeline-entry' in item['class']


class TestCalmReading:
    """The calm reading style has no Live, so the timelines offer none and a Live URL is plain."""

    @pytest.mark.parametrize('tab', list(TABS))
    def test_a_calm_reader_is_not_offered_live(self, app, world, tab):
        world['member'].reading_style = 'calm'
        db.session.commit()
        _response, soup = fetch(app, TABS[tab] + '?live=1', world['member'])
        assert not soup.find('a', id='live_link') and not live_list(soup) and not soup.find(id='live_status')
