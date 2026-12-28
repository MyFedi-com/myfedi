"""Refusals in `process_microblog_announce` (a boost) and `create_post_reply`, and the refresh of communities and feeds
in `app/activitypub/util.py`: how it is dispatched, and what a feed's document changes. Also `actor_json_to_model` with
an incomplete document.
"""
from unittest.mock import patch

import httpx
import pytest

from app import db
from app.activitypub import util as ap_util
from app.activitypub.util import (actor_json_to_model, banned_user_agents, create_post_reply,
                                  process_microblog_announce, refresh_community_profile,
                                  refresh_feed_profile)
from app.models import Feed, FeedMember, Post, User
from tests.factories import (make_community, make_feed, make_feed_member, make_follow,
                             make_instance, make_post, make_site, make_user)

PEER = 'm.example'


@pytest.fixture
def followed_booster(db_session):
    """A remote account that a local reader follows, as the boost's trust check requires."""
    make_site()
    instance = make_instance(PEER)
    booster = make_user(instance, 'booster')
    local = make_user(None, 'localreader', local=True)
    make_follow(local, booster)
    db.session.commit()
    return booster


@pytest.fixture
def log_spy(monkeypatch):
    """Record the inbox log entries as (type, result, message). Logging to the database is off in tests, and the message
    is the only thing that tells one refusal from another.
    """
    calls = []

    def fake_log(id, aplog_type, aplog_result, saved_json, message=None, session=None):
        calls.append((aplog_type, aplog_result, message))

    monkeypatch.setattr('app.activitypub.util.log_incoming_ap', fake_log)
    return calls


def announce(actor_uri, object_uri):
    return {
        'id': f'{actor_uri}/statuses/1/activity',
        'type': 'Announce',
        'actor': actor_uri,
        'object': object_uri,
    }


class TestABoostFromAnAccountThatIsBanned:
    """The refusals of `process_microblog_announce`, with a control for each."""

    def test_a_banned_announcer_is_refused(self, followed_booster, log_spy):
        """A second line of defence: `find_actor_or_create_cached` refuses a banned actor itself, so the lookup is
        stubbed to return one.
        """
        followed_booster.banned = True
        db.session.commit()
        fetched = []

        with patch.object(ap_util, 'find_actor_or_create_cached',
                          return_value=followed_booster), \
                patch.object(ap_util, 'remote_object_to_json',
                             side_effect=lambda uri, retry_delay=3: fetched.append(uri)):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, f'https://{PEER}/statuses/1'),
                'https://m.example/activities/1', False)

        assert result is None
        # Refused before any network call.
        assert fetched == []
        assert log_spy[-1][2] == f'{followed_booster.ap_id} is banned'

    def test_an_unbanned_announcer_gets_past_that_gate(self, followed_booster, log_spy):
        """The control: this one gets as far as the fetch, which answers nothing."""
        fetched = []

        with patch.object(ap_util, 'remote_object_to_json',
                          side_effect=lambda uri, retry_delay=3: fetched.append(uri)):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, f'https://{PEER}/statuses/1'),
                'https://m.example/activities/1', False)

        assert result is None
        assert fetched == [f'https://{PEER}/statuses/1']
        assert log_spy[-1][2] != f'{followed_booster.ap_id} is banned'

    def test_a_boost_of_something_that_is_not_a_post_is_refused(self, followed_booster, log_spy):
        """A boost of a reply has nothing to show in a feed. Its own message tells it from a failed fetch."""
        document = {'id': f'https://{PEER}/statuses/1', 'type': 'Note',
                    'attributedTo': followed_booster.ap_profile_id,
                    'content': '<p>a boosted note</p>',
                    'to': ['https://www.w3.org/ns/activitystreams#Public']}

        with patch.object(ap_util, 'remote_object_to_json', return_value=document), \
                patch.object(ap_util, 'create_resolved_object', return_value=None):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, f'https://{PEER}/statuses/1'),
                'https://m.example/activities/1', False)

        assert result is None
        assert log_spy[-1][2] == 'Boosted object did not resolve to a post'

    def test_a_boost_that_does_resolve_to_a_post_is_kept(self, followed_booster, log_spy):
        """The control for the refusal above. The boosted uri must not be a post here already, or the lookup finds it
        and nothing is resolved; the next test covers that.
        """
        community = make_community('microblogland')
        db.session.commit()
        post = make_post(community, followed_booster, ap_id=f'https://{PEER}/statuses/already')
        db.session.commit()
        uri = f'https://{PEER}/statuses/fresh'
        document = {'id': uri, 'type': 'Note',
                    'attributedTo': followed_booster.ap_profile_id,
                    'content': '<p>a boosted note</p>',
                    'to': ['https://www.w3.org/ns/activitystreams#Public']}
        boosted = []

        with patch.object(ap_util, 'remote_object_to_json', return_value=document), \
                patch.object(ap_util, 'create_resolved_object', return_value=post), \
                patch.object(ap_util, 'record_boost',
                             side_effect=lambda p, a: boosted.append((p.id, a.id))):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, uri),
                'https://m.example/activities/1', False)

        assert result is post
        assert boosted == [(post.id, followed_booster.id)]

    def test_a_boost_of_a_post_already_here_is_recorded_without_fetching(self, followed_booster,
                                                                       log_spy):
        """The uri can also be a local post's, whose id is easy to guess; the test below covers what that must not
        reach.
        """
        community = make_community('microblogland')
        db.session.commit()
        post = make_post(community, followed_booster, ap_id=f'https://{PEER}/statuses/here')
        db.session.commit()
        fetched = []
        boosted = []

        with patch.object(ap_util, 'remote_object_to_json',
                          side_effect=lambda uri, retry_delay=3: fetched.append(uri)), \
                patch.object(ap_util, 'record_boost',
                             side_effect=lambda p, a: boosted.append((p.id, a.id))):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, f'https://{PEER}/statuses/here'),
                'https://m.example/activities/1', False)

        assert result is post
        assert fetched == []
        assert boosted == [(post.id, followed_booster.id)]

    def test_a_boost_of_a_post_in_a_private_community_is_refused(self, followed_booster, log_spy):
        """A remote account with one local follower could otherwise announce a guessed post id and have a private post
        recorded as a boost.
        """
        community = make_community('privateland')
        community.private = True
        db.session.commit()
        make_post(community, followed_booster, ap_id=f'https://{PEER}/statuses/secret')
        db.session.commit()
        boosted = []

        with patch.object(ap_util, 'record_boost',
                          side_effect=lambda p, a: boosted.append(p.id)):
            result = process_microblog_announce(
                announce(followed_booster.ap_profile_id, f'https://{PEER}/statuses/secret'),
                'https://m.example/activities/1', False)

        assert result is None
        assert boosted == []
        assert log_spy[-1][2] == \
            'Boosted post belongs to a private or local_only community'


class TestAReplyWhoseParentIsNotHere:
    """`create_post_reply` without a post to attach to."""

    def test_a_reply_with_no_findable_parent_post_is_refused(self, db_session, log_spy):
        """A thread root was found but its post was not, for example because the post was deleted. The reply would be a
        comment on nothing. Finding no parent at all is a different refusal with its own message.
        """
        make_site()
        instance = make_instance(PEER)
        author = make_user(instance, 'replier')
        community = make_community('replyland')
        db.session.commit()

        with patch.object(ap_util, 'find_reply_parent', return_value=(None, None, 42)):
            result = create_post_reply(False, community, f'https://{PEER}/statuses/999', {
                'id': f'https://{PEER}/activities/r1',
                'type': 'Create',
                'to': ['https://www.w3.org/ns/activitystreams#Public'],
                'object': {'id': f'https://{PEER}/statuses/r1',
                           'type': 'Note',
                           'inReplyTo': f'https://{PEER}/statuses/999',
                           'content': '<p>a reply to nothing</p>',
                           'to': ['https://www.w3.org/ns/activitystreams#Public'],
                           'attributedTo': author.ap_profile_id}}, author)

        assert result is None
        assert log_spy[-1][2] == 'Could not find parent post'


class TestHowARefreshIsDispatched:
    """In debug the task runs at once; otherwise it is queued with a random delay. Rendering a page that names an actor
    triggers a refresh, so without the delay the workers would all fetch a popular community at the same moment.
    """

    def test_a_community_refresh_runs_inline_under_debug(self, db_session, monkeypatch):
        monkeypatch.setitem(ap_util.current_app.config, 'DEBUG', True)
        called = []

        with patch.object(ap_util, 'refresh_community_profile_task',
                          side_effect=lambda *args: called.append(args)):
            refresh_community_profile(7, {'type': 'Group'})

        assert called == [(7, {'type': 'Group'})]

    def test_a_community_refresh_is_queued_with_a_countdown_otherwise(self, db_session,
                                                                     monkeypatch):
        monkeypatch.setitem(ap_util.current_app.config, 'DEBUG', False)
        queued = []

        class Task:
            @staticmethod
            def apply_async(args=None, countdown=None):
                queued.append((args, countdown))

        with patch.object(ap_util, 'refresh_community_profile_task', Task):
            refresh_community_profile(7, {'type': 'Group'})

        assert len(queued) == 1
        args, countdown = queued[0]
        assert args == (7, {'type': 'Group'})
        assert 1 <= countdown <= 10

    def test_a_feed_refresh_runs_inline_under_debug(self, db_session, monkeypatch):
        monkeypatch.setitem(ap_util.current_app.config, 'DEBUG', True)
        called = []

        with patch.object(ap_util, 'refresh_feed_profile_task',
                          side_effect=lambda *args: called.append(args)):
            refresh_feed_profile(9, {'type': 'Feed'})

        assert called == [(9, {'type': 'Feed'})]  # the document is passed on

    def test_a_feed_refresh_is_queued_with_a_countdown_otherwise(self, db_session, monkeypatch):
        monkeypatch.setitem(ap_util.current_app.config, 'DEBUG', False)
        queued = []

        class Task:
            @staticmethod
            def apply_async(args=None, countdown=None):
                queued.append((args, countdown))

        with patch.object(ap_util, 'refresh_feed_profile_task', Task):
            refresh_feed_profile(9, {'type': 'Feed'})

        assert queued[0][0] == (9, {'type': 'Feed'})  # -
        assert 1 <= queued[0][1] <= 10


class TestRefreshingAFeedsProfile:
    """What `refresh_feed_profile_task` takes from a feed's document."""

    @pytest.fixture
    def remote_feed(self, db_session):
        make_site()
        instance = make_instance(PEER)
        owner = make_user(instance, 'feedowner')
        feed = make_feed(instance, 'news')
        feed.ap_public_url = f'https://{PEER}/f/news'
        feed.ap_followers_url = None
        feed.ap_moderators_url = None
        db.session.commit()
        from types import SimpleNamespace
        return SimpleNamespace(feed=feed, owner=owner, instance=instance)

    def _document(self, **fields):
        document = {
            'type': 'Feed',
            'id': f'https://{PEER}/f/news',
            'preferredUsername': 'news',
            'name': 'News, refreshed',
            'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----refreshed'},
        }
        document.update(fields)
        return document

    def _refresh(self, remote_feed, document):
        with patch.object(ap_util, 'get_request',
                          return_value=httpx.Response(200, json=document)):
            ap_util.refresh_feed_profile_task(remote_feed.feed.id)
        db.session.expire_all()
        return db.session.get(Feed, remote_feed.feed.id)

    def test_the_lemmy_spelling_of_the_owner_collection_is_read(self, remote_feed):
        """Lemmy, mbin and PieFed send `attributedTo`."""
        refreshed = self._refresh(remote_feed, self._document(
            attributedTo=f'https://{PEER}/f/news/moderators'))

        assert refreshed.ap_moderators_url == f'https://{PEER}/f/news/moderators'

    def test_the_kbin_spelling_is_read_too(self, remote_feed):
        """kbin sends `moderators`. The column is overwritten on every refresh, so an unread key would lose the owners.
        """
        refreshed = self._refresh(remote_feed, self._document(
            moderators=f'https://{PEER}/f/news/mods'))

        assert refreshed.ap_moderators_url == f'https://{PEER}/f/news/mods'

    def test_a_document_with_neither_clears_the_column(self, remote_feed):
        """The column is overwritten, so a collection the server no longer publishes is not fetched for ever."""
        remote_feed.feed.ap_moderators_url = f'https://{PEER}/f/news/old-mods'
        db.session.commit()

        refreshed = self._refresh(remote_feed, self._document())

        assert refreshed.ap_moderators_url is None

    @pytest.mark.usefixtures('nsfw_shown')
    def test_the_nsfl_flag_is_taken_from_the_document(self, remote_feed):
        """A content label from the feed's own server, which readers filter on."""
        refreshed = self._refresh(remote_feed, self._document(nsfl=True))

        assert refreshed.nsfl is True

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_false_nsfl_does_not_set_the_flag(self, remote_feed):
        """Unlike `sensitive`, a refresh only ever turns `nsfl` on."""
        remote_feed.feed.nsfl = True
        db.session.commit()

        refreshed = self._refresh(remote_feed, self._document(nsfl=False))

        assert refreshed.nsfl is True

    def test_an_existing_member_is_promoted_to_owner(self, remote_feed):
        """A subscriber named as an owner already has a row, and a second one would break the unique constraint."""
        member = make_feed_member(remote_feed.owner, remote_feed.feed)
        member.is_owner = False
        db.session.commit()

        # The task calls `get_request` twice: for the feed's document, then for the owner collection it names.
        with patch.object(ap_util, 'get_request', side_effect=[
                httpx.Response(200,
                               json=self._document(attributedTo=f'https://{PEER}/f/news/mods')),
                httpx.Response(200, json={'type': 'OrderedCollection', 'totalItems': 1,
                                          'orderedItems': [remote_feed.owner.ap_profile_id]})]), \
                patch.object(ap_util, 'find_actor_or_create',
                             return_value=remote_feed.owner), \
                patch.object(ap_util.time, 'sleep'):
            ap_util.refresh_feed_profile_task(remote_feed.feed.id)

        db.session.expire_all()
        rows = FeedMember.query.filter_by(feed_id=remote_feed.feed.id,
                                         user_id=remote_feed.owner.id).all()
        assert len(rows) == 1
        assert rows[0].is_owner is True


class TestADocumentThatCannotBeRead:
    """`actor_json_to_model` with keys missing from the document."""

    def test_endpoints_without_a_shared_inbox_still_produces_a_row(self, db_session):
        """`endpoints` without a `sharedInbox` leaves the inbox empty; it must not raise."""
        make_site()
        make_instance(PEER)
        db.session.commit()

        result = actor_json_to_model({
            'type': 'Person',
            'id': f'https://{PEER}/u/nokeys',
            'preferredUsername': 'nokeys',
            'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'},
            'endpoints': {},
        }, 'nokeys', PEER)

        assert result is not None
        assert result.ap_inbox_url == ''
        assert db.session.query(User).filter_by(user_name='nokeys').count() == 1

    def test_a_document_with_the_keys_produces_a_row(self, db_session):
        """The control: a document with its own inbox."""
        make_site()
        make_instance(PEER)
        db.session.commit()

        result = actor_json_to_model({
            'type': 'Person',
            'id': f'https://{PEER}/u/haskeys',
            'preferredUsername': 'haskeys',
            'inbox': f'https://{PEER}/u/haskeys/inbox',
            'outbox': f'https://{PEER}/u/haskeys/outbox',
            'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'},
        }, 'haskeys', PEER)

        assert result is not None
        assert result.user_name == 'haskeys'


class TestTheUserAgentBlocklistStub:
    """`banned_user_agents`, which is not implemented."""

    def test_it_blocks_nothing_yet(self):
        """`banned_user_agents` is a stub. Filling it in should be a visible change, because a blocklist that quietly
        starts to match cuts off federation.
        """
        assert banned_user_agents() == []
