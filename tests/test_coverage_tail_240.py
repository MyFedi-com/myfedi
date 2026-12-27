"""Helpers in app/models.py: deleting an RSS feed, which deletes every post it made, the "large community" threshold, a
domain's blocks and warning icon, a filter's keywords, the site's activity counts, and how a feed names and links
itself.
"""
import contextlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g

from app import cache, db
from app.models import (Community, Domain, DomainBlock, Feed, Filter, Post, RssFeed,
                        RssFeedItem, Site, User, utcnow)
from tests.factories import make_community, make_instance, make_post, make_user


class _LockOnlyRedis:
    """Stands in for `app.redis_client`. fakeredis has no Lua scripting here, which redis-py's real `Lock.release()`
    needs.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):   # new content marks the site as active
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline)


class TestDeletingAnRssFeed:
    """An RssFeed makes a post for each item, and an item's `delete_dependencies` deletes its post."""

    @pytest.fixture
    def seeded(self, env, monkeypatch):
        monkeypatch.setattr('app.redis_client', _LockOnlyRedis())
        community = make_community('feedland')
        author = make_user(env.baseline.instance_local, 'feedbot', local=True)
        db.session.commit()
        feed = RssFeed(url='https://news.example/rss', title='A Feed',
                       community_id=community.id, check_frequency=60)
        db.session.add(feed)
        db.session.commit()
        first = make_post(community, author, ap_id='https://test.piefed.local/r/1',
                          title='an imported story')
        second = make_post(community, author, ap_id='https://test.piefed.local/r/2',
                           title='another imported story')
        db.session.add_all([
            RssFeedItem(feed_id=feed.id, guid='guid-1', post_id=first.id),
            RssFeedItem(feed_id=feed.id, guid='guid-2', post_id=second.id),
        ])
        db.session.commit()
        env.feed = feed
        env.posts = [first, second]
        env.community = community
        env.author = author
        return env

    def test_deleting_the_feed_deletes_every_post_it_created(self, seeded):
        post_ids = [post.id for post in seeded.posts]

        seeded.feed.delete_dependencies()

        for post_id in post_ids:
            assert db.session.get(Post, post_id) is None

    def test_an_item_with_no_post_is_harmless(self, seeded):
        """The importer records an item without a post when it decides not to make one. The loop must go on to the
        other items.

        An item whose post was deleted cannot exist: the foreign key forbids it.
        """
        orphan = RssFeedItem(feed_id=seeded.feed.id, guid='guid-3', post_id=None)
        db.session.add(orphan)
        db.session.commit()
        post_ids = [post.id for post in seeded.posts]

        seeded.feed.delete_dependencies()

        for existing in post_ids:
            assert db.session.get(Post, existing) is None

    def test_one_item_deletes_only_its_own_post(self, seeded):
        """An item deletes its own post, not the feed's."""
        item = RssFeedItem.query.filter_by(guid='guid-1').one()
        kept = seeded.posts[1].id

        item.delete_dependencies()

        assert db.session.get(Post, seeded.posts[0].id) is None
        assert db.session.get(Post, kept) is not None


class TestTheLargeCommunityThreshold:
    """The average number of subscribers of the top 15% of communities, cached for an hour."""

    @pytest.fixture
    def real_cache(self, app, monkeypatch):
        """Swap the suite's NullCache for one that stores. With the NullCache every read misses, so a test of caching
        would prove nothing.
        """
        from cachelib import SimpleCache

        monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
        return cache

    @pytest.fixture
    def seeded(self, env, real_cache):
        cache.delete('large_community_subscribers')
        for n, count in enumerate([1000, 500, 100, 50, 10, 5, 1]):
            community = make_community(f'sized{n}')
            community.subscriptions_count = count
        db.session.commit()
        yield env
        cache.delete('large_community_subscribers')

    def _value(self):
        from app.models import _large_community_subscribers

        return _large_community_subscribers()

    def test_it_averages_only_the_biggest_communities(self, seeded):
        """Of these seven, only the largest is in the top 15%, so the answer is its own count. The average of all seven
        is far lower.
        """
        assert float(self._value()) == pytest.approx(1000.0)

    def test_a_banned_community_is_not_counted(self, seeded):
        """Nobody can reach a banned community, so it must not move the threshold."""
        biggest = Community.query.filter_by(name='sized0').one()
        biggest.banned = True
        db.session.commit()
        cache.delete('large_community_subscribers')

        assert float(self._value()) == pytest.approx(500.0)

    def test_a_community_with_no_subscribers_is_not_counted(self, seeded):
        """Empty communities would fill up the 15%, and pull the average down."""
        for n in range(20):
            empty = make_community(f'empty{n}')
            empty.subscriptions_count = 0
        db.session.commit()
        cache.delete('large_community_subscribers')

        assert float(self._value()) == pytest.approx(1000.0)

    def test_the_answer_is_cached(self, seeded):
        """The data behind the cache is changed, which shows that the cache is read and not only written."""
        first = float(self._value())

        biggest = Community.query.filter_by(name='sized0').one()
        biggest.subscriptions_count = 999999
        db.session.commit()

        assert float(self._value()) == pytest.approx(first)
        cache.delete('large_community_subscribers')
        assert float(self._value()) != pytest.approx(first)


class TestDomainHelpers:

    @pytest.fixture
    def seeded(self, env):
        domain = Domain(name='news.example', post_count=0)
        db.session.add(domain)
        db.session.commit()
        env.domain = domain
        env.reader = make_user(env.baseline.instance_local, 'domainreader', local=True)
        db.session.commit()
        return env

    def test_a_domain_is_blocked_only_for_the_user_who_blocked_it(self, seeded):
        """The second account shows that the user is part of the lookup."""
        other = make_user(seeded.baseline.instance_local, 'otherreader', local=True)
        db.session.commit()
        db.session.add(DomainBlock(domain_id=seeded.domain.id, user_id=seeded.reader.id))
        db.session.commit()

        assert seeded.domain.blocked_by(seeded.reader) is True
        assert seeded.domain.blocked_by(other) is False

    @pytest.mark.parametrize('warning_type,expected', [
        (None, 'fe-warning red'),
        (0, 'fe-warning red'),
        (1, 'fe-context green'),
        (2, 'fe-recommended red'),
    ])
    def test_the_warning_icon_matches_the_warning_type(self, seeded, warning_type,
                                                       expected):
        """The class sets the icon and its colour: green for context, red for the others. The column is nullable, and a
        domain without a type counts as a warning.
        """
        seeded.domain.warning_type = warning_type
        db.session.commit()

        assert seeded.domain.type_to_class() == expected

    def test_an_unknown_warning_type_renders_no_icon(self, seeded):
        seeded.domain.warning_type = 99
        db.session.commit()

        assert seeded.domain.type_to_class() == ''


class TestAFiltersKeywords:
    """Keywords are stored one per line, and shown in the edit form with commas."""

    def _filter(self, env, keywords):
        user = make_user(env.baseline.instance_local, f'filterer{abs(hash(keywords))%1000}',
                         local=True)
        db.session.commit()
        row = Filter(title='a filter', user_id=user.id, keywords=keywords)
        db.session.add(row)
        db.session.commit()
        return row

    def test_newlines_become_commas(self, env):
        assert self._filter(env, 'spam\nscam\nnonsense').keywords_string() == \
            'spam, scam, nonsense'

    def test_surrounding_whitespace_is_stripped(self, env):
        assert self._filter(env, '  spam  \n scam ').keywords_string() == 'spam, scam'

    @pytest.mark.parametrize('stored', [None, ''])
    def test_no_keywords_is_an_empty_string(self, env, stored):
        """The column is nullable."""
        assert self._filter(env, stored).keywords_string() == ''


class TestTheSiteActivityCounts:
    """`active_now` counts local, verified accounts. The four `all_active_*` counts take remote and unverified ones
    too. None counts a banned or deleted account. Each is a query of its own, so each can be wrong on its own.
    """

    @pytest.fixture
    def seeded(self, env):
        def account(name, **fields):
            user = make_user(env.baseline.instance_local, name, local=True)
            user.verified = True
            for key, value in fields.items():
                setattr(user, key, value)
            db.session.commit()
            return user

        # Every account made before is moved out of every window, so only the ones below are counted.
        for user in User.query.all():
            user.last_seen = utcnow() - timedelta(days=400)
        db.session.commit()

        env.now = account('seenjustnow', last_seen=utcnow())
        env.yesterday = account('seenyesterday',
                                last_seen=utcnow() - timedelta(days=2))
        env.banned = account('seenbutbanned', last_seen=utcnow(), banned=True)
        env.deleted = account('seenbutdeleted', last_seen=utcnow(), deleted=True)
        env.unverified = account('seenbutunverified', last_seen=utcnow(),
                                 verified=False)
        peer = make_instance('countpeer.example')
        remote = make_user(peer, 'seenbutremote')
        remote.last_seen = utcnow()
        remote.verified = True
        db.session.commit()
        env.remote = remote
        return env

    def test_active_now_counts_only_local_verified_accounts(self, seeded):
        """The banned, deleted, unverified and remote accounts are each excluded by a condition of their own."""
        assert seeded.site.active_now() == 1

    @pytest.mark.parametrize('method,expected', [
        ('all_active_daily', 3),
        ('all_active_weekly', 4),
        ('all_active_monthly', 4),
        ('all_active_6monthly', 4),
    ])
    def test_the_all_active_counts_widen_with_their_window(self, seeded, method,
                                                           expected):
        """Three were seen today: the local verified account, the remote one and the unverified one. The wider windows
        add the one seen two days ago.
        """
        assert getattr(seeded.site, method)() == expected

    def test_a_banned_or_deleted_account_is_in_none_of_them(self, seeded):
        """Unbanning one account raises the counts, so it was the ban that kept it out."""
        before = [seeded.site.all_active_daily(), seeded.site.all_active_weekly()]
        seeded.banned.banned = False
        db.session.commit()
        after = [seeded.site.all_active_daily(), seeded.site.all_active_weekly()]

        assert after == [before[0] + 1, before[1] + 1]


class TestHowAFeedNamesItself:

    @pytest.fixture
    def seeded(self, env):
        peer = make_instance('feedpeer.example')
        remote = Feed(name='remotefeed', title='Remote Feed', instance_id=peer.id,
                      ap_id='remotefeed@feedpeer.example',
                      ap_domain='feedpeer.example',
                      ap_profile_id='https://feedpeer.example/f/remotefeed',
                      ap_public_url='https://feedpeer.example/f/remotefeed')
        local = Feed(name='localfeed', title='Local Feed', instance_id=1,
                     ap_profile_id='https://test.piefed.local/f/localfeed',
                     ap_public_url='https://test.piefed.local/f/localfeed')
        db.session.add_all([remote, local])
        db.session.commit()
        env.remote = remote
        env.local = local
        return env

    def test_a_remote_feed_shows_its_host(self, seeded):
        """Feeds on two instances can have the same title, so a remote one also shows its host."""
        assert seeded.remote.display_name() == 'Remote Feed@feedpeer.example'
        assert seeded.local.display_name() == 'Local Feed'

    def test_a_remote_feeds_link_is_its_handle_in_lower_case(self, seeded):
        """The link goes into an address, where `/f/RemoteFeed@Host` and `/f/remotefeed@host` are the same feed."""
        seeded.remote.ap_id = 'RemoteFeed@FeedPeer.Example'
        db.session.commit()

        assert seeded.remote.link() == 'remotefeed@feedpeer.example'
        assert seeded.local.link() == 'localfeed'

    def test_a_remote_feed_has_a_local_url_on_this_instance(self, seeded):
        """A reader here browses a remote feed on this instance, not at its home."""
        assert seeded.remote.local_url().startswith(
            seeded.app.config['SERVER_URL'] + '/f/')
        assert seeded.remote.local_url().endswith('remotefeed@feedpeer.example')
        assert seeded.local.local_url() == 'https://test.piefed.local/f/localfeed'
