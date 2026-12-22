"""v1.9.3 and the fork around feeds: a feed's url may not take a local blocklist's name, subscribe_feed's
notification toggle on both arms, and the join and leave paths' remaining branches.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import db
from app.constants import NOTIF_FEED, SRC_API, SRC_WEB
from app.models import Blocklist, FeedItem, FeedMember, NotificationSubscription
from app.shared.feed import join_feed, subscribe_feed
from tests.factories import bearer, make_community, make_instance, make_local_feed, make_user, web_ctx
from tests.test_feed_forms import _seed as _form_seed, _validate
from tests.test_shared_feed_lifecycle import _remote_feed, _seed as _lifecycle_seed

pytestmark = pytest.mark.usefixtures('site')


# ----------------------------------------------------------------------------------------------------------------------
# AddCopyFeedForm: the blocklist name clash
# ----------------------------------------------------------------------------------------------------------------------

def test_a_url_that_is_a_local_blocklists_name_is_refused(app, db_session):
    instance, owner = _form_seed()
    db.session.add(Blocklist(title='Spam sources', machine_name='spamlist', user_id=owner.id))
    db.session.commit()

    valid, form = _validate(app, owner, url='spamlist')

    assert valid is False
    assert 'A blocklist with this url already exists.' in [str(e) for e in form.url.errors]


def test_a_remote_blocklist_of_the_same_name_is_no_clash(app, db_session):
    instance, owner = _form_seed()
    db.session.add(Blocklist(title='Theirs', machine_name='spamlist', ap_id='spamlist@remote.example',
                             ap_profile_id='https://remote.example/b/spamlist'))
    db.session.commit()

    valid, form = _validate(app, owner, url='spamlist')

    assert 'A blocklist with this url already exists.' not in [str(e) for e in form.url.errors]
    assert valid is True


# ----------------------------------------------------------------------------------------------------------------------
# subscribe_feed: new-post notifications for a feed
# ----------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def feed_world(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    assert make_user(instance, 'burnseat', local=True).id == 1
    reader = make_user(instance, 'reader', local=True)
    owner = make_user(instance, 'owner', local=True)
    feed = make_local_feed('newsfeed', public=True)
    feed.user_id = owner.id
    db.session.commit()
    return SimpleNamespace(reader=reader, owner=owner, feed=feed)


def subscriptions(user):
    return NotificationSubscription.query.filter_by(user_id=user.id, type=NOTIF_FEED).all()


def test_an_unknown_feed_is_refused(app, feed_world):
    with pytest.raises(Exception, match='feed_not_found'):
        subscribe_feed(9999, True, SRC_API, bearer(feed_world.reader))


def test_the_api_subscribes_and_unsubscribes(app, feed_world):
    auth = bearer(feed_world.reader)
    assert subscribe_feed(feed_world.feed.id, True, SRC_API, auth) == feed_world.reader.id
    row, = subscriptions(feed_world.reader)
    assert (row.entity_id, row.name) == (feed_world.feed.id, 'newsfeed')

    with pytest.raises(Exception, match='already existed'):
        subscribe_feed(feed_world.feed.id, True, SRC_API, auth)

    assert subscribe_feed(feed_world.feed.id, False, SRC_API, auth) == feed_world.reader.id
    assert subscriptions(feed_world.reader) == []

    with pytest.raises(Exception, match='did not exist'):
        subscribe_feed(feed_world.feed.id, False, SRC_API, auth)


def test_a_feed_the_caller_may_not_read_is_answered_as_unknown(app, feed_world):
    feed_world.feed.public = False
    db.session.commit()
    with pytest.raises(Exception, match='feed_not_found'):
        subscribe_feed(feed_world.feed.id, True, SRC_API, bearer(feed_world.reader))
    assert subscriptions(feed_world.reader) == []


def test_the_web_arm_toggles_and_renders_the_toggle(app, feed_world):
    with web_ctx(app, feed_world.reader):
        with patch('app.shared.feed.render_template', return_value='toggle') as render:
            assert subscribe_feed(feed_world.feed.id, None, SRC_WEB) == 'toggle'
        assert render.call_args.args[0] == 'feed/_notification_toggle.html'
        assert len(subscriptions(feed_world.reader)) == 1
        with patch('app.shared.feed.render_template', return_value='toggle'):
            subscribe_feed(feed_world.feed.id, None, SRC_WEB)
        assert subscriptions(feed_world.reader) == []


@pytest.mark.parametrize('subscribe, message', [(False, 'A subscription for this feed did not exist.'),
                                                (True, 'A subscription for this feed already existed.')])
def test_the_web_arm_flashes_what_the_api_raises(app, feed_world, subscribe, message):
    """Reached only by a caller that passes `subscribe` past the toggle: the web arm decides it from the current
    state, so this drives the two answers through a feed whose notify_new_posts says the opposite."""
    if subscribe:
        db.session.add(NotificationSubscription(name='x', user_id=feed_world.reader.id, entity_id=feed_world.feed.id,
                                                type=NOTIF_FEED))
        db.session.commit()
    with web_ctx(app, feed_world.reader):
        with patch('app.models.Feed.notify_new_posts', return_value=not subscribe), \
                patch('app.shared.feed.render_template', return_value='toggle'), \
                patch('app.shared.feed.flash') as flash:
            subscribe_feed(feed_world.feed.id, None, SRC_WEB)
    flash.assert_called_once_with(message)


# ----------------------------------------------------------------------------------------------------------------------
# join_feed: debug-mode subscription and a failed undo
# ----------------------------------------------------------------------------------------------------------------------

def test_in_debug_the_remote_collections_communities_are_joined_inline(app, db_session, monkeypatch):
    s = _lifecycle_seed()
    _remote_feed()
    s.member.feed_auto_follow = True
    resolved = make_community(name='fromcollection')
    resolved.ap_id = 'fromcollection@far.piefed.local'
    db.session.commit()
    member_id = s.member.id
    monkeypatch.setitem(app.config, 'DEBUG', True)

    subscribe = MagicMock()
    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.get_request') as get, \
                patch('app.community.subscribe.do_subscribe', subscribe), \
                patch('app.shared.feed.find_actor_or_create', return_value=resolved):
            get.return_value = SimpleNamespace(json=lambda: {'items': ['https://far.piefed.local/c/fromcollection']})
            join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert subscribe.call_args.args == ('fromcollection@far.piefed.local', member_id)
    assert subscribe.call_args.kwargs == {'joined_via_feed': True}
    assert subscribe.delay.call_count == 0
    assert FeedItem.query.count() == 1


def test_an_undo_that_fails_is_logged_and_the_join_still_fails_cleanly(app, db_session):
    s = _lifecycle_seed()
    _remote_feed()
    s.member.feed_auto_follow = False
    db.session.commit()
    member_id = s.member.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.task_selector', side_effect=RuntimeError('peer gone')) as undo, \
                patch('app.shared.feed.get_request') as get, \
                patch.object(app.logger, 'exception') as logged:
            get.return_value = SimpleNamespace(json=lambda: {'type': 'OrderedCollection'})
            with pytest.raises(ValueError):
                join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert undo.call_args.args[0] == 'leave_feed'
    assert 'Could not undo the Follow of feed' in logged.call_args.args[0]
    assert FeedMember.query.filter_by(user_id=member_id).count() == 0

