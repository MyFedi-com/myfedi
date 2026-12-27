"""The block and ban lists in `app/utils.py`, the admin's phrase and referrer lists, and the refusals in front of two
outbound fetches (`opengraph_parse` and `url_to_thumbnail_file`).
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from flask import g

from app import db
from app.models import (CommunityBan, CommunityBlock, DomainBlock, Domain, InstanceBan,
                        InstanceBlock, Site, UserBlock)
from app.utils import banned_instances, blocked_communities, blocked_domains, blocked_instances, \
    blocked_or_banned_instances, blocked_phrases, blocked_referrers, blocked_users, communities_banned_from, \
    opengraph_parse, url_to_thumbnail_file
from app.capped_fetch import MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS, _capped_get
from tests.factories import make_community, make_instance, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, site=g.site, baseline=api_baseline)


ANONYMOUS = 0

LIST_HELPERS = [communities_banned_from, blocked_domains, blocked_communities,
                blocked_or_banned_instances, blocked_instances, blocked_users,
                banned_instances]


class TestWhatAnAnonymousViewerBlocks:
    """An anonymous viewer has the id 0, and each helper returns early for it."""

    @pytest.fixture
    def seeded(self, env):
        """A row in every table behind the helpers, so an answer of `[]` is not just an empty database."""
        viewer = make_user(env.baseline.instance_local, 'blocker', local=True)
        target = make_user(env.baseline.instance_local, 'blocked', local=True)
        community = make_community('blockedland')
        peer = make_instance('blocked.example')
        domain = Domain(name='blocked.example', post_count=0)
        db.session.add(domain)
        db.session.commit()
        db.session.add_all([
            CommunityBan(user_id=viewer.id, community_id=community.id),
            CommunityBlock(user_id=viewer.id, community_id=community.id),
            DomainBlock(user_id=viewer.id, domain_id=domain.id),
            InstanceBlock(user_id=viewer.id, instance_id=peer.id),
            InstanceBan(user_id=viewer.id, instance_id=peer.id),
            UserBlock(blocker_id=viewer.id, blocked_id=target.id),
        ])
        db.session.commit()
        env.viewer = viewer
        env.target = target
        env.community = community
        env.peer = peer
        env.domain = domain
        return env

    @pytest.mark.parametrize('helper', LIST_HELPERS,
                             ids=[helper.__name__ for helper in LIST_HELPERS])
    def test_an_anonymous_viewer_has_nothing_blocked(self, seeded, helper):
        """No account has id 0, so the guard only saves the query. The next test shows that the same rows do count for
        their owner.
        """
        assert helper(ANONYMOUS) == []

    def test_a_signed_in_viewer_gets_their_own_lists(self, seeded):
        """The control: a helper that always answered `[]` would be a block that does not apply."""
        viewer_id = seeded.viewer.id

        assert communities_banned_from(viewer_id) == [seeded.community.id]
        assert blocked_communities(viewer_id) == [seeded.community.id]
        assert blocked_domains(viewer_id) == [seeded.domain.id]
        assert blocked_instances(viewer_id) == [seeded.peer.id]
        assert banned_instances(viewer_id) == [seeded.peer.id]
        assert blocked_users(viewer_id) == [seeded.target.id]

    def test_blocked_or_banned_instances_is_the_union_of_the_two(self, seeded):
        """The blocks a viewer made, plus the bans instances made against them. Duplicates are kept."""
        assert sorted(blocked_or_banned_instances(seeded.viewer.id)) == \
            [seeded.peer.id, seeded.peer.id]

    def test_a_community_ban_on_another_instance_counts_too(self, seeded):
        """An instance that banned the viewer hides all its communities, even ones that never banned them directly."""
        theirs = make_community('theirland', host='blocked.example')
        theirs.instance_id = seeded.peer.id
        db.session.commit()

        assert theirs.id in communities_banned_from(seeded.viewer.id)


class TestThePhrasesAnAdminBlocks:
    """These are checked against incoming posts, so a phrase that silently fails to match is a filter that does nothing.
    """

    def _phrases(self, env, value):
        env.site.blocked_phrases = value
        db.session.commit()
        return blocked_phrases()

    def test_each_line_is_a_phrase(self, env):
        assert self._phrases(env, 'buy now\nfree money') == ['buy now', 'free money']

    def test_a_windows_line_ending_is_trimmed(self, env):
        """A textarea submits CRLF. An untrimmed carriage return would make every phrase but the last match nothing."""
        assert self._phrases(env, 'buy now\r\nfree money\r\n') == ['buy now',
                                                                  'free money']

    def test_blank_lines_are_skipped(self, env):
        """An empty phrase is in every text, so a stray blank line would block every post."""
        assert self._phrases(env, 'buy now\n\n\nfree money') == ['buy now', 'free money']

    def test_an_unset_list_is_empty(self, env):
        assert self._phrases(env, None) == []
        assert self._phrases(env, '') == []


class TestTheReferrersAnAdminDeclines:
    """`blocked_referrers`, read from the setting an admin edits as lines of text."""

    def _referrers(self, env, value):
        env.site.auto_decline_referrers = value
        db.session.commit()
        return blocked_referrers()

    def test_each_line_is_a_referrer(self, env):
        assert self._referrers(env, 'spam.example\nscam.example') == ['spam.example',
                                                                     'scam.example']

    def test_blank_lines_are_skipped(self, env):
        assert self._referrers(env, 'spam.example\n\n') == ['spam.example']

    def test_an_unset_list_is_empty(self, env):
        assert self._referrers(env, None) == []


class TestReadingAPagesOpengraph:
    """`opengraph_parse` reads the meta tags of a URL a peer put in a post, and answers None for anything it cannot
    read.
    """

    def test_an_empty_url_is_refused_without_fetching(self, env):
        with patch('app.utils.parse_page') as parse:
            assert opengraph_parse('') is None

        assert parse.call_count == 0

    def test_a_query_string_is_dropped_before_fetching(self, env):
        """A tracking query is not passed on to the site being fetched."""
        fetched = []
        with patch('app.utils.parse_page',
                   side_effect=lambda url: fetched.append(url) or {'og:title': 'x'}):
            opengraph_parse('https://news.example/story?utm_source=piefed&id=7')

        assert fetched == ['https://news.example/story']

    def test_a_failure_answers_none(self, env):
        with patch('app.utils.parse_page', side_effect=Exception('unreachable')):
            assert opengraph_parse('https://news.example/story') is None

    def test_the_parsed_tags_are_returned_unchanged(self, env):
        """The control: the refusals above would also hold for a function that always answered None."""
        with patch('app.utils.parse_page', return_value={'og:image': 'https://x/y.png'}):
            assert opengraph_parse('https://news.example/story') == {
                'og:image': 'https://x/y.png'}


class TestFetchingARemoteThumbnail:
    """`url_to_thumbnail_file` downloads an image a peer named."""

    def test_a_uri_this_instance_refuses_is_not_fetched(self, env):
        """The server-side request forgery guard must run before any request, so this asserts on the fetch."""
        with patch('app.utils._capped_get') as fetch:
            assert url_to_thumbnail_file('https://thing.local/image.png') is None

        assert fetch.call_count == 0

    def test_a_failed_request_answers_none(self, env, http_mock):
        http_mock.get('https://news.example/image.png').mock(side_effect=httpx.ConnectError('no route to host'))

        assert url_to_thumbnail_file('https://news.example/image.png') is None

    def test_the_fetch_is_capped_and_does_not_follow_a_redirect(self, env, http_mock):
        """No route serves the Location, so following it would error the test."""
        route = http_mock.get('https://news.example/image.png').respond(
            302, headers={'Location': 'https://elsewhere.example/image.png'})

        with patch('app.utils._capped_get', wraps=_capped_get) as fetch:
            assert url_to_thumbnail_file('https://news.example/image.png') is None

        assert fetch.call_args.kwargs == {'timeout': 5, 'max_bytes': MEDIA_MAX_BYTES,
                                          'max_seconds': MEDIA_MAX_SECONDS}
        assert route.call_count == 1

    def test_the_slow_host_gets_a_longer_timeout(self, env):
        """`washingtonpost.com` is hardcoded to wait longer than the five seconds other hosts get."""
        timeouts = []

        def record(url, timeout=None, **caps):
            timeouts.append(timeout)
            raise httpx.ConnectError('stop here')

        with patch('app.utils._capped_get', side_effect=record):
            url_to_thumbnail_file('https://www.washingtonpost.com/i.png')
            url_to_thumbnail_file('https://news.example/i.png')

        assert timeouts == [15, 5]
