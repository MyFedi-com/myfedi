"""Telling the people who asked for it about a new post or reply."""
from flask import current_app
from flask_babel import _, force_locale, gettext
from sqlalchemy import update
from typing import Union

import app.extensions as app_pkg
from app.constants import NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_POST, NOTIF_REPLY, NOTIF_TOPIC, NOTIF_USER
from app.community_access import can_read, readable_title
from app.extensions import celery, db
from app.models import Community, Feed, FeedItem, Notification, Post, PostReply, ThreadMute, Topic, User
from app.utils import blocked_communities, blocked_or_banned_instances, blocked_users, feed_open_to, \
    get_recipient_language, get_task_session, notification_subscribers, patch_db_session, shorten_string


def notify_about_post(post: Post):
    """Tell everyone subscribed to the post's author, community, topic or feeds. Call it once the post is committed: a
    task reads it back (in debug mode it runs at once)."""
    if current_app.debug:
        notify_about_post_task(post.id)
    else:
        notify_about_post_task.delay(post.id)


# The name it always had: a task queued before an update is run after it.
@celery.task(name='app.activitypub.util.notify_about_post_task')
def notify_about_post_task(post_id):
    """Celery task behind notify_about_post. Each person is told once, by the first subscription that reaches them, and
    only when they may see the post and block neither its author, its community nor its instance."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            post = session.get(Post, post_id)

            author = session.get(User, post.user_id)

            community = session.get(Community, post.community_id)

            # A retried task skips anyone an earlier attempt already notified, as the fan-out commits per recipient
            notifications_sent_to = {row.user_id for row in session.query(Notification.user_id).filter(
                Notification.url == f"/post/{post.id}")}

            user_send_notifs_to = notification_subscribers(post.user_id, NOTIF_USER)
            for notify_id in user_send_notifs_to:
                blocked_senders = blocked_users(notify_id)
                blocked_comms = blocked_communities(notify_id)
                blocked_ints = blocked_or_banned_instances(notify_id)
                if notify_id != post.user_id and notify_id not in notifications_sent_to and \
                        post.user_id not in blocked_senders and \
                        post.community_id not in blocked_comms and \
                        post.instance_id not in blocked_ints and \
                        can_read(post, notify_id):
                    targets_data = {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': post.title,
                                    'community_id': community.id,
                                    'community_name': community.stored_link(),
                                    'author_id': post.user_id,
                                    'author_user_name': author.stored_link()}
                    new_notification = Notification(title=shorten_string(post.title, 150), url=f"/post/{post.id}",
                                                    user_id=notify_id, author_id=post.user_id,
                                                    notif_type=NOTIF_USER,
                                                    subtype='new_post_from_followed_user',
                                                    targets=targets_data)
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            community_send_notifs_to = notification_subscribers(post.community_id, NOTIF_COMMUNITY)
            for notify_id in community_send_notifs_to:
                blocked_senders = blocked_users(notify_id)
                blocked_comms = blocked_communities(notify_id)
                blocked_ints = blocked_or_banned_instances(notify_id)
                if notify_id != post.user_id and notify_id not in notifications_sent_to and \
                        post.user_id not in blocked_senders and post.community_id not in blocked_comms and \
                        post.instance_id not in blocked_ints and \
                        can_read(post, notify_id):
                    targets_data = {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': post.title,
                                    'community_name': community.stored_link(),
                                    'community_id': post.community_id}
                    new_notification = Notification(title=shorten_string(post.title, 150), url=f"/post/{post.id}",
                                                    user_id=notify_id, author_id=post.user_id,
                                                    notif_type=NOTIF_COMMUNITY,
                                                    subtype='new_post_in_followed_community',
                                                    targets=targets_data)
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            topic_send_notifs_to = notification_subscribers(post.community.topic_id, NOTIF_TOPIC)
            if post.community.topic_id:
                topic = session.get(Topic, post.community.topic_id)
            for notify_id in topic_send_notifs_to:
                blocked_senders = blocked_users(notify_id)
                blocked_comms = blocked_communities(notify_id)
                blocked_ints = blocked_or_banned_instances(notify_id)
                if notify_id != post.user_id and \
                        notify_id not in notifications_sent_to and \
                        post.user_id not in blocked_senders and \
                        post.community_id not in blocked_comms and \
                        post.instance_id not in blocked_ints and \
                        can_read(post, notify_id):
                    targets_data = {'gen': '0',
                                    'post_id': post.id,
                                    'post_title': post.title,
                                    'community_id': community.id,
                                    'community_name': community.stored_link(),
                                    'topic_name': topic.name,
                                    'topic_machine_name': topic.machine_name,
                                    'author_id': post.user_id}
                    new_notification = Notification(title=shorten_string(post.title, 150), url=f"/post/{post.id}",
                                                    user_id=notify_id, author_id=post.user_id,
                                                    notif_type=NOTIF_TOPIC,
                                                    subtype='new_post_in_followed_topic',
                                                    targets=targets_data)
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            community_feeds = session.query(Feed).join(FeedItem, FeedItem.feed_id == Feed.id).filter(
                FeedItem.community_id == post.community_id).all()

            for feed in community_feeds:
                feed_send_notifs_to = notification_subscribers(feed.id, NOTIF_FEED)
                for notify_id in feed_send_notifs_to:
                    blocked_senders = blocked_users(notify_id)
                    blocked_comms = blocked_communities(notify_id)
                    blocked_ints = blocked_or_banned_instances(notify_id)
                    if notify_id != post.user_id and \
                            notify_id not in notifications_sent_to and \
                            post.user_id not in blocked_senders and \
                            post.community_id not in blocked_comms and \
                            post.instance_id not in blocked_ints and \
                            can_read(post, notify_id) and \
                            feed_open_to(feed, notify_id):   # not one who may no longer read it
                        targets_data = {'gen': '0',
                                        'post_id': post.id,
                                        'post_title': post.title,
                                        'community_id': community.id,
                                        'community_name': community.stored_link(),
                                        'feed_id': feed.id,
                                        'feed_name': feed.title,
                                        'feed_link': feed.stored_link()
                                        }
                        new_notification = Notification(title=shorten_string(post.title, 150), url=f"/post/{post.id}",
                                                        user_id=notify_id, author_id=post.user_id,
                                                        notif_type=NOTIF_FEED,
                                                        subtype='new_post_in_followed_feed',
                                                        targets=targets_data)
                        with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                            session.add(new_notification)
                            user = session.get(User, notify_id)
                            user.unread_notifications += 1
                            session.commit()
                        notifications_sent_to.add(notify_id)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _thread_unmuted(user_ids, post_id: int) -> set:
    """`user_ids` but those who muted the thread of `post_id`."""
    wanted = set(user_ids)
    if not wanted:
        return wanted
    muted = {user_id for user_id, in db.session.query(ThreadMute.user_id).filter(ThreadMute.post_id == post_id,
                                                                                  ThreadMute.user_id.in_(wanted))}
    return wanted - muted


def notify_about_post_reply(parent_reply: Union[PostReply, None], new_reply: PostReply):
    """Tell everyone subscribed to what `new_reply` answers: the post when `parent_reply` is None, else that comment.
    People who muted the thread or may not see the reply are not told. Answering a comment also marks the replier's own
    notifications about it as read."""
    if parent_reply is None:
        send_notifs_to = _thread_unmuted(notification_subscribers(new_reply.post.id, NOTIF_POST), new_reply.post_id)
        post = db.session.get(Post, new_reply.post.id)
        community = db.session.get(Community, post.community_id)
        author = db.session.get(User, new_reply.user_id)
        for notify_id in send_notifs_to:
            if new_reply.user_id != notify_id and can_read(new_reply, notify_id):
                post_title = readable_title(post, notify_id)  # the reply may be visible where its post is not
                targets_data = {'gen': '0',
                                'post_id': new_reply.post.id,
                                'post_title': post_title,
                                'community_id': community.id,
                                'community_name': community.stored_link(),
                                'author_id': author.id,
                                'author_user_name': author.stored_link(),
                                'comment_id': new_reply.id,
                                'comment_body': new_reply.body}
                new_notification = Notification(title=shorten_string(_('Reply to %(post_title)s',
                                                                       post_title=post_title), 150),
                                                url=f"/post/{new_reply.post.id}/comment/{new_reply.id}#comment_{new_reply.id}",
                                                user_id=notify_id, author_id=new_reply.user_id,
                                                notif_type=NOTIF_POST,
                                                subtype='top_level_comment_on_followed_post',
                                                targets=targets_data)
                with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                    db.session.add(new_notification)
                    user = db.session.get(User, notify_id)
                    user.unread_notifications += 1
                    db.session.commit()
    else:
        db.session.execute(
            update(Notification)
            .where(Notification.user_id == new_reply.user_id)
            .where(Notification.targets['comment_id'].as_string() == str(parent_reply.id))
            .values(read=True)
        )
        db.session.commit()

        with app_pkg.redis_client.lock(f"lock:user:{new_reply.user_id}", timeout=10, blocking_timeout=6):
            user = db.session.get(User, new_reply.user_id)
            user.unread_notifications = Notification.query.filter_by(user_id=user.id, read=False).count()
            db.session.commit()

        send_notifs_to = _thread_unmuted(notification_subscribers(parent_reply.id, NOTIF_REPLY), new_reply.post_id)
        for notify_id in send_notifs_to:
            if new_reply.user_id != notify_id and can_read(new_reply, notify_id):
                author = db.session.get(User, new_reply.user_id)
                targets_data = {'gen': '0',
                                'post_id': parent_reply.post.id,
                                'parent_comment_id': new_reply.parent_id,
                                'parent_reply_body': parent_reply.body if can_read(parent_reply, notify_id) else '',
                                'comment_id': new_reply.id,
                                'comment_body': new_reply.body,
                                'author_id': new_reply.user_id,
                                'author_user_name': author.stored_link(), }
                with force_locale(get_recipient_language(notify_id)):
                    new_notification = Notification(
                        title=shorten_string(gettext('Reply to comment on %(post_title)s',
                                                     post_title=readable_title(parent_reply.post, notify_id)), 150),
                        url=f"/post/{parent_reply.post.id}/comment/{new_reply.parent_id}#comment_{new_reply.id}",
                        user_id=notify_id, author_id=new_reply.user_id,
                        notif_type=NOTIF_REPLY,
                        subtype='new_reply_on_followed_comment',
                        targets=targets_data)
                db.session.add(new_notification)
                with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):
                    user = db.session.get(User, notify_id)
                    user.unread_notifications += 1
                    db.session.commit()
