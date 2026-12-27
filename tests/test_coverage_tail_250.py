"""Three parts of `app/activitypub/util.py`: what a local account sees and loses when a peer bans it from a community
(`ban_user`, `unban_user`), attaching a remote feed as a child of a local one, and the inbox log (`log_incoming_ap`).
The ban row and modlog entry themselves are covered in tests/test_ap_moderation.py.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.activitypub import util as ap_util
from app.constants import NOTIF_BAN
from app.models import (ActivityPubLog, CommunityBan, CommunityJoinRequest,
                        CommunityMember, Notification, NotificationSubscription, Site)
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_site, make_user, seed_community_owner)


@pytest.fixture
def scene(app, db_session):
    make_site()
    instance = seed_community_owner('peer.example')
    community = make_community(name='books', host='test.piefed.local')
    author = make_user(instance, 'contentauthor', local=True)
    moderator = make_user(instance, 'themoderator', local=True)
    make_community_member(moderator, community, is_moderator=True)
    db.session.commit()
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, instance=instance, community=community,
                           author=author, moderator=moderator)


def a_block(summary='spam'):
    activity = {'id': 'https://peer.example/activities/block/1'}
    if summary is not None:
        activity['summary'] = summary
    return activity


class TestWhatABannedLocalAccountIsTold:
    """A remote community's ban of a local account: who is notified, and what else it removes."""

    def _ban(self, scene, summary='spam'):
        ap_util.ban_user(scene.moderator, scene.author, scene.community,
                         a_block(summary))

    def _notifications(self):
        return Notification.query.filter_by(notif_type=NOTIF_BAN).all()

    def test_somebody_who_has_posted_there_is_notified(self, scene):
        """The url opens a chat with the moderators, where the person can ask about the ban."""
        make_post(scene.community, scene.author, ap_id='https://test.piefed.local/p/1')
        db.session.commit()

        self._ban(scene)

        notification = self._notifications()[0]
        assert notification.user_id == scene.author.id
        assert notification.author_id == scene.moderator.id
        assert 'books' in notification.title
        assert notification.url == \
            f'/chat/ban_from_mod/{scene.author.id}/{scene.community.id}'
        assert notification.targets['community_id'] == scene.community.id

    def test_somebody_who_never_posted_there_is_not_notified(self, scene):
        """A ban from a community they never posted in is not news to them. The ban still happens."""
        self._ban(scene)

        assert self._notifications() == []
        assert CommunityBan.query.filter_by(user_id=scene.author.id,
                                            community_id=scene.community.id).count() == 1

    def test_the_unread_badge_goes_up_outside_debug(self, scene, monkeypatch):
        """Incrementing the badge can hang the app in debug, when an activity is re-submitted from the admin pages, so
        it is decided apart from the notification row.
        """
        make_post(scene.community, scene.author, ap_id='https://test.piefed.local/p/1')
        db.session.commit()
        monkeypatch.setattr(scene.app, 'debug', False)
        before = scene.author.unread_notifications or 0

        self._ban(scene)

        db.session.refresh(scene.author)
        assert scene.author.unread_notifications == before + 1

    def test_the_badge_is_left_alone_in_debug(self, scene, monkeypatch):
        make_post(scene.community, scene.author, ap_id='https://test.piefed.local/p/1')
        db.session.commit()
        monkeypatch.setattr(scene.app, 'debug', True)
        before = scene.author.unread_notifications or 0

        self._ban(scene)

        db.session.refresh(scene.author)
        assert scene.author.unread_notifications == before
        assert self._notifications() != []

    def test_a_pending_join_request_is_withdrawn(self, scene):
        """Otherwise a later approval would let them back in."""
        db.session.add(CommunityJoinRequest(user_id=scene.author.id,
                                            community_id=scene.community.id))
        db.session.commit()

        self._ban(scene)

        assert CommunityJoinRequest.query.filter_by(
            user_id=scene.author.id, community_id=scene.community.id).count() == 0

    def test_their_notification_subscription_is_removed(self, scene):
        """Otherwise they keep being told about posts they cannot reply to."""
        from app.constants import NOTIF_COMMUNITY

        db.session.add(NotificationSubscription(name='books', user_id=scene.author.id,
                                                entity_id=scene.community.id,
                                                type=NOTIF_COMMUNITY))
        db.session.commit()

        self._ban(scene)

        assert NotificationSubscription.query.filter_by(
            user_id=scene.author.id, entity_id=scene.community.id).count() == 0

    def test_a_remote_account_gets_none_of_it(self, scene):
        """A remote account's notifications, join requests and subscriptions belong to its own instance."""
        remote = make_user(scene.instance, 'faraway')
        remote.ap_id = 'faraway@peer.example'
        remote.ap_profile_id = 'https://peer.example/u/faraway'
        db.session.commit()
        make_post(scene.community, remote, ap_id='https://peer.example/p/1')
        db.session.add(CommunityJoinRequest(user_id=remote.id,
                                            community_id=scene.community.id))
        db.session.commit()

        ap_util.ban_user(scene.moderator, remote, scene.community, a_block())

        assert Notification.query.filter_by(notif_type=NOTIF_BAN).count() == 0
        assert CommunityJoinRequest.query.filter_by(user_id=remote.id).count() == 1
        # The ban itself is ours to record.
        assert CommunityBan.query.filter_by(user_id=remote.id).count() == 1

    def test_a_block_with_no_summary_bans_with_no_reason(self, scene):
        """`summary` is optional, and None would show in the modlog as the word None."""
        self._ban(scene, summary=None)

        ban = CommunityBan.query.filter_by(user_id=scene.author.id).one()
        assert ban.reason == ''


class TestAttachingARemoteFeedAsAChild:
    """`populate_child_feed_worker` resolves a handle like `~name@host` and records that feed as a child of one here."""

    def test_the_resolved_feed_is_attached_to_the_parent(self, scene):
        from app.models import Feed

        parent = Feed(name='parent', title='Parent', instance_id=1,
                      ap_profile_id='https://test.piefed.local/f/parent',
                      ap_public_url='https://test.piefed.local/f/parent')
        child = Feed(name='child', title='Child', instance_id=1,
                     ap_profile_id='https://peer.example/f/child',
                     ap_public_url='https://peer.example/f/child')
        db.session.add_all([parent, child])
        db.session.commit()

        parent_id, child_id = parent.id, child.id

        with patch('app.feed.util.search_for_feed', return_value=child) as search:
            ap_util.populate_child_feed_worker(parent_id, '~child@peer.example')

        # A Celery task, so it keeps the webfinger retry that requests do without.
        assert search.call_args.kwargs == {'retry': True, 'signed_in': True}

        # The worker ends with `db.session.remove()`, which detaches the objects held here, so read the row by id.
        assert db.session.get(Feed, child_id).parent_feed_id == parent_id

    def test_a_feed_that_cannot_be_resolved_raises(self, scene):
        """The task fails loudly instead of silently attaching nothing."""
        with patch('app.feed.util.search_for_feed', return_value=None):
            with pytest.raises(AttributeError):
                ap_util.populate_child_feed_worker(1, '~nothing@peer.example')

    def test_the_dispatcher_runs_inline_in_debug(self, scene, monkeypatch):
        monkeypatch.setattr(scene.app, 'debug', True)
        ran = []

        with patch.object(ap_util, 'populate_child_feed_worker') as worker:
            worker.side_effect = lambda *args: ran.append(args)
            ap_util.populate_child_feed(7, '~child@peer.example')

            assert worker.delay.call_count == 0

        assert ran == [(7, '~child@peer.example')]

    def test_the_dispatcher_queues_in_production(self, scene, monkeypatch):
        monkeypatch.setattr(scene.app, 'debug', False)
        queued = []

        with patch.object(ap_util, 'populate_child_feed_worker') as worker:
            worker.delay.side_effect = lambda *args: queued.append(args)
            ap_util.populate_child_feed(7, '~child@peer.example')

        assert queued == [(7, '~child@peer.example')]


class TestWritingTheInboxAuditTrail:
    """`log_incoming_ap` records what a peer sent and what was done with it. An operator reads it when something did not
    arrive.
    """

    def test_a_row_is_written_with_the_type_and_the_result(self, scene, monkeypatch):
        from app.constants import APLOG_CREATE, APLOG_SUCCESS

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_SUCCESS, None)

        row = ActivityPubLog.query.one()
        assert row.activity_id == 'https://peer.example/activities/1'
        assert row.result == 'success'
        assert row.direction == 'in'
        # Nothing was passed, so not even the string 'null' is stored.
        assert row.activity_json is None

    def test_a_failure_message_is_recorded(self, scene, monkeypatch):
        from app.constants import APLOG_CREATE, APLOG_FAILURE

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_FAILURE, None, 'the community is local only')

        assert ActivityPubLog.query.one().exception_message == \
            'the community is local only'

    def test_the_activity_body_is_stored_when_the_caller_passes_it(self, scene,
                                                                  monkeypatch):
        """Bodies take space and can be private messages, so they are kept only when the caller asks."""
        from app.constants import APLOG_CREATE, APLOG_SUCCESS

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_SUCCESS, {'type': 'Create'})

        assert '"type": "Create"' in ActivityPubLog.query.one().activity_json

    def test_a_callers_own_session_is_used_when_given(self, scene, monkeypatch):
        """Celery tasks have their own session, and must not commit through the request's."""
        from app.constants import APLOG_CREATE, APLOG_SUCCESS

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        added = []

        class Recording:
            def add(self, row):
                added.append(row)

            def commit(self):
                added.append('commit')

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_SUCCESS, None, session=Recording())

        assert added[-1] == 'commit'
        assert isinstance(added[0], ActivityPubLog)
        assert ActivityPubLog.query.count() == 0

    def test_nothing_is_written_when_db_logging_is_off(self, scene, monkeypatch):
        from app.constants import APLOG_CREATE, APLOG_SUCCESS

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', False)

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_SUCCESS, None)

        assert ActivityPubLog.query.count() == 0

    def test_file_logging_is_a_separate_switch(self, scene, monkeypatch):
        from app.constants import APLOG_CREATE, APLOG_SUCCESS

        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_DB', False)
        monkeypatch.setitem(scene.app.config, 'LOG_ACTIVITYPUB_TO_FILE', True)
        logged = []
        monkeypatch.setattr(scene.app.logger, 'info',
                            lambda message, *args, **kwargs: logged.append(message))

        ap_util.log_incoming_ap('https://peer.example/activities/1', APLOG_CREATE,
                                APLOG_SUCCESS, None)

        assert any('https://peer.example/activities/1' in line for line in logged)
        assert ActivityPubLog.query.count() == 0


class TestUnbanningWithNoStatedReason:
    """An unban whose activity gives no reason."""

    def test_an_undo_with_no_summary_unbans_with_an_empty_reason(self, scene):
        """The Undo usually has no `summary`: the reason was given with the ban. None would show in the public modlog as
        the word None.
        """
        from app.models import ModLog

        make_community_member(scene.author, scene.community)
        db.session.commit()
        ap_util.ban_user(scene.moderator, scene.author, scene.community, a_block())

        ap_util.unban_user(scene.moderator, scene.author, scene.community,
                           {'id': 'https://peer.example/activities/undo/1',
                            'object': {'id': 'https://peer.example/activities/block/1'}})

        assert CommunityBan.query.filter_by(user_id=scene.author.id,
                                            community_id=scene.community.id).count() == 0
        entry = ModLog.query.filter_by(action='unban_user').one()
        assert entry.reason == ''
