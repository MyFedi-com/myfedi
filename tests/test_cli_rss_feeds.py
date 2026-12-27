"""`flask rss-feeds` (app/cli.py), which send-queue runs each minute when RSS_FEEDS is set. Each due feed is fetched,
following one redirect, and skipped when nothing changed (304, or the same ETag); each new item becomes a link post by
the feed_bot account. A feed's first fetch only records the items it already has, so a new feed does not flood its
community.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape

import pytest

from app import cli, db
from app.constants import POST_TYPE_LINK
from app.models import Post, RssFeed, RssFeedItem, SiteDomain, User, utcnow
from tests.factories import make_community, make_instance, make_site, make_user


def rss(*items):
    """An RSS 2.0 channel; each item is (guid or None, link or None, title or None, description)."""
    body = ''.join(
        '<item>'
        + (f'<title>{title}</title>' if title else '')
        + (f'<link>{escape(link)}</link>' if link else '')
        + (f'<guid isPermaLink="false">{guid}</guid>' if guid else '')
        + '<pubDate>Sat, 12 Dec 2026 06:00:00 +0000</pubDate>'
        + f'<description><![CDATA[{description}]]></description>'
        + '</item>'
        for guid, link, title, description in items)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel><title>Example blog</title>'
            '<link>https://blog.example/</link><description>Notes</description>'
            f'<lastBuildDate>Sat, 12 Dec 2026 06:00:00 +0000</lastBuildDate>{body}</channel></rss>').encode()


def atom(*entries):
    """An Atom 1.0 feed; each entry is (id, link, title, summary)."""
    body = ''.join(f'<entry><id>{entry_id}</id><title>{title}</title><link href="{link}"/>'
                   f'<updated>2026-12-12T06:00:00Z</updated><summary>{summary}</summary></entry>'
                   for entry_id, link, title, summary in entries)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom"><title>Example</title>'
            '<id>urn:uuid:60a76c80-d399-11d9-b93C-0003939e0af6</id><updated>2026-12-12T06:00:00Z</updated>'
            f'{body}</feed>').encode()


OLD = ('https://blog.example/?p=1', 'https://blog.example/first', 'First', '<p>The first post.</p>')
NEW = ('https://blog.example/?p=2', 'https://blog.example/second?utm_source=rss&utm_medium=feed&page=2',
       'Second', '<p>The <b>second</b> post.</p>')


@pytest.fixture
def pages(http_mock):
    """The linked pages, for the HEAD make_post sends to learn a link's type."""
    http_mock.head(url__startswith='https://blog.example/').respond(200, headers={'Content-Type': 'text/html'})
    return http_mock


def response(status=200, content=b'', **headers):
    return Mock(status_code=status, content=content, headers=headers)


@pytest.fixture
def feeds(app, db_session, monkeypatch):
    """A community with one due feed. `serve` queues the answers to the next fetches, an exception among them being
    raised; `fetched` lists the urls asked for.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    make_site()
    if SiteDomain.query.filter_by(is_primary=True).first() is None:
        db.session.add(SiteDomain(domain='test.piefed.local', scheme='https', is_primary=True))
        db.session.commit()
    make_user(instance, 'founder', local=True)
    community = make_community('news')
    feed = RssFeed(community_id=community.id, title='Example blog', url='https://blog.example/feed/',
                   check_frequency=60, next_check=utcnow() - timedelta(minutes=1))
    db.session.add(feed)
    db.session.commit()
    fetched = []

    def serve(*responses):
        queue = list(responses)

        def get_request(url, **kwargs):
            fetched.append(url)
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr('app.cli.get_request', get_request)
    monkeypatch.setattr('app.shared.post.task_selector', lambda *args, **kwargs: None)
    cli.register(app)
    return SimpleNamespace(community=community, feed=feed, serve=serve, fetched=fetched, instance=instance)


def run(app):
    result = app.test_cli_runner().invoke(args=['rss-feeds'])
    db.session.expire_all()
    return result


def feed_row(feeds):
    return db.session.get(RssFeed, feeds.feed.id)


def guids(feeds):
    """Each recorded item as (its key, whether it was posted)."""
    return sorted((item.guid, item.post_id is not None) for item in RssFeedItem.query.filter_by(feed_id=feeds.feed.id))


def test_the_first_fetch_records_the_items_without_posting_and_makes_the_feed_bot(app, feeds):
    feeds.serve(response(200, rss(OLD, NEW), ETag='W/"5f2"', **{'Last-Modified': 'Sat, 12 Dec 2026 06:00:00 GMT'}))

    result = run(app)

    assert result.exit_code == 0, result.exception
    assert guids(feeds) == [(OLD[0], False), (NEW[0], False)]
    assert Post.query.count() == 0
    bot = User.query.filter_by(user_name='feed_bot').one()
    assert bot.bot and bot.verified and not bot.searchable and not bot.newsletter
    assert bot.ap_profile_id == 'https://test.piefed.local/u/feed_bot'
    row = feed_row(feeds)
    assert row.etag == '"5f2"'
    assert row.last_modified == 'Sat, 12 Dec 2026 06:00:00 GMT'
    assert row.next_check > utcnow() + timedelta(minutes=59) and row.error_count == 0


def test_a_new_item_becomes_a_link_post_and_known_items_are_skipped(app, feeds, pages):
    feeds.serve(response(200, rss(OLD)), response(200, rss(NEW, OLD)))
    run(app)
    feed_row(feeds).next_check = utcnow() - timedelta(minutes=1)
    db.session.commit()

    run(app)

    post = Post.query.one()
    assert post.community_id == feeds.community.id and post.type == POST_TYPE_LINK
    assert post.title == 'Second'
    assert post.url == 'https://blog.example/second?page=2'  # tracking parameters are stripped
    assert post.body == 'The second post.'
    assert post.author.user_name == 'feed_bot'
    assert guids(feeds) == [(OLD[0], False), (NEW[0], True)]


def test_an_atom_feed_and_items_identified_by_link_or_by_hash(app, feeds, pages):
    """What tells a known item from a new one: an Atom entry's id, an RSS item's guid, else its link, else a sha256 of
    its title, date and description.
    """
    feeds.serve(response(200, rss((None, 'https://blog.example/only-link', 'Linked', 'x'),
                                  (None, None, 'Bare', 'no link at all'))))
    run(app)

    keys = [guid for guid, _ in guids(feeds)]
    assert 'https://blog.example/only-link' in keys
    hashed = [key for key in keys if key != 'https://blog.example/only-link']
    assert len(hashed) == 1 and len(hashed[0]) == 64 and int(hashed[0], 16) >= 0

    feeds.serve(response(200, atom(('tag:blog.example,2026:1', 'https://blog.example/a', 'Atom entry', 'Hi'))))
    feed_row(feeds).next_check = utcnow() - timedelta(minutes=1)
    db.session.commit()
    run(app)

    assert Post.query.one().title == 'Atom entry'
    assert ('tag:blog.example,2026:1', True) in guids(feeds)


def test_an_untitled_item_is_posted_as_untitled(app, feeds, pages):
    feeds.serve(response(200, rss(OLD)), response(200, rss((None, 'https://blog.example/notitle', None, 'text'), OLD)))
    run(app)
    feed_row(feeds).next_check = utcnow() - timedelta(minutes=1)
    db.session.commit()

    run(app)

    assert Post.query.one().title == 'Untitled'


def test_not_modified_resets_the_error_count_and_waits(app, feeds):
    feeds.feed.error_count = 4
    db.session.commit()
    feeds.serve(response(304))

    run(app)

    row = feed_row(feeds)
    assert row.error_count == 0 and row.next_check > utcnow() + timedelta(minutes=59)
    assert guids(feeds) == []


@pytest.mark.parametrize('status', [404, 500])
def test_an_error_answer_counts_an_error_and_waits(app, feeds, status):
    feeds.serve(response(status))

    run(app)

    row = feed_row(feeds)
    assert row.error_count == 1 and row.last_error is not None
    assert row.next_check > utcnow() + timedelta(minutes=59)


def test_one_redirect_is_followed(app, feeds):
    feeds.serve(response(302, Location='https://blog.example/new-feed/'), response(200, rss(OLD)))

    run(app)

    assert feeds.fetched == ['https://blog.example/feed/', 'https://blog.example/new-feed/']
    assert guids(feeds) == [(OLD[0], False)]


@pytest.mark.parametrize('after, errors', [(304, 0), (410, 1)])
def test_a_redirect_to_not_modified_or_to_an_error(app, feeds, after, errors):
    feeds.feed.error_count = 0
    db.session.commit()
    feeds.serve(response(302, Location='https://blog.example/new-feed/'), response(after))

    run(app)

    row = feed_row(feeds)
    assert row.error_count == errors and row.next_check > utcnow() + timedelta(minutes=59)
    assert guids(feeds) == []


@pytest.mark.parametrize('stored, served', [('"5f2"', '"5f2"'), ('"5f2-gzip"', '"5f2-gzip"'), ('W/"5f2"', '"5f2"-br'),
                                            ('"5f2"-deflate', 'W/"5f2"')])
def test_an_unchanged_etag_is_skipped_though_the_server_sent_a_body(app, feeds, stored, served):
    """Some servers never answer 304. The comparison drops a weak prefix and a compression suffix after the closing
    quote; the suffix Apache's mod_deflate writes inside the quotes is compared as it is.
    """
    feeds.feed.etag = stored
    feeds.feed.error_count = 2
    db.session.commit()
    feeds.serve(response(200, rss(OLD), etag=served))

    run(app)

    assert guids(feeds) == [] and feed_row(feeds).error_count == 0


def test_a_changed_etag_is_stored_and_the_body_read(app, feeds):
    feeds.feed.etag = '"old"'
    db.session.commit()
    feeds.serve(response(200, rss(OLD), ETag='"new"-compress'))

    run(app)

    assert feed_row(feeds).etag == '"new"' and guids(feeds) == [(OLD[0], False)]


@pytest.mark.parametrize('content', [b'', b'<html><body>Not a feed</body></html>',
                                     b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'])
def test_an_empty_body_or_a_feed_without_items_adds_nothing(app, feeds, content):
    feeds.serve(response(200, content))

    result = run(app)

    assert result.exit_code == 0
    assert guids(feeds) == [] and feed_row(feeds).next_check > utcnow()


def test_a_fetch_that_raises_counts_an_error(app, feeds):
    feeds.serve(ConnectionError('connection reset'))

    result = run(app)

    assert result.exit_code == 0
    row = feed_row(feeds)
    assert row.error_count == 1 and row.last_error is not None


def test_an_item_that_cannot_be_posted_is_recorded_and_the_rest_go_on(app, feeds, pages, monkeypatch):
    """A refused item is remembered without a post, so it is not tried again every minute."""
    feeds.serve(response(200, rss(OLD)), response(200, rss(NEW, ('urn:3', 'https://blog.example/third', 'Third', 'x'),
                                                           OLD)))
    run(app)
    feed_row(feeds).next_check = utcnow() - timedelta(minutes=1)
    db.session.commit()
    real = cli.make_post

    def make_post(input, **kwargs):
        if input['title'] == 'Second':
            raise Exception('rate_limited')
        return real(input, **kwargs)
    monkeypatch.setattr('app.cli.make_post', make_post)

    run(app)

    assert guids(feeds) == [(OLD[0], False), (NEW[0], False), ('urn:3', True)]
    assert [post.title for post in Post.query.all()] == ['Third']


@pytest.mark.parametrize('column, value', [('error_count', 30), ('next_check', 'later')])
def test_a_feed_not_due_or_failing_thirty_times_is_not_fetched(app, feeds, column, value):
    setattr(feeds.feed, column, utcnow() + timedelta(minutes=5) if value == 'later' else value)
    db.session.commit()
    feeds.serve()

    run(app)

    assert feeds.fetched == []


def test_an_existing_feed_bot_is_reused(app, feeds):
    bot = make_user(feeds.instance, 'feed_bot', local=True, with_keys=True)
    feeds.serve(response(200, rss(OLD)))

    run(app)

    assert User.query.filter_by(user_name='feed_bot').one().id == bot.id


def test_send_queue_runs_the_feeds_only_when_rss_feeds_is_set(app, feeds, monkeypatch):
    monkeypatch.setattr('app.cli.sleep', lambda seconds: None)
    feeds.serve(response(304))

    monkeypatch.setitem(app.config, 'RSS_FEEDS', False)
    app.test_cli_runner().invoke(args=['send-queue'])
    assert feeds.fetched == []

    monkeypatch.setitem(app.config, 'RSS_FEEDS', True)
    result = app.test_cli_runner().invoke(args=['send-queue'])
    assert result.exception is None, result.exception
    assert feeds.fetched == ['https://blog.example/feed/']


def test_a_make_post_that_returns_the_post_alone_is_recorded_too(app, feeds, monkeypatch):
    """make_post answers (user id, post) for the API; the command accepts a bare post as well."""
    feeds.serve(response(200, rss(OLD)), response(200, rss(NEW, OLD)))
    run(app)
    feed_row(feeds).next_check = utcnow() - timedelta(minutes=1)
    db.session.commit()
    made = []

    def make_post(input, community, **kwargs):
        post = Post(title=input['title'], community_id=community.id, user_id=1, instance_id=1)
        db.session.add(post)
        db.session.flush()
        made.append(post.id)
        return post
    monkeypatch.setattr('app.cli.make_post', make_post)

    run(app)

    assert RssFeedItem.query.filter_by(guid=NEW[0]).one().post_id == made[0]
