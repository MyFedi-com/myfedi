"""Small decisions in `app/utils.py`: the key a rendered page is cached under, the http rewrite of the mixed protocol
setting, unreadable settings, how `get_request` reports failures, which image urls are ours, giving up on a dead
instance, the language of a notification, and the posts pinned instance-wide.
"""
import json as jsonlib
from unittest.mock import patch

import httpx
import pytest
from flask import g
from flask_login import login_user

from app import db
from app.models import Instance, Language, Post, Settings, Site, User, utcnow
from app.utils import (awaken_dormant_instance, get_recipient_language, get_request, get_setting,
                       instance_sticky_post_ids, is_local_image_url, make_cache_key)
from tests.factories import make_community, make_instance, make_post, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('utilsland')
    author = make_user(api_baseline.instance_local, 'utilsauthor', local=True)
    db.session.commit()
    from types import SimpleNamespace
    return SimpleNamespace(app=app, community=community, author=author, baseline=api_baseline)


class TestTheKeyARenderedPageIsCachedUnder:
    """`make_cache_key` decides whose page a later request is served. Each test makes two requests that must not share a
    page and checks that their keys differ.
    """

    def _key(self, env, path, **kwargs):
        with env.app.test_request_context(path, **kwargs):
            return make_cache_key()

    def test_an_anonymous_key_says_anon_and_names_no_account(self, env):
        key = self._key(env, '/')

        assert '_anon_' in key
        assert '_user_' not in key

    def test_a_signed_in_key_names_the_account(self, env):
        """The page holds the reader's subscriptions, filters and votes."""
        with env.app.test_request_context('/'):
            login_user(env.author)
            key = make_cache_key()

        assert f'_user_{env.author.id}' in key
        assert '_anon_' not in key

    def test_two_accounts_do_not_share_a_key(self, env):
        other = make_user(env.baseline.instance_local, 'otherreader', local=True)
        db.session.commit()
        keys = []

        for account in (env.author, other):
            with env.app.test_request_context('/'):
                login_user(account)
                keys.append(make_cache_key())

        assert keys[0] != keys[1]

    def test_an_anonymous_visitor_does_not_share_a_signed_in_key(self, env):
        anonymous = self._key(env, '/')
        with env.app.test_request_context('/'):
            login_user(env.author)
            signed_in = make_cache_key()

        assert anonymous != signed_in

    def test_the_accept_header_is_part_of_an_anonymous_key(self, env):
        """The same url answers HTML to a browser and ActivityPub JSON to a peer, and both are anonymous."""
        html = self._key(env, '/', headers={'Accept': 'text/html'})
        activitypub = self._key(env, '/',
                                headers={'Accept': 'application/activity+json'})

        assert html != activitypub

    def test_the_accept_language_header_is_part_of_it_too(self, env):
        """Anonymous pages are rendered in the language the browser asks for."""
        english = self._key(env, '/', headers={'Accept-Language': 'en'})
        german = self._key(env, '/', headers={'Accept-Language': 'de'})

        assert english != german

    def test_the_url_is_part_of_the_key(self, env):
        assert self._key(env, '/') != self._key(env, '/communities')

    def test_the_query_string_is_part_of_the_key(self, env):
        assert self._key(env, '/?page=1') != self._key(env, '/?page=2')

    def test_the_query_string_is_part_of_a_signed_in_key_too(self, env):
        """The anonymous and signed-in keys are built separately."""
        keys = []

        for query in ('?page=1', '?page=2'):
            with env.app.test_request_context(f'/{query}'):
                login_user(env.author)
                keys.append(make_cache_key())

        assert keys[0] != keys[1]

    def test_the_sort_and_the_post_id_are_part_of_the_key(self, env):
        with env.app.test_request_context('/'):
            assert make_cache_key(sort='hot') != make_cache_key(sort='new')
            assert make_cache_key(post_id=1) != make_cache_key(post_id=2)


class TestTheMixedProtocolRewrite:
    """With `HTTP_PROTOCOL` set to `mixed`, the web pages are served over http while federation uses https. The rendered
    page is rewritten, but only for this server's own name.
    """

    def test_this_instances_own_urls_are_rewritten(self, env, monkeypatch):
        from app.utils import render_template

        monkeypatch.setitem(env.app.config, 'HTTP_PROTOCOL', 'mixed')
        server_name = env.app.config['SERVER_NAME']

        with env.app.test_request_context('/'):
            with patch('app.utils.flask.render_template',
                       return_value=f'<a href="https://{server_name}/c/x">ours</a>'
                                    f'<a href="https://peer.example/c/y">theirs</a>'):
                response = render_template('anything.html')

        body = response.get_data(as_text=True)
        assert f'http://{server_name}/c/x' in body
        assert 'https://peer.example/c/y' in body

    def test_nothing_is_rewritten_in_the_ordinary_configuration(self, env, monkeypatch):
        from app.utils import render_template

        monkeypatch.setitem(env.app.config, 'HTTP_PROTOCOL', 'https')
        server_name = env.app.config['SERVER_NAME']

        with env.app.test_request_context('/'):
            with patch('app.utils.flask.render_template',
                       return_value=f'<a href="https://{server_name}/c/x">ours</a>'):
                response = render_template('anything.html')

        assert f'https://{server_name}/c/x' in response.get_data(as_text=True)


class TestASettingThatCannotBeRead:
    """`get_setting` when the stored value is unreadable or missing."""

    def test_an_unreadable_setting_falls_back_to_the_default(self, env):
        """A row edited by hand, or written before a format change, must not break every page that reads it."""
        db.session.add(Settings(name='a_broken_setting', value='not json at all'))
        db.session.commit()

        assert get_setting('a_broken_setting', 'the default') == 'the default'

    def test_a_readable_setting_is_returned(self, env):
        db.session.add(Settings(name='a_good_setting', value=jsonlib.dumps(False)))
        db.session.commit()

        assert get_setting('a_good_setting', True) is False

    def test_a_missing_setting_falls_back_too(self, env):
        assert get_setting('no_such_setting_at_all', 42) == 42


class TestEveryFetchFailureBecomesAnHttpError:
    """Callers of `get_request` catch only `httpx.HTTPError`. Each error here is not one, so unconverted it would escape
    them all.
    """

    def test_a_value_error_is_converted(self, env):
        with patch('app.utils.httpx_client.stream',
                   side_effect=ValueError('not a url httpx will accept')):
            with pytest.raises(httpx.HTTPError, match='not a url httpx will accept'):
                get_request('https://peer.example/thing')

    def test_a_stream_error_is_converted(self, env):
        """`httpx.StreamError` descends from `RuntimeError`."""
        with patch('app.utils.httpx_client.stream',
                   side_effect=httpx.StreamError('the stream went away')):
            with pytest.raises(httpx.HTTPError, match='the stream went away'):
                get_request('https://peer.example/thing')

    def test_an_invalid_url_is_converted(self, env):
        """`httpx.InvalidURL` descends straight from `Exception`."""
        with patch('app.utils.httpx_client.stream',
                   side_effect=httpx.InvalidURL('that is not a url')):
            with pytest.raises(httpx.HTTPError, match='that is not a url'):
                get_request('https://peer.example/thing')


class TestWhichImageUrlsAreOurs:
    """`is_local_image_url` tells callers which files are already ours. `is_image_url` sends a HEAD request first, so
    that is switched off here: these tests are about the host.
    """

    @pytest.fixture(autouse=True)
    def no_head_requests(self):
        with patch('app.utils.mime_type_using_head', return_value=None):
            yield

    def test_an_image_on_this_server_is_local(self, env):
        server_name = env.app.config['SERVER_NAME']

        assert is_local_image_url(f'https://{server_name}/static/media/x.png') is True

    def test_an_image_on_localhost_is_local(self, env):
        """A development server uses this address."""
        assert is_local_image_url('http://127.0.0.1/static/media/x.png') is True

    def test_an_image_in_our_own_bucket_is_local(self, env, monkeypatch):
        monkeypatch.setitem(env.app.config, 'S3_PUBLIC_URL', 'cdn.example')

        assert is_local_image_url('https://cdn.example/posts/ab/cd/x.png') is True

    def test_a_peers_image_is_not_local(self, env):
        assert is_local_image_url('https://peer.example/media/x.png') is False

    def test_something_that_is_not_an_image_is_not_local_either(self, env):
        """A caller would otherwise try to resize an HTML page."""
        server_name = env.app.config['SERVER_NAME']

        assert is_local_image_url(f'https://{server_name}/c/utilsland') is False


class TestAnInstanceThatStoppedAnswering:
    """`awaken_dormant_instance` runs when something arrives from a dormant instance. When the wait before the next try
    ends more than five days ahead, the instance is marked `gone_forever`.
    """

    def test_an_instance_that_has_failed_for_five_days_is_given_up_on(self, env):
        instance = make_instance('dormant.example')
        instance.dormant = True
        instance.gone_forever = False
        instance.start_trying_again = utcnow() + __import__('datetime').timedelta(days=6)
        db.session.commit()

        awaken_dormant_instance(instance)
        db.session.commit()

        db.session.expire_all()
        refreshed = db.session.get(Instance, instance.id)
        assert refreshed.gone_forever is True
        assert refreshed.dormant is True

    def test_an_instance_still_within_the_window_is_not_given_up_on(self, env):
        instance = make_instance('sleepy.example')
        instance.dormant = True
        instance.gone_forever = False
        instance.start_trying_again = utcnow() + __import__('datetime').timedelta(days=1)
        db.session.commit()

        awaken_dormant_instance(instance)
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Instance, instance.id).gone_forever is False

    def test_an_instance_with_no_retry_time_is_left_alone(self, env):
        """A wait that has not been set yet is started; it says nothing about how long the instance has failed."""
        instance = make_instance('untried.example')
        instance.dormant = True
        instance.gone_forever = False
        instance.start_trying_again = None
        db.session.commit()

        awaken_dormant_instance(instance)
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Instance, instance.id).gone_forever is False

    def test_nothing_happens_for_an_instance_that_is_not_dormant(self, env):
        assert awaken_dormant_instance(None) is None


class TestWhichLanguageANotificationIsWrittenIn:
    """A notification is written in the recipient's language, not in that of whoever caused it."""

    def test_the_posting_language_is_used_when_it_is_set(self, env):
        language = Language(code='de', name='German')
        db.session.add(language)
        db.session.commit()
        env.author.language_id = language.id
        env.author.interface_language = 'fr'
        db.session.commit()

        assert get_recipient_language(env.author.id) == 'de'

    def test_the_interface_language_is_the_fallback(self, env):
        env.author.language_id = None
        env.author.interface_language = 'fr'
        db.session.commit()

        assert get_recipient_language(env.author.id) == 'fr'

    def test_english_is_the_last_resort(self, env):
        env.author.language_id = None
        env.author.interface_language = None
        db.session.commit()

        assert get_recipient_language(env.author.id) == 'en'


class TestTheInstanceWidePinnedPosts:
    """`instance_sticky_post_ids`."""

    def test_only_pinned_undeleted_posts_are_listed(self, env):
        pinned = make_post(env.community, env.author, ap_id='https://test.piefed.local/s/1')
        pinned.instance_sticky = True
        deleted_pin = make_post(env.community, env.author,
                                ap_id='https://test.piefed.local/s/2')
        deleted_pin.instance_sticky = True
        deleted_pin.deleted = True
        ordinary = make_post(env.community, env.author, ap_id='https://test.piefed.local/s/3')
        db.session.commit()

        from app import cache
        cache.delete_memoized(instance_sticky_post_ids)
        ids = instance_sticky_post_ids()

        assert pinned.id in ids
        assert deleted_pin.id not in ids
        assert ordinary.id not in ids
