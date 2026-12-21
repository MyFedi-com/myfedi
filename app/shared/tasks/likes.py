from app.extensions import celery
from app.activitypub.signature import default_context, publish_async_posts, send_post_request, HttpSignature
from app.federation_urls import activity_id
from app.local_only import refused_outbound
from app.models import Post, PostReply, User, ActivityBatch, Community, PollChoiceVote, PollChoice, PostVote, PostReplyVote, utcnow
from app.shared.tasks import task_selector
from app.utils import user_banned_from_community, instance_banned, get_task_session, patch_db_session
from app.visibility import is_open

from flask import current_app

""" JSON format
{
  'id':
  'type':
  'actor':
  'object':
  '@context':   (outer object only)
  'audience':   (inner object only)
  'to': []      (announce only)
  'cc': []      (announce only)
}
"""


@celery.task
def vote_for_post(send_async, user_id, post_id, vote_to_undo, vote_direction, federate: bool=True, emoji: str=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                post = session.get(Post, post_id)
                if federate:
                    send_vote(user_id, post, vote_to_undo, vote_direction, emoji)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def vote_for_reply(send_async, user_id, reply_id, vote_to_undo, vote_direction, federate: bool=True, emoji: str=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                reply = session.query(PostReply).filter_by(id=reply_id).one()
                if federate:
                    send_vote(user_id, reply, vote_to_undo, vote_direction, emoji)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def send_vote(user_id, object, vote_to_undo, vote_direction, emoji):
    session = get_task_session()
    try:
        user = session.get(User, user_id)
        community = object.community
        if community.local_only or community.private or not (community.instance_id and community.instance.online()):
            return

        banned = user_banned_from_community(user_id, community.id)  # D995
        if banned:
            return
        if not community.is_local():
            if user.has_blocked_instance(community.instance.id) or instance_banned(community.instance.domain):
                return

        # E9: a followers-only object never reached a community's followers, so no vote on it does either. A remote
        # community holds a remote author's (R-a); a local author's went to their followers only (Task 29).
        if not is_open(object) and (community.is_local() or object.author.is_local()):
            return

        # Every check has passed: a Like/Dislike or an Undo is now sent or queued. Record on the vote row
        # whether peers now hold a Like from this user, so `liked` (interop C5) counts only Likes a peer was told
        # about. A Dislike or an Undo means they hold none.
        if isinstance(object, Post):
            vote_row = session.query(PostVote).filter_by(user_id=user_id, post_id=object.id).first()
        else:
            vote_row = session.query(PostReplyVote).filter_by(user_id=user_id, post_reply_id=object.id).first()
        if vote_row:
            vote_row.federated_like = not vote_to_undo and vote_direction == 'upvote'
            session.commit()

        if vote_to_undo:
            type = vote_to_undo
        else:
            type = 'Like' if vote_direction == 'upvote' else 'Dislike'
        vote_id = activity_id(type.lower(), user)

        # public actor URL
        public_actor = user.public_url()

        # Vote payload
        vote_public = {
          'id': vote_id,
          'type': type,
          'actor': public_actor,
          'object': object.public_url(),
          '@context': default_context(),
          'audience': community.public_url()
        }
        if emoji:
            vote_public['content'] = emoji

        # Create undo
        if vote_to_undo:
            undo_id = activity_id('undo', user)

            # Undo payload
            vote_public_copy = vote_public.copy()
            del vote_public_copy['@context']
            undo_public = {
              'id': undo_id,
              'type': 'Undo',
              'actor': public_actor,
              'object': vote_public_copy,
              '@context': default_context(),
              'audience': community.public_url()
            }

        if community.is_local():
            # Select the appropriate payload
            if vote_to_undo:
                payload_copy = undo_public.copy()
            else:
                payload_copy = vote_public.copy()

            # Remove context for inner object
            del payload_copy['@context']

            # Create announcement with the selected payload
            announce_id = activity_id('announce', community)
            actor = community.public_url()
            to = ["https://www.w3.org/ns/activitystreams#Public"]
            cc = [community.ap_followers_url]
            announce = {
                'id': announce_id,
                'type': 'Announce',
                'actor': actor,
                'object': payload_copy,
                '@context': default_context(),
                'to': to,
                'cc': cc
            }

            # checked once, before the batch, the notification server and the send queue below
            if refused_outbound(announce, community.public_url(), session):
                return

            send_async = []

            # For local communities, we need to sends announcements to each instance
            for instance in community.following_instances():
                if not (instance.inbox and instance.online() and
                       not user.has_blocked_instance(instance.id) and
                       not instance_banned(instance.domain)):
                    continue

                if instance.software == 'piefed' or instance.software == 'pylova':  # Send in a batch later
                    session.add(ActivityBatch(instance_id=instance.id, community_id=community.id, payload=payload_copy))
                    session.commit()
                else:
                    if current_app.config['NOTIF_SERVER']:   # Votes make up a very high percentage of activities, so it is more efficient to send them via fastapi_server.py. However fastapi_server.py does not retry failed sends. For votes this is acceptable.
                        send_async.append(HttpSignature.signed_request(instance.inbox, announce,
                                                                       community.private_key,
                                                                       community.public_url() + '#main-key',
                                                                       send_via_async=True))
                    else:
                        # Send the announcement directly
                        send_post_request(instance.inbox, announce, community.private_key, community.public_url() + '#main-key')

            # send announce_activity via redis pub/sub to piefed_notifs service, none for one of our domains (plan C4)
            publish_async_posts(send_async)

            # The Announce above reaches the community's followers, not the author of a remote object: a Mastodon
            # note filed in microblogs would never hear of its Like. Tell the author, with the same activity.
            author = object.author
            if not author.is_local() and author.follow_answer_inbox() and author.instance_id and author.instance.online() and \
                    not instance_banned(author.instance.domain) and not user.has_blocked_instance(author.instance_id):
                direct = undo_public if vote_to_undo else vote_public
                if current_app.config['NOTIF_SERVER']:   # as the Announce above: votes go without retry when they can
                    publish_async_posts([HttpSignature.signed_request(author.follow_answer_inbox(), direct, user.private_key,
                                                                      public_actor + '#main-key', send_via_async=True)])
                else:
                    send_post_request(author.follow_answer_inbox(), direct, user.private_key, public_actor + '#main-key')
        else:
            # For remote communities, select appropriate payload
            if vote_to_undo:
                payload = undo_public
            else:
                payload = vote_public

            send_post_request(community.ap_inbox_url, payload, user.private_key, public_actor + '#main-key')
    except:
        session.rollback()
        raise
    finally:
        session.close()


@celery.task
def vote_for_poll(send_async, user_id, post_id, choice_text):
    session = get_task_session()
    try:
        post = session.get(Post, post_id)
        user = session.get(User, user_id)
        if post:
            community = post.community
            if community.local_only or community.private or not (community.instance_id and community.instance.online()):
                return
            type = 'PollVote'
            poll_vote_id = activity_id(type.lower(), user)

            # public actor URL
            public_actor = user.public_url()

            # Vote payload
            payload = {
                'id': poll_vote_id,
                'type': type,
                'actor': public_actor,
                'object': post.public_url(),
                'choice_text': choice_text,
                '@context': default_context(),
                'audience': post.community.public_url()
            }

            if post.community.is_local():
                # Select the appropriate payload

                # Remove context for inner object
                del payload['@context']

                # Create announcement with the selected payload
                announce_id = activity_id('announce', post.community)
                actor = post.community.public_url()
                to = ["https://www.w3.org/ns/activitystreams#Public"]
                cc = [post.community.ap_followers_url]
                announce = {
                    'id': announce_id,
                    'type': 'Announce',
                    'actor': actor,
                    'object': payload,
                    '@context': default_context(),
                    'to': to,
                    'cc': cc
                }

                # For local communities, we need to sends announcements to each instance
                for instance in post.community.following_instances():
                    if not (instance.inbox and instance.online() and
                            not user.has_blocked_instance(instance.id) and
                            not instance_banned(instance.domain)):
                        continue

                    send_post_request(instance.inbox, announce, post.community.private_key,
                                      post.community.public_url() + '#main-key')
            else:
                send_post_request(post.community.ap_inbox_url, payload, user.private_key, public_actor + '#main-key')

    except:
        session.rollback()
        raise
    finally:
        session.close()
