from app.extensions import celery, db
from app.activitypub.serializers import peertube_video, uses_peertube_video
from app.activitypub.signature import default_context, send_post_request
from app.constants import MICROBLOG_APPS, NOTIFS_KEPT_WHEN_POST_GOES
from app.federation_urls import activity_id
from app.local_only import federated_mentions
from app.models import Community, Instance, Post, PostReply, User, UserFollower, File, Notification, ChatMessage
from app.utils import instance_banned, get_task_session, patch_db_session
from app.shared.tasks.pages import can_deliver_to, mentioned_users
from app.storefront import hosted_instance_ids
from app.visibility import community_never_held, follower_instances, followers_only_reply_instances

from flask import current_app
from sqlalchemy import Integer


""" JSON format
Delete:
{
  'id':
  'type':
  'actor':
  'object':
  'summary':    (if deleted by mod / admin)
  '@context':
  'audience':
  'to': []
  'cc': []
}
For Announce, remove @context from inner object, and use same fields except audience
"""


def tombstone(ap_id: str) -> dict:
    """The object of a Delete of content: `ap_id` as an embedded Tombstone."""
    return {'id': ap_id, 'type': 'Tombstone'}


@celery.task
def delete_reply(send_async, user_id, reply_id, reason=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                reply = session.query(PostReply).filter_by(id=reply_id).one()
                delete_object(user_id, reply, reason=reason, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def restore_reply(send_async, user_id, reply_id, reason=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                reply = session.query(PostReply).filter_by(id=reply_id).one()
                delete_object(user_id, reply, is_restore=True, reason=reason, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def delete_post(send_async, user_id, post_id, reason=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                post = session.get(Post, post_id)
                delete_object(user_id, post, is_post=True, reason=reason, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def restore_post(send_async, user_id, post_id, reason=None):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                post = session.get(Post, post_id)
                delete_object(user_id, post, is_post=True, is_restore=True, reason=reason, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def delete_community(send_async, user_id, community_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                community = session.query(Community).filter_by(id=community_id).one()
                delete_object(user_id, community, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def restore_community(send_async, user_id, community_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                community = session.query(Community).filter_by(id=community_id).one()
                delete_object(user_id, community, is_restore=True, session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def _video_create(post) -> dict:
    """The Create that sends a restored video to PeerTube again, which has no Undo of a Delete."""
    video = peertube_video(post)
    return {'id': activity_id('create', post.author), 'type': 'Create',
            'actor': post.author.public_url(), 'object': video, 'to': video['to'], 'cc': video['cc'],
            '@context': default_context()}


def _in_name_of(author: User, activity: dict) -> dict:
    """`activity`, a Delete of `author`'s post or reply or the Undo of one, as if the author had sent it without a
    reason: for servers that take a Delete only from the author, whoever removed it. The reason is for the community."""
    renamed = dict(activity, id=activity_id(activity['type'].lower(), author), actor=author.public_url(),
                   cc=list(activity['cc']))
    renamed.pop('summary', None)
    if activity['type'] == 'Undo':
        renamed['object'] = _in_name_of(author, activity['object'])
    return renamed


def remove_post_notifications(post, session):
    """Delete the notifications about a deleted `post`, except the kinds in NOTIFS_KEPT_WHEN_POST_GOES. delete_object
    calls it before deciding whether anyone is sent the Delete, as a post that federates to nobody has them too."""
    notifs = session.query(Notification).filter(Notification.targets.op("->>")("post_id").cast(Integer) == post.id)
    for notif in notifs:
        if notif.notif_type in NOTIFS_KEPT_WHEN_POST_GOES:
            continue
        session.delete(notif)
    session.commit()


def delete_object(user_id, object, is_post=False, is_restore=False, reason=None, session=None):
    if object is None:
        return
    if is_post and not is_restore:
        remove_post_notifications(object, session)
    user = session.get(User, user_id)
    if isinstance(object, Community):
        community = object
    else:
        community = object.community

    # The Delete of a followers-only object goes where the object went (the author's followers, the author it replies to
    # and the people it mentions), with no Public, and never to a community's followers or a remote community's inbox.
    # Only a remote author's, in a remote community, takes the ordinary path: the community is its home. A moderator's
    # or admin's removal is sent as the author too, as Mastodon honours only the owner's Delete, and its reason stays
    # local.
    followers_only = community_never_held(object, community)
    if followers_only:
        user = object.author
        reason = None
    if not user.is_local():
        return   # a remote account's Delete is its own server's to send: none of our domains names it

    # local_only communities can also be used to send activity to User Followers (only applies to posts, not comments)
    # return now though, if there aren't any
    if not is_post and community.local_only:
        return
    # A post went to its author's followers, so its removal does too, in the author's name whoever removed it. A remote
    # author's Delete is their own server's to send, and a deleted account signs nothing.
    follower_sender = user
    if is_post and object.user_id != user.id:
        author = object.author
        follower_sender = author if author.is_local() and not author.deleted else None
    followers = [] if follower_sender is None else \
        session.query(UserFollower).filter_by(local_user_id=follower_sender.id, is_inward=True).all()
    if not followers and community.local_only:
        return

    if community.private or community.is_gone():   # nothing goes to a deleted Group
        return
    if not followers_only and not (community.instance_id and community.instance.online()):
        return

    # commented out because surely we still want to be able to delete stuff in banned/blocked places?
    #banned = CommunityBan.query.filter_by(user_id=user_id, community_id=community.id).first()
    #if banned:
    #    return
    #if not community.is_local():
    #    if user.has_blocked_instance(community.instance.id) or instance_banned(community.instance.domain):
    #        return

    delete_id = activity_id('delete', user)
    if followers_only:
        recipients = federated_mentions(mentioned_users(object, allow_fetch=False))   # as send_post addressed it
        to = [user.followers_url()]
        cc = [recipient.public_url() for recipient in recipients]
        if not is_post:     # a reply also named the author it answers, as send_reply addressed it
            cc = [object.to()] + [actor for actor in cc if actor != object.to()]
    else:
        to = ["https://www.w3.org/ns/activitystreams#Public"]
        cc = [community.public_url()]
    delete = {
      'id': delete_id,
      'type': 'Delete',
      'actor': user.public_url(),
      # a post or reply as an embedded Tombstone: Pixelfed acts on no other Delete of content, and Mastodon, Lemmy and
      # PieFed take both forms. A community's own Delete keeps its bare id.
      'object': object.public_url() if isinstance(object, Community) else tombstone(object.public_url()),
      '@context': default_context(),
      'audience': community.public_url(),
      'to': to,
      'cc': cc
    }
    if reason:
        delete['summary'] = reason
    if followers_only:
        del delete['audience']

    if is_restore:
        del delete['@context']
        undo_id = activity_id('undo', user)
        undo = {
          'id': undo_id,
          'type': 'Undo',
          'actor': user.public_url(),
          'object': delete,
          '@context': default_context(),
          'audience': community.public_url(),
          'to': to,
          'cc': cc
        }
        if followers_only:
            del undo['audience']

    domains_sent_to = []

    # A local_only community federates nothing itself, and a followers-only object never reached the community; only the
    # author's followers (below) are told. Anything else in a remote community goes to that community's inbox.
    if community.local_only or followers_only:
        pass
    elif community.is_local():
        if is_restore:
            del undo['@context']
            object_json=undo
        else:
            del delete['@context']
            object_json=delete

        announce_id = activity_id('announce', community)
        actor = community.public_url()
        cc = [community.ap_followers_url]
        announce = {
          'id': announce_id,
          'type': 'Announce',
          'actor': actor,
          'object': object_json,
          '@context': default_context(),
          'to': to,
          'cc': cc
        }
        video = is_post and uses_peertube_video(object)   # it takes only the channel's Delete
        owner = session.get(User, community.user_id) if video and community.user_id else None
        if owner is not None and (not owner.is_local() or owner.deleted):   # only a live local owner can sign
            owner = None
        # Mastodon deletes a status only at its author's word, and ignores a community's Announce of a Delete, so it
        # gets the author's own Delete. A moderator's removal of a local author's object goes as the author's too; a
        # remote author's Delete is theirs to send. Mastodon has no Undo of a Delete, so a restore keeps the Announce.
        author = None if isinstance(object, Community) else object.author
        if author is not None and (not author.is_local() or author.deleted):
            author = None
        authors_delete = None
        if author is not None and not is_restore:
            authors_delete = dict(delete if author.id == user.id else _in_name_of(author, delete),
                                  **{'@context': default_context()})
        for instance in community.following_instances():
            if instance.inbox and instance.online() and not user.has_blocked_instance(instance.id) and not instance_banned(instance.domain):
                if instance.software in MICROBLOG_APPS and not is_restore and not isinstance(object, Community):
                    if authors_delete is not None:
                        send_post_request(instance.inbox, authors_delete, author.private_key,
                                          author.public_url() + '#main-key')
                    domains_sent_to.append(instance.domain)
                    continue
                if video and instance.software == 'peertube':
                    if is_restore:      # PeerTube has no Undo(Delete): the video is sent again
                        send_post_request(instance.inbox, _video_create(object), object.author.private_key,
                                          object.author.public_url() + '#main-key')
                    elif owner is None:     # PeerTube refuses a community's or anyone else's Delete: leave the instance unsent
                        current_app.logger.warning(f'Delete of video {object.id} in community {community.id} not sent to '
                                                   f'{instance.domain}: the community has no live local owner to sign it')
                        continue
                    else:
                        send_post_request(instance.inbox, dict(delete, actor=owner.public_url(),
                                                               **{'@context': default_context()}),
                                          owner.private_key, owner.public_url() + '#main-key')
                    domains_sent_to.append(instance.domain)
                    continue
                send_post_request(instance.inbox, announce, community.private_key, community.public_url() + '#main-key')
                domains_sent_to.append(instance.domain)
    else:
        payload = undo if is_restore else delete
        send_post_request(community.ap_inbox_url, payload, user.private_key, user.public_url() + '#main-key')
        domains_sent_to.append(community.instance.domain)


    if followers_only:
        # `user` is the author here, and local: a remote author returned above. A reply went to the replier's followers,
        # the parent's author and its mentions; the parent's host comes from followers_only_reply_instances.
        payload = undo if is_restore else delete
        audience = follower_instances(user) if is_post else followers_only_reply_instances(object)
        hosted = hosted_instance_ids()
        for instance in audience + [recipient.instance for recipient in recipients]:
            if instance.id not in hosted and instance.domain not in domains_sent_to and can_deliver_to(user, instance):
                send_post_request(instance.inbox, payload, user.private_key, user.public_url() + '#main-key')
                domains_sent_to.append(instance.domain)
    elif is_post and followers:
        payload = undo if is_restore else delete
        if follower_sender.id != user.id or reason:
            payload = _in_name_of(follower_sender, payload)
        for follower in followers:
            # remote_user_id is nullable, and SQLAlchemy warns about get() with a NULL primary key.
            user_details = (session.get(User, follower.remote_user_id)
                            if follower.remote_user_id else None)
            if user_details:
                payload['cc'].append(user_details.public_url())
        instances = session.query(Instance).join(User, User.instance_id == Instance.id).join(UserFollower, UserFollower.remote_user_id == User.id)
        instances = instances.filter(UserFollower.local_user_id == follower_sender.id, UserFollower.is_inward == True)   # who follow the author, not who the author follows
        instances = instances.filter(Instance.gone_forever == False, Instance.dormant == False, Instance.id.not_in(hosted_instance_ids()))
        for instance in instances:
            if instance.inbox and instance.domain not in domains_sent_to:
                send_post_request(instance.inbox, payload, follower_sender.private_key,
                                  follower_sender.public_url() + '#main-key')


@celery.task
def delete_posts_with_blocked_images(post_ids, user_id, send_async):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                for post_id in post_ids:
                    post = session.get(Post, post_id)
                    if post:
                        if post.url:
                            post.calculate_cross_posts(delete_only=True)
                        post.deleted = True
                        post.deleted_by = user_id
                        post.author.post_count -= 1
                        post.community.post_count -= 1
                        if post.image_id:
                            file = session.get(File, post.image_id)
                            file.delete_from_disk()
                        for gallery_file in post.gallery:  # an album's other images may be the blocked one
                            gallery_file.delete_from_disk()
                        session.commit()

                        delete_object(user_id, post, is_post=True, reason='Contains blocked image', session=session)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


# deleting PMs will get a new function: I can't be bothered reworking delete_object to remove community logic for such an obscure activity
@celery.task
def delete_pm(send_async, message_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                message = session.query(ChatMessage).filter_by(id=message_id).one()
                recipient = session.query(User).filter_by(id=message.recipient_id).one()
                delete_message(message, recipient)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


@celery.task
def restore_pm(send_async, message_id):
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                message = session.query(ChatMessage).filter_by(id=message_id).one()
                recipient = session.query(User).filter_by(id=message.recipient_id).one()
                delete_message(message, recipient, is_restore=True)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def delete_message(message, recipient, is_restore=False):
    if recipient.is_local():
        return

    delete_id = activity_id('delete', message.sender)
    delete = {
      'id': delete_id,
      'type': 'Delete',
      'actor': message.sender.public_url(),
      'object': tombstone(message.ap_id),   # as delete_object's: Pixelfed matches a DM's Delete by Tombstone
      '@context': default_context(),
      'to': recipient.public_url()
    }

    if is_restore:
        del delete['@context']
        undo_id = activity_id('undo', message.sender)
        undo = {
          'id': undo_id,
          'type': 'Undo',
          'actor': message.sender.public_url(),
          'object': delete,
          '@context': default_context(),
          'to': recipient.public_url()
        }

    payload = undo if is_restore else delete
    send_post_request(recipient.ap_inbox_url, payload, message.sender.private_key, message.sender.public_url() + '#main-key')
