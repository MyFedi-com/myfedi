"""Helpers in app/utils.py: the two blocklists this instance downloads, how alike two accounts' upvotes are,
translation by LibreTranslate, and which accounts are in a country where NSFW content is restricted.
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from flask import g

from app import cache, db
from app.models import Site, User
from app.utils import jaccard_similarity, libretranslate_string, retrieve_block_list, retrieve_peertube_block_list, \
    user_in_restricted_country, user2_cache
from app.capped_fetch import FETCH_MAX_BYTES
from tests.factories import (make_community, make_community_member, make_post,
                             make_post_reply, make_post_reply_vote, make_post_vote,
                             make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, site=g.site, baseline=api_baseline)


BLOCK_LIST_URL = ('https://raw.githubusercontent.com/rimu/no-qanon/master/'
                  'domains.txt')
PEERTUBE_URL = ('https://peertube_isolation.frama.io/list/'
                'peertube_isolation.json')


class TestDownloadingTheDomainBlockList:
    """`retrieve_block_list` returns the list's text, from which `flask init-db` fills the banned domains, or None when
    there is none to read.
    """

    def test_the_body_is_returned_when_the_fetch_succeeds(self, env, http_mock):
        http_mock.get(BLOCK_LIST_URL).respond(200, text='bad.example\nworse.example\n')

        assert retrieve_block_list() == 'bad.example\nworse.example\n'

    def test_a_failed_request_answers_none_rather_than_an_empty_list(self, env,
                                                                    http_mock):
        http_mock.get(BLOCK_LIST_URL).mock(
            side_effect=httpx.ConnectError('no route to host'))

        assert retrieve_block_list() is None

    def test_a_body_over_the_cap_answers_none(self, env, http_mock):
        """It is refused rather than buffered whole."""
        http_mock.get(BLOCK_LIST_URL).respond(200, content=b'x' * (FETCH_MAX_BYTES + 1))

        assert retrieve_block_list() is None

    def test_the_one_second_timeout_is_kept(self, env, http_mock):
        route = http_mock.get(BLOCK_LIST_URL).respond(200, text='bad.example\n')

        retrieve_block_list()

        assert route.calls[0].request.extensions['timeout']['read'] == 1

    def test_a_non_200_answers_nothing_at_all(self, env, http_mock):
        http_mock.get(BLOCK_LIST_URL).respond(404, text='not found')

        assert retrieve_block_list() is None


class TestDownloadingThePeertubeBlockList:
    """The list is JSON: rows of `{'value': domain}`, joined into one domain per line."""

    def test_the_values_are_joined_into_one_list(self, env, http_mock):
        http_mock.get(PEERTUBE_URL).respond(
            200, json={'data': [{'value': 'one.example'},
                                {'value': 'two.example'}]})

        assert retrieve_peertube_block_list() == 'one.example\ntwo.example'

    def test_the_trailing_newline_is_stripped(self, env, http_mock):
        http_mock.get(PEERTUBE_URL).respond(200, json={'data': [{'value': 'one.example'}]})

        assert retrieve_peertube_block_list() == 'one.example'

    def test_a_body_over_the_cap_answers_none(self, env, http_mock):
        http_mock.get(PEERTUBE_URL).respond(200, content=b'x' * (FETCH_MAX_BYTES + 1))

        assert retrieve_peertube_block_list() is None

    def test_the_one_second_timeout_is_kept(self, env, http_mock):
        route = http_mock.get(PEERTUBE_URL).respond(200, json={'data': []})

        retrieve_peertube_block_list()

        assert route.calls[0].request.extensions['timeout']['read'] == 1

    def test_a_failed_request_answers_none(self, env, http_mock):
        http_mock.get(PEERTUBE_URL).mock(
            side_effect=httpx.ConnectError('no route to host'))

        assert retrieve_peertube_block_list() is None

    def test_a_non_200_answers_an_empty_string(self, env, http_mock):
        """None means no answer at all, and an empty string any other status. The PeerTube filter takes both as a list
        that could not be read.
        """
        http_mock.get(PEERTUBE_URL).respond(500, json={})

        assert retrieve_peertube_block_list() == ''


class TestHowAlikeTwoAccountsAre:
    """`jaccard_similarity` compares the things two accounts upvoted, keyed `post/<id>` and `reply/<id>`, and answers a
    percentage, or 0 for an account with too few upvotes to judge.
    """

    @pytest.fixture
    def seeded(self, env):
        user2_cache.clear()
        community = make_community('similarland')
        author = make_user(env.baseline.instance_local, 'similarauthor', local=True)
        other = make_user(env.baseline.instance_local, 'theother', local=True)
        db.session.commit()
        make_community_member(author, community)
        posts = [make_post(community, author,
                           ap_id=f'https://test.piefed.local/s/{n}', title=f'post {n}')
                 for n in range(16)]
        db.session.commit()
        env.community = community
        env.author = author
        env.other = other
        env.posts = posts
        yield env
        user2_cache.clear()

    def _upvote(self, env, user, posts):
        for post in posts:
            make_post_vote(user, post, 1.0)
        db.session.commit()

    def test_two_accounts_that_upvoted_the_same_things_are_a_hundred_percent(self,
                                                                            seeded):
        self._upvote(seeded, seeded.other, seeded.posts[:13])
        mine = {f'post/{post.id}' for post in seeded.posts[:13]}

        assert jaccard_similarity(mine, seeded.other.id) == 100

    def test_a_half_overlap_is_a_third(self, seeded):
        """Jaccard divides by the union: ten shared out of sixteen is 62.5%, where dividing by one account's thirteen
        would give 77%.
        """
        self._upvote(seeded, seeded.other, seeded.posts[:13])
        mine = {f'post/{post.id}' for post in seeded.posts[3:16]}

        assert jaccard_similarity(mine, seeded.other.id) == pytest.approx(62.5)

    def test_an_account_with_too_few_upvotes_scores_zero(self, seeded):
        """Among a few upvotes a high similarity means nothing: two accounts that share a single one would score 100%.
        """
        self._upvote(seeded, seeded.other, seeded.posts[:12])
        mine = {f'post/{post.id}' for post in seeded.posts[:12]}

        assert jaccard_similarity(mine, seeded.other.id) == 0

    def test_replies_count_as_well_as_posts(self, seeded):
        """The prefixes keep a post and a reply with the same id apart."""
        reply_ids = []
        for n in range(13):
            reply = make_post_reply(seeded.posts[0], seeded.author, body=f'reply {n}')
            db.session.commit()
            make_post_reply_vote(seeded.other, reply, 1.0)
            reply_ids.append(reply.id)
        db.session.commit()
        mine = {f'reply/{reply_id}' for reply_id in reply_ids}

        assert jaccard_similarity(mine, seeded.other.id) == 100

    def test_the_second_accounts_upvotes_are_cached(self, seeded):
        """`user2_cache` is a module-level dict that lives as long as the process. The votes behind it are changed,
        which shows that it is read.
        """
        self._upvote(seeded, seeded.other, seeded.posts[:13])
        mine = {f'post/{post.id}' for post in seeded.posts[:13]}
        first = jaccard_similarity(mine, seeded.other.id)

        self._upvote(seeded, seeded.other, seeded.posts[13:16])

        assert jaccard_similarity(mine, seeded.other.id) == first
        user2_cache.clear()
        assert jaccard_similarity(mine, seeded.other.id) != first


class TestTranslatingAString:

    @pytest.fixture
    def real_cache(self, app, monkeypatch):
        from cachelib import SimpleCache

        monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
        return cache

    @pytest.fixture
    def endpoint(self, app, monkeypatch):
        monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://translate.example:5000')
        return 'http://translate.example:5000/translate'

    def test_the_translated_text_is_returned(self, env, real_cache):
        with patch('app.utils.LibreTranslateAPI') as api:
            api.return_value.translate.return_value = 'bonjour'

            assert libretranslate_string('hello', 'en', 'fr') == 'bonjour'

    def test_a_failure_is_logged_and_answered_with_an_empty_string(self, env,
                                                                   real_cache):
        """The endpoint is somebody else's server, and its failure must not break the page that asked."""
        with patch('app.utils.LibreTranslateAPI',
                   side_effect=Exception('the endpoint is down')):
            assert libretranslate_string('hello', 'en', 'fr') == ''

    def test_a_rejected_request_is_one_error_line_without_a_traceback(self, env, real_cache, endpoint, http_mock, caplog):
        """LibreTranslate answers 400 for a language pair it has no model for. That is its answer, not a bug here."""
        http_mock.post(endpoint).respond(
            400, json={'error': 'zz is not supported'})

        assert libretranslate_string('hello', 'zz', 'en') == ''

        record, = [r for r in caplog.records if r.name == env.app.logger.name]
        assert record.levelname == 'ERROR'
        assert record.exc_info is None
        assert '400' in record.getMessage()
        assert 'zz is not supported' in record.getMessage()
        assert 'zz->en' in record.getMessage()

    def test_a_non_json_rejection_logs_its_body_shortened(self, env, real_cache, endpoint, http_mock, caplog):
        http_mock.post(endpoint).respond(
            502, text='Bad Gateway' + 'x' * 1000)

        assert libretranslate_string('hello', 'en', 'fr') == ''

        record, = [r for r in caplog.records if r.name == env.app.logger.name]
        assert record.exc_info is None
        assert '502' in record.getMessage() and 'Bad Gateway' in record.getMessage()
        assert len(record.getMessage()) < 400

    def test_a_json_rejection_that_is_not_an_object_logs_its_body(self, env, real_cache, endpoint, http_mock,
                                                                 caplog):
        """A proxy in front of LibreTranslate may answer with any JSON. Reading its reason must not raise."""
        http_mock.post(endpoint).respond(400, json=['unexpected'])

        assert libretranslate_string('hello', 'en', 'fr') == ''

        record, = [r for r in caplog.records if r.name == env.app.logger.name]
        assert record.exc_info is None
        assert 'unexpected' in record.getMessage()

    def test_an_unreachable_endpoint_is_one_error_line_without_a_traceback(self, env, real_cache, endpoint,
                                                                          http_mock, caplog):
        http_mock.post(endpoint).mock(
            side_effect=httpx.ConnectError('connection refused'))

        assert libretranslate_string('hello', 'en', 'fr') == ''

        record, = [r for r in caplog.records if r.name == env.app.logger.name]
        assert record.levelname == 'ERROR'
        assert record.exc_info is None
        assert 'connection refused' in record.getMessage()

    def test_the_answer_is_cached_per_string_and_language_pair(self, env, real_cache):
        """The languages must be part of the cache key, or asking for French could return the German answer."""
        with patch('app.utils.LibreTranslateAPI') as api:
            api.return_value.translate.side_effect = ['bonjour', 'hallo']

            first = libretranslate_string('hello', 'en', 'fr')
            again = libretranslate_string('hello', 'en', 'fr')
            german = libretranslate_string('hello', 'en', 'de')

        assert first == 'bonjour'
        assert again == 'bonjour'
        assert german == 'hallo'


class TestTheNsfwCountryRestriction:
    """An admin can list country codes where NSFW content is not shown. The account's country comes from its address,
    and may be unset.
    """

    def _user(self, env, country):
        user = make_user(env.baseline.instance_local, f'from{country or "nowhere"}',
                         local=True)
        user.ip_address_country = country
        db.session.commit()
        return user

    def _restrict(self, env, value):
        """`value` is the setting: country codes, one per line."""
        from app.utils import set_setting

        set_setting('nsfw_country_restriction', value)   # the default domain's (app.domain_config)

    def test_an_account_in_a_restricted_country_is_restricted(self, env):
        self._restrict(env, 'GB\nFR')

        assert user_in_restricted_country(self._user(env, 'GB')) is True

    def test_an_account_elsewhere_is_not(self, env):
        self._restrict(env, 'GB\nFR')

        assert user_in_restricted_country(self._user(env, 'DE')) is False

    def test_surrounding_whitespace_in_the_setting_is_ignored(self, env):
        """The setting is a textarea, so stray spaces are ordinary."""
        self._restrict(env, ' GB \n FR ')

        assert user_in_restricted_country(self._user(env, 'GB')) is True

    def test_an_account_with_no_country_is_not_restricted(self, env):
        self._restrict(env, 'GB')

        assert not user_in_restricted_country(self._user(env, None))
