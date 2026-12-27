"""The front page and its RSS feed: `index`, `home_page` and `index_rss` in app/main/routes.py. Covers paging,
conditional requests, private instances, and the instance actor that a fediverse peer gets at `/`.
"""
from unittest.mock import patch

import pytest
from flask import current_app, g

from app import db
from app.models import Site, utcnow
from tests.factories import (make_community, make_community_member, make_post,
                             make_user)


class TestTheNextPageLink:
    """Five ids at two a page fill pages 0 to 2, so page 1 has a next page and page 2 has none."""

    def _next_url(self, main_front_page_env, app, monkeypatch, page):
        monkeypatch.setitem(app.config, 'PAGE_LENGTH', 2)
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.main.routes.get_deduped_post_ids', return_value=[1, 2, 3, 4, 5]), \
                patch('app.main.routes.render_template', side_effect=fake_render):
            assert main_front_page_env.client.get(f'/home/new/all?page={page}').status_code == 200
        return captured['next_url']

    def test_a_middle_page_offers_the_next(self, main_front_page_env, app, monkeypatch):
        assert self._next_url(main_front_page_env, app, monkeypatch, page=1) is not None

    def test_the_last_page_offers_no_next(self, main_front_page_env, app, monkeypatch):
        assert self._next_url(main_front_page_env, app, monkeypatch, page=2) is None


class TestTheFrontPage:
    """The page for a visitor, for a conditional request and for a fediverse peer."""
    def test_it_answers(self, main_front_page_env):
        response = main_front_page_env.client.get('/')
        assert response.status_code == 200
        assert 'the first post' in response.get_data(as_text=True)

    @pytest.mark.parametrize('path', ['/', '/home', '/home/new',
                                      '/home/new/popular'])
    def test_every_way_of_asking_for_it(self, main_front_page_env, path):
        assert main_front_page_env.client.get(path).status_code == 200

    def test_an_anonymous_reader_cannot_ask_for_subscribed(self, main_front_page_env):
        """`subscribed` means nothing without an account, so it falls back to `popular` instead of an empty page."""
        response = main_front_page_env.client.get('/home/hot/subscribed')
        assert response.status_code == 200
        assert 'the first post' in response.get_data(as_text=True)

    def test_a_conditional_request_is_answered_with_a_304(self, main_front_page_env):
        first = main_front_page_env.client.get('/')
        assert first.status_code == 200
        second = main_front_page_env.client.get(
            '/', headers={'If-None-Match': first.headers['ETag']})
        assert second.status_code == 304

    def test_an_etag_from_another_sort_is_not_a_match(self, main_front_page_env):
        hot = main_front_page_env.client.get('/home/hot')
        new = main_front_page_env.client.get('/home/new',
                             headers={'If-None-Match': hot.headers['ETag']})
        assert new.status_code == 200

    def test_a_fediverse_peer_gets_the_instance_actor(self, main_front_page_env):
        """The site's name and description are both nullable, and the actor's summary is made from them."""
        response = main_front_page_env.client.get(
            '/', headers={'Accept': 'application/activity+json'})
        assert response.status_code == 200
        assert response.get_json()['type'] == 'Application'

    def test_the_instance_actor_when_the_site_has_a_name_and_a_tagline(
            self, main_front_page_env):
        main_front_page_env.site.name = 'Probeland'
        main_front_page_env.site.description = 'a nice place'
        db.session.commit()
        actor = main_front_page_env.client.get(
            '/', headers={'Accept': 'application/activity+json'}).get_json()
        assert actor['summary'] == 'Probeland - a nice place'

    def test_the_instance_actor_when_only_the_name_is_set(self, main_front_page_env):
        main_front_page_env.site.name = 'Probeland'
        main_front_page_env.site.description = None
        db.session.commit()
        actor = main_front_page_env.client.get(
            '/', headers={'Accept': 'application/activity+json'}).get_json()
        assert actor['summary'] == 'Probeland'

    def test_the_instance_actor_when_neither_is_set(self, main_front_page_env):
        main_front_page_env.site.name = None
        main_front_page_env.site.description = None
        db.session.commit()
        actor = main_front_page_env.client.get(
            '/', headers={'Accept': 'application/activity+json'}).get_json()
        assert actor['summary'] == current_app.config['SERVER_NAME']  # an unnamed domain goes by its own name

    def test_a_private_instance_sends_an_anonymous_reader_to_the_login(
            self, main_front_page_env):
        main_front_page_env.site.private_instance = True
        db.session.commit()
        response = main_front_page_env.client.get('/')
        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']

    def test_a_private_instance_still_answers_a_fediverse_peer(self, main_front_page_env):
        main_front_page_env.site.private_instance = True
        db.session.commit()
        response = main_front_page_env.client.get(
            '/', headers={'Accept': 'application/activity+json'})
        assert response.status_code == 200
        assert response.get_json()['type'] == 'Application'

    def test_a_low_bandwidth_reader(self, main_front_page_env):
        main_front_page_env.client.set_cookie('low_bandwidth', '1')
        assert main_front_page_env.client.get('/').status_code == 200

    def test_a_tag_narrows_the_page(self, main_front_page_env):
        assert main_front_page_env.client.get('/?tag=news').status_code == 200

    def test_a_page_past_the_first(self, main_front_page_env):
        assert main_front_page_env.client.get('/?page=2').status_code == 200


class TestTheFrontPageRss:
    """`/index/feed`; tests/test_main_index_rss.py covers its content and its tokens."""
    def test_it_answers(self, main_front_page_env):
        response = main_front_page_env.client.get('/index/feed')
        assert response.status_code == 200
        assert response.mimetype == 'application/rss+xml'
        assert 'the first post' in response.get_data(as_text=True)

    @pytest.mark.parametrize('feed_type', ['local', 'popular', 'all', 'subscribed'])
    def test_every_kind_of_feed(self, main_front_page_env, feed_type):
        response = main_front_page_env.client.get(f'/index/feed/{feed_type}')
        assert response.status_code == 200

    @pytest.mark.parametrize('feed_type', ['new', 'active', 'hot', 'top', 'nonsense'])
    def test_a_sort_or_a_guess_is_not_a_feed(self, main_front_page_env, feed_type):
        assert main_front_page_env.client.get(f'/index/feed/{feed_type}').status_code == 404

    def test_a_conditional_request_is_answered_with_a_304(self, main_front_page_env):
        first = main_front_page_env.client.get('/index/feed')
        second = main_front_page_env.client.get(
            '/index/feed', headers={'If-None-Match': first.headers['ETag']})
        assert second.status_code == 304

    def test_a_private_instance_refuses_it(self, main_front_page_env):
        main_front_page_env.site.private_instance = True
        db.session.commit()
        assert main_front_page_env.client.get('/index/feed').status_code == 404

    def test_a_private_instance_refuses_a_conditional_request_too(self, main_front_page_env):
        """The private check must come before the 304, or a caller with an ETag from when the instance was public would
        still get an answer.
        """
        public = main_front_page_env.client.get('/index/feed')
        etag = public.headers['ETag']
        main_front_page_env.site.private_instance = True
        db.session.commit()
        response = main_front_page_env.client.get('/index/feed',
                                  headers={'If-None-Match': etag})
        assert response.status_code == 404

    def test_a_token_reads_the_feed_as_its_owner(self, main_front_page_env):
        main_front_page_env.reader.rss_token = 'a-token'
        db.session.commit()
        response = main_front_page_env.client.get('/index/feed?token=a-token')
        assert response.status_code == 200

    def test_a_token_nobody_holds_reads_it_anonymously(self, main_front_page_env):
        response = main_front_page_env.client.get('/index/feed?token=nobody-holds-this')
        assert response.status_code == 200
