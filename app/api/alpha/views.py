from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from typing import Optional

from flask import current_app, g
from sqlalchemy import text, func, or_, inspect, select
from sqlalchemy.orm.exc import NoResultFound

import app.shared.community_flair as shared_flair
from app.rfc3339 import utc_z
from app.extensions import cache, db
from app.branding import own_value
from app.activitypub.util import active_month
from app.activitypub.objects import normalise_actor_string
from app.constants import *
import app.discovery.credits as discovery_credits   # the module, not names: app.discovery.credits imports this package indirectly
from app.models import ChatMessage, Community, Language, Instance, Post, PostReply, User, utcnow, AllowedInstances, \
    BannedInstances, Site, Feed, FeedItem, Topic, CommunityFlair, UserNote, Poll, Event, PollChoice, Conversation, \
    Report, File, post_file, NotificationSubscription, Blocklist, BlocklistItem, Domain, Filter
from app.models import federation_base
from app.post.util import tags_to_string, flair_to_string
from app.utils import blocked_communities, blocked_or_banned_instances, blocked_users, communities_banned_from, \
    get_setting, \
    num_topics, moderating_communities_ids, moderating_communities, joined_communities, \
    moderating_communities_ids_all_users, community_membership_private, months_since, user_filters_replies, \
    in_sorted_list, captcha_enabled
# The module, not the names: app.shared.community reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.community)
# The module, not the names: app.shared.post reaches this file through a blueprint
# package before they are defined (import cycle: app.shared.post)
import app.shared.post as shared_post
from app.federation_urls import admins_shown_on, domain_site_name
from app.storefront import DomainInfo, current_storefront, primary_domain, domain_base_url, hosted_instance_ids, registration_mode_on, storefront_link, storefront_memo_name, storefront_url
from app.local_names import hidden_note_text
from app.local_only import hidden_here, hidden_here_clause, hidden_here_sql, hides_nothing, reporter_hidden_here, \
    shown_here, without_local_only_actors
from app.feed_domains import shown_community_count, shown_feed_communities
from app.visibility import can_view, visible_to_sql


from app.permissions import user_access
import app.reads.users as reads_users   # the module, looked up when called, as app/api/alpha/utils/user.py does
import app.profile_privacy as profile_privacy
# 'stub' param: set to True to exclude optional fields


def galleries_for_posts(posts) -> dict:
    """{post id: [File, ...]} -- the gallery of every gallery post (and link post with images beside its link) in
    `posts`, in order, read with one query. A post without a gallery_count is not looked up at all."""
    ids = [post.id for post in posts if post.type in (POST_TYPE_GALLERY, POST_TYPE_LINK) and post.gallery_count]
    galleries = {}
    if ids:
        rows = db.session.execute(
            db.select(post_file.c.post_id, File).join(File, File.id == post_file.c.file_id)
            .where(post_file.c.post_id.in_(ids), func.coalesce(post_file.c.weight, 0) >= 0).order_by(post_file.c.weight)).all()
        for post_id, file in rows:
            galleries.setdefault(post_id, []).append(file)
    return galleries


def post_view(post: Post | int, variant, stub=False, user_id=None, my_vote=0, communities_moderating=None, banned_from=None,
              bookmarked_posts=None, post_subscriptions=None, communities_joined=None, read_posts=None, content_filters=None,
              usernotes=None, unread_counts=None, interacted_at=None, report_queue=False, galleries=None) -> dict:
    if isinstance(post, int):
        post = db.session.get(Post, post)
        if post is None:
            raise NoResultFound

    # Interop D7: the single-post views answer for a followers-only post exactly as for one that does not exist.
    if variant in (3, 4) and not can_view(post, user_id):
        raise Exception('post not found')
    # R1: embedded in something the viewer may see (a reply's parent, a cross-post, a modlog entry), a post they may
    # not see is a stub. The report queue is the one exemption (D19), for the reported post itself.
    if variant in (1, 2) and not report_queue and not can_view(post, user_id):
        return _neutral_post(post) if variant == 1 else _neutral_post_view(post)

    # Variant 1 - models/post/post.dart
    if variant == 1:
        include = ['id', 'title', 'user_id', 'community_id', 'deleted', 'sticky', 'instance_sticky', 'emoji_reactions']
        v1 = {column.name: getattr(post, column.name) for column in post.__table__.columns if column.name in include}

        v1.update({'published': utc_z(post.posted_at, 'microseconds'),
                   'ap_id': post.profile_id(),
                   'local': post.is_local(),
                   'language_id': post.language_id if post.language_id else 0,
                   'removed': False,
                   'locked': not post.comments_enabled,
                   'nsfw': post.nsfw if post.nsfw is not None else False,
                   'ai_generated': post.ai_generated if post.ai_generated is not None else False,
                   'quote_ap_id': post.quote_ap_id,
                   'language_variants': post.language_variants})
        if post.body:
            v1['body'] = post.body
        if post.deleted and not user_access('administer all communities', user_id, on=post):
            v1['body'] = ''
            v1['quote_ap_id'] = None
            v1['language_variants'] = None
        if post.edited_at:
            v1['updated'] = utc_z(post.edited_at, 'microseconds')
        if post.deleted == True:
            if post.deleted_by and post.user_id != post.deleted_by:
                v1['removed'] = True
                v1['deleted'] = False
        v1['post_type'] = POST_TYPE_NAMES.get(post.type, "Discussion")
        if post.type == POST_TYPE_LINK or post.type == POST_TYPE_VIDEO:
            if post.url:
                v1['url'] = post.url
            if post.image_id:
                valid_url = post.image.medium_url()
                if valid_url:
                    v1['thumbnail_url'] = valid_url
                valid_url = post.image.thumbnail_url()
                if valid_url:
                    v1['small_thumbnail_url'] = valid_url
                if post.image.alt_text:
                    v1['alt_text'] = post.image.alt_text
        if post.type == POST_TYPE_IMAGE:
            if post.image_id:
                valid_url = storefront_link(post.image.view_url())
                if valid_url:
                    v1['url'] = valid_url
                valid_url = post.image.medium_url()
                if valid_url:
                    v1['thumbnail_url'] = valid_url
                valid_url = post.image.thumbnail_url()
                if valid_url:
                    v1['small_thumbnail_url'] = valid_url
                if post.image.alt_text:
                    v1['alt_text'] = post.image.alt_text
        if post.type == POST_TYPE_GALLERY:
            if post.image_id:
                if valid_url := post.image.view_url():
                    v1['thumbnail_url'] = valid_url
                if valid_url := post.image.thumbnail_url():
                    v1['small_thumbnail_url'] = valid_url
            v1['url'] = post.url if post.url else federation_base(post) + post.slug   # a gallery: the post itself
        if post.cross_posts:
            v1['cross_posts'] = []
            # for a token user only (spec §3.4), and on its own domain only (follow-up F6)
            local_only_filter = f' AND NOT {hidden_here_sql("p", Post, user_id is not None)}'
            cross_post_data = db.session.execute(text('SELECT p.id, reply_count, c.title FROM "post" as p INNER JOIN "community" as c ON p.community_id = c.id WHERE p.id IN :cross_posts AND '
                                                      + visible_to_sql('p') + local_only_filter),
                                                 {'cross_posts': tuple(post.cross_posts), 'visibility_viewer_id': user_id}).all()
            for cross_post in cross_post_data:
                v1['cross_posts'].append({'post_id': cross_post[0], 'reply_count': cross_post[1], 'community_name': cross_post[2]})
        else:
            v1['cross_posts'] = []
        if post.image_id and post.image.width and post.image.height:
            v1['image_details'] = {
                'width': post.image.width,
                'height': post.image.height,
            }

        if post.type in (POST_TYPE_GALLERY, POST_TYPE_LINK) and post.gallery_count:
            # Fork extension (spec D17): a gallery's pictures (every one, spec 2026-11-01 G-5), or the images beside
            # a link, kept out of the bare Lemmy fields
            # A listing passes `galleries` (galleries_for_posts), so the page costs one query
            images = galleries.get(post.id, []) if galleries is not None else post.gallery
            gallery = [{'url': storefront_link(image.view_url()), 'alt_text': image.alt_text, 'width': image.width, 'height': image.height}
                       for image in images]
            if gallery:
                v1.setdefault('extensions', {})['gallery'] = gallery
        if post.content_warning and not post.deleted:
            # Fork extension: the warning a peer sent as `summary`, for a client that collapses the body under it
            v1.setdefault('extensions', {})['content_warning'] = post.content_warning
        if not post.deleted and (credits := discovery_credits.podcast_api_credits(post)):
            # Fork extension (D24): a Castopod episode's hosts and guests; the creator stays the podcast account
            v1.setdefault('extensions', {})['podcast'] = {'credits': credits}

        v1['tags'] = tags_to_string(post) or ''
        v1['flair'] = flair_to_string(post) or ''

        return v1

    # Variant 2 - views/post_view.dart - /post/list api endpoint
    if variant == 2:
        # counts - models/post/post_aggregates.dart
        counts = {'post_id': post.id, 'comments': post.reply_count, 'score': post.up_votes - post.down_votes, 'upvotes': post.up_votes,
                  'downvotes': post.down_votes,
                  'published': utc_z(post.posted_at, 'microseconds'),
                  'newest_comment_time': utc_z(post.last_active, 'microseconds') if post.last_active else utc_z(post.posted_at, 'microseconds'),
                  'cross_posts': len(post.cross_posts) if post.cross_posts else 0}
        
        if user_id:
            if bookmarked_posts is None:
                bookmarked = db.session.execute(
                    text('SELECT user_id FROM "post_bookmark" WHERE post_id = :post_id and user_id = :user_id'),
                    {'post_id': post.id, 'user_id': user_id}).scalar()
            else:
                bookmarked = post.id in bookmarked_posts

            if post_subscriptions is None:
                post_sub = db.session.execute(text(
                    'SELECT user_id FROM "notification_subscription" WHERE type = :type and entity_id = :entity_id and user_id = :user_id'),
                                              {'type': NOTIF_POST, 'entity_id': post.id, 'user_id': user_id}).scalar()
            else:
                post_sub = post.id in post_subscriptions

            if communities_joined is None:
                followed = db.session.execute(text(
                    'SELECT user_id FROM "community_member" WHERE community_id = :community_id and user_id = :user_id'),
                                              {"community_id": post.community_id, "user_id": user_id}).scalar()
            else:
                followed = post.community_id in communities_joined

            if read_posts is None:
                read_post = db.session.execute(
                    text('SELECT user_id FROM "read_posts" WHERE read_post_id = :post_id and user_id = :user_id'),
                    {'post_id': post.id, 'user_id': user_id}).scalar()
            else:
                read_post = post.id in read_posts

            # unread comments on post
            if unread_counts is None:
                if interacted_at is None:
                    since = db.session.execute(
                        text('SELECT interacted_at FROM "read_posts" WHERE read_post_id = :post_id and user_id = :user_id'),
                        {'post_id': post.id, 'user_id': user_id}).scalar()
                else:
                    since = interacted_at.get(post.id) or utcnow() - timedelta(days=1)
                unread_comments = db.session.execute(text("""SELECT
                                    COUNT(pr.id) AS reply_count
                                FROM
                                    post p
                                LEFT JOIN
                                    post_reply pr ON pr.post_id = p.id
                                    AND pr.posted_at >= :since
                                WHERE
                                    p.id = :post_id"""), {'since': since, 'post_id': post.id}).scalar()
            else:
                unread_comments = unread_counts.get(post.id) or 0
        else:
            bookmarked = post_sub = followed = read_post = False
            unread_comments = 0
        if not stub:
            if banned_from is None:
                banned = post.community_id in communities_banned_from(post.user_id)
            else:
                banned = post.community_id in banned_from[post.user_id] if post.user_id in banned_from else []
            if communities_moderating is None:
                moderator = post.community.is_moderator(post.author) or post.community.is_owner(post.author)
            else:
                moderator = post.community_id in communities_moderating[post.user_id] if post.user_id in communities_moderating else []
            admin = post.user_id in g.admin_ids
        else:
            banned = False
            moderator = False
            admin = False
        if my_vote == 0 and user_id is not None:
            post_vote = db.session.execute(
                text('SELECT effect FROM "post_vote" WHERE post_id = :post_id and user_id = :user_id'),
                {'post_id': post.id, 'user_id': user_id}).scalar()
            effect = post_vote if post_vote else 0
        else:
            effect = my_vote

        my_vote = int(effect)
        saved = True if bookmarked else False
        read = True if read_post else False
        activity_alert = True if post_sub else False
        creator_banned_from_community = True if banned else False
        creator_is_moderator = True if moderator else False
        creator_is_admin = True if admin else False
        subscribe_type = 'Subscribed' if followed else 'NotSubscribed'
        can_auth_user_moderate = True if user_id and communities_moderating and user_id in communities_moderating and \
                                         post.community_id in communities_moderating[user_id] else False
        v2 = {'post': post_view(post=post, variant=1, stub=stub, user_id=user_id, report_queue=report_queue, galleries=galleries), 'counts': counts, 'banned_from_community': False,
              'subscribed': subscribe_type,
              'saved': saved, 'read': read, 'hidden': False, 'unread_comments': unread_comments, 'my_vote': my_vote,
              'filtered': post.blocked_by_content_filter(content_filters, user_id) == '-1',
              'blurred': post.blurred(g.user if hasattr(g, 'user') else None),
              'activity_alert': activity_alert,
              'creator_banned_from_community': creator_banned_from_community,
              'creator_is_moderator': creator_is_moderator, 'creator_is_admin': creator_is_admin,
              'can_auth_user_moderate': can_auth_user_moderate}
        
        post_flair =[]
        
        flair_list = shared_post.get_post_flair_list(post)
        for flair in flair_list:
            post_flair.append(flair_view(flair))
        
        v2['flair_list'] = post_flair

        creator = user_view(user=post.author, variant=1, stub=True, flair_community_id=post.community_id, user_id=user_id, usernotes=usernotes)
        community = community_view(community=post.community, variant=1, stub=True)
        if user_id:
            if hasattr(g, 'user'):
                user = g.user
            else:
                user = db.session.get(User, user_id)
            can_auth_user_moderate = post.community.is_moderator(user)
            v2.update({'can_auth_user_moderate': can_auth_user_moderate})

        v2.update({'creator': creator, 'community': community})

        # Add event and poll data when not stub
        if not stub:
            # Event data
            if post.type == POST_TYPE_EVENT:
                event = Event.query.filter_by(post_id=post.id).first()
                if event:
                    event_data = {
                        'timezone': event.timezone,
                        'max_attendees': event.max_attendees,
                        'participant_count': event.participant_count,
                        'full': event.full,
                        'join_mode': event.join_mode,
                        'anonymous_participation': event.anonymous_participation,
                        'online': event.online
                    }
                    # a federated event may lack either time
                    if event.start:
                        event_data['start'] = utc_z(event.start, 'microseconds')
                    if event.end:
                        event_data['end'] = utc_z(event.end, 'microseconds')
                    if event.online_link:
                        event_data['online_link'] = event.online_link
                    if event.external_participation_url:
                        event_data['external_participation_url'] = event.external_participation_url
                    if event.buy_tickets_link:
                        event_data['buy_tickets_link'] = event.buy_tickets_link
                    if event.event_fee_currency:
                        event_data['event_fee_currency'] = event.event_fee_currency
                    if event.event_fee_amount:
                        event_data['event_fee_amount'] = event.event_fee_amount
                    # a peer's location may be any JSON; the schema serves an object
                    if event.location and isinstance(event.location, dict):
                        event_data['location'] = event.location

                    v2['post']['event'] = event_data

            # Poll data
            if post.type == POST_TYPE_POLL:
                poll = Poll.query.filter_by(post_id=post.id).first()
                if poll:
                    poll_data = {
                        'mode': poll.mode,
                        'local_only': poll.local_only,
                        'choices': []
                    }
                    if poll.end_poll:
                        poll_data['end_poll'] = utc_z(poll.end_poll, 'microseconds')
                    if poll.latest_vote:
                        poll_data['latest_vote'] = utc_z(poll.latest_vote, 'microseconds')

                    # Get poll choices
                    choices = PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all()
                    for choice in choices:
                        choice_data = {
                            'id': choice.id,
                            'choice_text': choice.choice_text,
                            'sort_order': choice.sort_order,
                            'num_votes': choice.num_votes
                        }
                        poll_data['choices'].append(choice_data)
                    
                    if user_id:
                        my_poll_votes = poll.user_votes(user_id)
                        if my_poll_votes:
                            poll_data['my_votes'] = [vote.choice_id for vote in my_poll_votes]

                    v2['post']['poll'] = poll_data

            # Gallery data
            if post.type == POST_TYPE_GALLERY:   # every picture (G-5); a listing's `galleries` saves a query per post
                pictures = galleries.get(post.id, []) if galleries is not None else post.gallery_pictures()
                v2['post']['gallery'] = [picture.source_url for picture in pictures]

        return v2

    # Variant 3 - models/post/get_post_response.dart - /post api endpoint
    if variant == 3:
        modlist = shown_community_modlist(post.community_id, user_id)
        if communities_moderating is None:
            communities_moderating = moderating_communities_ids_all_users() if user_id else []

        xplist = []
        if post.cross_posts:
            for xp_id in post.cross_posts:
                xp = db.session.get(Post, xp_id)
                if xp is None or not can_view(xp, user_id):
                    continue  # a cross-post the viewer may not see is not offered at all
                xplist.append(post_view(post=xp, variant=2, stub=True, user_id=user_id,
                                        communities_moderating=communities_moderating))

        if post.community.private and post.community_id not in community_membership_private(user_id):
            raise Exception('Private community - membership required')

        v3 = {'post_view': post_view(post=post, variant=2, user_id=user_id, communities_moderating=communities_moderating),
              'community_view': community_view(community=post.community, variant=2, user_id=user_id),
              'moderators': modlist,
              'cross_posts': xplist}

        return v3

    # Variant 4 - models/post/post_response.dart - api endpoint for /post/like and post/save
    if variant == 4:
        if communities_moderating is None:
            communities_moderating = moderating_communities_ids_all_users() if user_id else []
        v4 = {'post_view': post_view(post=post, variant=2, user_id=user_id, communities_moderating=communities_moderating)}

        return v4

    # Variant 5 - from resolve_object
    if variant == 5:
        if communities_moderating is None:
            communities_moderating = moderating_communities_ids_all_users() if user_id else []
        v5 = {'post': post_view(post=post, variant=2, user_id=user_id, communities_moderating=communities_moderating)}

        return v5


def scheduled_post_view(post: Post | int, variant: int, user_id: int | None = None) -> dict:
    if isinstance(post, int):
        post = db.session.get(Post, post)
        if post is None:
            raise NoResultFound

    # Ensure that the auth'd user is the author of the post
    if not user_id == post.author.id:
        raise Exception("Not authorized to view")

    if not post.scheduled_for:
        raise Exception("Not a scheduled post")

    # Variant 1 - ScheduledPost schema
    if variant == 1:
        v1 = post_view(post, variant=1, user_id=user_id)
        v1['created'] = v1.pop('published')
        v1['next_scheduled_for'] = utc_z(post.scheduled_for, 'microseconds')
        v1['repeat'] = post.repeat.capitalize() if post.repeat else "None"

        return v1

    # Variant 2 - ScheduledPostView schema
    if variant == 2:
        v2 = post_view(post, variant=3, user_id=user_id)
        post_json = v2["post_view"]
        del v2["post_view"]

        # Clean up some stuff that isn't needed for scheduled posts
        keys_to_remove = ["post", "hidden", "read", "saved", "unread_comments", "my_vote"]
        for key in keys_to_remove:
            if key in post_json:
                del post_json[key]

        post_json["scheduled_post"] = scheduled_post_view(post, variant=1, user_id=user_id)

        v2['scheduled_post_view'] = post_json

        return v2


# 'user' param can be anyone (including the logged in user), 'user_id' param belongs to the user making the request
@cache.memoize(timeout=600, make_name=storefront_memo_name)
def user_view(user: User | int, variant, stub=False, user_id=None, flair_community_id=None, usernotes=None,
              counted=None) -> dict:

    if isinstance(user, int):
        user = db.session.get(User, user)
        if user is None:
            # D1367. `db.session.get` answers None, and every line below reads an
            # attribute off it, so an id nobody holds was `AttributeError: 'NoneType'
            # object has no attribute '__table__'` -- a 500. `NoResultFound` is what
            # `post_view` raises here and what `shared_error_handler` turns into the
            # 400 'Not found' this is supposed to be.
            raise NoResultFound
    if variant == 3 and hidden_here(user, user_id is not None):
        raise NoResultFound   # a logged-out caller is never shown a local-only account (owner ruling 2026-10-21), nor
        # anyone off its own domain (follow-up F6)
    if variant in (2, 4, 5) and hidden_here(user, True):
        raise NoResultFound   # the profile an action answers with: none off its own domain (follow-up F6, review N2)

    # Variant 1 - models/person/person.dart
    if variant == 1:
        include = ['id', 'user_name', 'title', 'banned', 'deleted', 'bot']
        v1 = {column.name: getattr(user, column.name) for column in user.__table__.columns if column.name in include}
        v1['bot'] = v1['bot'] or user.bot_override or False
        v1.update({'published': utc_z(user.created, 'microseconds'),
                   'actor_id': user.public_url(),
                   'local': user.is_local(),
                   'instance_id': user.instance_id if user.instance_id else 1})
        if user.about and not stub:
            v1['about'] = user.about
        if user.about_html and not stub:
            v1['about_html'] = user.about_html
        if user.avatar_id:
            valid_url = user.avatar.medium_url()
            if valid_url:
                v1['avatar'] = valid_url
        if user.cover_id and not stub:
            valid_url = user.cover.medium_url()
            if valid_url:
                v1['banner'] = valid_url
        if getattr(user, 'matrix_user_id'):
            v1['matrix_user_id'] = user.matrix_user_id
        if not v1['title']:
            v1['title'] = v1['user_name']
        if flair_community_id:
            flair = user.community_flair(flair_community_id)
            if flair:
                v1['flair'] = flair
        # D1437: archived threads build temporary User objects (convert_archived_replies_to_tree), and a dynamic
        # relationship read off an object outside the session is empty, so read the fields off the attached author
        if inspect(user).persistent:
            author = user
        else:
            with db.session.no_autoflush:
                author = db.session.get(User, user.id) if user.id is not None else None
        extra_fields = author.extra_fields if author is not None else []
        v1['extra_fields'] = []
        num_extra_fields = 0
        for field in extra_fields:
            user_field = {}
            user_field['id'] = field.id
            user_field['label'] = field.label
            user_field['text'] = field.text
            v1['extra_fields'].append(user_field)
            num_extra_fields += 1
            if num_extra_fields == 4:
                break
        if user_id:
            usernote_body = None
            if usernotes is not None:
                usernote_body = usernotes.get(user.id, None)
            else:
                usernote = UserNote.query.filter(UserNote.target_id == user.id, UserNote.user_id == user_id).first()
                if usernote:
                    usernote_body = usernote.body
            if usernote_body:
                v1['note'] = usernote_body

        return v1

    # Variant 2 - views/person_view.dart
    if variant == 2:
        # what the viewer could list, but to the person and admins (`reads_users.listable_counts`); a list of people
        # passes `counted`, its page's counts read in one statement
        post_count, comment_count = counted if counted is not None else \
            reads_users.listable_counts([user], user_id)[user.id]
        counts = {'person_id': user.id, 'post_count': post_count, 'comment_count': comment_count}
        
        if user.num_following:
            counts["following_count"] = user.num_following
        else:
            counts["following_count"] = 0

        # 0 when the person discloses none of their followers (spec 2026-11-26-profile-privacy)
        counts["follower_count"] = profile_privacy.follower_count_shown(user, user_id, user.num_followers or 0)
        
        user_sub = False
        if user_id and user_id != user.id:
            user_sub = db.session.execute(text(
                'SELECT user_id FROM "notification_subscription" WHERE type = :type and entity_id = :entity_id and user_id = :user_id'),
                                          {'type': NOTIF_USER, 'entity_id': user.id, 'user_id': user_id}).scalar()
        activity_alert = True if user_sub else False
        v2 = {'person': user_view(user=user, variant=1, flair_community_id=flair_community_id, user_id=user_id), 'activity_alert': activity_alert, 'counts': counts,
              'is_admin': user.is_admin() or user_access('shown as admin', user.id, on=described_domain())}
        return v2

    # Variant 3 - models/user/get_person_details.dart - /user?person_id api endpoint
    if variant == 3:
        modlist = shown_person_modlist(user, user_id)

        v3 = {'person_view': user_view(user=user, variant=2, user_id=user_id),
              'moderates': modlist,
              'posts': [],
              'comments': []}
        return v3

    # Variant 4 - models/user/block_person_response.dart - /user/block api endpoint
    if variant == 4:
        block = db.session.execute(
            text('SELECT blocker_id FROM "user_block" WHERE blocker_id = :blocker_id and blocked_id = :blocked_id'),
            {'blocker_id': user_id, 'blocked_id': user.id}).scalar()
        blocked = True if block else False
        v4 = {'person_view': user_view(user=user, variant=2, user_id=user_id),
              'blocked': blocked}
        return v4

    # Variant 5 - PersonResponse (for user activity_alert subscriptions, to be consistent with the response to community activity_alert subscriptions)
    if variant == 5:
        v5 = {'person_view': user_view(user=user, variant=2, user_id=user_id, flair_community_id=flair_community_id)}
        return v5

    # Variant 6 - User Settings - api/user.dart saveUserSettings
    if variant == 6:
        extra_fields = []
        if user.extra_fields:
            for field in user.extra_fields.limit(4):
                user_field = {}
                user_field['id'] = field.id
                user_field['label'] = field.label
                user_field['text'] = field.text
                extra_fields.append(user_field)
        
        visibility_options = ["Show", "Hide", "Blur", "Transparent"]
        private_message_options = ["None", "Local", "Trusted", "All"]
        ai_visibility_options = ["Show", "Hide", "Label", "Transparent"]

        v6 = {
            "local_user_view": {
                "local_user": {
                    "show_nsfw": not user.hide_nsfw == 1,
                    "nsfw_visibility": visibility_options[user.hide_nsfw],
                    "show_nsfl": not user.hide_nsfl == 1,
                    "nsfl_visibility": visibility_options[user.hide_nsfl],
                    "default_sort_type": user.default_sort.capitalize() if user.default_sort else 'Hot',
                    "default_comment_sort_type": user.default_comment_sort.capitalize() if user.default_comment_sort else 'Hot',
                    "default_listing_type": user.default_filter.capitalize() if user.default_filter else 'Popular',
                    "show_scores": True,
                    "show_bot_accounts": not user.ignore_bots == 1,
                    "show_reposter_accounts": not user.ignore_reposters == 1,
                    "show_read_posts": not user.hide_read_posts == True,
                    "reply_collapse_threshold": user.reply_collapse_threshold,
                    "reply_hide_threshold": user.reply_hide_threshold,
                    "hide_low_quality": user.hide_low_quality if user.hide_low_quality else False,
                    "community_keyword_filter": user.community_keyword_filter.split(", ") if user.community_keyword_filter else [],
                    "bot_visibility": visibility_options[user.ignore_bots],
                    "accept_private_messages": private_message_options[user.accept_private_messages],
                    "newsletter": user.newsletter,
                    "email_unread": user.email_unread,
                    "searchable": user.searchable,
                    "indexable": user.indexable,
                    "federate_votes": not user.vote_privately == True,
                    "feed_auto_follow": user.feed_auto_follow,
                    "feed_auto_leave": user.feed_auto_leave,
                    "ai_visibility": ai_visibility_options[user.hide_gen_ai],
                    "manually_approves_followers": user.ap_manually_approves_followers,
                    "posts_subject_to_admin_approval": user.is_local() and user.ban_posts
                },
                "person": {
                    "id": user.id,
                    "user_name": user.user_name,
                    "banned": user.banned,
                    "published": utc_z(user.created, 'microseconds'),
                    "actor_id": user.public_url(),
                    "local": True,
                    "deleted": user.deleted,
                    "bot": user.bot,
                    "instance_id": user.instance_id,
                    "title": user.display_name(),
                    "avatar": user.avatar.medium_url() if user.avatar_id else None,
                    "banner": user.cover.medium_url() if user.cover_id else None,
                    "about": user.about,
                    "about_html": user.about_html,
                    "extra_fields": extra_fields,
                    "matrix_user_id": user.matrix_user_id if user.matrix_user_id else ""
                },
                "counts": {
                    "person_id": user.id,
                    "post_count": user.post_count,
                    "comment_count": user.post_reply_count,
                    "follower_count": user.num_followers,
                    "following_count": user.num_following
                }
            },
            "moderates": moderating_communities_view(user),
            "follows": joined_communities_view(user),
            "community_blocks": blocked_communities_view(user),
            "instance_blocks": blocked_instances_view(user),
            "person_blocks": blocked_people_view(user),
            "discussion_languages": []  # TODO
        }

        # Delete some fields if they are null for backwards compatibility
        if not v6["local_user_view"]["person"]["about"]:
            del v6["local_user_view"]["person"]["about"]
        if not v6["local_user_view"]["person"]["about_html"]:
            del v6["local_user_view"]["person"]["about_html"]
        if not v6["local_user_view"]["person"]["extra_fields"]:
            del v6["local_user_view"]["person"]["extra_fields"]
        if not v6["local_user_view"]["person"]["matrix_user_id"]:
            del v6["local_user_view"]["person"]["matrix_user_id"]

        return v6

    # Variant 7 - from resolve_object
    if variant == 7:
        v7 = {'person': user_view(user=user, variant=2, user_id=user_id)}
        return v7


def community_view(community: Community | int | str, variant, stub=False, user_id=None) -> dict:
    if isinstance(community, int):
        community = Community.query.filter_by(id=community).one()
    elif isinstance(community, str):
        name, ap_domain = normalise_actor_string(community)
        if not name or not ap_domain:
            raise Exception('invalid_request')
        community = Community.query.filter_by(name=name, ap_domain=ap_domain).first()
        if community is None:
            community = Community.query.filter(func.lower(Community.name) == name.lower(),
                                               func.lower(Community.ap_domain) == ap_domain.lower()).one()
    if variant in (3, 4) and hidden_here(community, user_id is not None):
        raise NoResultFound   # a logged-out caller is never shown a local-only community (owner ruling 2026-10-21), nor
        # anyone off its own domain (follow-up F6)

    # Variant 1 - models/community/community.dart
    if variant == 1:
        include = ['id', 'name', 'title', 'banned', 'nsfw', 'restricted_to_mods', 'question_answer', 'ai_generated']
        v1 = {column.name: getattr(community, column.name) for column in community.__table__.columns if
              column.name in include}
        v1.update({'published': utc_z(community.created_at, 'microseconds'),
                   'updated': utc_z(community.created_at, 'microseconds'),
                   'deleted': community.banned,
                   'removed': False,
                   'actor_id': community.public_url(),
                   'local': community.is_local(),
                   'hidden': community.private,
                   'instance_id': community.instance_id if community.instance_id else 1,
                   'ap_domain': community.ap_domain,
                   'ai_generated': bool(v1['ai_generated']),
                   'podcast_category': community.podcast_category or '',
                   'downvote_accept_mode': community.downvote_accept_mode})
        if community.description and not stub:
            v1['description'] = community.description
        if not stub:
            v1['posting_warning'] = community.posting_warning
        if community.icon_id:
            valid_url = community.icon.medium_url()
            if valid_url:
                v1['icon'] = valid_url
        if community.image_id and not stub:
            valid_url = community.image.medium_url()
            if valid_url:
                v1['banner'] = valid_url

        return v1

    # Variant 2 - views/community_view.dart - /community/list api endpoint
    if variant == 2:
        # counts - models/community/community_aggregates
        include = ['id', 'subscriptions_count', 'total_subscriptions_count', 'post_count', 'post_reply_count',
                   'active_daily', 'active_weekly', 'active_monthly', 'active_6monthly', 'average_rating']
        counts = {column.name: getattr(community, column.name) for column in community.__table__.columns if
                  column.name in include}
        if counts['total_subscriptions_count'] == None or counts['total_subscriptions_count'] == 0:
            counts['total_subscriptions_count'] = counts['subscriptions_count']
        counts.update({'published': utc_z(community.created_at, 'microseconds')})
        
        # Return zero if stats are None
        stats_list = ['active_daily', 'active_weekly', 'active_monthly', 'active_6monthly']
        for stat in stats_list:
            if not counts[stat]:
                counts[stat] = 0
        
        if user_id:
            followed = db.session.execute(text(
                'SELECT user_id FROM "community_member" WHERE community_id = :community_id and user_id = :user_id'),
                                          {"community_id": community.id, "user_id": user_id}).scalar()
            blocked = True if community.id in blocked_communities(user_id) else False
            community_sub = db.session.execute(text(
                'SELECT user_id FROM "notification_subscription" WHERE type = :type and entity_id = :entity_id and user_id = :user_id'),
                                               {'type': NOTIF_COMMUNITY, 'entity_id': community.id,
                                                'user_id': user_id}).scalar()
        else:
            followed = blocked = community_sub = False
        subscribe_type = 'Subscribed' if followed else 'NotSubscribed'
        activity_alert = True if community_sub else False
        v2 = {'community': community_view(community=community, variant=1, stub=stub), 'subscribed': subscribe_type,
              'blocked': blocked, 'activity_alert': activity_alert, 'counts': counts,}
        
        comm_flair = []
        flair_list = shared_flair.get_comm_flair_list(community)
        for flair in flair_list:
            comm_flair.append(flair_view(flair))
        
        v2['flair_list'] = comm_flair
        
        return v2

    # Variant 3 - models/community/get_community_response.dart - /community api endpoint
    if variant == 3:
        modlist = shown_community_modlist(community.id, user_id)

        if community.private and community.id not in community_membership_private(user_id):
            raise Exception('Private community - membership required')

        v3 = {'community_view': community_view(community=community, variant=2, stub=False, user_id=user_id),
              'moderators': modlist, 'discussion_languages': []}
        
        return v3

    # Variant 4 - models/community/community_response.dart - /community/follow api endpoint
    if variant == 4:
        v4 = {'community_view': community_view(community=community, variant=2, stub=False, user_id=user_id),
              'discussion_languages': []}
        return v4

    # Variant 5 - models/community/block_community_response.dart - /community/block api endpoint
    if variant == 5:
        block = db.session.execute(
            text('SELECT user_id FROM "community_block" WHERE user_id = :user_id and community_id = :community_id'),
            {'user_id': user_id, 'community_id': community.id}).scalar()
        blocked = True if block else False
        v5 = {'community_view': community_view(community=community, variant=2, stub=False, user_id=user_id),
              'blocked': blocked}
        return v5

    # Variant 6 - from resolve_object
    if variant == 6:
        if community.private and community.id not in community_membership_private(user_id):
            raise Exception('Private community - membership required')
        v6 = {'community': community_view(community=community, variant=2, stub=False, user_id=user_id)}
        return v6


def flair_view(flair: CommunityFlair | int):
    if isinstance(flair, int):
        flair = CommunityFlair.query.filter_by(id=flair).one()
    
    flair_item = {}
    flair_item["id"] = flair.id
    flair_item["community_id"] = flair.community_id
    flair_item["flair_title"] = flair.flair
    flair_item["text_color"] = flair.text_color
    flair_item["background_color"] = flair.background_color

    if flair.blur_images:
        flair_item["blur_images"] = flair.blur_images
    else:
        flair_item["blur_images"] = False
    
    flair_item["ap_id"] = flair.get_ap_id()
    
    return flair_item


# emergency function - shouldn't be called in normal circumstances
@cache.memoize(timeout=86400)
def calculate_path(reply):
    path = [0, reply.id]
    if reply.depth == 1:
        path = [0, reply.parent_id, reply.id]
    elif reply.depth > 1:
        path = [0]
        parent_id = reply.parent_id
        depth = reply.depth - 1
        path_ids = [reply.id, reply.parent_id]
        while depth > 0:
            pid = db.session.execute(text('SELECT parent_id FROM "post_reply" WHERE id = :parent_id'),
                                     {'parent_id': parent_id}).scalar()
            path_ids.append(pid)
            parent_id = pid
            depth -= 1
        for pid in path_ids[::-1]:
            path.append(pid)
    reply.path = path
    db.session.commit()


# emergency function - shouldn't be called in normal circumstances
def calculate_child_count(reply):
    child_count = db.session.execute(
        text('select count(id) as c from post_reply where :id = ANY(path) and id != :id and deleted = false'),
        {"id": reply.id}).scalar()
    reply.child_count = child_count
    db.session.commit()


def reply_view(reply: PostReply | int, variant: int, user_id=None,
                        is_user_banned_from_community=None,
                        is_user_following_community=None,
                        is_reply_bookmarked=None,
                        is_creator_blocked=None,
                        vote_effect=None,
                        is_reply_subscribed=None,
                        is_creator_banned_from_community=None,
                        is_creator_moderator=None,
                        is_creator_admin=None,
                        is_user_moderator=None,
                        add_creator_in_view=True,
                        add_post_in_view=True,
                        add_community_in_view=True,
                        read_comment_ids=None) -> dict:
    if isinstance(reply, int):
        reply = db.session.get(PostReply, reply)
        if reply is None:  # D1367, as in post_view
            raise NoResultFound

    # Interop D7, as in post_view. Variant 3 stays open: the reply lists use it and Task 5 turns hidden replies into stubs there.
    if variant == 4 and not can_view(reply, user_id):
        raise Exception('comment not found')

    if read_comment_ids is None:
        read_comment_ids = []

    # Variant 1 - Comment model
    if variant == 1:
        include = ['id', 'user_id', 'post_id', 'body', 'deleted', 'answer', 'emoji_reactions']
        v1 = {column.name: getattr(reply, column.name) for column in reply.__table__.columns if column.name in include}

        v1.update({'published': utc_z(reply.posted_at, 'microseconds'),
                   'ap_id': reply.profile_id(),
                   'local': reply.is_local(),
                   'language_id': reply.language_id if reply.language_id else 0,
                   'distinguished': reply.distinguished if reply.distinguished else False,
                   'locked': not reply.replies_enabled if reply.replies_enabled is not None else False,
                   'removed': False,
                   'quote_ap_id': reply.quote_ap_id,
                   'language_variants': reply.language_variants})
        v1['repliesEnabled'] = not v1['locked']

        if not reply.path:
            calculate_path(reply)
        v1['path'] = '.'.join(str(id) for id in reply.path)
        if reply.edited_at:
            v1['updated'] = utc_z(reply.edited_at, 'microseconds')
        if reply.content_warning and not reply.deleted:
            v1['extensions'] = {'content_warning': reply.content_warning}  # fork extension, as on a post
        if reply.deleted == True:
            v1['body'] = ''
            v1['quote_ap_id'] = None
            v1['language_variants'] = None
            if reply.deleted_by and reply.user_id != reply.deleted_by:
                v1['removed'] = True
                v1['deleted'] = False

        return v1

    # Variant 2 - CommentAggregatesModel
    if variant == 2:
        v2 = {'comment_id': reply.id, 'score': reply.up_votes - reply.down_votes, 'upvotes': reply.up_votes,
              'downvotes': reply.down_votes,
              'published': utc_z(reply.posted_at, 'microseconds'),
              'child_count': reply.child_count if reply.child_count is not None else 0}

        return v2

    # Variant 3 - CommentView
    if variant == 3:
        if is_user_banned_from_community is not None:
            user_banned = is_user_banned_from_community
        else:
            user_banned = reply.community_id in communities_banned_from(user_id) if user_id else False

        if is_user_following_community is not None:
            subscribe_type = 'Subscribed' if is_user_following_community else 'NotSubscribed'
        else:
            subscribe_type = 'NotSubscribed'
            if user_id:
                followed = db.session.execute(text(
                            'SELECT user_id FROM "community_member" WHERE community_id = :community_id and user_id = :user_id'),
                            {"community_id": reply.community_id, "user_id": user_id}).scalar()
                if followed:
                    subscribe_type = 'Subscribed'

        if is_reply_bookmarked is not None:
            saved = is_reply_bookmarked
        else:
            bookmarked = db.session.execute(text(
                'SELECT user_id FROM "post_reply_bookmark" WHERE post_reply_id = :post_reply_id and user_id = :user_id'),
                {'post_reply_id': reply.id, 'user_id': user_id}).scalar() if user_id else False
            saved = True if bookmarked else False

        if is_creator_blocked is not None:
            creator_blocked = is_creator_blocked
        else:
            creator_blocked = in_sorted_list(blocked_users(user_id), reply.user_id) if user_id else False

        if vote_effect is not None:
            my_vote = vote_effect
        else:
            reply_vote = db.session.execute(text(
                'SELECT effect FROM "post_reply_vote" WHERE post_reply_id = :post_reply_id and user_id = :user_id'),
                {'post_reply_id': reply.id, 'user_id': user_id}).scalar() if user_id else 0
            effect = reply_vote if reply_vote else 0
            my_vote = int(effect)

        if is_reply_subscribed is not None:
            activity_alert = is_reply_subscribed
        else:
            reply_sub = db.session.execute(text(
                'SELECT user_id FROM "notification_subscription" WHERE type = :type and entity_id = :entity_id and user_id = :user_id'),
                {'type': NOTIF_REPLY, 'entity_id': reply.id, 'user_id': user_id}).scalar() if user_id else False
            activity_alert = True if reply_sub else False

        if is_creator_banned_from_community is not None:
            creator_banned = is_creator_banned_from_community
        else:
            creator_banned = reply.community_id in communities_banned_from(reply.user_id)

        if is_creator_moderator is not None:
            creator_is_moderator = is_creator_moderator
        else:
            creator_is_moderator = reply.community.is_moderator(reply.author)

        if is_creator_admin is not None:
            creator_is_admin = is_creator_admin
        else:
            creator_is_admin = reply.user_id in g.admin_ids

        if is_user_moderator is not None:
            can_auth_user_moderate = is_user_moderator
        else:
            can_auth_user_moderate = any(
                moderator.user_id == user_id for moderator in reply.community.moderators()) if user_id else False

        v3 = {
            'comment': reply_view(reply=reply, variant=1),
            'counts': reply_view(reply=reply, variant=2),
            'banned_from_community': user_banned,
            'subscribed': subscribe_type,
            'saved': saved,
            'creator_blocked': creator_blocked,
            'my_vote': my_vote,
            'activity_alert': activity_alert,
            'creator_banned_from_community': creator_banned,
            'creator_is_moderator': creator_is_moderator,
            'creator_is_admin': creator_is_admin,
            'can_auth_user_moderate': can_auth_user_moderate,
            # R168: as post_view's flag, True when a 'hide completely' reply filter matched
            'filtered': reply.blocked_by_content_filter(user_filters_replies(user_id) if user_id else {},
                                                        user_id) == '-1'
        }
        if add_creator_in_view:
            v3['creator'] = user_view(user=reply.author, variant=1, stub=True, flair_community_id=reply.community_id,
                                      user_id=user_id)
        if add_post_in_view:
            v3['post'] = post_view(post=reply.post, variant=1, user_id=user_id)
        if add_community_in_view:
            v3['community'] = community_view(community=reply.community, variant=1, stub=True)

        return v3

    # Variant 4 - CommentResponse
    if variant == 4:
        v4 = {
            'comment_view': reply_view(reply=reply, variant=3, user_id=user_id,
                                                is_reply_bookmarked=is_reply_bookmarked,
                                                is_reply_subscribed=is_reply_subscribed)
        }

        return v4

    # Variant 5 - ResolveObjectResponse
    if variant == 5:
        v5 = {
            'comment': reply_view(reply=reply, variant=3, user_id=user_id)
        }

        return v5

    # Variant 6 - CommentReply model (part of GetRepliesResponse to /user/replies endpoint)
    if variant == 6:
        v6 = {
            'id': reply.id, 'recipient_id': user_id, 'comment_id': reply.id,
            'read': reply.id in read_comment_ids,
            'published': utc_z(reply.posted_at, 'microseconds')
        }

        return v6


NEUTRAL_TIME = '1970-01-01T00:00:00.000000Z'


def shown_reporter_id(report) -> int:
    """The id a report view names its reporter by: 0 for an account hidden here (ruling, F6 round 3)."""
    return 0 if reporter_hidden_here(report) else report.reporter_id


def reporter_person(report) -> dict:
    """The reporter as a report view shows it: the account, or, hidden here, a neutral person whose title is the
    note, so the view names nobody."""
    if reporter_hidden_here(report):
        return {**neutral_person(), 'title': hidden_note_text()}
    return user_view(report.reporter_id, variant=1)


def neutral_person() -> dict:
    return {'actor_id': '', 'banned': False, 'bot': False, 'deleted': False, 'id': 0, 'instance_id': 0, 'local': False,
            'user_name': ''}


def _neutral_post(post) -> dict:
    """A Post carrying only ids and the removed flag: nothing of the post's text, link, author, tags or flair."""
    return {'ap_id': f"{current_app.config['SERVER_URL']}/post/{post.id}", 'community_id': post.community_id,
            'deleted': False, 'id': post.id, 'language_id': 0, 'local': False, 'locked': False, 'nsfw': False,
            'ai_generated': False, 'published': NEUTRAL_TIME, 'removed': bool(post.deleted), 'sticky': False,
            'instance_sticky': False, 'title': '', 'user_id': 0, 'post_type': 'Discussion', 'visibility': post.visibility,
            'cross_posts': [], 'tags': '', 'flair': ''}


def post_removal_ack_view(post) -> dict:
    """D19: what a moderator who may not see a followers-only post is told after removing it. Every field the response
    schema requires is present and neutral; nothing identifies the author or carries the post's content."""
    return {'post': _neutral_post(post), 'creator': neutral_person(),
            'community': community_view(community=post.community, variant=1, stub=True),
            'counts': {'comments': 0, 'downvotes': 0, 'newest_comment_time': NEUTRAL_TIME, 'post_id': post.id,
                       'published': NEUTRAL_TIME, 'score': 0, 'upvotes': 0, 'cross_posts': 0},
            'banned_from_community': False, 'creator_banned_from_community': False, 'creator_is_admin': False,
            'creator_is_moderator': False, 'hidden': False, 'read': False, 'saved': False,
            'subscribed': 'NotSubscribed', 'unread_comments': 0}


def _neutral_post_view(post) -> dict:
    """R1: a PostView of a post the viewer may not see, as post_removal_ack_view with the PostView extras."""
    return {**post_removal_ack_view(post), 'my_vote': 0, 'filtered': False, 'blurred': False, 'activity_alert': False,
            'can_auth_user_moderate': False, 'flair_list': []}


def reply_removal_ack_view(reply) -> dict:
    """As post_removal_ack_view, for a followers-only reply. The embedded post is neutral too: its title and body may
    themselves be followers-only."""
    return {'comment': {'ap_id': f"{current_app.config['SERVER_URL']}/comment/{reply.id}", 'body': '',
                        'deleted': False, 'id': reply.id, 'language_id': 0, 'local': False,
                        'path': '.'.join(str(i) for i in reply.path) if reply.path else f'0.{reply.id}',
                        'post_id': reply.post_id, 'published': NEUTRAL_TIME, 'removed': bool(reply.deleted),
                        'user_id': 0, 'visibility': reply.visibility},
            'creator': neutral_person(), 'post': _neutral_post(reply.post),
            'community': community_view(community=reply.community, variant=1, stub=True),
            'counts': {'child_count': 0, 'comment_id': reply.id, 'downvotes': 0, 'published': NEUTRAL_TIME,
                       'score': 0, 'upvotes': 0},
            'activity_alert': False, 'banned_from_community': False, 'creator_banned_from_community': False,
            'creator_blocked': False, 'creator_is_admin': False, 'creator_is_moderator': False, 'saved': False,
            'subscribed': 'NotSubscribed'}


def reply_stub_view(reply, neutral_by_post: Optional[dict] = None) -> dict:
    """D18: what the API shows of a reply the viewer may not see. A CommentView with the same nesting
    (clients read comment.id and comment.path) but nothing of the reply. `reply` needs id, post_id and path
    only: a RestrictedReply, or a PostReply in the flat lists. Creator, counts, community and post are neutral
    objects, never null (R2), as in the removal acknowledgements.

    `neutral_by_post` is a dict the caller keeps for one listing: it holds each post's neutral community and post,
    so a thread of hidden replies builds them once rather than once per stub."""
    path = '.'.join(str(id) for id in reply.path) if reply.path else f'0.{reply.id}'
    neutral = neutral_by_post.get(reply.post_id) if neutral_by_post is not None else None
    if neutral is None:
        post = db.session.get(Post, reply.post_id)  # already in the session: the stub sits in that post's thread or list
        neutral = (community_view(community=post.community, variant=1, stub=True), _neutral_post(post))
        if neutral_by_post is not None:
            neutral_by_post[reply.post_id] = neutral
    neutral_community, neutral_post = neutral
    return {'comment': {'id': reply.id, 'post_id': reply.post_id, 'path': path, 'body': None,
                        'visibility': VISIBILITY_FOLLOWERS, 'ap_id': None, 'deleted': False, 'removed': False,
                        'local': False, 'language_id': 0, 'user_id': None, 'published': None},
            'creator': neutral_person(),
            'counts': {'child_count': 0, 'comment_id': reply.id, 'downvotes': 0, 'published': NEUTRAL_TIME,
                       'score': 0, 'upvotes': 0},
            'community': {**neutral_community},
            'post': {**neutral_post},
            'visibility': VISIBILITY_FOLLOWERS,
            'activity_alert': False, 'banned_from_community': False, 'creator_banned_from_community': False,
            'creator_blocked': False, 'creator_is_admin': False, 'creator_is_moderator': False,
            'saved': False, 'subscribed': 'NotSubscribed', 'my_vote': 0,
            'replies': []}


def reply_report_view(report, reply_id, user_id, variant=1) -> dict:
    # /comment/report api endpoint
    # similar to a reply_view in many ways, except that the 'creator' is the report creator,
    # not the reported comment's creator.
    reporter_id = shown_reporter_id(report)
    is_creator_blocked = in_sorted_list(blocked_users(user_id), reporter_id)
    is_creator_banned_from_community = report.suspect_community_id in communities_banned_from(reporter_id)
    is_creator_moderator = report.suspect_community_id in moderating_communities_ids(reporter_id)
    is_creator_admin = reporter_id in g.admin_ids
    report_json = reply_view(reply=reply_id, variant=3, user_id=user_id,
                             is_creator_blocked=is_creator_blocked,
                             is_creator_banned_from_community=is_creator_banned_from_community,
                             is_creator_moderator=is_creator_moderator,
                             is_creator_admin=is_creator_admin)
    report_json['comment_creator'] = user_view(user=report.suspect_user_id, variant=1, stub=True, user_id=user_id)
    report_json['creator'] = reporter_person(report)   # the reporter, as post_report_view names them, not the viewer

    report_json['comment_report'] = {
        'id': report.id,
        'creator_id': reporter_id,
        'comment_id': report.suspect_post_reply_id,
        'original_comment_text': report_json['comment']['body'],
        'reason': report.reasons,
        'resolved': report.status == 3,
        'published': utc_z(report.created_at, 'microseconds')
    }

    if report.description:
        report_json['comment_report']['description'] = report.description
    # TODO when it's easy to get a report's resolver
    # - add resolver_id to 'comment_report'
    # - add resolver{} user_view

    if variant == 1:
        v1 = {'comment_report_view': report_json}
        return v1
    
    if variant == 2:
        # GET /comment/report/list - just return the bare json to be appended onto a list by another function
        return report_json


def post_report_view(report, post_id, user_id, variant=1) -> dict:
    # views/post_report_view.dart - /post/report api endpoint
    post_json = post_view(post=post_id, variant=2, user_id=user_id, report_queue=True)
    reporter_id = shown_reporter_id(report)

    post_report_dict =  {
        "id": report.id,
        "creator_id": reporter_id,
        "post_id": report.suspect_post_id,
        "original_post_name": post_json["post"]["title"],
        "original_post_body": "",
        "reason": report.reasons,
        "resolved": report.status == 3,
        "published": utc_z(report.created_at, 'microseconds'),
        }

    if report.description:
        post_report_dict["description"] = report.description

    report_json = post_json

    # Rename and add some report-specific fields
    report_json["post_creator"] = report_json.pop("creator")
    report_json["creator"] = reporter_person(report) if reporter_hidden_here(report) \
        else user_view(user=report.reporter_id, variant=1, stub=True, user_id=user_id)   # follow-up F6
    report_json["post_report"] = post_report_dict

    # Not sure why this is hardcoded, but I didn't want to change it
    report_json["creator_blocked"] = False

    if variant == 1:
        v1 = {'post_report_view': report_json}
        return v1
    
    if variant == 2:
        # GET /post/report/list - just return the bare json to be appended onto a list by another function
        return report_json


def search_view(type) -> dict:
    v1 = {
        'type_': type,
        'comments': [],
        'posts': [],
        'communities': [],
        'users': []
    }
    return v1


def instance_view(instance: Instance | int, variant) -> dict:
    if isinstance(instance, int):
        instance = Instance.query.filter_by(id=instance).one()

    if variant == 1:
        include = ['id', 'domain', 'software', 'version']
        v1 = {column.name: getattr(instance, column.name) for column in instance.__table__.columns if
              column.name in include}
        if not v1['version']:
            v1.update({'version': '0.0.1'})
        v1.update(
            {'published': utc_z(instance.created_at, 'microseconds'),
             'updated': utc_z(instance.updated_at, 'microseconds')})

        return v1


def feed_view(feed: Feed | int, variant: int, user_id, subscribed, include_communities, communities_moderating,
              banned_from, communities_joined, blocked_community_ids, blocked_instance_ids, ) -> dict:
    if isinstance(feed, int):
        feed = db.session.get(Feed, feed)
        if feed is None:  # D1367
            raise NoResultFound

    if variant == 1:
        include = ['id', 'user_id', 'title', 'name', 'machine_name', 'description', 'description_html', 'nsfw', 'nsfl',
                   'subscriptions_count', 'num_communities', 'public', 'parent_feed_id',
                   'is_instance_feed', 'ap_domain', 'show_posts_in_children']
        v1 = {column.name: getattr(feed, column.name) for column in feed.__table__.columns if
              column.name in include}
        
        # Rename some fields for consistency with other endpoints
        v1.pop("num_communities")
        v1["communities_count"] = shown_community_count(feed, user_id is not None)   # never one that is hidden here
        v1["show_posts_from_children"] = v1.pop("show_posts_in_children")

        if not v1["public"]:        # a private feed is its owner's alone
            if not user_id:
                raise Exception("insufficient permissions")
            if not user_id == feed.user_id:
                if not user_access('manage instance feeds', user_id):
                    raise Exception("insufficient permissions")

        # This used to be `public_url() + "/" + feed.name.rsplit("/", 1)[1]`
        # for a private feed. `feed.name` is the url slug the feed was created
        # with (app/shared/feed.py:214, `name=url`) and holds no '/', so that
        # was IndexError for every feed this instance hosts: the branch had
        # never once returned. `public_url()` is already the feed's address.
        v1["actor_id"] = feed.public_url()

        if feed.icon_id:
            valid_url = feed.icon.medium_url()
            if valid_url:
                v1['icon'] = valid_url
        if feed.image_id:
            valid_url = feed.image.medium_url()
            if valid_url:
                v1['banner'] = valid_url

        v1['subscribed'] = feed.id in subscribed
        v1['owner'] = user_id == feed.user_id
        v1['local'] = feed.is_local()

        if user_id:
            existing_notification = NotificationSubscription.query.filter(
                NotificationSubscription.entity_id == feed.id,
                NotificationSubscription.user_id == user_id,
                NotificationSubscription.type == NOTIF_FEED).first()

            v1["activity_alert"] = bool(existing_notification)

        else:
            v1["activity_alert"] = False

        v1['communities'] = []
        if include_communities:
            listed = Community.query.filter(Community.banned == False, Community.private == False).\
                join(FeedItem, FeedItem.community_id == Community.id).filter(FeedItem.feed_id == feed.id)
            for community in shown_feed_communities(listed, signed_in=user_id is not None):
                if community.id not in blocked_community_ids and \
                        community.instance_id not in blocked_instance_ids and \
                        community.id not in banned_from:
                    v1['communities'].append(community_view(community, variant=1, stub=True))

        v1.update(
            {'published': utc_z(feed.created_at, 'microseconds'),
             'updated': utc_z(feed.last_edit, 'microseconds')})

        return v1

    # This variant is from the resolve_object endpoint    
    elif variant == 2:
        v2 = {"feed": feed_view(feed=feed, variant=1, user_id=user_id, subscribed=subscribed,
                                include_communities=include_communities, communities_moderating=communities_moderating,
                                banned_from=banned_from, communities_joined=communities_joined,
                                blocked_community_ids=blocked_community_ids, blocked_instance_ids=blocked_instance_ids)}
        
        v2["feed"]["children"] = []
        return v2


def blocklist_view(blocklist: Blocklist | int, user_id, subscribed: list, include_blocked: bool) -> dict:
    if isinstance(blocklist, int):
        blocklist = db.session.get(Blocklist, blocklist)
        if blocklist is None:
            raise NoResultFound

    v1 = {
        'id': blocklist.id,
        'actor_id': blocklist.public_url(),
        'ap_domain': blocklist.ap_domain,
        'name': blocklist.machine_name,
        'title': blocklist.title,
        'description': blocklist.description,
        'description_html': blocklist.description_html,
        'user_id': blocklist.user_id,
        'owner': user_id is not None and user_id == blocklist.user_id,
        'subscribed': blocklist.id in subscribed,
        'local': blocklist.is_local(),
        'subscriptions_count': blocklist.subscriptions_count or 0,
        'blocked_count': blocklist.num_blocked or 0,
        'published': utc_z(blocklist.created_at, 'microseconds'),
        'updated': utc_z(blocklist.last_edit, 'microseconds'),
        'blocked': []
    }
    if include_blocked:
        listed = User.query.join(BlocklistItem, BlocklistItem.user_id == User.id).\
            filter(BlocklistItem.blocklist_id == blocklist.id).order_by(User.user_name)
        # no local-only account to a logged-out caller, nor off its own domain, as every other user list
        for user in without_local_only_actors(listed, User, user_id is not None):
            v1['blocked'].append(user_view(user, variant=1, stub=True))
    return v1


def private_message_view(cm: ChatMessage, variant, report=None) -> dict:
    creator = user_view(cm.sender_id, variant=1)
    recipient = user_view(cm.recipient_id, variant=1)
    hosted = hosted_instance_ids()
    is_local = (creator['instance_id'] in hosted and recipient['instance_id'] in hosted)
    ap_id = cm.ap_id
    if ap_id is None:
        # old CMs will be missing an ap_id
        if creator['instance_id'] in hosted:
            ap_id = f"{current_app.config['SERVER_URL']}/private_message/{cm.id}"
        else:
            # CMs from remote instances can't be re-created so fudge something here to keep validator happy
            ap_id = f"{creator['actor_id']}/message/{cm.id}"

    v1 = {
        'private_message': {
            'id': cm.id,
            'creator_id': cm.sender_id,
            'recipient_id': cm.recipient_id,
            'content': cm.body if not cm.deleted else 'Deleted by author',
            'deleted': cm.deleted if cm.deleted is not None else False,
            'read': cm.read,
            'published': utc_z(cm.created_at, 'microseconds'),
            'ap_id': ap_id,
            'local': is_local
        },
        'creator': creator,
        'recipient': recipient,
        'conversation_id': cm.conversation_id
    }

    if variant == 1:
        return v1

    v2 = {
        'private_message_view': v1
    }

    if variant == 2:
        return v2

    v3 = {
        "private_message_report": {
            "id": report.id,
            "creator_id": shown_reporter_id(report),
            "private_message_id": cm.id,
            "original_pm_text": cm.body,
            "reason": report.reasons,
            "resolved": report.status == REPORT_STATE_RESOLVED,
            "published": utc_z(report.created_at, 'microseconds'),
        },
        "private_message": {
            "id": cm.id,
            "creator_id": cm.sender_id,
            "recipient_id": cm.recipient_id,
            "content": cm.body if not cm.deleted else "Deleted by author",
            "deleted": cm.deleted,
            "read": cm.read,
            "published": utc_z(cm.created_at, 'microseconds'),
            "ap_id": ap_id,
            "local": is_local,
        },
        "private_message_creator": creator,
        "creator": reporter_person(report),
    }

    if variant == 3:
        return v3


def conversation_information_view(conversation: int | Conversation, variant=1) -> dict:
    if isinstance(conversation, int):
        conversation = db.session.get(Conversation, conversation)
        if conversation is None:  # D1367
            raise NoResultFound
    
    conversation_id = conversation.id
    members = []
    for member in conversation.members:
        members.append(user_view(member, variant=1))
    creator_id = conversation.user_id
    published = utc_z(conversation.created_at, 'microseconds')
    updated = utc_z(conversation.updated_at, 'microseconds')

    if variant == 1:
        # ConversationInfoView schema
        v1 = {"id": conversation_id,
              "members": members,
              "creator_id": creator_id,
              "published": published,
              "updated": updated}
        
        return v1


def conversation_report_view(report: int | Report, variant=1) -> dict:
    if isinstance(report, int):
        report = db.session.get(Report, report)
        if report is None:  # D1367
            raise NoResultFound
    
    if not report.suspect_conversation_id:
        raise Exception("report is not for a conversation")
    
    report_id = report.id
    creator_id = shown_reporter_id(report)
    conversation_id = report.suspect_conversation_id
    reason = report.reasons
    description = report.description
    resolved = report.status == REPORT_STATE_RESOLVED
    published = utc_z(report.created_at, 'microseconds')

    v1 = {"id": report_id,
          "creator_id": creator_id,
          "conversation_id": conversation_id,
          "reason": reason,
          "description": description,
          "resolved": resolved,
          "published": published}
    
    if variant == 1:
        # ConversationReport schema
        return v1
    
    conversation = db.session.get(Conversation, conversation_id)

    v2 = dict()
    v2["conversation_report"] = v1
    v2["conversation_information"] = conversation_information_view(conversation)
    v2["creator"] = reporter_person(report)

    if variant == 2:
        # ConversationReportView schema
        # the `message_history` key is populated separately, back where this function is called
        return v2


def topic_view(topic: Topic | int, variant: int, communities_moderating, banned_from,
               communities_joined, blocked_community_ids, blocked_instance_ids,
               include_communities, user_id: int | None = None) -> dict:
    if isinstance(topic, int):
        topic = db.session.get(Topic, topic)
        if topic is None:  # D1367
            raise NoResultFound

    if variant == 1:
        include = ['id', 'machine_name', 'name', 'num_communities', 'parent_id', 'show_posts_in_children']
        v1 = {column.name: getattr(topic, column.name) for column in topic.__table__.columns if
              column.name in include}

        # Rename some fields for consistency with other endpoints
        v1["title"] = v1.pop("name")
        v1["name"] = v1.pop("machine_name")
        v1["communities_count"] = v1.pop("num_communities")
        v1["show_posts_from_children"] = v1.pop("show_posts_in_children") or False
        v1["parent_topic_id"] = v1.pop("parent_id")

        v1['communities'] = []
        if include_communities:
            listed = Community.query.filter(Community.banned == False, Community.topic_id == topic.id,
                                            Community.private == False)
            for community in without_local_only_actors(listed, Community, visible=user_id is not None):
                if community.id not in blocked_community_ids and \
                        community.instance_id not in blocked_instance_ids and \
                        community.id not in banned_from:
                    v1['communities'].append(community_view(community, variant=1, stub=True))

        if user_id:
            existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == topic.id,
                                                                          NotificationSubscription.user_id == user_id,
                                                                          NotificationSubscription.type == NOTIF_TOPIC).first()

            v1["activity_alert"] = bool(existing_notification)

        else:
            v1["activity_alert"] = False

        return v1


def advertised_registration_mode() -> str:
    """The site's registration mode as this storefront offers it: Closed where public sign-up is not open."""
    return registration_mode_on(current_storefront(), g.site)


def described_domain() -> DomainInfo:
    """The domain the site documents describe: a federating storefront itself (plan C3), so nothing a sister domain
    publishes names the primary domain; a local-only one (the onion) the primary domain's site, as before."""
    return current_storefront() if current_storefront().federates else primary_domain()


def site_view(user) -> dict:
    storefront = described_domain()
    # A sister domain's own logo, sidebar and description where it set them (per-domain branding, spec §3.3), else
    # the site's, as before
    logo = own_value(storefront, 'logo') or (g.site.logo if g.site.logo else '/static/images/piefed_logo_icon_t_75.png')
    sidebar = own_value(storefront, 'sidebar') or g.site.sidebar
    sidebar_html = own_value(storefront, 'sidebar_html') or g.site.sidebar_html
    description = own_value(storefront, 'description') or g.site.description

    site_response = {
        "enable_downvotes": g.site.enable_downvotes,
        "icon": f"{storefront_url()}{logo}",
        "registration_mode": advertised_registration_mode(),
        "name": domain_site_name(storefront, g.site),   # a sister domain is named by itself
        "actor_id": f"{domain_base_url(storefront)}/",
        "user_count": users_total(storefront.instance_id),
        "all_languages": []
    }

    if sidebar and sidebar_html:
        if sidebar == sidebar_html:
            site_response['sidebar'] = sidebar_html
        else:
            site_response['sidebar_md'] = sidebar
            site_response['sidebar'] = sidebar_html
    elif sidebar:
        site_response['sidebar'] = sidebar
    
    announcement = get_setting('announcement')
    if announcement:
        site_response['announcement_md'] = announcement
    
    announcement_html = get_setting('announcement_html')
    if announcement_html:
        site_response['announcement'] = announcement_html
    
    if description:
        site_response['description'] = description
    for language in Language.query.all():
        site_response["all_languages"].append({
            "id": language.id,
            "code": language.code,
            "name": language.name
        })

    site_response["captcha_enabled"] = captcha_enabled()

    site_response["require_email_verification"] = get_setting('email_verification', True)

    site_response["new_account_posts_need_approval"] = get_setting('ban_posts', False) is True
    site_response["allow_local_image_posts"] = g.site.allow_local_image_posts is not False

    if site_response["registration_mode"] == "RequireApplication" and g.site.application_question:
        site_response["application_question"] = g.site.application_question

    v1 = {
        "version": current_app.config['VERSION'],
        "admins": [],
        "site": site_response
    }
    for admin in admins_shown_on(storefront):   # a sister domain's own, and the holders of `shown as admin` there (RB12)
        if not hidden_here(admin, user is not None):   # no local-only account to a logged-out caller, nor off its domain
            v1['admins'].append(user_view(user=admin, variant=2))
    if user:
        # never the memo: it names what the reader follows and blocks, which an app reads again right after a change
        v1['my_user'] = user_view.uncached(user=user, variant=6)

    return v1


def site_instance_chooser_view():
    storefront = described_domain()
    # A sister domain's own branding where it set it (per-domain branding, spec §3.3), else the site's, as before
    logo = own_value(storefront, 'logo') or (g.site.logo if g.site.logo else '/static/images/piefed_logo_icon_t_75.png')
    # Site.language_id is nullable and an instance that has never chosen one
    # leaves it so, which made `language.id` below an AttributeError: the
    # instance chooser -- the page a NEW instance is most likely to be asked
    # for -- was a 500 on exactly the instances least likely to have set it.
    language = db.session.get(Language, g.site.language_id) if g.site.language_id else None
    defed_list = BannedInstances.query.filter(or_(BannedInstances.domain == 'hexbear.net',
                                                  BannedInstances.domain == 'lemmygrad.ml',
                                                  BannedInstances.domain == 'hilariouschaos.com',
                                                  BannedInstances.domain == 'gregtech.eu',
                                                  BannedInstances.domain == 'lemmy.ml')).order_by(BannedInstances.domain).all()
    trusted_list = Instance.query.filter(Instance.trusted, Instance.id.not_in(hosted_instance_ids())).all()
    maturity = 0
    if get_setting('financial_stability', False):
        maturity += 1
    if get_setting('number_of_admins', 0) > 1:
        maturity += 1
    if get_setting('daily_backups', False):
        maturity += 1

    if maturity >= 3:
        maturity = 'High'
    elif maturity == 2:
        maturity = 'Medium'
    elif maturity == 1:
        maturity = 'Low'
    elif maturity <= 0:
        maturity = 'Embryonic'

    result = {
        # None, not a dict of Nones: an instance that has never chosen a site
        # language has no language to report, and the schema says so with
        # allow_none. The lookup above is skipped rather than handed the None
        # id, because db.session.get(Model, None) warns that a fully NULL
        # primary key identity cannot load any object.
        'language': {
            "id": language.id,
            "code": language.code,
            "name": language.name
        } if language else None,
        'nsfw': g.site.enable_nsfw,
        'newbie_friendly': num_topics() >= 3,
        'name': domain_site_name(storefront, g.site),
        'elevator_pitch': get_setting('elevator_pitch', ''),
        'description': own_value(storefront, 'description') or g.site.description or '',
        'about': own_value(storefront, 'about_html') or g.site.about_html or '',
        'sidebar': own_value(storefront, 'sidebar_html') or g.site.sidebar_html or '',
        'logo_url': f"{storefront_url()}{logo}",
        'maturity': maturity,
        'mau': active_month(instance_id=storefront.instance_id),   # the described domain's own accounts
        'can_make_communities': not g.site.community_creation_admin_only,
        'defederation': list(set([instance.domain for instance in defed_list])),
        'trusts': list(set([instance.domain for instance in trusted_list])),
        'tos_url': g.site.tos_url or '',
        'registration_mode': advertised_registration_mode(),
        'new_account_posts_need_approval': get_setting('ban_posts', False) is True,
        'allow_local_image_posts': g.site.allow_local_image_posts is not False,
        'software': 'piefed',
        'monthsmonitored': months_since(g.site.created_at)
    }
    return result


@cache.memoize(timeout=600)
def federated_instances_view():
    instances = Instance.query.filter(Instance.id.not_in(hosted_instance_ids()), Instance.gone_forever == False).all()
    linked = []
    allowed = []
    blocked = []
    for instance in AllowedInstances.query.all():
        allowed.append({"id": instance.id,
                        "domain": instance.domain,
                        "published": utc_z(utcnow(), 'microseconds'),
                        "updated": utc_z(utcnow(), 'microseconds')})
    for instance in BannedInstances.query.all():
        blocked.append({"id": instance.id,
                        "domain": instance.domain,
                        "published": utc_z(utcnow(), 'microseconds'),
                        "updated": utc_z(utcnow(), 'microseconds')})
    for instance in instances:
        instance_data = {"id": instance.id,
                         "domain": instance.domain,
                         "published": utc_z(instance.created_at, 'microseconds'),
                         "updated": utc_z(instance.updated_at, 'microseconds')}
        if instance.software:
            instance_data['software'] = instance.software
        if instance.version:
            instance_data['version'] = instance.version
        if not any(blocked_instance.get('domain') == instance.domain for blocked_instance in blocked):
            linked.append(instance_data)
    v1 = {
        "federated_instances": {
            "linked": linked,
            "allowed": allowed,
            "blocked": blocked
        }
    }
    return v1


@cache.memoize(timeout=3000, make_name=storefront_memo_name)
def cached_modlist_for_community(community_id):
    moderator_ids = db.session.execute(
        text('SELECT user_id FROM "community_member" WHERE community_id = :community_id and (is_moderator = True or is_owner = True)'),
        {'community_id': community_id}).scalars()
    modlist = []
    for m_id in moderator_ids:
        entry = {
            'community': community_view(community=community_id, variant=1, stub=True),
            'moderator': user_view(user=m_id, variant=1, stub=True)
        }
        modlist.append(entry)
    return modlist


def shown_modlist(modlist: list, user_id) -> list:
    """`modlist` (a cached_modlist_for_* answer) as `user_id` may see it: without the entries naming a moderator or
    community hidden here (`hidden_here`: from a logged-out caller by the owner ruling of 2026-10-21, and off its own
    domain from everyone by follow-up F6). The cached list is shared by every caller, so it is narrowed here rather
    than when it is built."""
    hidden_user, hidden_community = (hidden_here_clause(User, user_id is not None),
                                     hidden_here_clause(Community, user_id is not None))
    if not modlist or (hides_nothing(hidden_user) and hides_nothing(hidden_community)):
        return modlist
    hidden = set(db.session.scalars(select(User.id).where(User.id.in_([m['moderator']['id'] for m in modlist]),
                                                          hidden_user)))
    hidden_communities = set(db.session.scalars(
        select(Community.id).where(Community.id.in_([m['community']['id'] for m in modlist]), hidden_community)))
    return [m for m in modlist if m['moderator']['id'] not in hidden and m['community']['id'] not in hidden_communities]


def shown_community_modlist(community_id: int, user_id) -> list:
    """The moderators of `community_id` as `user_id` may see them: none when they are private to this viewer
    (`reads_users.moderators_hidden`), else the cached list narrowed by `shown_modlist`. Asked after the cache, which
    every caller shares."""
    if reads_users.moderators_hidden(community_id, user_id):
        return []
    return shown_modlist(cached_modlist_for_community(community_id), user_id)


def shown_person_modlist(person: User, user_id) -> list:
    """The communities `person` moderates as `user_id` may see them: the cached list narrowed by `shown_modlist`, without
    those `reads_users.moderates_hidden_from` hides from this viewer. Asked after the cache, which every caller
    shares."""
    modlist = shown_modlist(cached_modlist_for_user(person), user_id)
    hidden = reads_users.moderates_hidden_from(person, user_id, [m['community']['id'] for m in modlist])
    return [m for m in modlist if m['community']['id'] not in hidden]


@cache.memoize(timeout=3000, make_name=storefront_memo_name)
def cached_modlist_for_user(user):
    if user is None:
        return []
    community_ids = db.session.execute(
        text('SELECT community_id FROM "community_member" WHERE user_id = :user_id and (is_moderator = True or is_owner = True)'),
        {'user_id': user.id}).scalars()
    modlist = []
    for c_id in community_ids:
        entry = {
            'community': community_view(community=c_id, variant=1, stub=True),
            'moderator': user_view(user=user, variant=1, stub=True)
        }
        modlist.append(entry)
    return modlist


@cache.memoize(timeout=3000)
def users_total(instance_id: int | None = None):
    """The accounts on `instance_id`'s row (the primary domain's when None): what other servers and logged-out callers
    are told, as NodeInfo tells them. A hosted local-only domain's accounts are on its own instance row, so they are
    not counted on another domain's. The row is part of the memo key."""
    return db.session.execute(text(
        'SELECT COUNT(*) as c FROM "user" WHERE ap_id is null AND verified is true AND banned is false AND deleted is false'
        ' AND instance_id = :instance_id'), {'instance_id': instance_id or primary_domain().instance_id}).scalar()


def moderating_communities_view(user):
    moderates = []
    inner_user_view = user_view(user, variant=1, stub=True)
    for community in shown_here(moderating_communities(user.id), True):   # none hidden here (follow-up F6)
        moderates.append({'community': community_view(community, variant=1, stub=True), 'moderator': inner_user_view})
    return moderates


def joined_communities_view(user):
    follows = []
    inner_user_view = user_view(user, variant=1, stub=True)
    for community in shown_here(joined_communities(user.id), True):
        follows.append({'community': community_view(community, variant=1, stub=True), 'follower': inner_user_view})
    return follows


def blocked_people_view(user) -> list[dict]:
    blocked_ids = blocked_users(user.id)
    blocked = []
    for blocked_user in User.query.filter(User.id.in_(blocked_ids)).all():
        blocked.append({'person': user_view(user, variant=1, stub=True), 'target': user_view(blocked_user, variant=1, stub=True)})
    return blocked


def blocked_communities_view(user) -> list[dict]:
    blocked_ids = blocked_communities(user.id)
    blocked = []
    for blocked_comm in Community.query.filter(Community.id.in_(blocked_ids)).all():
        blocked.append({'person': user_view(user, variant=1, stub=True), 'community': community_view(blocked_comm, variant=1, stub=True)})
    return blocked


def blocked_instances_view(user) -> list[dict]:
    blocked_ids = blocked_or_banned_instances(user.id)
    blocked = []
    for blocked_instance in Instance.query.filter(Instance.id.in_(blocked_ids)).all():
        blocked.append({'person': user_view(user, variant=1, stub=True), 'instance': instance_view(blocked_instance, variant=1)})
    return blocked


def registration_view(registration) -> dict:
    if current_app.config['FLAG_THROWAWAY_EMAILS'] and os.path.isfile('app/static/tmp/disposable_domains.txt'):
        with open('app/static/tmp/disposable_domains.txt', 'r', encoding='utf-8') as f:
            disposable_domains = [line.rstrip('\n') for line in f]
    else:
        disposable_domains = []

    v1 = dict()
    v1["answer"] = registration.answer
    v1["applied_at"] = utc_z(registration.created_at, 'microseconds')
    v1["email"] = registration.user.email
    v1["user_id"] = registration.user.id
    v1["user_name"] = registration.user.display_name()
    
    # Always present, null when there is none. The schema declares
    # `ip_address` required AND allow_none, so omitting the key -- which is
    # what this used to do for any account with no recorded address -- failed
    # validation for the WHOLE listing: one such applicant and the admin could
    # not see the registration queue at all, only a 400 naming a field.
    v1["ip_address"] = registration.user.ip_address if registration.user.ip_address else None

    if registration.user.ip_address_country:
        v1["country_code"] = registration.user.ip_address_country
    
    if registration.user.email_domain() in disposable_domains:
        v1["throwaway_email"] = True
    
    if registration.user.referrer:
        v1["referrer"] = registration.user.referrer
    
    if registration.status == 1:
        v1["status"] = "approved"
        if registration.approved_by:
            v1["approved_by"] = user_view(registration.approved_by, variant=1)
        if registration.approved_at:
            v1["approved_at"] = utc_z(registration.approved_at, 'microseconds')
    else:
        v1["status"] = "awaiting review"
    
    return v1


def captcha_view(captcha) -> dict:
    v1 = dict()

    v1["png"] = captcha["image"].split(",")[-1]
    v1["wav"] = captcha["audio"].split(",")[-1]
    v1["uuid"] = captcha["uuid"]

    return v1


def domain_view(domain: Domain | int, variant: int, user_id: int | None = None) -> dict:
    if isinstance(domain, int):
        domain = db.session.get(Domain, domain)
        if domain is None:
            raise NoResultFound
    if user_id:
        user = db.session.get(User, user_id)

    if variant == 1:
        v1 = dict()
        v1["id"] = domain.id
        v1["name"] = domain.name
        v1["post_count"] = domain.post_count
        v1["banned"] = domain.banned

        if domain.post_warning:
            v1["post_warning"] = domain.post_warning

        if user_id:
            v1["blocked"] = domain.blocked_by(user=user)
        else:
            v1["blocked"] = False

        return v1


def filter_view(filter: Filter | int, variant: int) -> dict:
    if isinstance(filter, int):
        filter = db.session.get(Filter, filter)
        if filter is None:
            raise NoResultFound

    if variant == 1:
        v1 = dict()
        v1["id"] = filter.id
        v1["title"] = filter.title
        v1["filter_home"] = filter.filter_home
        v1["filter_posts"] = filter.filter_posts
        v1["filter_replies"] = filter.filter_replies
        v1["expire_after"] = str(filter.expire_after) if filter.expire_after else None
        v1["keywords"] = filter.keywords

        if filter.hide_type == 0:
            v1["hide_type"] = "Transparent"
        else:
            v1["hide_type"] = "Hide"

        return v1
