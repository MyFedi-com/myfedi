"""The links in a peer's Event are kept only if they are http or https.

The post page puts the online link straight into an `href`, so a stored `javascript:` url would run in the reader's
browser at one click. `_as_url` checks the online, participation, ticket and 'More info' links, on Create and on Update,
as the local form checks its own. A bad link is dropped and the rest of the event is kept: None is what the column holds
for an event that names no link.
"""
import contextlib

import pytest
from flask import g

from app import db
from app.models import Event, Post, Site
from app.ap_values import _as_url
from app.shared.new_content import new_post
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')
PEER = 'peer.test'
HOST = 'test.piefed.local'

# Schemes a browser will act on from an href, and shapes that are not links at all. More than `javascript:`, so that a
# guard for that word alone fails.
NOT_HTTP_URLS = [
    'javascript:alert(document.domain)',
    'JavaScript:alert(1)',
    'javascript&colon;alert(1)',
    'data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    'ftp://example.test/x',
    '//evil.example/x',
    '/relative/path',
    'example.test/no-scheme',
    'httpjavascript:alert(1)',
    # A valid scheme that is not at the start: a check with `in` would pass these.
    "javascript:fetch('https://evil.example/steal')",
    'data:text/html,<a href="https://ok.example">x</a>',
    ' javascript:alert(1)',
    '',
]

HTTP_URLS = [
    'https://example.test/room',
    'http://example.test/room',
    'HTTPS://EXAMPLE.TEST/ROOM',
    'https://example.test/room?a=b#c',
]


class _RedisLockOnlyDouble:
    """Stands in for Redis: `update_post_from_activity` takes a lock, and new content sets a timestamp."""

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


@pytest.fixture
def env(app, db_session):
    """An open site, and a peer's author with a community to post to."""
    from types import SimpleNamespace
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    g.admin_ids = []
    db.session.commit()
    local = make_instance(HOST, software='piefed')
    make_user(local, 'founder', local=True)
    peer = make_instance(PEER)
    author = make_user(peer, 'author')
    author.ap_profile_id = f'https://{PEER}/u/author'
    community = make_community('general')
    db.session.commit()
    return SimpleNamespace(author=author, community=community, peer=peer)


def _event_activity(env, **object_fields):
    """A Create of an online Event by the peer's author; `object_fields` override its fields."""
    fields = {'id': f'https://{PEER}/events/1', 'type': 'Event',
              'name': 'An event', 'attributedTo': env.author.ap_profile_id,
              'audience': env.community.ap_profile_id,
              'startTime': '2050-01-01T00:00:00Z', 'isOnline': True}
    fields.update(object_fields)
    return {'id': f'https://{PEER}/activities/1', 'type': 'Create',
            'actor': env.author.ap_profile_id, 'object': fields}


def _ingested(env, **object_fields):
    """The Event row stored from such a Create."""
    post = new_post(env.author, env.community, _event_activity(env, **object_fields))
    db.session.commit()
    return Event.query.filter_by(post_id=post.id).first()


class TestTheCoercion:
    """`_as_url` itself."""
    @pytest.mark.parametrize('value', HTTP_URLS)
    def test_an_http_url_is_kept(self, value):
        assert _as_url(value) == value

    @pytest.mark.parametrize('value', NOT_HTTP_URLS)
    def test_anything_a_browser_would_not_fetch_over_http_is_dropped(self, value):
        assert _as_url(value) is None

    @pytest.mark.parametrize('value', [None, 42, True, ['https://example.test'],
                                       {'href': 'https://example.test'}])
    def test_a_value_that_is_not_a_string_is_dropped(self, value):
        assert _as_url(value) is None

    def test_the_column_width_is_still_applied(self):
        """A url longer than the column must not fail the ingest with a DataError at commit."""
        long_url = 'https://example.test/' + 'a' * 5000

        assert len(_as_url(long_url, 1024)) == 1024

    def test_the_scheme_is_checked_after_trimming(self):
        """A url cut to the column's width still starts with its scheme, so it is kept."""
        assert _as_url('https://example.test/x', 10) == 'https://ex'


class TestIngestingANewEvent:
    """The links of an Event that arrives in a Create."""
    @pytest.mark.parametrize('value', NOT_HTTP_URLS)
    def test_an_online_link_that_is_not_an_http_url_is_dropped(self, env, value):
        event = _ingested(env, onlineLink=value)

        assert event is not None
        assert event.online_link is None

    @pytest.mark.parametrize('value', NOT_HTTP_URLS)
    def test_the_other_two_links_are_dropped_too(self, env, value):
        event = _ingested(env, externalParticipationUrl=value,
                          buyTicketsLink=value)

        assert event.external_participation_url is None
        assert event.buy_tickets_link is None

    def test_a_real_link_is_kept(self, env):
        """The control: a fix that dropped every link would pass the tests above."""
        event = _ingested(env, onlineLink='https://meet.example/room',
                          externalParticipationUrl='https://tickets.example/e/1',
                          buyTicketsLink='http://shop.example/t/1')

        assert event.online_link == 'https://meet.example/room'
        assert event.external_participation_url == 'https://tickets.example/e/1'
        assert event.buy_tickets_link == 'http://shop.example/t/1'

    def test_the_rest_of_the_event_still_arrives(self, env):
        """`startTime` is what makes the post an Event, so the type also proves that the Event branch ran."""
        from app import constants
        event = _ingested(env, onlineLink='javascript:alert(1)',
                          timezone='Europe/London', participantCount=7)

        assert event is not None
        assert event.online_link is None
        assert event.timezone == 'Europe/London'
        assert event.participant_count == 7
        assert db.session.get(Post, event.post_id).type == constants.POST_TYPE_EVENT

    def test_an_event_naming_no_link_is_unchanged(self, env):
        event = _ingested(env)

        assert event.online_link is None


class TestUpdatingAnEvent:
    """The links of an Event that a later Update changes."""
    @pytest.fixture
    def existing(self, env, redis_lock_only_double):
        """An event already stored with good links, for an Update to overwrite."""
        event = _ingested(env, onlineLink='https://meet.example/room',
                          buyTicketsLink='https://shop.example/t/1',
                          externalParticipationUrl='https://tickets.example/e/1')
        return db.session.get(Post, event.post_id), event

    @pytest.mark.parametrize('value', NOT_HTTP_URLS)
    def test_an_update_cannot_replace_a_good_link_with_a_bad_one(self, env,
                                                                existing, value):
        from app.activitypub.util import update_post_from_activity
        post, event = existing

        update_post_from_activity(post, {'object': {
            'id': post.ap_id, 'type': 'Event', 'name': 'An event',
            'startTime': '2050-01-01T00:00:00Z', 'isOnline': True,
            'onlineLink': value, 'buyTicketsLink': value,
            'externalParticipationUrl': value}})

        refreshed = Event.query.filter_by(post_id=post.id).one()
        assert refreshed.online_link is None
        assert refreshed.buy_tickets_link is None
        assert refreshed.external_participation_url is None

    def test_an_update_can_still_change_a_link(self, env, existing):
        """The control for the update path."""
        from app.activitypub.util import update_post_from_activity
        post, event = existing

        update_post_from_activity(post, {'object': {
            'id': post.ap_id, 'type': 'Event', 'name': 'An event',
            'startTime': '2050-01-01T00:00:00Z', 'isOnline': True,
            'onlineLink': 'https://meet.example/other'}})

        assert Event.query.filter_by(post_id=post.id).one().online_link == \
            'https://meet.example/other'

    def test_an_update_that_omits_a_link_leaves_it_alone(self, env, existing):
        from app.activitypub.util import update_post_from_activity
        post, event = existing

        update_post_from_activity(post, {'object': {
            'id': post.ap_id, 'type': 'Event', 'name': 'An event',
            'startTime': '2050-01-01T00:00:00Z', 'isOnline': True}})

        assert Event.query.filter_by(post_id=post.id).one().online_link == \
            'https://meet.example/room'


class TestTheMoreInfoLink:
    """An event's 'More info' link travels as an extra Link attachment with that name. It is read back into
    Event.more_info_url, not into the post's url, and its scheme is checked like the others'.
    """

    MORE_INFO = {'type': 'Link', 'href': 'https://info.example/e', 'name': 'More info'}

    def test_a_new_event_stores_it_and_keeps_its_url_separate(self, env, http_mock):
        http_mock.head('https://site.example/e').respond(200, headers={'Content-Type': 'text/html'})
        event = _ingested(env, attachment=[self.MORE_INFO,
                                           {'type': 'Link', 'href': 'https://site.example/e'}])

        assert event.more_info_url == 'https://info.example/e'
        assert db.session.get(Post, event.post_id).url == 'https://site.example/e'

    def test_a_dangerous_one_is_dropped(self, env):
        event = _ingested(env, attachment=[dict(self.MORE_INFO, href='javascript:alert(1)')])

        assert event.more_info_url is None

    def test_an_update_changes_it_and_one_without_it_clears_it(self, env, redis_lock_only_double):
        from app.activitypub.util import update_post_from_activity
        event = _ingested(env, attachment=[self.MORE_INFO])
        post = db.session.get(Post, event.post_id)
        update = {'id': post.ap_id, 'type': 'Event', 'name': 'An event',
                  'startTime': '2050-01-01T00:00:00Z', 'isOnline': True}

        update_post_from_activity(post, {'object': dict(update, attachment=[
            dict(self.MORE_INFO, href='https://info.example/other')])})
        assert Event.query.filter_by(post_id=post.id).one().more_info_url == 'https://info.example/other'
        assert db.session.get(Post, post.id).url is None

        update_post_from_activity(post, {'object': dict(update, attachment=[])})
        assert Event.query.filter_by(post_id=post.id).one().more_info_url is None


def test_the_template_links_the_online_link_with_no_guard_of_its_own():
    """Why `_as_url` has to be exact: the template puts the link into an `href` with no check of its own."""
    from pathlib import Path

    template = (Path(__file__).resolve().parent.parent
                / 'app' / 'templates' / 'post' / '_post_full.html').read_text()

    assert '<a href="{{ event.online_link }}"' in template


def test_the_local_form_requires_the_same_scheme():
    """An event is made by the local form or by a peer, and both must require the same scheme."""
    from app.community.forms import CreateEventForm

    validators = CreateEventForm.online_link.kwargs['validators']
    regexes = [v.regex.pattern for v in validators if hasattr(v, 'regex')]

    assert any('https?://' in pattern for pattern in regexes)
