"""Server views (microblogs@<host>, one per server with microblogs here) in the All Communities list, /communities: the
query that makes their rows, its union with the communities, and the page's filters.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from sqlalchemy import event

from app import cache, db
from app.community.live import join_server_view
from app.models import BannedInstances, Community, CommunityBan, CommunityBlock, InstanceBlock, Site
from app.utils import utcnow
from tests.discovery_fixtures import fresh_cache  # noqa: F401
from tests.factories import make_community, make_instance, make_post, make_user
from tests.test_microblog_live import login
from tests.test_microblog_server_views import with_instance_details

pytestmark = pytest.mark.usefixtures('site', 'fresh_cache')


def server(live, host, posts=1):
    """`posts` microblogs in the microblogs community by an author on `host`."""
    instance = make_instance(host)
    author = make_user(instance, f'u_{host}')
    for n in range(posts):
        make_post(live.microblogs, author, f'https://{host}/statuses/{n}', microblog=True)
    return instance


def community(name, post_count):
    """A local community with `post_count` posts, to sort by."""
    row = make_community(name)
    row.post_count = post_count
    db.session.commit()
    return row


from app.community.server_view_list import (ServerView, _hydrate, like_pattern, paginate_union, parse_sort,
                                            server_view_select, view_side_allowed)


def view_rows(app, live, **kwargs):
    """The server views the select returns, by title."""
    with app.test_request_context():
        return {row.title: row for row in db.session.execute(server_view_select(live.microblogs.id, **kwargs)).all()}


def page(app, live, sort_by='post_count desc', n=1, per_page=50, view=True, query=None, **kwargs):
    """One page of the union, and the links of its items."""
    with app.test_request_context():
        communities = query if query is not None else Community.query.filter_by(banned=False)
        views = server_view_select(live.microblogs.id, **kwargs) if view else None
        result = paginate_union(communities, views, sort_by, n, per_page, live.microblogs)
        return result, [item.link() for item in result.items]


class TestServerViewSelect:
    """The rows for the server views: which servers get one, and its counts."""

    def test_one_row_per_server_with_its_counts(self, app, live):
        live.toot()
        live.toot(posted_at=utcnow() - timedelta(days=10), reply_count=3)

        row = view_rows(app, live)['microblogs@mastodon.example']

        assert row.community_id is None and row.instance_id == live.remote.id
        assert (row.subscriptions_count, row.post_count, row.post_reply_count, row.active_weekly) == (0, 2, 3, 1)
        assert row.last_active > row.created_at

    def test_local_deleted_banned_and_real_community_servers_are_left_out(self, app, live):
        make_post(live.microblogs, live.viewer, 'https://test.piefed.local/post/1', microblog=True)
        live.toot(deleted=True)
        server(live, 'banned.example')
        db.session.add(BannedInstances(domain='banned.example'))
        server(live, 'piefed.example')
        real = make_community('microblogs', host='piefed.example')
        real.ap_id = 'microblogs@piefed.example'
        db.session.commit()

        assert view_rows(app, live) == {}

    def test_a_ban_with_no_domain_does_not_hide_every_server(self, app, live):
        live.toot()
        db.session.add(BannedInstances(domain=None))
        db.session.commit()

        assert list(view_rows(app, live)) == ['microblogs@mastodon.example']

    def test_a_viewers_blocked_servers_are_left_out(self, app, live):
        live.toot()
        server(live, 'other.example')

        assert list(view_rows(app, live, blocked_instance_ids=[live.remote.id])) == ['microblogs@other.example']

    @pytest.mark.parametrize('search, expected', [
        ('microblogs', {'microblogs@mastodon.example', 'microblogs@security.example'}),
        ('Security', {'microblogs@security.example'}),
        ('%', set()),
        ('_', set()),
    ])
    def test_search_matches_the_title_literally(self, app, live, search, expected):
        live.toot()
        server(live, 'security.example')

        assert set(view_rows(app, live, search=search)) == expected

    def test_the_instance_filter_picks_one_host(self, app, live):
        live.toot()
        server(live, 'security.example')

        assert list(view_rows(app, live, host='Security.Example')) == ['microblogs@security.example']

    def test_excluded_keywords_hide_matching_titles(self, app, live):
        live.toot()
        server(live, 'security.example')

        assert list(view_rows(app, live, exclude_keywords=('MASTODON', ' ', '', '_'))) == \
            ['microblogs@security.example']

    def test_hosts_differing_only_by_case_are_one_row(self, app, live):
        server(live, 'Dup.example')
        server(live, 'dup.example')

        with app.test_request_context():
            titles = [row.title for row in db.session.execute(server_view_select(live.microblogs.id)).all()]

        assert titles.count('microblogs@dup.example') == 1


class TestHydrate:
    """Turning union rows back into communities and server views."""

    def test_skips_a_union_row_whose_community_is_gone(self, app, live):
        first = community('first', 2)
        last = community('last', 1)
        rows = [SimpleNamespace(community_id=first.id, instance_id=None),
                SimpleNamespace(community_id=999_999, instance_id=None),
                SimpleNamespace(community_id=last.id, instance_id=None)]

        with app.test_request_context():
            items = _hydrate(rows, live.microblogs)

        assert [item.id for item in items] == [first.id, last.id]


class TestPaginateUnion:
    """The page of the union: its order, totals and page numbers."""

    def test_a_non_empty_page_runs_the_union_once(self, app, live):
        live.toot()
        community('one', 3)
        statements = []

        def record(conn, cursor, statement, *rest):
            statements.append(statement)

        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            result, _ = page(app, live)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)

        assert result.total == Community.query.filter_by(banned=False).count() + 1
        assert len([s for s in statements if 'UNION ALL' in s.upper()]) == 1

    def test_an_empty_page_past_the_end_still_knows_the_total(self, app, live):
        live.toot()

        result, links = page(app, live, n=5, per_page=1)

        assert links == [] and result.total == Community.query.filter_by(banned=False).count() + 1

    def test_views_sort_among_communities(self, app, live):
        community('big', 5)
        community('small', 1)
        server(live, 'mid.example', posts=3)

        _, links = page(app, live, search='', sort_by='post_count desc')

        assert links.index('big') < links.index('microblogs@mid.example') < links.index('small')

    def test_items_are_communities_or_server_views(self, app, live):
        community('big', 5)
        live.toot()

        result, _ = page(app, live)

        kinds = {type(item) for item in result.items}
        assert kinds == {Community, ServerView}
        view = next(item for item in result.items if isinstance(item, ServerView))
        assert view.link() == view.display_name() == 'microblogs@mastodon.example'
        assert view.id is None and view.subscriptions_count == 0 and not view.nsfw and not view.nsfl
        assert view.is_server_view and view.instance.id == live.remote.id
        assert view.icon_image('tiny') == live.microblogs.icon_image('tiny')

    def test_pages_continue_without_gaps_or_repeats_when_keys_tie(self, app, live):
        for n in range(3):
            community(f'c{n}', 1)
        for n in range(3):
            server(live, f's{n}.example', posts=1)

        first, one = page(app, live, per_page=4)
        second, two = page(app, live, per_page=4, n=2)

        assert first.total == 7   # 3 communities + 3 views + the microblogs community itself
        assert len(one) == 4 and len(two) == 3 and not set(one) & set(two)
        assert first.has_next and not first.has_prev and first.next_num == 2 and first.prev_num is None
        assert second.has_prev and not second.has_next and second.prev_num == 1 and second.next_num is None

    def test_without_a_view_side_only_communities_are_listed(self, app, live):
        live.toot()

        _, links = page(app, live, view=False)

        assert not any(link.startswith('microblogs@') for link in links)

    def test_a_wildcard_ban_hides_the_view(self, app, live):
        server(live, 'evil.example')
        db.session.add(BannedInstances(domain='ev*l.example'))
        db.session.commit()

        _, links = page(app, live)

        assert 'microblogs@evil.example' not in links

    def test_a_page_below_one_is_page_one(self, app, live):
        result, _ = page(app, live, n=0)

        assert result.page == 1


class TestHelpers:
    """The sort and search parsing, and which filters leave server views out."""

    @pytest.mark.parametrize('sort_by, expected', [
        ('post_count desc', ('post_count', 'desc')),
        ('title', ('title', 'asc')),
        ('title ASC', ('title', 'asc')),
        ('', ('active_weekly', 'desc')),
        (None, ('active_weekly', 'desc')),
        ('nonsense desc', ('active_weekly', 'desc')),
        ('id desc', ('active_weekly', 'desc')),
    ])
    def test_parse_sort(self, sort_by, expected):
        assert parse_sort(sort_by) == expected

    def test_like_pattern_escapes_wildcards(self):
        assert like_pattern('a%b_c\\') == '%a\\%b\\_c\\\\%'

    base = dict(home_select='any', subscribe_select='any', topic_id=0, language_id=0, feed_id=0, platform='',
                nsfw='all')

    def test_the_view_side_is_allowed_by_default(self):
        assert view_side_allowed(**self.base)

    @pytest.mark.parametrize('change', [
        {'home_select': 'local'},
        {'topic_id': 3}, {'topic_id': -1}, {'language_id': 2}, {'feed_id': 1}, {'platform': 'peertube'},
        {'nsfw': 'yes'},
    ])
    def test_filters_a_view_cannot_match_drop_it(self, change):
        assert not view_side_allowed(**{**self.base, **change})

    @pytest.mark.parametrize('change', [{'home_select': 'remote'}, {'nsfw': 'no'}, {'subscribe_select': 'subscribed'},
                                        {'subscribe_select': 'not_subscribed'}])
    def test_filters_a_view_can_match_keep_it(self, change):
        assert view_side_allowed(**{**self.base, **change})


VIEW_LINK = 'href="/c/microblogs@mastodon.example"'


class TestTheList:
    """The list with instance details on: without them the server views are not listed (TestWithoutInstanceDetails)."""

    @pytest.fixture(autouse=True)
    def details(self, site, microblog_live_client, live):
        with_instance_details(microblog_live_client, live)

    def test_search_microblogs_lists_every_server_view(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')

        html = microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

        assert VIEW_LINK in html and 'href="/c/microblogs@security.example"' in html

    def test_a_host_search_finds_its_view(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')

        html = microblog_live_client.get('/communities?search=security').get_data(as_text=True)

        assert 'href="/c/microblogs@security.example"' in html and VIEW_LINK not in html

    def test_the_unfiltered_list_includes_views(self, microblog_live_client, live):
        live.toot()

        assert VIEW_LINK in microblog_live_client.get('/communities').get_data(as_text=True)

    def test_a_view_row_joins_the_server_view(self, microblog_live_client, live):
        # it joins the server view, never the microblogs community; tests/test_server_view_join.py covers Leave
        live.toot()
        login(microblog_live_client, live.viewer)

        html = microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

        assert VIEW_LINK in html
        assert '/community/microblogs@mastodon.example/subscribe' in html

    @pytest.mark.parametrize('query', ['home_select=local', 'topic_id=1',
                                       'language_id=1', 'feed_id=1', 'platform=peertube', 'nsfw=yes'])
    def test_filters_a_view_cannot_match_drop_views(self, microblog_live_client, live, query):
        live.toot()
        Site.query.first().enable_nsfw = True   # with NSFW hidden by the site or the viewer, nsfw=yes is ignored
        live.viewer.hide_nsfw = 0
        db.session.commit()
        cache.clear()   # the site settings are cached
        login(microblog_live_client, live.viewer)

        response = microblog_live_client.get(f'/communities?{query}')

        assert response.status_code == 200 and VIEW_LINK not in response.get_data(as_text=True)

    def test_subscribed_lists_the_server_views_the_viewer_joined_and_no_others(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')
        join_server_view(live.viewer.id, live.remote)
        login(microblog_live_client, live.viewer)

        html = microblog_live_client.get('/communities?subscribe_select=subscribed').get_data(as_text=True)

        assert VIEW_LINK in html and 'href="/c/microblogs@security.example"' not in html

    def test_not_subscribed_lists_the_server_views_the_viewer_has_not_joined(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')
        join_server_view(live.viewer.id, live.remote)
        login(microblog_live_client, live.viewer)

        html = microblog_live_client.get('/communities?subscribe_select=not_subscribed').get_data(as_text=True)

        assert VIEW_LINK not in html and 'href="/c/microblogs@security.example"' in html

    def test_subscribed_lists_no_server_view_for_a_viewer_who_joined_none(self, microblog_live_client, live):
        live.toot()
        login(microblog_live_client, live.viewer)

        assert VIEW_LINK not in microblog_live_client.get('/communities?subscribe_select=subscribed').get_data(as_text=True)

    @pytest.mark.parametrize('query', ['home_select=remote', 'nsfw=no', 'instance=mastodon.example'])
    def test_filters_a_view_can_match_keep_views(self, microblog_live_client, live, query):
        live.toot()

        assert VIEW_LINK in microblog_live_client.get(f'/communities?{query}').get_data(as_text=True)

    def test_a_blocked_server_is_not_listed_for_its_blocker(self, microblog_live_client, live):
        live.toot()
        db.session.add(InstanceBlock(user_id=live.viewer.id, instance_id=live.remote.id))
        db.session.commit()
        login(microblog_live_client, live.viewer)

        assert VIEW_LINK not in microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

    def test_a_community_search_takes_wildcards_literally(self, microblog_live_client, live):
        make_community('plain')

        assert 'href="/c/plain"' not in microblog_live_client.get('/communities?search=%25').get_data(as_text=True)

    @pytest.mark.parametrize('sort_by', ['', 'title asc', 'post_count desc', 'nonsense', '1; DROP TABLE x'])
    def test_every_sort_answers(self, microblog_live_client, live, sort_by):
        live.toot()

        assert microblog_live_client.get('/communities', query_string={'sort_by': sort_by}).status_code == 200

    def test_pagination_crosses_from_communities_to_views(self, microblog_live_client, live):
        for n in range(110):   # a signed-in page holds 100
            community(f'c{n:03d}', 100 + n)
        live.toot()

        first = microblog_live_client.get('/communities?sort_by=post_count desc').get_data(as_text=True)
        second = microblog_live_client.get('/communities?sort_by=post_count desc&page=2').get_data(as_text=True)

        assert VIEW_LINK not in first and 'page=2' in first
        assert VIEW_LINK in second

    def test_a_blocked_microblogs_community_hides_the_views(self, microblog_live_client, live):
        live.toot()
        db.session.add(CommunityBlock(user_id=live.viewer.id, community_id=live.microblogs.id))
        db.session.commit()
        login(microblog_live_client, live.viewer)

        assert VIEW_LINK not in microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

    def test_a_ban_from_the_microblogs_community_hides_the_views(self, microblog_live_client, live):
        live.toot()
        db.session.add(CommunityBan(user_id=live.viewer.id, community_id=live.microblogs.id))
        db.session.commit()
        login(microblog_live_client, live.viewer)

        assert VIEW_LINK not in microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

    def test_a_keyword_filter_hides_matching_views_only(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')
        live.viewer.community_keyword_filter = 'mastodon.example'
        db.session.commit()
        login(microblog_live_client, live.viewer)

        html = microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

        assert VIEW_LINK not in html and 'href="/c/microblogs@security.example"' in html

    def test_a_filtered_out_microblogs_community_hides_the_views(self, microblog_live_client, live):
        live.toot()
        live.viewer.community_keyword_filter = 'microblogs'
        db.session.commit()
        login(microblog_live_client, live.viewer)

        assert VIEW_LINK not in microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)


class TestWithoutInstanceDetails:
    """Every server view would read "microblogs", so none is listed."""

    def test_a_visitor_sees_no_server_view(self, microblog_live_client, live):
        live.toot()
        server(live, 'security.example')

        html = microblog_live_client.get('/communities?search=microblogs').get_data(as_text=True)

        assert 'href="/c/microblogs@' not in html
        assert 'href="/c/microblogs"' in html   # the microblogs community stands for them

    def test_a_viewer_without_details_sees_no_server_view(self, microblog_live_client, live):
        live.toot()
        live.viewer.private_key = 'a key'
        db.session.commit()
        login(microblog_live_client, live.viewer)

        assert 'href="/c/microblogs@' not in microblog_live_client.get('/communities').get_data(as_text=True)
