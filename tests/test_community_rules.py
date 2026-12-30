"""A community's rules: ours from what is stored, another server's fetched from it (app/community_rules.py)."""
import json
from datetime import datetime

import httpx
import pytest
import respx
from redis.exceptions import RedisError

from app import db
from app import community_rules
from app.community_rules import local_rules, shown_rules
from app.models import Community
from tests.discovery_fixtures import fresh_cache  # noqa: F401
from tests.factories import make_community
from tests.test_activitypub_util import real_cache  # noqa: F401 (fixture)
from tests.test_plain_names import remote_community, world  # noqa: F401 (fixtures)

pytestmark = pytest.mark.usefixtures('db_session', 'site', 'fresh_cache')


@pytest.fixture
def memes(app, world):  # noqa: F811
    community = remote_community('memes', 'a.example')
    community.ap_public_url = 'https://a.example/c/Memes'
    community.ap_profile_id = 'https://a.example/c/memes'
    community.description_html = '<p>Stored.</p><h2>Rules</h2><p>Stored rule</p>'
    community.ap_fetched_at = datetime(2026, 12, 1)
    db.session.commit()
    return community


@pytest.fixture
def server():
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def request_context(app, db_session, site, world):  # noqa: F811
    with app.test_request_context('/'):
        yield


@pytest.fixture
def kept(monkeypatch):
    """How long each fetched answer was kept, instead of keeping it."""
    times = []
    real = community_rules.cache.set

    def note(key, value, timeout=None):
        if key.startswith('community_rules_'):
            times.append(timeout)
            return True
        return real(key, value, timeout=timeout)
    monkeypatch.setattr(community_rules.cache, 'set', note)
    return times


def group(**values):
    return {'id': 'https://a.example/c/Memes', 'type': 'Group', 'summary': '<h2>Rules</h2><p>Live rule</p>', **values}


def answer(server, document=None, status=200, **kwargs):
    if document is not None:
        kwargs['content'] = json.dumps(document)
    return server.get('https://a.example/c/Memes').mock(
        return_value=httpx.Response(status, headers={'Content-Type': 'application/activity+json'}, **kwargs))


@pytest.mark.usefixtures('request_context')
class TestLocalRules:
    def test_the_rules_column_comes_first(self):
        community = make_community('tea')
        community.rules, community.description_html = '1. Be **kind**', '<h2>Rules</h2><p>Older</p>'
        assert '<strong>kind</strong>' in local_rules(community) and 'Older' not in local_rules(community)

    def test_else_the_descriptions_section(self):
        community = make_community('tea')
        community.rules, community.description_html = ' \n', '<p>Hi</p><h2>Rules</h2><p>Be kind</p>'
        assert local_rules(community) == '<p>Be kind</p>'

    def test_none_written(self):
        community = make_community('tea')
        community.description_html = '<p>Hi</p>'
        assert local_rules(community) is None

    def test_a_local_community_is_never_fetched(self, server):
        community = make_community('tea')
        community.description_html = '<h2>Rules</h2><p>Be kind</p>'
        rules = shown_rules(community)
        assert (rules.html, rules.whole_description, rules.live) == ('<p>Be kind</p>', False, True)
        assert not server.calls

    def test_a_local_community_without_rules_shows_its_description(self, server):
        community = make_community('tea')
        community.description_html = '<p>Hi</p>'
        rules = shown_rules(community)
        assert (rules.html, rules.whole_description, rules.live) == ('<p>Hi</p>', True, True)


@pytest.mark.usefixtures('request_context')
class TestFetched:
    def test_the_section_its_server_sends_now(self, server, memes):
        answer(server, group())
        rules = shown_rules(memes)
        assert (rules.html, rules.whole_description, rules.live) == ('<p>Live rule</p>', False, True)

    def test_markdown_is_preferred(self, server, memes):
        answer(server, group(source={'mediaType': 'text/markdown', 'content': '## Rules\n\nFrom *markdown*'}))
        assert '<em>markdown</em>' in shown_rules(memes).html

    def test_plain_text_becomes_a_paragraph(self, server, memes):
        answer(server, group(summary='Just text'))
        rules = shown_rules(memes)
        assert rules.html == '<p>Just text</p>' and rules.whole_description

    @pytest.mark.parametrize('summary', ['', None, 5, '<script>x</script>'])
    def test_no_text_at_all(self, server, memes, summary):
        answer(server, group(summary=summary))
        rules = shown_rules(memes)
        assert (rules.html, rules.whole_description, rules.live) == ('', True, True)

    def test_hostile_html_is_cleaned(self, server, memes):
        answer(server, group(summary='<h2>Rules</h2><p onclick="x()">a<script>alert(1)</script></p>'
                                     '<a href="javascript:x()">b</a>'))
        html = shown_rules(memes).html
        assert 'script' not in html and 'onclick' not in html

    def test_nothing_is_written(self, server, memes):
        answer(server, group())
        shown_rules(memes)
        assert not db.session.dirty and not db.session.new
        db.session.expire_all()
        assert 'Stored rule' in db.session.get(Community, memes.id).description_html

    def test_a_401_is_asked_again_signed(self, server, memes, monkeypatch):
        answer(server, status=401)
        monkeypatch.setattr('app.activitypub.fetch.instance_actor_signing', lambda domain: ('key', 'id'))
        monkeypatch.setattr('app.activitypub.fetch.signed_get_capped',
                            lambda uri, key, key_id, size: (200, json.dumps(group()).encode()))
        assert shown_rules(memes).html == '<p>Live rule</p>'


@pytest.mark.usefixtures('request_context')
class TestOurCopy:
    def assert_copy(self, rules):
        assert (rules.html, rules.whole_description, rules.live) == ('<p>Stored rule</p>', False, False)
        assert rules.copied_at == datetime(2026, 12, 1)

    @pytest.mark.parametrize('document', [
        {'id': 'https://b.example/c/memes'}, {'id': None}, {'type': 'Person'}, {'type': None}, {'type': 7}])
    def test_another_document_is_refused(self, server, memes, document):
        answer(server, group(**document))
        self.assert_copy(shown_rules(memes))

    def test_a_group_of_several_types_is_a_group(self, server, memes):
        answer(server, group(type=['Group', 'x:Forum']))
        assert shown_rules(memes).live

    @pytest.mark.parametrize('kwargs', [{'status': 404}, {'status': 200, 'text': '<html></html>'},
                                        {'status': 200, 'content': b'x' * (1024 * 1024 + 1)}])
    def test_an_unusable_answer(self, server, memes, kwargs):
        answer(server, **kwargs)
        self.assert_copy(shown_rules(memes))

    def test_a_timeout(self, server, memes):
        server.get('https://a.example/c/Memes').mock(side_effect=httpx.ConnectTimeout('slow'))
        self.assert_copy(shown_rules(memes))

    def test_a_deleted_community_is_not_asked_for(self, server, memes):
        memes.ap_deleted_at = datetime(2026, 12, 2)
        self.assert_copy(shown_rules(memes))
        assert not server.calls

    def test_a_stored_description_without_rules(self, server, memes):
        answer(server, status=404)
        memes.description_html, memes.ap_fetched_at = None, None
        rules = shown_rules(memes)
        assert (rules.html, rules.whole_description, rules.live, rules.copied_at) == ('', True, False, None)

    @pytest.mark.parametrize('blocked', [True, False])
    def test_a_server_this_site_does_not_federate_with_is_not_asked(self, server, memes, monkeypatch, blocked):
        route = answer(server, group())
        monkeypatch.setattr(community_rules, 'instance_banned', lambda host: blocked)
        monkeypatch.setattr(community_rules, 'get_setting', lambda name: name == 'use_allowlist')
        monkeypatch.setattr(community_rules, 'instance_allowed', lambda host: False)
        shown = shown_rules(memes)
        assert not shown.live and 'Stored rule' in shown.html and not route.called

    def test_a_community_without_a_public_address_is_asked_at_its_id(self, server, memes):
        memes.ap_public_url = None
        server.get('https://a.example/c/memes').mock(return_value=httpx.Response(200, json=group()))
        assert shown_rules(memes).live

    def test_no_leave_to_fetch(self, server, memes):
        self.assert_copy(shown_rules(memes, may_fetch=lambda: False))
        assert not server.calls
        answer(server, group())
        assert shown_rules(memes, may_fetch=lambda: True).live   # and the refusal was not remembered


@pytest.mark.usefixtures('request_context')
class TestCache:
    def test_an_answer_is_kept_an_hour(self, server, memes, kept):
        answer(server, group())
        shown_rules(memes)
        assert kept == [3600]

    def test_a_failure_is_kept_five_minutes(self, server, memes, kept):
        answer(server, status=500)
        shown_rules(memes)
        assert kept == [300]

    @pytest.mark.parametrize('status', [200, 500])
    def test_a_kept_answer_or_failure_is_not_fetched_again(self, server, memes, status, real_cache):  # noqa: F811
        route = answer(server, group(), status=status)
        first = shown_rules(memes)
        asked = []
        assert shown_rules(memes, may_fetch=lambda: asked.append(1)) == first
        assert route.call_count == 1 and not asked

    def test_without_redis_it_is_fetched(self, server, memes, monkeypatch):
        real_get, real_set = community_rules.cache.get, community_rules.cache.set

        def get(key):
            if key.startswith('community_rules_'):
                raise RedisError('down')
            return real_get(key)

        def keep(key, value, timeout=None):
            if key.startswith('community_rules_'):
                raise RedisError('down')
            return real_set(key, value, timeout=timeout)
        monkeypatch.setattr(community_rules.cache, 'get', get)
        monkeypatch.setattr(community_rules.cache, 'set', keep)
        answer(server, group())
        assert shown_rules(memes).html == '<p>Live rule</p>'
