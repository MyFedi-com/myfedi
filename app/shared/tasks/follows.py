from app.extensions import cache, celery, db
from app.constants import *
from app.activitypub.signature import default_context, post_request, send_post_request
from app.federation_urls import activity_id
from app.models import Community, CommunityJoinRequest, User, Feed, FeedJoinRequest, UserFollower, UserFollowRequest
from app.utils import user_banned_from_community, community_membership, gibberish, joined_communities, instance_banned, get_task_session, \
    feed_membership, menu_subscribed_feeds, patch_db_session, \
    community_link_markup

from flask import current_app, flash
from markupsafe import Markup
from flask_babel import _



""" JSON format
{
  'id':
  'type':
  'actor':
  'object':
  '@context':   (outer object only)
  'to': []
}
"""

"""
async:
    delete memoized
    add or delete community_join_request
    used for admin preload in production (return values are ignored)
    used for API
sync:
    add or delete community_member
    used for debug mode
    used for web users to provide feedback
"""


@celery.task
def join_community(send_async, user_id, community_id, src):
    session = get_task_session()
    try:
        with patch_db_session(session):
            user = session.get(User, user_id)
            community = session.query(Community).filter_by(id=community_id).one()

            pre_load_message = {}
            banned = user_banned_from_community(user_id, community_id)  # D995
            if banned:
                if not send_async:
                    if src == SRC_WEB:
                        flash(_('You cannot join this community'))
                        return
                    elif src == SRC_PLD:
                        pre_load_message['user_banned'] = True
                        return pre_load_message
                    elif src == SRC_API:
                        raise Exception('banned_from_community')
                return

            if (not community.is_local() and community.instance_id and
                (user.has_blocked_instance(community.instance.id) or
                 instance_banned(community.instance.domain))):
                if not send_async:
                    if src == SRC_WEB:
                        flash(_('Community is on banned or blocked instance'))
                        return
                    elif src == SRC_PLD:
                        pre_load_message['community_on_banned_or_blocked_instance'] = True
                        return pre_load_message
                    elif src == SRC_API:
                        raise Exception('community_on_banned_or_blocked_instance')
                return

            if not community.is_local() and community.instance_id and community.instance.online():
                join_request = CommunityJoinRequest(user_id=user_id, community_id=community_id)
                session.add(join_request)
                session.commit()

                follow_id = activity_id('follow', user, join_request.uuid)
                follow = {
                  'id': follow_id,
                  'type': 'Follow',
                  'actor': user.public_url(),
                  'object': community.public_url(),
                  '@context': default_context(),
                  'to': [community.public_url()],
                }
                send_post_request(community.ap_inbox_url, follow, user.private_key,
                                  user.public_url() + '#main-key', timeout=10)

            # for communities on local or offline instances, joining is instant
            cache.delete_memoized(community_membership, user, community)
            cache.delete_memoized(joined_communities, user.id)

            if src == SRC_WEB:
                flash(Markup(_('You joined %(community_name)s',
                               community_name=community_link_markup(community))))
                return
            elif src == SRC_PLD:
                pre_load_message['status'] = 'joined'
                return pre_load_message

            return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def leave_community(send_async, user_id, community_id):
    session = get_task_session()
    try:
        with patch_db_session(session):
            user = session.get(User, user_id)
            community = session.query(Community).filter_by(id=community_id).one()

            cache.delete_memoized(community_membership, user, community)
            cache.delete_memoized(joined_communities, user.id)

            if community.is_local():
                return

            # join_community above writes this row only when the remote instance
            # was ONLINE at the time, and a membership can arrive without ever
            # going through it -- a feed auto-follow, an import, an Accept
            # federated in. Reading .uuid off the None that leaves here was an
            # AttributeError that took the whole Undo Follow with it, so the
            # remote community was never told and kept sending posts. The
            # Follow id only has to be a URI the Undo can name.
            join_request = session.query(CommunityJoinRequest).filter_by(user_id=user_id, community_id=community_id).first()
            if join_request:
                join_request_uuid = join_request.uuid
                session.delete(join_request)
                session.commit()
            else:
                join_request_uuid = gibberish(15)

            if (not (community.instance_id and community.instance.online()) or
               user.has_blocked_instance(community.instance.id) or
               instance_banned(community.instance.domain)):
                return

            follow_id = activity_id('follow', user, join_request_uuid)
            follow = {
              'id': follow_id,
              'type': 'Follow',
              'actor': user.public_url(),
              'object': community.public_url(),
              'to': [community.public_url()]
            }
            undo_id = activity_id('undo', user)
            undo = {
              'id': undo_id,
              'type': 'Undo',
              'actor': user.public_url(),
              'object': follow,
              '@context': default_context(),
              'to': [community.public_url()]
            }

            send_post_request(community.ap_inbox_url, undo, user.private_key, user.public_url() + '#main-key', timeout=10)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def leave_feed(send_async, user_id, feed_id):
    session = get_task_session()
    try:
        with patch_db_session(session):
            user = session.get(User, user_id)
            feed = session.query(Feed).filter_by(id=feed_id).one()

            cache.delete_memoized(feed_membership, user, feed)
            cache.delete_memoized(menu_subscribed_feeds, user_id)
            cache.delete_memoized(joined_communities, user_id)

            if feed.is_local():
                return

            join_request = session.query(FeedJoinRequest).filter_by(user_id=user_id, feed_id=feed_id).first()
            if join_request:
                uuid = join_request.uuid
            else:
                uuid = gibberish(15)
            session.query(FeedJoinRequest).filter_by(user_id=user_id, feed_id=feed_id).delete()
            session.commit()

            if (not feed.instance.online()
                or user.has_blocked_instance(feed.instance.id)
                or instance_banned(feed.instance.domain)):
                return

            # This code is based on feed.feed_unsubscribe and leave_community above
            if not feed.instance.gone_forever:  # pragma: no branch -- see proof in test_shared_tasks_follows.py
                follow_id = activity_id('follow', user, uuid)
                undo_id = activity_id('undo', user)
                follow = {
                    "actor": user.public_url(),
                    "to": [feed.public_url()],
                    "object": feed.public_url(),
                    "type": "Follow",
                    "id": follow_id
                }
                undo = {
                    'actor': user.public_url(),
                    'to': [feed.public_url()],
                    'type': 'Undo',
                    'id': undo_id,
                    'object': follow
                }
                send_post_request(feed.ap_inbox_url, undo, user.private_key,
                                    user.public_url() + '#main-key', timeout=10)

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def follow_user(to_follow_id, user_id, send_async=True):
    session = get_task_session()
    try:
        to_follow: User = session.get(User, to_follow_id)
        user: User = session.get(User, user_id)
        if not to_follow.is_local() and to_follow.instance.online():
            join_request = UserFollowRequest(user_id=user_id, follow_id=to_follow_id)
            session.add(join_request)
            session.commit()

            _send_user_follow(user, to_follow, join_request.uuid)
            if to_follow.instance.software == 'loops':
                # Loops drops the first activity of an actor it has not stored yet (spec 2026-10-30 §3.4, U1)
                resend_pending_follow.apply_async(args=(to_follow_id, user_id, str(join_request.uuid)),
                                                  countdown=current_app.config['LOOPS_FOLLOW_RESEND_SECONDS'])
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()



def _send_user_follow(user, to_follow, request_uuid):
    follow = {
        'id': activity_id('follow_user', user, request_uuid),
        'type': 'Follow',
        'actor': user.public_url(),
        'object': to_follow.public_url(),
        '@context': default_context(),
        'to': [to_follow.public_url()],
    }
    send_post_request(to_follow.ap_inbox_url, follow, user.private_key, user.public_url() + '#main-key')


@celery.task
def resend_pending_follow(to_follow_id, user_id, request_uuid):
    """The same Follow once more, when it is still unanswered and still the user's request: Loops dropped it if it
    was the first activity Loops saw from this user (U1)."""
    session = get_task_session()
    try:
        to_follow: User = session.get(User, to_follow_id)
        user: User = session.get(User, user_id)
        request = session.query(UserFollowRequest).filter_by(user_id=user_id, follow_id=to_follow_id).first()
        pending = session.query(UserFollower).filter_by(local_user_id=user_id, remote_user_id=to_follow_id,
                                                        is_inward=False).first()
        if request is None or str(request.uuid) != request_uuid or pending is None or \
                pending.is_accepted is not None or not to_follow.instance.online():
            return
        _send_user_follow(user, to_follow, request.uuid)
    finally:
        session.close()


@celery.task
def unfollow_user(to_follow_id, user_id, send_async=True):
    session = get_task_session()
    try:
        to_follow: User = session.get(User, to_follow_id)
        user: User = session.get(User, user_id)
        if not to_follow.is_local() and to_follow.instance.online():
            join_request = session.query(UserFollowRequest).filter(UserFollowRequest.user_id == int(user_id),
                                                                   UserFollowRequest.follow_id == int(to_follow_id)).first()
            if join_request:
                join_request_uuid = join_request.uuid
                session.delete(join_request)
                session.commit()
                to_follow_ap_id = activity_id('follow_user', user, join_request_uuid)
            else:
                to_follow_ap_id = activity_id('follow_user', user)
            undo_id = activity_id('undo', user)
            follow = {
                'id': to_follow_ap_id,
                'type': 'Follow',
                'actor': user.public_url(),
                'object': to_follow.public_url(),
                '@context': default_context(),
                'to': [to_follow.public_url()],
            }
            undo = {
                'actor': user.public_url(),
                'to': [to_follow.public_url()],
                'type': 'Undo',
                'id': undo_id,
                'object': follow
            }
            send_post_request(to_follow.ap_inbox_url, undo, user.private_key, user.public_url() + '#main-key')
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
