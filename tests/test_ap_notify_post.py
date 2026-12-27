"""Two of `create_post`'s refusals (a local-only community, a blocked domain), `notify_about_post`, and
`notify_about_post_task`, which tells the subscribers of the author, the community, its topic and the feeds holding it
about a new post, in that order.

Most tests notify a second subscriber in the same run, so an empty result cannot mean that nothing ran.

The task commits on its own session, which expires nothing in `db.session`. Read its results with a fresh query
(`_notifications_for`) or after `db.session.refresh()`.
"""
import contextlib
import json

import pytest
from sqlalchemy.exc import DataError

from app import db
from app.activitypub.util import create_post
from app.shared.post_notices import notify_about_post, notify_about_post_task
from app.constants import (NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_TOPIC,
                           NOTIF_USER)
from app.models import ActivityPubLog, Instance, Notification, Post, Topic
from app.utils import utcnow
from tests.factories import (make_community, make_community_block, make_domain,
                             make_feed, make_feed_item, make_instance,
                             make_instance_block, make_notification_subscription,
                             make_post, make_site, make_user, make_user_block)

PEER = 'peer.example'


@pytest.fixture
def ap_log(app):
    """Turn on the ActivityPubLog rows, the only thing that tells one `create_post` refusal from another: they all
    return None and create nothing. The `app` fixture is session-scoped, so the setting must be restored.
    """
    app.config['LOG_ACTIVITYPUB_TO_DB'] = True
    yield
    app.config['LOG_ACTIVITYPUB_TO_DB'] = False


def _seed_scenario(local_only=False):
    """A community on the peer, a remote author and one Post by them.

    An instance and a user are seeded first, because `make_community` hardcodes `instance_id=1` and `user_id=1`.
    """
    make_site()
    instance = make_instance(PEER)
    make_user(instance, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    community.local_only = local_only
    author = make_user(instance, 'author')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/1')
    db.session.commit()
    return community, post, author


def _post_doc(**fields):
    """A Create activity with a public Page as its object; `fields` override the object's.

    `to` is Public because `create_post` refuses an object with no addressing as 'direct' before it reaches anything
    else. The object's id differs from the seeded post's: `Post.ap_id` is unique, and on a clash `new_post` returns
    the existing row as if it had just been created.
    """
    obj = {'id': f'https://{PEER}/post/2', 'type': 'Page',
           'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': []}
    obj.update(fields)
    return {'id': f'https://{PEER}/activities/create/1',
            'type': 'Create',
            'object': obj}


def _subscribe(user, entity_id, type_):
    """Subscribe `user` to an entity. `entity_id` is a user, community, topic or feed id, depending on `type_`."""
    return make_notification_subscription(user, entity_id, type_)


class _Recorder:
    """Stands in for `notify_about_post_task` and records whether it was called directly or through `.delay()`. Celery
    is eager in tests, so both have the same effect and only the call itself tells them apart.
    """

    def __init__(self):
        self.inline = []
        self.delayed = []

    def __call__(self, *args, **kwargs):
        self.inline.append((args, kwargs))

    def delay(self, *args, **kwargs):
        self.delayed.append((args, kwargs))


def test_a_local_only_community_discards_the_post(app, db_session, ap_log):
    """The log message is compared whole: a substring could match another refusal's row."""
    community, seeded_post, author = _seed_scenario(local_only=True)

    result = create_post(store_ap_json=True, community=community,
                         request_json=_post_doc(name='a federated post'), user=author)

    assert result is None
    assert Post.query.count() == 1
    assert Post.query.one().id == seeded_post.id
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Community is local only, post discarded'


def test_a_post_on_an_admin_blocked_domain_is_swallowed_by_the_tail_except(app, db_session, ap_log, http_mock):
    """`create_post` catches what `new_post` raises and logs it. The failure here is a real one, a link to a domain an
    admin has blocked.

    `new_post` first asks the link's type with a HEAD request, and respx's error for an unmocked request would be
    logged instead. The type served is not an image, so no File row is added.
    """
    community, seeded_post, author = _seed_scenario()
    http_mock.head('https://blocked.example/article').respond(
        200, headers={'Content-Type': 'text/html'})
    domain = make_domain('blocked.example')
    domain.banned = True
    db.session.commit()
    document = _post_doc(name='a federated post',
                         attachment=[{'type': 'Link',
                                      'href': 'https://blocked.example/article'}])

    result = create_post(store_ap_json=True, community=community,
                         request_json=document, user=author)

    assert result is None
    assert Post.query.count() == 1
    assert Post.query.one().id == seeded_post.id
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'blocked.example is blocked by admin'


@pytest.mark.parametrize('debug', [True, False])
def test_notify_about_post_dispatches_inline_only_under_debug(app, db_session, monkeypatch, debug):
    """Flask's `app.debug` reads `config['DEBUG']`."""
    community, post, author = _seed_scenario()
    recorder = _Recorder()
    monkeypatch.setattr('app.shared.post_notices.notify_about_post_task', recorder)
    monkeypatch.setitem(app.config, 'DEBUG', debug)

    notify_about_post(post)

    if debug:
        assert recorder.inline == [((post.id,), {})]
        assert recorder.delayed == []
    else:
        assert recorder.delayed == [((post.id,), {})]
        assert recorder.inline == []


def _notifications_for(user):
    """Every Notification for one recipient, freshly read, in the order they were created."""
    return (db.session.query(Notification)
            .filter_by(user_id=user.id)
            .order_by(Notification.id)
            .all())


def _peer_instance():
    """The Instance `_seed_scenario` seeds for PEER, which it does not return. It is also the posts' `instance_id`."""
    return Instance.query.filter_by(domain=PEER).one()


def test_a_subscriber_to_the_author_is_notified(app, db_session):
    """`community.ap_id` is set to something other than the community's name, so `targets` shows which of the two was
    used.

    The task runs on the fourth post, so that no two ids in `targets` are the same number. Every table's ids start at
    1, and equal ids would hide one being used for another.
    """
    community, seeded_post, author = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    make_post(community, author, ap_id=f'https://{PEER}/post/2')
    make_post(community, author, ap_id=f'https://{PEER}/post/3')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/4')
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    assert len({community.id, post.id, author.id, subscriber.id}) == 4
    # The post's instance shares its id with the community, so it cannot join the distinct set above. What matters is
    # that it is not the post's own id.
    assert post.instance_id == community.id
    assert post.instance_id != post.id
    _subscribe(subscriber, author.id, NOTIF_USER)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification.notif_type == NOTIF_USER
    assert notification.subtype == 'new_post_from_followed_user'
    assert notification.url == f'/post/{post.id}'
    assert notification.title == 'a post'
    assert notification.author_id == author.id
    assert notification.targets == {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': 'a post',
                                    'community_id': post.community_id,
                                    'community_name': f'microblogs@{PEER}',
                                    'author_id': author.id,
                                    'author_user_name': f'author@{PEER}'}


def test_the_author_is_not_notified_even_when_subscribed_to_themselves(app, db_session):
    """`subscribe_user` refuses a self-subscription, but the table holds one without complaint."""
    community, post, author = _seed_scenario()
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(author, author.id, NOTIF_USER)
    _subscribe(subscriber, author.id, NOTIF_USER)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(author) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_who_blocked_the_community_is_not_notified(app, db_session):
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'community_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, author.id, NOTIF_USER)
    _subscribe(subscriber, author.id, NOTIF_USER)
    make_community_block(blocker, community)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_who_blocked_the_author_is_not_notified(app, db_session):
    """Blocking an author does not delete an earlier subscription to them."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'author_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, author.id, NOTIF_USER)
    _subscribe(subscriber, author.id, NOTIF_USER)
    make_user_block(blocker, author)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_who_blocked_the_instance_is_not_notified(app, db_session):
    """The instance that counts is the post's, which `make_post` copies from the author."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'instance_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, author.id, NOTIF_USER)
    _subscribe(subscriber, author.id, NOTIF_USER)
    make_instance_block(blocker, instance)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_the_notified_subscribers_unread_counter_is_incremented(app, db_session):
    """The counter starts at 7, so that 8 can be neither the column's default nor a constant."""
    community, post, author = _seed_scenario()
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    subscriber.unread_notifications = 7
    _subscribe(subscriber, author.id, NOTIF_USER)
    db.session.commit()

    notify_about_post_task(post.id)

    db.session.refresh(subscriber)
    assert subscriber.unread_notifications == 8
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_to_the_community_is_notified(app, db_session):
    """The task runs on a second post, so that `post_id` and `community_id` are different numbers. `community.ap_id`
    is set to something other than the community's name, so `targets` shows which was used.
    """
    community, seeded_post, author = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
    assert post.id != community.id
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification.notif_type == NOTIF_COMMUNITY
    assert notification.subtype == 'new_post_in_followed_community'
    assert notification.url == f'/post/{post.id}'
    assert notification.title == 'a post'
    assert notification.author_id == author.id
    assert notification.targets == {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': 'a post',
                                    'community_name': f'microblogs@{PEER}',
                                    'community_id': community.id}


def test_the_author_is_not_notified_even_when_subscribed_to_their_own_community(app, db_session):
    """Nothing stops a user from subscribing to a community and then posting in it."""
    community, post, author = _seed_scenario()
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(author, community.id, NOTIF_COMMUNITY)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(author) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_already_notified_by_the_user_arm_is_not_notified_again(app, db_session):
    """`dual` subscribes to the author and to the community. The author arm runs first, so theirs is the only row.
    `community_only` shows that the community arm ran too.
    """
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    dual = make_user(instance, 'dual_subscriber', local=True)
    community_only = make_user(instance, 'community_subscriber', local=True)
    _subscribe(dual, author.id, NOTIF_USER)
    _subscribe(dual, community.id, NOTIF_COMMUNITY)
    _subscribe(community_only, community.id, NOTIF_COMMUNITY)
    db.session.commit()

    notify_about_post_task(post.id)

    dual_notifications = _notifications_for(dual)
    assert len(dual_notifications) == 1
    assert dual_notifications[0].notif_type == NOTIF_USER
    assert dual_notifications[0].subtype == 'new_post_from_followed_user'
    assert dual_notifications[0].targets['community_id'] == post.community_id
    assert dual_notifications[0].targets['author_user_name'] == f'author@{PEER}'

    control_notifications = _notifications_for(community_only)
    assert len(control_notifications) == 1
    assert control_notifications[0].notif_type == NOTIF_COMMUNITY
    assert control_notifications[0].subtype == 'new_post_in_followed_community'


def test_a_community_subscriber_who_blocked_the_author_is_not_notified(app, db_session):
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'author_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, community.id, NOTIF_COMMUNITY)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    make_user_block(blocker, author)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_community_subscriber_who_blocked_the_community_is_not_notified(app, db_session):
    """Blocking a community deletes no subscription to it."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'community_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, community.id, NOTIF_COMMUNITY)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    make_community_block(blocker, community)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_community_subscriber_who_blocked_the_instance_is_not_notified(app, db_session):
    """The instance that counts is the post's, which `make_post` copies from the author."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'instance_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, community.id, NOTIF_COMMUNITY)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    make_instance_block(blocker, instance)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_the_notified_community_subscribers_unread_counter_is_incremented(app, db_session):
    """The counter starts at 7, so that 8 can be neither the column's default nor a constant."""
    community, post, author = _seed_scenario()
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    subscriber.unread_notifications = 7
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    db.session.commit()

    notify_about_post_task(post.id)

    db.session.refresh(subscriber)
    assert subscriber.unread_notifications == 8
    assert len(_notifications_for(subscriber)) == 1


def _seed_topic(community, name='news'):
    """A Topic holding `community`. Call it once per test.

    The id is fixed at 9, away from the ids the sequences give the community and the post. The arms differ only in
    which entity id they look subscribers up by, so equal ids would hide a mix-up. `name` and `machine_name` differ
    for the same reason.
    """
    topic = Topic(id=9, machine_name=name, name=name.title())
    db.session.add(topic)
    db.session.commit()
    community.topic_id = topic.id
    db.session.commit()
    return topic


def test_a_subscriber_to_the_communitys_topic_is_notified(app, db_session):
    """The subscriber follows the topic and not the community, so no other arm can notify them.

    The ids in play are all different numbers, so `targets` cannot name the wrong one unnoticed; that is why the test
    seeds its own author before its own post. The unread counter starts at 7, so that 8 can be neither the default nor
    a constant.
    """
    community, seeded_post, seeded_author = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    topic = _seed_topic(community)
    instance = _peer_instance()
    author = make_user(instance, 'topic_author')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
    subscriber = make_user(instance, 'subscriber', local=True)
    subscriber.unread_notifications = 7
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    db.session.commit()
    assert len({community.id, post.id, author.id, subscriber.id, topic.id}) == 5

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification.notif_type == NOTIF_TOPIC
    assert notification.subtype == 'new_post_in_followed_topic'
    assert notification.url == f'/post/{post.id}'
    assert notification.title == 'a post'
    assert notification.author_id == author.id
    assert notification.targets == {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': 'a post',
                                    'community_id': post.community_id,
                                    'community_name': f'microblogs@{PEER}',
                                    'topic_name': 'News',
                                    'topic_machine_name': 'news',
                                    'author_id': author.id}
    db.session.refresh(subscriber)
    assert subscriber.unread_notifications == 8


def test_the_author_is_not_notified_even_when_subscribed_to_their_communitys_topic(app, db_session):
    """Nothing stops a user from following a topic and then posting into one of its communities."""
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(author, topic.id, NOTIF_TOPIC)
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(author) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_already_notified_by_the_community_arm_is_not_notified_again(app, db_session):
    """`dual` subscribes to the community and to the topic. The community arm runs first, so theirs is the only row.
    `topic_only` shows that the topic arm ran too.
    """
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    instance = _peer_instance()
    dual = make_user(instance, 'dual_subscriber', local=True)
    topic_only = make_user(instance, 'topic_subscriber', local=True)
    _subscribe(dual, community.id, NOTIF_COMMUNITY)
    _subscribe(dual, topic.id, NOTIF_TOPIC)
    _subscribe(topic_only, topic.id, NOTIF_TOPIC)
    db.session.commit()

    notify_about_post_task(post.id)

    dual_notifications = _notifications_for(dual)
    assert len(dual_notifications) == 1
    assert dual_notifications[0].notif_type == NOTIF_COMMUNITY
    assert dual_notifications[0].subtype == 'new_post_in_followed_community'
    assert 'topic_name' not in dual_notifications[0].targets
    assert 'community_id' in dual_notifications[0].targets

    control_notifications = _notifications_for(topic_only)
    assert len(control_notifications) == 1
    assert control_notifications[0].notif_type == NOTIF_TOPIC
    assert control_notifications[0].subtype == 'new_post_in_followed_topic'


def test_a_topic_subscriber_who_blocked_the_author_is_not_notified(app, db_session):
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    instance = _peer_instance()
    blocker = make_user(instance, 'author_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, topic.id, NOTIF_TOPIC)
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    make_user_block(blocker, author)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_topic_subscriber_who_blocked_the_community_is_not_notified(app, db_session):
    """The recipient follows the topic, not the community, so only their block of the community can keep the post out.
    """
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    instance = _peer_instance()
    blocker = make_user(instance, 'community_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, topic.id, NOTIF_TOPIC)
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    make_community_block(blocker, community)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_topic_subscriber_who_blocked_the_instance_is_not_notified(app, db_session):
    """The instance that counts is the post's, which `make_post` copies from the author."""
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    instance = _peer_instance()
    blocker = make_user(instance, 'instance_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(blocker, topic.id, NOTIF_TOPIC)
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    make_instance_block(blocker, instance)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def _seed_feed(community, instance, name, feed_id, title):
    """A Feed holding `community`, with an id the caller picks: not 9, which is `_seed_topic`'s, nor one the sequences
    give.

    The arms differ only in which entity id they look subscribers up by, so equal ids would hide a mix-up. `title`
    must differ from `name`, because the notification names the feed by its title.
    """
    # Public: a subscriber who may not read a private feed is not notified of it.
    feed = make_feed(instance, name=name, public=True)
    feed.title = title
    feed.id = feed_id
    db.session.commit()
    make_feed_item(feed, community)
    return feed


def test_a_subscriber_to_a_feed_containing_the_community_is_notified(app, db_session):
    """`unrelated` subscribes to a feed that holds another community. A feed that held none would be left out by the
    join alone and would not test the filter.

    The ids in play are all different numbers, so `targets` cannot name the wrong one unnoticed. The unread counter
    starts at 7, so that 8 can be neither the default nor a constant.
    """
    community, seeded_post, seeded_author = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    instance = _peer_instance()
    author = make_user(instance, 'feed_author')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
    subscriber = make_user(instance, 'subscriber', local=True)
    subscriber.unread_notifications = 7
    unrelated = make_user(instance, 'unrelated_subscriber', local=True)
    other_community = make_community(name='othercommunity', host=PEER)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    other_feed = _seed_feed(other_community, instance, name='otherfeed', feed_id=7,
                            title='Another Feed')
    _subscribe(subscriber, feed.id, NOTIF_FEED)
    _subscribe(unrelated, other_feed.id, NOTIF_FEED)
    db.session.commit()
    assert len({community.id, post.id, author.id, subscriber.id, unrelated.id,
                feed.id, other_feed.id}) == 7

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification.notif_type == NOTIF_FEED
    assert notification.subtype == 'new_post_in_followed_feed'
    assert notification.url == f'/post/{post.id}'
    assert notification.title == 'a post'
    assert notification.author_id == author.id
    assert notification.targets == {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': 'a post',
                                    'community_id': post.community_id,
                                    'community_name': f'microblogs@{PEER}',
                                    'feed_id': feed.id,
                                    'feed_name': 'A Feed',
                                    'feed_link': feed.stored_link()}
    assert _notifications_for(unrelated) == []
    db.session.refresh(subscriber)
    assert subscriber.unread_notifications == 8


def test_the_author_is_not_notified_even_when_subscribed_to_a_feed(app, db_session):
    """Nothing stops a user from following a feed and then posting into one of its communities."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    subscriber = make_user(instance, 'subscriber', local=True)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(author, feed.id, NOTIF_FEED)
    _subscribe(subscriber, feed.id, NOTIF_FEED)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(author) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_subscriber_already_notified_by_the_topic_arm_is_not_notified_again(app, db_session):
    """`dual` subscribes to the topic and to the feed. The topic arm runs first, so theirs is the only row.
    `feed_only` shows that the feed arm ran too.
    """
    community, post, author = _seed_scenario()
    topic = _seed_topic(community)
    instance = _peer_instance()
    dual = make_user(instance, 'dual_subscriber', local=True)
    feed_only = make_user(instance, 'feed_subscriber', local=True)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(dual, topic.id, NOTIF_TOPIC)
    _subscribe(dual, feed.id, NOTIF_FEED)
    _subscribe(feed_only, feed.id, NOTIF_FEED)
    db.session.commit()
    assert len({community.id, topic.id, feed.id}) == 3

    notify_about_post_task(post.id)

    dual_notifications = _notifications_for(dual)
    assert len(dual_notifications) == 1
    assert dual_notifications[0].notif_type == NOTIF_TOPIC
    assert dual_notifications[0].subtype == 'new_post_in_followed_topic'
    assert 'feed_id' not in dual_notifications[0].targets
    assert 'topic_name' in dual_notifications[0].targets

    control_notifications = _notifications_for(feed_only)
    assert len(control_notifications) == 1
    assert control_notifications[0].notif_type == NOTIF_FEED
    assert control_notifications[0].subtype == 'new_post_in_followed_feed'
    assert control_notifications[0].targets['feed_id'] == feed.id


def test_a_feed_subscriber_who_blocked_the_author_is_not_notified(app, db_session):
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'author_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(blocker, feed.id, NOTIF_FEED)
    _subscribe(subscriber, feed.id, NOTIF_FEED)
    make_user_block(blocker, author)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_feed_subscriber_who_blocked_the_community_is_not_notified(app, db_session):
    """The recipient follows the feed, not the community, so only their block of the community can keep the post out.
    """
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    blocker = make_user(instance, 'community_blocker', local=True)
    subscriber = make_user(instance, 'subscriber', local=True)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(blocker, feed.id, NOTIF_FEED)
    _subscribe(subscriber, feed.id, NOTIF_FEED)
    make_community_block(blocker, community)
    db.session.commit()

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []
    assert len(_notifications_for(subscriber)) == 1


def test_a_feed_subscriber_who_blocked_the_instance_is_skipped_for_every_feed(app, db_session):
    """The feed arm is the only one that can reach the same subscriber twice, once per feed.

    `dual_feed` follows both feeds and must get one row; which feed it names is not asserted, because the query has no
    order. `second_only` follows the second feed alone, which shows that both feeds were processed.
    """
    community, seeded_post, seeded_author = _seed_scenario()
    instance = _peer_instance()
    author = make_user(instance, 'feed_author')
    post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
    blocker = make_user(instance, 'instance_blocker', local=True)
    dual_feed = make_user(instance, 'two_feed_subscriber', local=True)
    second_only = make_user(instance, 'second_feed_subscriber', local=True)
    feed_one = _seed_feed(community, instance, name='firstfeed', feed_id=8,
                          title='First Feed')
    feed_two = _seed_feed(community, instance, name='secondfeed', feed_id=10,
                          title='Second Feed')
    _subscribe(blocker, feed_one.id, NOTIF_FEED)
    _subscribe(blocker, feed_two.id, NOTIF_FEED)
    _subscribe(dual_feed, feed_one.id, NOTIF_FEED)
    _subscribe(dual_feed, feed_two.id, NOTIF_FEED)
    _subscribe(second_only, feed_two.id, NOTIF_FEED)
    make_instance_block(blocker, instance)
    db.session.commit()
    assert len({community.id, post.id, author.id, blocker.id, dual_feed.id,
                second_only.id, feed_one.id, feed_two.id}) == 8

    notify_about_post_task(post.id)

    assert _notifications_for(blocker) == []

    dual_notifications = _notifications_for(dual_feed)
    assert len(dual_notifications) == 1
    assert dual_notifications[0].notif_type == NOTIF_FEED
    assert dual_notifications[0].subtype == 'new_post_in_followed_feed'

    second_notifications = _notifications_for(second_only)
    assert len(second_notifications) == 1
    assert second_notifications[0].notif_type == NOTIF_FEED
    assert second_notifications[0].targets['feed_id'] == feed_two.id
    assert second_notifications[0].targets['feed_name'] == 'Second Feed'


def test_store_ap_json_decides_whether_the_log_row_carries_the_activity(app, db_session, ap_log):
    """Both cases in one test, because the column has no default: None alone would also pass if nothing were ever
    written.

    The stored activity is compared after json.loads, because Flask's `json.dumps` sorts keys.
    """
    community, seeded_post, author = _seed_scenario(local_only=True)
    document = _post_doc(name='a federated post')

    stored = create_post(store_ap_json=True, community=community,
                         request_json=document, user=author)
    not_stored = create_post(store_ap_json=False, community=community,
                             request_json=document, user=author)

    assert stored is None
    assert not_stored is None
    assert Post.query.count() == 1
    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert len(logs) == 2
    assert [log.exception_message for log in logs] == [
        'Community is local only, post discarded',
        'Community is local only, post discarded']
    assert json.loads(logs[0].activity_json) == document
    assert logs[1].activity_json is None


def test_a_community_with_no_ap_id_is_named_by_its_name_in_the_user_arm(app, db_session):
    """`make_community` sets no `ap_id`. The author does have one, so both forms of name appear in the same `targets`.
    """
    community, post, author = _seed_scenario()
    assert community.ap_id is None
    assert community.name == 'microblogs'
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(subscriber, author.id, NOTIF_USER)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_USER
    assert notifications[0].targets['community_name'] == 'microblogs'
    assert notifications[0].targets['author_user_name'] == f'author@{PEER}'


def test_a_local_author_is_named_by_their_user_name(app, db_session):
    """A local user has no `ap_id`. The community does here, the reverse of the test above."""
    community, seeded_post, seeded_author = _seed_scenario()
    community.ap_id = f'microblogs@{PEER}'
    instance = _peer_instance()
    author = make_user(instance, 'local_author', local=True)
    assert author.ap_id is None
    post = make_post(community, author, ap_id=f'https://{PEER}/post/2')
    subscriber = make_user(instance, 'subscriber', local=True)
    _subscribe(subscriber, author.id, NOTIF_USER)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_USER
    assert notifications[0].targets['author_user_name'] == 'local_author'
    assert notifications[0].targets['community_name'] == f'microblogs@{PEER}'


def test_a_community_with_no_ap_id_is_named_by_its_name_in_the_community_arm(app, db_session):
    community, post, author = _seed_scenario()
    assert community.ap_id is None
    assert community.name == 'microblogs'
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(subscriber, community.id, NOTIF_COMMUNITY)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_COMMUNITY
    assert notifications[0].targets['community_name'] == 'microblogs'


def test_a_community_with_no_ap_id_is_named_by_its_name_in_the_topic_arm(app, db_session):
    community, post, author = _seed_scenario()
    assert community.ap_id is None
    assert community.name == 'microblogs'
    topic = _seed_topic(community)
    subscriber = make_user(_peer_instance(), 'subscriber', local=True)
    _subscribe(subscriber, topic.id, NOTIF_TOPIC)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_TOPIC
    assert notifications[0].targets['community_name'] == 'microblogs'
    assert notifications[0].targets['topic_name'] == 'News'


def test_a_community_with_no_ap_id_is_named_by_its_name_in_the_feed_arm(app, db_session):
    community, post, author = _seed_scenario()
    assert community.ap_id is None
    assert community.name == 'microblogs'
    instance = _peer_instance()
    subscriber = make_user(instance, 'subscriber', local=True)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(subscriber, feed.id, NOTIF_FEED)
    db.session.commit()

    notify_about_post_task(post.id)

    notifications = _notifications_for(subscriber)
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_FEED
    assert notifications[0].targets['community_name'] == 'microblogs'
    assert notifications[0].targets['feed_name'] == 'A Feed'


INT_MAX = 2147483647  # PostgreSQL's integer maximum


def test_a_failing_recipient_mid_fan_out_rolls_back_only_that_recipient(app, db_session):
    """Each arm commits per recipient, so someone an earlier arm notified keeps their notification when a later arm
    fails.

    `notified` is reached by the author arm, then `broken` by the community arm. The unread counter of `broken` is at
    the integer maximum, so the COMMIT refuses its increment with DataError after the notification was added, and
    there is something to roll back.
    """
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    notified = make_user(instance, 'notified', local=True)
    notified.unread_notifications = 7
    broken = make_user(instance, 'broken', local=True)
    broken.unread_notifications = INT_MAX
    _subscribe(notified, author.id, NOTIF_USER)
    _subscribe(broken, community.id, NOTIF_COMMUNITY)
    db.session.commit()
    assert len({author.id, notified.id, broken.id}) == 3
    assert Notification.query.count() == 0

    with pytest.raises(DataError) as excinfo:
        notify_about_post_task(post.id)

    assert 'out of range' in str(excinfo.value)

    survivors = _notifications_for(notified)
    assert len(survivors) == 1
    assert survivors[0].notif_type == NOTIF_USER
    assert survivors[0].subtype == 'new_post_from_followed_user'
    assert survivors[0].author_id == author.id
    assert _notifications_for(broken) == []
    assert Notification.query.count() == 1
    db.session.refresh(notified)
    db.session.refresh(broken)
    assert notified.unread_notifications == 8
    assert broken.unread_notifications == INT_MAX


def test_a_retried_fan_out_skips_recipients_already_notified(app, db_session):
    """Celery retries the task from the top. A recipient who already has a notification for this post's url is
    skipped, so the retry reaches only those the failed attempt missed.
    """
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    notified = make_user(instance, 'notified', local=True)
    notified.unread_notifications = 7
    broken = make_user(instance, 'broken', local=True)
    broken.unread_notifications = INT_MAX
    _subscribe(notified, author.id, NOTIF_USER)
    _subscribe(broken, community.id, NOTIF_COMMUNITY)
    db.session.commit()
    with pytest.raises(DataError):
        notify_about_post_task(post.id)
    db.session.rollback()
    broken.unread_notifications = 0
    db.session.commit()

    notify_about_post_task(post.id)

    assert len(_notifications_for(notified)) == 1
    assert len(_notifications_for(broken)) == 1
    db.session.refresh(notified)
    db.session.refresh(broken)
    assert notified.unread_notifications == 8
    assert broken.unread_notifications == 1


class _RecordingLockDouble:
    """An `app.redis_client` double whose `.lock(...)` records its key and
    returns a no-op context manager."""

    def __init__(self):
        self.keys = []

    def lock(self, key, *args, **kwargs):
        self.keys.append(key)
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # mark_site_active: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


def test_every_arm_increments_the_unread_counter_under_the_users_lock(app, db_session, monkeypatch):
    """Two posts reaching one recipient at the same time could lose an increment without the lock."""
    community, post, author = _seed_scenario()
    instance = _peer_instance()
    by_user = make_user(instance, 'user_subscriber', local=True)
    by_community = make_user(instance, 'community_subscriber', local=True)
    by_topic = make_user(instance, 'topic_subscriber', local=True)
    by_feed = make_user(instance, 'feed_subscriber', local=True)
    topic = _seed_topic(community)
    feed = _seed_feed(community, instance, name='afeed', feed_id=8, title='A Feed')
    _subscribe(by_user, author.id, NOTIF_USER)
    _subscribe(by_community, community.id, NOTIF_COMMUNITY)
    _subscribe(by_topic, topic.id, NOTIF_TOPIC)
    _subscribe(by_feed, feed.id, NOTIF_FEED)
    db.session.commit()
    double = _RecordingLockDouble()
    monkeypatch.setattr('app.redis_client', double)

    notify_about_post_task(post.id)

    assert double.keys == [f'lock:user:{by_user.id}', f'lock:user:{by_community.id}',
                           f'lock:user:{by_topic.id}', f'lock:user:{by_feed.id}']
    for subscriber in (by_user, by_community, by_topic, by_feed):
        db.session.refresh(subscriber)
        assert subscriber.unread_notifications == 1
