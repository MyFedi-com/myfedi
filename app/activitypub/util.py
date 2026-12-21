from __future__ import annotations

import base64
import copy
import hashlib
import html
import os
from contextvars import ContextVar
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from io import BytesIO
from json import JSONDecodeError
from random import randint
from typing import Union, Tuple, List
from urllib.parse import urlparse, urlsplit, parse_qs

from bs4 import BeautifulSoup

import pendulum
import boto3
import httpx
import pillow_jxl
import pytesseract
from PIL import Image, ImageOps
from flask import current_app, request, g, url_for, json, abort, jsonify
from flask_babel import _, force_locale, gettext
from furl import furl
from redis.exceptions import LockNotOwnedError
from sqlalchemy import text, Integer, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session as sa_object_session

from app.rfc3339 import utc_z
from app import plugins
from app.extensions import db, cache, celery
from app.atproto import actors as atproto_actors
from app.custom_themes import federated_theme, received_theme
from app.activitypub.signature import signed_get_capped, signed_get_request, send_post_request, default_context, RsaKeys
from app.branding import own_value
from app.constants import *
from app.domain_config import any_domain, effective
from app.local_only import _federating_users, active_day, active_half_year, active_month, active_week, \
    federated_mentions, federating_clause, federating_sql
from app.local_names import local_named
from app.federation_urls import MissingInstanceKey, activity_id, domain_site_name, instance_actor_public_key, \
    instance_actor_signing, is_federating_url, local_object_for_url, object_base, owner_base, owner_domain
from app.storefront import DomainInfo, acting_domain, primary_domain, domain_authority, domain_by_id, domain_base_url, \
    hosted_instance_ids, instance_id_of, is_hosted_uri, link_on, on_domain, registration_mode_on
from app.profiles import received_fields   # modern UI P8
from app.shared.tasks.people import queue_link_check   # modern UI P8
from app.shared.media import queue_video_thumbnail   # spec 2026-12-12
from app.models import User, Post, Community, File, PostReply, Instance, ThreadMute, utcnow, vote_lock, \
    PostVote, PostReplyVote, ActivityPubLog, Notification, Site, CommunityMember, InstanceRole, Report, Conversation, \
    Language, Tag, Poll, PollChoice, CommunityBan, CommunityJoinRequest, NotificationSubscription, \
    Licence, UserExtraField, Feed, FeedMember, FeedItem, CommunityFlair, UserFlair, Topic, Event, InstanceBan, Emoji, \
    UserFollower, PostBoost, QuoteAuthorization, Relay, storable_alt_text, parse_ap_timestamp, parse_ap_published, image_url_from, video_preview, markdown_source, \
    _as_text, _as_int, _as_float, _as_dict, _as_url, property_value_fields, public_key_pem, \
    more_info_link, is_more_info_link, more_info_url_from, \
    language_from_ap, mark_audio_attachment, adjust_domain_post_count, actor_name_from_ap, PostReplyValidationError, post_file, GALLERY_BLOCKED_WEIGHT, \
    Blocklist
from app.utils import mimetype_from_url, strip_quote_fallback, FETCH_MAX_BYTES, get_request, get_request_capped, allowlist_html, get_setting, ap_datetime, markdown_to_html, \
    MEDIA_MAX_SECONDS, PAGE_MAX_BYTES, REMOTE_IMAGE_MAX_BYTES, \
    sanitise_posting_warning, \
    is_image_url, domain_from_url, gibberish, ensure_directory_exists, shorten_string, fixup_url, \
    microblog_content_to_title, is_video_url, \
    notification_subscribers, communities_banned_from, html_to_text, add_to_modlog, joined_communities, \
    moderating_communities, community_membership, get_task_session, is_video_hosting_site, opengraph_parse, \
    mastodon_extra_field_link, \
    blocked_users, piefed_markdown_to_lemmy_markdown, store_files_in_s3, guess_mime_type, get_recipient_language, \
    patch_db_session, to_srgb, communities_banned_from_all_users, blocked_communities, blocked_or_banned_instances, \
    instance_community_ids, banned_instances, communities_run_by_inactive_mods, inspect_image_c2pa, \
    url_is_storable, can_create_post, can_create_post_reply, retrieve_image_hash, hash_matches_blocked_image, \
    is_activitypub_request, instance_allowed, instance_banned, community_moderators, moderating_communities_ids, \
    moderating_communities_ids_all_users, can_downvote, can_upvote, activity_is_type
import app.activitypub.actor as activitypub_actor
import app.discovery.credits as discovery_credits   # the module: app.discovery.credits imports this one
import app.activitypub.serializers.microblog as microblog_serializer   # the module: it imports this one
import app.activitypub.serializers.peertube as peertube_serializer   # likewise
import app.activitypub.serializers.podcast as podcast_serializer   # likewise
import app.activitypub.featured_collections as featured_collections   # likewise
import urllib.parse
from app.permissions import shown_as_admin_ids
from app.utils import recipients_for, emoji_url_filtered, holds_blocked_phrase, link_refused
from app.activitypub.custom_emoji import emoji_tags, remote_emoji, learn_emoji, relayed_fetch_waiting, \
    _learns_for, _relayed_fetch_failed, _relayed_fetch_key, _SHORTCODE_RE
from app.utils import captcha_enabled, feed_open_to, random_chars, site_language_id, is_hex_color, save_image_without_metadata, \
    refuse_over_remote_thumbnail_cap, domain_refused
from app.visibility import OPEN_VISIBILITIES, can_view, is_open, post_served_to_any_peer, post_title_for, \
    post_withheld_from_peers
from app.mentions import stored_mentioned_users
from app.discovery.podcast import ensure_podcast_community, podcast_twin_named_by_other
from app.interop.workarounds import is_castopod_podcast
import app.extensions as app_pkg
from app.models import ProfilePin
from app.profiles import PINS_MAX


def community_members(community_id):
    """How many members the community's followers collection counts. A local-only account is never one: it does not
    exist to other servers."""
    sql = 'SELECT COUNT(*) as c FROM "user" as u '
    sql += 'INNER JOIN community_member cm on u.id = cm.user_id '
    sql += 'WHERE u.banned is false AND u.deleted is false AND cm.is_banned is false and cm.community_id = :community_id'
    sql += f' AND {federating_sql("u")}'
    return db.session.execute(text(sql), {'community_id': community_id}).scalar()


def user_followers_count(user_id: int) -> int:
    """How many accepted followers local user `user_id` has, local and remote (interop C1 item 6).

    A remote follower's row is inward (local_user_id is this user); a local follower's row is the follower's own
    outward follow (remote_user_id is this user). A pending or refused follow, a banned or deleted follower and a
    follower this user has blocked (D182) and a local-only follower do not count."""
    sql = ('SELECT COUNT(*) FROM user_follower uf '
           'JOIN "user" u ON u.id = CASE WHEN uf.is_inward THEN uf.remote_user_id ELSE uf.local_user_id END '
           f'WHERE uf.is_accepted IS TRUE AND u.banned IS FALSE AND u.deleted IS FALSE AND {federating_sql("u")} '
           'AND ((uf.is_inward IS TRUE AND uf.local_user_id = :user_id) '
           'OR (uf.is_inward IS FALSE AND uf.remote_user_id = :user_id)) '
           'AND NOT EXISTS (SELECT 1 FROM user_block ub WHERE ub.blocker_id = :user_id AND ub.blocked_id = u.id)')
    return db.session.execute(text(sql), {'user_id': user_id}).scalar()


def user_following_count(user_id: int) -> int:
    """How many accounts local user `user_id` follows (interop C1 item 6): accepted follows of users, plus
    communities joined -- a join is a Follow of a Group actor, so peers count it too. A followed account that is
    banned or deleted, a membership the user is banned from, a banned community and one deleted on its home server
    (ap_deleted_at, interop C1 item 10) do not count, nor a local-only account or community."""
    sql = ('SELECT (SELECT COUNT(*) FROM user_follower uf JOIN "user" u ON u.id = uf.remote_user_id '
           'WHERE uf.local_user_id = :user_id AND uf.is_inward IS FALSE AND uf.is_accepted IS TRUE '
           f'AND u.banned IS FALSE AND u.deleted IS FALSE AND {federating_sql("u")}) + '
           '(SELECT COUNT(*) FROM community_member cm JOIN community c ON c.id = cm.community_id '
           'WHERE cm.user_id = :user_id AND cm.is_banned IS FALSE AND c.banned IS NOT TRUE '
           f'AND c.ap_deleted_at IS NULL AND {federating_sql("c")})')
    return db.session.execute(text(sql), {'user_id': user_id}).scalar()


def user_liked_count(user: User) -> int:
    """How many Likes local `user` has federated (interop C5, count-only): upvotes whose last federated
    activity send_vote recorded as a Like (`federated_like`), on posts and comments that are not deleted, are open,
    are not local-only and sit outside local-only and private communities. 0 for a user who votes privately (owner
    ruling). send_vote sets federated_like before the outbound guard refuses a vote on local-only content, so the
    local_only stamp is what leaves those out."""
    if user.vote_privately:
        return 0
    posts = (db.session.query(func.count(PostVote.id))
             .join(Post, Post.id == PostVote.post_id)
             .join(Community, Community.id == Post.community_id)
             .filter(PostVote.user_id == user.id, PostVote.federated_like.is_(True), PostVote.effect > 0,
                     Post.deleted.isnot(True), Post.local_only.isnot(True),
                     Post.visibility.in_(OPEN_VISIBILITIES),
                     Community.local_only.isnot(True), Community.private.isnot(True))
             .scalar())
    replies = (db.session.query(func.count(PostReplyVote.id))
               .join(PostReply, PostReply.id == PostReplyVote.post_reply_id)
               .join(Community, Community.id == PostReply.community_id)
               .filter(PostReplyVote.user_id == user.id, PostReplyVote.federated_like.is_(True),
                       PostReplyVote.effect > 0, PostReply.deleted.isnot(True), PostReply.local_only.isnot(True),
                       PostReply.visibility.in_(OPEN_VISIBILITIES),
                       Community.local_only.isnot(True), Community.private.isnot(True))
               .scalar())
    return posts + replies


# The counts below take federated=True where another server reads them (NodeInfo, /api/v1/instance, /api/v3/site):
# local-only accounts, communities and content do not exist to other servers, so they are left out.

def users_total(federated: bool = False, instance_id: int | None = None):
    return db.session.execute(text(
        'SELECT COUNT(*) as c FROM "user" WHERE ap_id is null AND verified is true AND banned is false AND deleted is false'
        + _federating_users(federated, instance_id))).scalar()


def local_posts(federated: bool = False, instance_id: int | None = None):
    """Posts on `instance_id`'s row: a hosted domain's own. Row 1, the primary domain's, when none is named."""
    return db.session.execute(
        text('SELECT COUNT(*) as c FROM "post" WHERE instance_id = :instance_id AND deleted is false'
             + (' AND local_only IS NOT TRUE' if federated else '')),
        {'instance_id': instance_id or primary_domain().instance_id}).scalar()


def local_comments(federated: bool = False, instance_id: int | None = None):
    return db.session.execute(
        text('SELECT COUNT(*) as c FROM "post_reply" WHERE instance_id = :instance_id and deleted is false'
             + (' AND local_only IS NOT TRUE' if federated else '')),
        {'instance_id': instance_id or primary_domain().instance_id}).scalar()


def local_communities(federated: bool = False, instance_id: int | None = None):
    return db.session.execute(text('SELECT COUNT(*) as c FROM "community" WHERE instance_id = :instance_id'
                                   + (f' AND {federating_sql("community")}' if federated else '')),
                              {'instance_id': instance_id or primary_domain().instance_id}).scalar()


def stable_create_token(object_id: str) -> str:
    """15 characters of gibberish()'s alphabet, always the same for `object_id`: the last part of an outbox Create id
    for an object with no stored one (Task 10 review M4)."""
    number = int.from_bytes(hashlib.sha256(f'create {object_id}'.encode()).digest(), 'big')
    token = ''
    for _position in range(15):
        number, digit = divmod(number, len(random_chars))
        token += random_chars[digit]
    return token


def create_activity_of(obj: Post | PostReply, as_object: dict | None = None) -> dict:
    """The Create a post or comment is wrapped in where an outbox lists it: inside the community outbox's Announce
    (post_to_activity) and in its author's outbox (interop C1 item 7). A local object has no stored Create id, so
    one is derived from the object's id, in the shape the community outbox always used: a random one made the same
    item a new activity on every poll, and on the root and ?page=1 (Task 10 review M4). `as_object`: the object as
    the caller already rendered it (a non-public one addressed for its readers), else rendered here."""
    community = obj.community
    if as_object is None:
        as_object = post_to_page(obj) if isinstance(obj, Post) else comment_model_to_json(obj)
    create_id = obj.ap_create_id if obj.ap_create_id else \
        f"{object_base(obj)}/activities/create/{stable_create_token(as_object['id'])}"
    activity = {
        "id": create_id,
        "actor": obj.author.public_url(),
        "to": [
            "https://www.w3.org/ns/activitystreams#Public"
        ],
        "object": as_object,
        "cc": [
            community.public_url()
        ],
        "type": "Create",
        "audience": community.public_url()
    }
    # A followers-only object (its owner's C2S outbox, spec 2026-12-18-c2s-api-design §3) keeps its own addressing:
    # its Create must not name Public when the object does not
    to, cc = ([value] if isinstance(value, str) else list(value or []) for value in (as_object.get('to'),
                                                                                       as_object.get('cc')))
    if (to or cc) and "https://www.w3.org/ns/activitystreams#Public" not in to + cc:
        activity['to'], activity['cc'] = to, cc
    return activity


def post_to_activity(post: Post, community: Community):
    # local PieFed posts do not have a create or announce id
    announce_id = post.ap_announce_id if post.ap_announce_id else activity_id('announce', community)
    activity_data = {
        "actor": community.public_url(),
        "to": [
            "https://www.w3.org/ns/activitystreams#Public"
        ],
        "object": create_activity_of(post),   # its only caller, community_outbox, passes post.community
        "cc": [
            f"{community.public_url()}/followers"
        ],
        "type": "Announce",
        "id": announce_id
    }

    return activity_data


CONTENT_WARNING_MAX_LENGTH = 500


def content_warning_from(obj: dict):
    """The content warning in a peer's object: its `summary`, as plain text, or None.

    Mastodon and Pixelfed put the warning there on a Note. On a Page `summary` is
    a description (PieFed and Lemmy do not send one), so it counts there only
    alongside `sensitive: true`, which is how a warning is flagged outbound.
    """
    summary = obj.get('summary')
    if not isinstance(summary, str):
        return None
    if obj.get('type') != 'Note' and obj.get('sensitive') is not True:
        return None
    return shorten_string(html_to_text(summary).strip(), CONTENT_WARNING_MAX_LENGTH) or None


LANGUAGE_TAG = re.compile(r'[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*')
MAX_LANGUAGE_VARIANTS = 10
MAX_VARIANT_SOURCE = 100_000  # characters of a variant's source HTML (C3 ruling R2)


def primary_subtag(code) -> str | None:
    """`pt-BR` -> `pt`: the lowercase primary subtag of a BCP 47 tag, or None for anything that is not one."""
    if not isinstance(code, str) or not LANGUAGE_TAG.fullmatch(code):
        return None
    return code.split('-')[0].lower()


def _language_map(obj: dict, key: str) -> dict:
    """A peer's `contentMap`/`nameMap`/`summaryMap` as {primary subtag: str}; unusable entries are skipped."""
    value = obj.get(key)
    result = {}
    if isinstance(value, dict):
        for tag, entry in value.items():   # not `text`: that is sqlalchemy's, imported above
            code = primary_subtag(tag)
            if code is not None and isinstance(entry, str):
                result.setdefault(code, entry)
    return result


def language_variants_from(obj: dict, quote_ap_id: str | None = None, titles: bool = True) -> tuple[str | None, dict | None]:
    """C3. The default language code of `obj` and its other languages as {code: {title, body_html, cw}}.

    The default is the `contentMap` key whose text is `content`, else the `language` property's code, else the
    first usable key; (None, None) without a usable `contentMap`. Variant HTML is sanitised and loses the C2 quote
    fallback exactly as `content` does."""
    contents = _language_map(obj, 'contentMap')
    if not contents:
        return None, None
    ap_language = language_from_ap(obj.get('language'))
    default = (next((code for code, text in contents.items() if text == obj.get('content')), None)
               or (primary_subtag(ap_language[0]) if ap_language else None)
               or next(iter(contents)))
    names, summaries = _language_map(obj, 'nameMap'), _language_map(obj, 'summaryMap')
    variants = {}
    # never another server's, and never one the admin's filter excludes (custom_emoji)
    own_emoji = {key: url for key, (_, url) in emoji_tags(obj).items() if not emoji_url_filtered(url)}
    for code, source in contents.items():
        if code == default or len(source) > MAX_VARIANT_SOURCE:
            continue
        if len(variants) == MAX_LANGUAGE_VARIANTS:
            break
        if not (source.startswith('<p>') or source.startswith('<blockquote>')):
            source = '<p>' + source + '</p>'
        body_html = strip_quote_fallback(allowlist_html(source, emoji=own_emoji), quote_ap_id)
        if not html_to_text(body_html).strip():
            continue
        title = html.unescape(names[code].strip()) if titles and names.get(code, '').strip() else None
        cw = content_warning_from({**obj, 'summary': summaries[code]}) if code in summaries else None
        variants[code] = {'title': shorten_string(title, 255) if title else None, 'body_html': body_html, 'cw': cw}
    return default, variants or None


def object_language(obj: dict, map_code: str | None):
    """C3. The Language of an inbound object: its `language` property when no map names another default, else the
    map's default code if this instance knows it. None means "leave it to the caller" (the four sites differ)."""
    ap_language = language_from_ap(obj.get('language'))
    if ap_language is not None and map_code in (None, primary_subtag(ap_language[0])):
        return find_language_or_create(*ap_language)
    if map_code is not None:
        return find_language(map_code)
    return None


MEDIA_OBJECT_TYPES = ('Audio', 'Document', 'Image', 'Video')  # C4: media objects a peer may Create as posts
NEW_CONTENT_TYPES = ('Page', 'Article', 'Link', 'Note', 'Question', 'Event', *MEDIA_OBJECT_TYPES)  # what the inbox and resolve_object file as a post
MEDIA_URL_KIND = {'Image': 'image', 'Audio': 'audio', 'Document': None}  # Video keeps its object id as the url
MAX_MEDIA_URL_ENTRIES = 20  # url or attachment entries read per object: each costs a url_is_storable check
MAX_POST_URL_LENGTH = 2048  # Post.url
MAX_IMAGE_SOURCE_URL_LENGTH = 1024  # File.source_url


def media_url_from(obj: dict, kind: str | None) -> str | None:
    """C4. The media URL of an Image/Audio/Document object: from `url` (a string, a Link dict's `href`, a dict's
    `url`, or a list of those), the first entry whose `mediaType` is `kind/*`; else the first entry without a
    `mediaType` (any entry when `kind` is None). Only http(s) URLs that url_is_storable accepts, and that fit
    their column, count."""
    value = obj.get('url')
    entries = value[:MAX_MEDIA_URL_ENTRIES] if isinstance(value, list) else [value]
    fallback = None
    for entry in entries:
        media_type = None
        if isinstance(entry, dict):
            media_type = entry.get('mediaType') if isinstance(entry.get('mediaType'), str) else None
            entry = entry.get('href') or entry.get('url')
        # Longer than its column is a DataError; tested before url_is_storable, whose IDNA check of the host costs
        # time in proportion to its length.
        if not isinstance(entry, str) or not entry.lower().startswith(('http://', 'https://')) \
                or len(entry) > MAX_POST_URL_LENGTH or (kind == 'image' and len(entry) > MAX_IMAGE_SOURCE_URL_LENGTH) \
                or not url_is_storable(entry):
            continue
        if kind and media_type:
            if media_type.lower().startswith(kind + '/'):
                return entry
            continue  # an entry of another kind, e.g. Funkwhale's text/html page beside the audio
        if fallback is None:
            fallback = entry
    return fallback


def count_collection(collection_id: str, total: int) -> dict:
    """A count-only collection as embedded in an object (interop C5, owner ruling): its id and `totalItems`, no
    items. Mastodon reads the inline `totalItems` of `likes` and `shares` without fetching; the route at `id` serves
    the same dict plus @context."""
    return {'id': collection_id, 'type': 'Collection', 'totalItems': total}


def post_shares_count(post_id: int) -> int:
    """How many boosts (Announces) `post_id` has received, from PostBoost. A local-only account's boost never left
    this server, so it is not counted."""
    return (db.session.query(func.count(PostBoost.id)).join(User, User.id == PostBoost.user_id)
            .filter(PostBoost.post_id == post_id, federating_clause(User)).scalar())


def post_count_collections(post: Post) -> dict:
    """`likes`, `dislikes` and `shares` of local `post`, as post_to_page embeds them and post_count_collection_ap
    serves them. A NULL cached count is 0."""
    base = f"{object_base(post)}/post/{post.id}"
    return {'likes': count_collection(f'{base}/likes', post.up_votes or 0),
            'dislikes': count_collection(f'{base}/dislikes', post.down_votes or 0),
            'shares': count_collection(f'{base}/shares', post_shares_count(post.id))}


def comment_count_collections(reply: PostReply) -> dict:
    """`likes` and `dislikes` of local `reply`. No `shares`: comments have no boost records, and an inline 0 could
    make a peer overwrite its own count with 0."""
    base = f"{object_base(reply)}/comment/{reply.id}"
    return {'likes': count_collection(f'{base}/likes', reply.up_votes or 0),
            'dislikes': count_collection(f'{base}/dislikes', reply.down_votes or 0)}


def mentions_linked(obj) -> str:
    """A post's or comment's body as it is fetched, with the handles of the users it Mentions linked, as a push links
    them (link_mentions). Resolved among stored actors only, as answering a fetch never fetches; a local-only account
    stays plain text (federated_mentions)."""
    return microblog_serializer.link_mentions(obj.body_html, federated_mentions(stored_mentioned_users(obj)))


def post_to_page(post: Post):
    # Spec 2026-10-14 §10 A1: a local microblogs post is a Note, built by the same function send_post pushes with.
    # Mentions are resolved among stored actors only: answering a fetch never fetches.
    if microblog_serializer.uses_microblog_note(post):
        return microblog_serializer.microblog_note(post, stored_mentioned_users(post))
    if peertube_serializer.uses_peertube_video(post):    # spec §10 A15.4: push and fetch share one builder
        return peertube_serializer.peertube_video(post)
    activity_data = {
        "type": "Page",
        "id": post.ap_id,
        "context": f"{object_base(post)}/post/{post.id}/context",
        "attributedTo": post.author.ap_public_url,
        "to": [
            post.community.public_url(),
            "https://www.w3.org/ns/activitystreams#Public"
        ],
        "name": post.title,
        "cc": [],
        "content": mentions_linked(post) or '',
        "mediaType": "text/html",
        "source": {"content": post.body if post.body else '', "mediaType": "text/markdown"},
        "attachment": [],
        "commentsEnabled": post.comments_enabled,
        "sensitive": post.nsfw or post.nsfl,
        "genAI": post.ai_generated,
        "published": ap_datetime(post.posted_at),
        "stickied": post.sticky,
        "audience": post.community.public_url(),
        "tag": post.tags_for_activitypub(),
        "replies": f'{object_base(post)}/post/{post.id}/replies',
        "language": {
            "identifier": post.language_code(),
            "name": post.language_name()
        },
        'interactionPolicy': {
            'canQuote': {
                'automaticApproval': ['https://www.w3.org/ns/activitystreams#Public']
            }
        },
    }
    if post.is_local():
        activity_data.update(post_count_collections(post))
    if post.language_id:
        activity_data['contentMap'] = {post.language_code(): activity_data['content']}
    if post.content_warning:
        activity_data['summary'] = post.content_warning
        activity_data['sensitive'] = True  # a peer takes `summary` as a warning only alongside this
    if post.edited_at is not None:
        activity_data["updated"] = ap_datetime(post.edited_at)
    if podcast_serializer.uses_podcast_episode(post):   # spec §10 A17.2: the Document send_post pushes too
        activity_data["attachment"] = [podcast_serializer.episode_attachment(post)]
    elif (post.type == POST_TYPE_LINK or post.type == POST_TYPE_VIDEO or post.type == POST_TYPE_EVENT) and post.url is not None:
        activity_data["attachment"] = [{"href": post.url, "type": "Link"}]
    if post.image_id is not None:
        activity_data["image"] = {"url": post.image.view_url(base=object_base(post)), "type": "Image"}   # plan C3
        if post.type == POST_TYPE_IMAGE:
            activity_data['attachment'] = [{'type': 'Image', 'url': post.image.source_url, 'name': post.image.alt_text}]
    if post.type == POST_TYPE_GALLERY:
        # every picture, in order, as Documents -- what v1.8.10 reads as a gallery and Pixelfed as an album (R5) --
        # then v1.8.10's Link to the post's page, for a Lemmy reader (spec 2026-11-01 G-4)
        activity_data["attachment"] = microblog_serializer.gallery_documents(post) + [{'href': post.public_url(), 'type': 'Link'}]
    if post.type == POST_TYPE_POLL:
        poll = Poll.query.filter_by(post_id=post.id).first()
        if poll is not None and poll.end_poll is not None:
            activity_data['type'] = 'Question'
            del activity_data['name']
            activity_data['content'] = f"<p>{post.title}</p>{post.body_html if post.body_html else ''}"
            mode = 'oneOf' if poll.mode == 'single' else 'anyOf'
            choices = []
            for choice in PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all():
                choices.append({
                    "type": "Note",
                    "name": choice.choice_text,
                    "replies": {
                        "type": "Collection",
                        "totalItems": choice.num_votes
                    }
                })
            activity_data[mode] = choices
            activity_data['endTime'] = ap_datetime(poll.end_poll)
            activity_data['votersCount'] = poll.total_votes()
    elif post.type == POST_TYPE_EVENT:
        # D1338, the same shape as D1337 one branch up and reachable the same two
        # ways: a post typed EVENT with no `event` row was `AttributeError:
        # 'NoneType' object has no attribute 'start'`, and `Event.start`/`Event.end`
        # are nullable -- `app/shared/post.py` sets `end` only `if 'end' in
        # event_data and event_data['end']` -- so `ap_datetime(None)` was
        # `AttributeError: 'NoneType' object has no attribute 'isoformat'`.
        #
        # An event with no start is not an event this instance can describe, so it
        # goes out as the Page it can. An end time is optional in the document:
        # `new_post` reads it with `.get` (D1339), so a peer running PieFed takes
        # the event without one.
        event = Event.query.filter_by(post_id=post.id).first()
        if event is not None and event.start is not None:
            activity_data['type'] = 'Event'
            activity_data['startTime'] = ap_datetime(event.start)
            if event.end is not None:
                activity_data['endTime'] = ap_datetime(event.end)
            # D306 (owner ruling): a property the event does not have is left out, not sent as a null
            optional = {'timezone': event.timezone,
                        'maximumAttendeeCapacity': event.max_attendees,
                        'participantCount': event.participant_count,
                        'onlineLink': event.online_link,
                        'joinMode': event.join_mode,
                        'externalParticipationUrl': event.external_participation_url,
                        'anonymousParticipation': event.anonymous_participation,
                        'isOnline': event.online,
                        'buyTicketsLink': event.buy_tickets_link,
                        'feeCurrency': event.event_fee_currency,
                        'feeAmount': event.event_fee_amount,
                        'location': event.location}
            activity_data.update({key: value for key, value in optional.items() if value is not None})
            if event.more_info_url:  # R223
                activity_data['attachment'].append(more_info_link(event.more_info_url))

    if post.indexable:
        activity_data['searchableBy'] = 'https://www.w3.org/ns/activitystreams#Public'
    return activity_data


def post_replies_for_ap(post_id: int) -> List[dict]:
    replies = PostReply.query.filter_by(post_id=post_id, deleted=False).filter(PostReply.visibility.in_(OPEN_VISIBILITIES),
                                                                              PostReply.local_only.isnot(True)) \
        .order_by(PostReply.posted_at).limit(2000)
    return [comment_model_to_json(reply) for reply in replies]


def comment_model_to_json(reply: PostReply) -> dict:
    reply_data = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            "https://w3id.org/security/v1",
        ],
        "type": "Note",
        "id": reply.ap_id,
        "context": f"{object_base(reply.post)}/post/{reply.post.id}/context",
        "attributedTo": reply.author.public_url(),
        "inReplyTo": reply.in_reply_to(),
        "to": [
            "https://www.w3.org/ns/activitystreams#Public",
            reply.to()
        ],
        "cc": [
            reply.community.public_url(),
            reply.author.followers_url()
        ],
        'content': mentions_linked(reply),
        'mediaType': 'text/html',
        'source': {'content': reply.body, 'mediaType': 'text/markdown'},
        'published': ap_datetime(reply.created_at),
        'distinguished': reply.distinguished,
        'audience': reply.community.public_url(),
        'language': {
            'identifier': reply.language_code(),
            'name': reply.language_name()
        },
        'flair': reply.author.community_flair(reply.community_id),
        'repliesEnabled': reply.replies_enabled,
        'answer': reply.answer,
        'interactionPolicy': {
            'canQuote': {
                'automaticApproval': ['https://www.w3.org/ns/activitystreams#Public']
            }
        },
        'tag': reply.tags_for_activitypub()
    }
    if reply.is_local():
        reply_data.update(comment_count_collections(reply))
    if reply.content_warning:
        reply_data['summary'] = reply.content_warning
        reply_data['sensitive'] = True
    if reply.edited_at:
        reply_data['updated'] = ap_datetime(reply.edited_at)
    if reply.deleted:
        if reply.deleted_by == reply.user_id:
            reply_data['content'] = '<p>Deleted by author</p>'
            reply_data['source']['content'] = 'Deleted by author'
        else:
            reply_data['content'] = '<p>Deleted by moderator</p>'
            reply_data['source']['content'] = 'Deleted by moderator'
    return reply_data


def banned_user_agents():
    return []  # todo: finish this function


def find_actor_or_create(actor: str, create_if_not_found=True, community_only=False, feed_only=False,
                         allow_banned=False, retry=False) -> Union[User, Community, Feed, None]:
    """Find an actor by URL or webfinger, optionally creating it if not found.

    retry lets a failed fetch sleep and try again. Only housekeeping Celery tasks
    pass it: the inbox and web requests must not sleep (D775).

    Consider using find_actor_or_create_cached() for better performance
    """
    if isinstance(actor, dict):
        actor = actor['id']

    actor_url = actor.strip()
    if not activitypub_actor.validate_remote_actor(actor_url, allow_banned=allow_banned):
        return None

    # Find the actor
    actor_obj = activitypub_actor.find_actor_by_url(actor_url, community_only, feed_only, allow_banned=allow_banned)

    if actor_obj is False:  # banned or deleted actor was found
        return None

    if actor_obj:
        # Schedule a refresh if needed
        activitypub_actor.schedule_actor_refresh(actor_obj)
        return actor_obj
    elif create_if_not_found:
        # Create the actor from remote data
        return activitypub_actor.create_actor_from_remote(actor_url, community_only, feed_only, retry=retry)
    else:
        return None


@cache.memoize(timeout=600)  # 10 minutes
def _find_actor_id_cached(actor_url: str, community_only: bool, feed_only: bool) -> Union[Tuple[int, str], None]:
    """Cache only the actor ID and type, not the full SQLAlchemy model (cache.memoize cannot do DB models).
    Returns a tuple of (id, class_name) or None if not found, to avoid Redis serialization issues with SQLAlchemy models.
    """
    actor_obj = find_actor_or_create(actor_url, create_if_not_found=False, community_only=community_only, feed_only=feed_only)
    if actor_obj:
        return (actor_obj.id, actor_obj.__class__.__name__)
    return None


def find_actor_or_create_cached(actor: str, create_if_not_found=True, community_only=False, feed_only=False) -> Union[User, Community, Feed, None]:
    """Cached wrapper for find_actor_or_create().

    This function provides significantly better performance (~24x faster) by caching
    the actor ID in Redis and then fetching the model from the database using model.get().

    Args:
        actor: Actor URL or dict with 'id' key
        create_if_not_found: If True, create the actor if not found (default: True)
        community_only: Only return Community actors
        feed_only: Only return Feed actors

    Returns:
        The actor model (User, Community, or Feed) or None if not found
    """

    if isinstance(actor, dict):
        actor = actor['id']

    actor_url = actor.strip()
    if not activitypub_actor.validate_remote_actor(actor_url):
        return None

    # Try to get cached ID and type
    result = _find_actor_id_cached(actor_url, community_only, feed_only)

    if result:
        actor_id, actor_type = result
        # Fetch fresh model from database using primary key lookup (very fast)
        actor_obj = None
        if actor_type == 'User':
            actor_obj = db.session.get(User, actor_id)
        elif actor_type == 'Community':
            actor_obj = db.session.get(Community, actor_id)
        elif actor_type == 'Feed':
            actor_obj = db.session.get(Feed, actor_id)
        elif actor_type == 'Blocklist':
            actor_obj = db.session.get(Blocklist, actor_id)

        # The cache holds only the id, so an actor banned or deleted since it was cached must be refused here, with
        # the same checks the uncached path applies: find_local_user for local users, validate_remote_actor otherwise
        if actor_obj:
            if actor_obj.is_local():
                if isinstance(actor_obj, User) and actor_obj.banned:
                    return None
            elif not activitypub_actor.validate_remote_actor(actor_url, actor_obj):
                return None

            # Schedule a refresh if needed
            activitypub_actor.schedule_actor_refresh(actor_obj)
            return actor_obj

    # Not in cache - fall back to the original function
    actor_obj = find_actor_or_create(actor_url, create_if_not_found=create_if_not_found, community_only=community_only, feed_only=feed_only)
    # Cache the actor for next time
    if actor_obj:
        cache.set(f"_find_actor_id_cached({actor_url},{community_only},{feed_only})",
                 (actor_obj.id, actor_obj.__class__.__name__), timeout=600)
    return actor_obj


def find_language(code: str) -> Language | None:
    existing_language = Language.query.filter(Language.code == code).first()
    if existing_language:
        return existing_language
    else:
        return None


def find_language_or_create(code: str, name: str, session=None) -> Language:
    if session:
        existing_language: Language = session.query(Language).filter(Language.code == code).first()
    else:
        existing_language = Language.query.filter(Language.code == code).first()
    if existing_language:
        return existing_language
    else:
        new_language = Language(code=code, name=name)
        if session:
            session.add(new_language)
        else:
            db.session.add(new_language)
        return new_language


def find_licence_or_create(name: str) -> Licence:
    existing_licence = Licence.query.filter(Licence.name == name.strip()).first()
    if existing_licence:
        return existing_licence
    else:
        new_licence = Licence(name=name.strip())
        db.session.add(new_licence)
        return new_licence


def find_hashtag_or_create(hashtag: str) -> Tag:
    if hashtag is None or hashtag == '':
        return None

    hashtag = hashtag.strip()
    if hashtag[0] == '#':
        hashtag = hashtag[1:]

    existing_tag = db.session.query(Tag).filter(Tag.name == hashtag.lower()).first()
    if existing_tag:
        return existing_tag
    else:
        new_tag = Tag(name=hashtag.lower(), display_as=hashtag, post_count=1)
        db.session.add(new_tag)
        return new_tag


def find_flair_or_create(flair: dict, community_id: int, session=None) -> CommunityFlair | None:
    if session is None:
        session = db.session
    if 'id' in flair:
        existing_flair = session.query(CommunityFlair).filter(CommunityFlair.ap_id == flair['id']).first()
    else:
        existing_flair = None

    if existing_flair is None:
        if 'preferredUsername' in flair:
            lookup_name = flair['preferredUsername'].strip()
        elif 'display_name' in flair:
            lookup_name = flair['display_name'].strip()
        else:
            lookup_name = None
        if lookup_name is not None:
            existing_flair = session.query(CommunityFlair).filter(CommunityFlair.flair == lookup_name,
                                                                  CommunityFlair.community_id == community_id).first()
            if existing_flair is None:
                # Under autoflush=False a row an earlier call created in this session
                # is still pending and invisible to the query above, so one peer list
                # naming a flair twice created it twice (D27). Search the pending rows too.
                existing_flair = next((pending for pending in session.new
                                       if isinstance(pending, CommunityFlair)
                                       and pending.community_id == community_id
                                       and pending.flair == lookup_name), None)

    if existing_flair:
        # Update flair properties
        # A colour that is missing or not #hex leaves the stored one alone (remote_flair_color).
        text_color = remote_flair_color(flair, 'text_color', 'textColor')
        if text_color is not None:
            existing_flair.text_color = text_color

        background_color = remote_flair_color(flair, 'background_color', 'backgroundColor')
        if background_color is not None:
            existing_flair.background_color = background_color
        
        if "blur_images" in flair:
            existing_flair.blur_images = flair['blur_images'] if 'blur_images' in flair else False
        elif "blurImages" in flair:
            existing_flair.blur_images = flair["blurImages"]
        
        if "display_name" in flair:
            existing_flair.flair = flair["display_name"].strip()
        elif "preferredUsername" in flair:
            existing_flair.flair = flair['preferredUsername'].strip()

        if not existing_flair.ap_id:
            if 'id' in flair and flair['id']:
                existing_flair.ap_id = flair['id']
            elif existing_flair.id is not None:  # a pending row has no id to derive from yet
                # The peer named no ap_id for this entry: either the key is absent
                # (legacy 'lemmy:tagsForPosts' entries never carry one) or it is empty.
                # Skip the peer's id the way every other optional key here is skipped,
                # and derive a local one instead. Reading flair['id'] unconditionally
                # used to raise KeyError out of refresh_community_profile_task AFTER
                # that task had committed the community's refreshed profile.
                current_app.logger.info(
                    f"find_flair_or_create: skipping the ap_id backfill for flair "
                    f"{existing_flair.flair!r} on community {community_id} -- the peer's "
                    f"entry supplies no usable 'id'; deriving a local ap_id instead")
                existing_flair.ap_id = existing_flair.get_ap_id()

        return existing_flair
    else:
        flair_text = ''
        blur_images = False
        # A colour that is missing or not #hex starts as '' (remote_flair_color).
        text_color = remote_flair_color(flair, 'text_color', 'textColor') or ''
        background_color = remote_flair_color(flair, 'background_color', 'backgroundColor') or ''

        if "blur_images" in flair:
            blur_images = flair['blur_images'] if 'blur_images' in flair else False
        elif "blurImages" in flair:
            blur_images = flair["blurImages"]

        if "display_name" in flair:
            flair_text = flair["display_name"]
        elif "preferredUsername" in flair:
            flair_text = flair['preferredUsername']
        
        new_ap_id = flair["id"] if "id" in flair else None

        if flair_text:
            new_flair = CommunityFlair(flair=flair_text.strip(), community_id=community_id,
                                       text_color=text_color, background_color=background_color,
                                       blur_images=blur_images,
                                       ap_id=new_ap_id)
            session.add(new_flair)
            return new_flair
        else:
            return None


def remote_flair_color(flair, snake_key: str, camel_key: str) -> str | None:
    """The colour a peer's flair entry gives under snake_key, else under camel_key, when it is a #hex colour
    (app.utils.is_hex_color, the rule the API holds a local flair colour to); None when it gives none or gives
    anything else, which the caller treats alike.

    The colour is written into the style attribute of every page showing the flair. Jinja escapes it for HTML but
    not for CSS, so a peer's 'red; background-image: url(...)' used to become CSS of its choosing on this
    instance's pages."""
    if not isinstance(flair, dict):
        return None
    value = flair[snake_key] if snake_key in flair else flair.get(camel_key)
    return value if is_hex_color(value) else None


def find_flair(flair: str, community_id: int, session=None) -> CommunityFlair | None:
    if session is None:
        session = db.session
    return session.query(CommunityFlair).\
        filter(CommunityFlair.flair == flair, CommunityFlair.community_id == community_id).first()


def update_community_flair_from_tags(community: Community, flair_tags: list, session=None):
    """Update community flair from activity_json tags, preserving existing post associations."""
    if session is None:
        session = db.session
    
    # Track which flair should be kept
    updated_flair = []
    processed_ap_ids = set()
    processed_names = set()
    
    # Update existing flair or create new ones
    for flair in flair_tags:
        updated_flair_obj = find_flair_or_create(flair, community.id, session)
        if updated_flair_obj is None:
            return
        updated_flair.append(updated_flair_obj)
        
        # Track which flair should be kept.
        if updated_flair_obj.ap_id:
            processed_ap_ids.add(updated_flair_obj.ap_id)
        if updated_flair_obj.flair:
            processed_names.add(updated_flair_obj.flair)
    
    # Remove flair that's no longer in the activity_json (check processed_ap_ids and processed_names)
    remove_outdated_community_flair(community, processed_ap_ids, processed_names, session)


def remove_outdated_community_flair(community: Community, keep_ap_ids: set, keep_names: set, session=None):
    """Remove community flair that's no longer present in the remote activity."""
    if session is None:
        session = db.session
    
    flair_to_remove = []
    for existing_flair in community.flair:
        should_remove = False
        if existing_flair.ap_id and existing_flair.ap_id not in keep_ap_ids:
            should_remove = True
        elif not existing_flair.ap_id and existing_flair.flair not in keep_names:
            should_remove = True
        
        if should_remove:
            flair_to_remove.append(existing_flair)
    
    # Remove outdated flair
    for flair in flair_to_remove:
        community.flair.remove(flair)
        session.delete(flair)


# How long an inbound activity id is remembered so a redelivery is not processed twice (S2.4)
ACTIVITY_DEDUPE_SECONDS = 86400


def activity_dedupe_key(activity_id, actor_url) -> str:
    """The Redis key remembering an inbound activity. Namespaced so a sender-chosen id can never name another
    mechanism's key, and scoped to the actor's host so one host cannot claim another host's id."""
    return f'ap-dedupe:{host_of(actor_url) if isinstance(actor_url, str) else ""}:{activity_id}'


def claim_activity(activity_id, actor_url) -> bool:
    """True when this is the first verified delivery of the activity; False when it was already claimed.

    Called only after the signature has verified. set(nx=True) is also the gate for two deliveries verified at once."""
    return bool(app_pkg.redis_client.set(activity_dedupe_key(activity_id, actor_url), 1,
                                         ex=ACTIVITY_DEDUPE_SECONDS, nx=True))


def release_activity(activity_id, actor_url) -> None:
    """Forget a claim whose activity was never handed on for processing (R-DEDUPEUNDO): the request failed, the
    sender will retry the same id, and that retry must be processed rather than dropped as already seen."""
    app_pkg.redis_client.delete(activity_dedupe_key(activity_id, actor_url))


def activity_accepted_key(activity_id, actor_url) -> str:
    """The Redis key recording that PieFed took an inbound Follow or vote: scoped like the dedupe key."""
    return 'ap-accepted:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


# R-UNDORELEASE: the types an Undo arm undoes, so only an activity of that type has its claim released
FOLLOW_TYPES = ('Follow',)
VOTE_TYPES = ('Like', 'Dislike', 'EmojiReact')
# A verified duplicate of one of these is parked (_park_duplicate) for the Undo it may have overtaken
DEFERRABLE_TYPES = FOLLOW_TYPES + VOTE_TYPES
DEFERRED_MAX_BYTES = 8 * 1024   # a Follow or vote is a few hundred bytes: anything larger is not parked
# What the inbox's signature checks read, kept with a parked body so the re-run verifies it as it was sent
DEFERRED_HEADERS = ('Host', 'Date', 'Digest', 'Content-Digest', 'Signature', 'Signature-Input', 'Content-Type')
# How long a verified duplicate Follow or vote is parked for the Undo it may have overtaken (R-UNDORELEASE). PeerTube
# sends the two at once: in the interop harness the parked Follow and its Undo landed 2 to 6 ms apart (log rows
# 37/38, 58/59). A minute leaves room for a busy sender's queue, and keeps a parked copy from waiting for a later Undo.
DEFERRED_SECONDS = 60
# At most this many parked requests per sending host within DEFERRED_SECONDS (security review, 2026-10-16)
DEFERRED_PER_HOST = 50
# The signed time (signature.signed_at), in epoch seconds, of the delivery process_inbox_request is handling, when it
# was HTTP-signed with its actor's own key (not bounced, not LD-only, not relayed); None otherwise. An Undo's is what
# a request parked for the activity it undoes must be at least as late as (parked_request, review ruling 2026-10-16).
current_signed_at: ContextVar = ContextVar('current_signed_at', default=None)
# Set in the environ of a parked request's re-run (rerun_parked_request): it has no sender address of its own (M6)
PARKED_RERUN_ENVIRON = 'piefed.parked_rerun'


def deferred_count_key(actor_url) -> str:
    """The Redis counter of requests the actor's host has parked in the current window."""
    return f'ap-deferred-count:{host_of(actor_url) if isinstance(actor_url, str) else ""}'


def deferred_key(activity_id, actor_url) -> str:
    """The Redis key holding a parked request: a verified Follow or vote dropped as a duplicate. PeerTube sends an
    Undo and the activity re-using the undone id at once, so the new one can land while the old claim stands."""
    return 'ap-deferred:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def undo_of_key(activity_id, actor_url) -> str:
    """The Redis key naming the Undo whose acceptance released this activity's claim: `<undo id>|<actor>`."""
    return 'ap-undo-of:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def activity_undoable_key(activity_id, actor_url) -> str:
    """The Redis key holding what an accepted Follow, vote or boost named (remember_undoable): scoped like the
    dedupe key, so one host can never name another host's activity."""
    return 'ap-undoable:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def remember_undoable(activity: dict) -> None:
    """Remember what a top-level Follow, vote or boost PieFed took named, so that an Undo naming it only by its id can
    be resolved (resolve_undone, audit F3). AS2 lets an Undo's `object` be the URI of the activity undone rather than
    the activity itself, and AP §6.10/§7.12 define Undo over a previous activity in either form; votes carry no
    activity id in the database, so the record is kept in Redis for ACTIVITY_DEDUPE_SECONDS, the window this inbox
    already remembers an inbound activity id for. Kept: the id, type, actor, the object's id and an EmojiReact's
    content -- what the Undo arm reads. Only an id on its own actor's host is kept: the key is scoped to that host."""
    actor = _id_of(activity.get('actor'))
    activity_id = activity.get('id')
    object_id = _id_of(activity.get('object'))
    if not actor or not isinstance(activity_id, str) or not object_id or not host_of(actor) or \
            host_of(activity_id) != host_of(actor) or not isinstance(activity.get('type'), str):
        return
    record = {'id': activity_id, 'type': activity['type'], 'actor': actor, 'object': object_id}
    if isinstance(activity.get('content'), str):
        record['content'] = activity['content']
    app_pkg.redis_client.set(activity_undoable_key(activity_id, actor), json.dumps(record), ex=ACTIVITY_DEDUPE_SECONDS)


def resolve_undone(object_id, actor) -> dict | None:
    """The activity an Undo names only by its id: the record remember_undoable kept of an activity with that id sent by
    `actor` (the Undo's own actor), or None when there is none -- unknown, expired, or another actor's. The record is
    consumed, so one acceptance is undone by id once; the delete decides between two Undos that read it at once."""
    if not isinstance(object_id, str) or not object_id or not isinstance(actor, str) or not actor:
        return None
    key = activity_undoable_key(object_id, actor)
    raw = app_pkg.redis_client.get(key)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    # checked before the delete, so another actor on the same host cannot consume this actor's record
    if not isinstance(record, dict) or record.get('actor') != actor or record.get('id') != object_id or \
            app_pkg.redis_client.delete(key) != 1:
        return None
    return record


def mark_accepted(activity: dict, announced: bool) -> None:
    """Remember, for ACTIVITY_DEDUPE_SECONDS, that the top-level `activity` (a Follow or a vote) made a membership,
    follower or vote here: `<type>|<actor>`. Only such an id can later have its claim released by an Undo
    (R-UNDORELEASE); the AP log cannot be the record, LOG_ACTIVITYPUB_TO_DB may be off. One inside an Announce is not
    marked, as an announced Undo releases nothing."""
    actor = activity.get('actor')
    if announced or not isinstance(actor, str):
        return
    app_pkg.redis_client.set(activity_accepted_key(activity['id'], actor), f"{activity['type']}|{actor}",
                             ex=ACTIVITY_DEDUPE_SECONDS)
    remember_undoable(activity)   # audit F3: an Undo may name it by its id alone
    # R-UNDORELEASE, repeated cycles: PeerTube reuses the Undo's id as well (`<id>/undo`). This activity was undone
    # before and now really took effect again, so the Undo that undid it is released too: the next one is processed.
    recorded = app_pkg.redis_client.get(undo_of_key(activity['id'], actor))
    # the delete decides (review M1): of two acceptances that both read the record, only one acts on it
    if recorded is None or app_pkg.redis_client.delete(undo_of_key(activity['id'], actor)) != 1:
        return
    undo_id, _, undo_actor = recorded.rpartition('|')
    if undo_actor == actor:
        release_activity(undo_id, actor)


def release_undone_activity(undo: dict, announced: bool, types: tuple) -> dict | None:
    """Forget the claim of the activity an accepted Undo took back (R-UNDORELEASE, spec §6.4, amendment A14), so a
    later activity reusing its id is processed: PeerTube re-sends a Follow with the same id after an unsubscribe, and
    a Like after an Undo(Like) with the same id.

    Called only once the Undo's handler really undid something. Released only when the Undo is the verified
    top-level activity (not `announced`: one inside an Announce was verified as the announcer's), the undone
    activity is embedded with a string id other than the Undo's own, its actor is the Undo's actor, its id lives on
    that actor's host -- the claim being scoped to the host, no other host's id is ever touched -- and its type is
    one of `types`, those the handler undid. The id must also be one PieFed accepted as that type from that actor
    (mark_accepted): otherwise an Undo could name the id of any earlier activity of its actor, a Create say, and
    reopen it to replay. The marker is consumed, so one acceptance allows one release. The Undo is recorded against
    the activity (undo_of_key), so the activity's next acceptance releases the Undo's claim in turn.

    Returns the request parked for the released activity (parked_request), for the caller to run again."""
    actor = undo['actor']
    undone = undo['object']
    if announced or not isinstance(actor, str) or not isinstance(undone, dict):
        return
    undone_id = undone.get('id')
    if not isinstance(undone_id, str) or undone_id == undo.get('id') or undone.get('actor') != actor or \
            host_of(undone_id) != host_of(actor) or undone.get('type') not in types:
        return
    marker = activity_accepted_key(undone_id, actor)
    # the delete decides (review M1): of two Undos that both read the marker, only one releases
    if app_pkg.redis_client.get(marker) != f"{undone['type']}|{actor}" or app_pkg.redis_client.delete(marker) != 1:
        return
    release_activity(undone_id, actor)
    app_pkg.redis_client.set(undo_of_key(undone_id, actor), f"{undo['id']}|{actor}", ex=ACTIVITY_DEDUPE_SECONDS)
    return parked_request(undone_id, actor, types, current_signed_at.get())


def parked_request(activity_id, actor, types: tuple, undo_signed_at: int | None) -> dict | None:
    """Take the request parked under `activity_id` (deferred_key), if any: {'path', 'headers', 'body', 'signed_at'},
    the body base64. It is returned only when it is that activity, of one of `types`, from `actor`, and was signed no
    earlier than the Undo (`undo_signed_at`); otherwise it is discarded. The caller runs it through the inbox again,
    signature check included.

    The signed times tell the two apart (review ruling 2026-10-16): in PeerTube's race the new activity is signed
    after its Undo and only lands first, while a sender's retry of the old one was signed before the Undo it would
    otherwise reverse. Either time missing: discarded."""
    key = deferred_key(activity_id, actor)
    raw = app_pkg.redis_client.get(key)
    if raw is None or app_pkg.redis_client.delete(key) != 1:   # the delete decides who runs it (review M1)
        return None
    parked = json.loads(raw)
    body = json.loads(base64.b64decode(parked['body']))
    if body.get('id') != activity_id or body.get('actor') != actor or body.get('type') not in types or \
            parked.get('signed_at') is None or undo_signed_at is None or parked['signed_at'] < undo_signed_at:
        return None
    return parked


def served_by_us(url: str, file) -> bool:
    """Whether `url` is an image this instance serves itself: any URL on our own host, or one of the URLs `file`
    (the image a community holds now, or None) renders as.

    Final review I2. Lemmy echoes a community's whole Group document in every Update{Group}, our own icon and
    banner URLs included. Compared only with `source_url` -- None for an upload -- they read as new images, and a
    remote moderator's edit of a LOCAL community deleted its uploads and fetched the URL of the file just deleted.
    For a local community such a URL is no change."""
    if is_federating_url(url):   # any federating domain of ours serves its own communities' images (plan C3)
        return True
    return file is not None and url in (file.source_url, file.view_url(canonical=True), file.medium_url(canonical=True),
                                        file.thumbnail_url(canonical=True))


def community_actor_data(community: Community) -> dict:
    """The ActivityPub actor document of LOCAL `community`, as community_profile serves it and as its re-announce of
    a moderator's Group Update carries it (final review M1)."""
    base = owner_base(community)   # its home domain's, never the primary domain's for a sister domain's community
    actor = community.ap_profile_id.rsplit('/', 1)[-1]   # the canonical name community_profile looked it up by
    actor_data = {"@context": default_context(),
                  "type": "Group",
                  "id": f"{base}/c/{actor}",
                  "name": community.title,
                  "postingWarning": community.posting_warning,
                  "sensitive": True if community.nsfw or community.nsfl else False,
                  "preferredUsername": actor,
                  "inbox": f"{base}/c/{actor}/inbox",
                  "outbox": f"{base}/c/{actor}/outbox",
                  "followers": f"{base}/c/{actor}/followers",
                  "following": f"{base}/c/{actor}/following",
                  "moderators": f"{base}/c/{actor}/moderators",
                  "featured": f"{base}/c/{actor}/featured",
                  "attributedTo": f"{base}/c/{actor}/moderators",
                  "postingRestrictedToMods": community.restricted_to_mods or community.local_only,
                  "questionAnswer": community.question_answer,
                  "defaultPostType": community.default_post_type,
                  "newModsWanted": community.new_mods_wanted,
                  "privateMods": community.private_mods,
                  "genAI": community.ai_generated,
                  "url": f"{base}/c/{actor}",
                  "publicKey": {
                      "id": f"{base}/c/{actor}#main-key",
                      "owner": f"{base}/c/{actor}",
                      "publicKeyPem": community.public_key
                  },
                  "endpoints": {
                      "sharedInbox": f"{base}/inbox"
                  },
                  "published": ap_datetime(community.created_at),
                  "updated": ap_datetime(community.last_active),
                  "lemmy:tagsForPosts": community.flair_for_ap(version=1),
                  "tag": community.flair_for_ap(version=2),
                  "postUrlType": community.post_url_type if community.post_url_type else "friendly",
                  "defaultHashtag": community.default_hashtag,
                  "contentRetention": community.content_retention,   # days a peer keeps its posts, -1 for ever
                  }
    if community.kind == COMMUNITY_KIND_VIDEO_CHANNEL and community.user_id:
        # PeerTube subscribes only to a Group naming its owner Person, the channel's account (spec 2026-10-14 §6.2)
        owner = db.session.get(User, community.user_id)   # user_id is a foreign key: the row exists
        actor_data['attributedTo'] = [{'type': 'Person', 'id': owner.public_url()}]
    if community.description_html:
        actor_data["summary"] = community.description_html
        actor_data['source'] = {'content': community.description, 'mediaType': 'text/markdown'}
    if federated_theme(community.theme):
        actor_data["theme"] = federated_theme(community.theme)   # a custom theme as its base theme (custom themes §3.9)
    if community.icon_id is not None:
        icon_image = community.icon_image()
        if icon_image.startswith('http'):
            actor_data["icon"] = {
                "type": "Image",
                "url": community.icon_image()
            }
        else:
            actor_data["icon"] = {
                "type": "Image",
                "url": f"{base}{community.icon_image()}"
            }
    if community.image_id is not None:
        header_image = community.header_image()
        if header_image.startswith('http'):
            actor_data["image"] = {
                "type": "Image",
                "url": community.header_image()
            }
        else:
            actor_data["image"] = {
                "type": "Image",
                "url": f"{base}{community.header_image()}"
            }
    actor_data['language'] = []
    for language in community.languages:
        actor_data['language'].append({'identifier': language.code, 'name': language.name})
    return actor_data


def host_of(url_string: str) -> str:
    """The lowercased host of a URL, or '' when it has none.

    RFC 3986 section 3.2: the authority may carry userinfo and a port, neither
    of which identifies the host. urlparse's `hostname` strips both and
    lowercases what is left; `netloc` does not, which is the defect this
    closes at every call site.

    Every string reaching this function is chosen by a remote peer, and
    urlparse raises ValueError on a netloc it refuses -- an unbalanced IPv6
    bracket, two '::' runs, a host failing its NFKC confusability check. We
    degrade to '' rather than propagate, matching extract_domain_and_actor.

    '' rather than None is deliberate, but it does not by itself stop two
    failed parses comparing equal -- '' == '' just as None == None. The
    return value only makes the obligation checkable; discharging it is the
    caller's job, and each caller does so differently:

    - ensure_domains_match refuses an empty side explicitly, because both of
      its operands are peer-supplied and either can fail to parse.
    - verify_object_from_source returns early when the object URI has no
      host, which leaves that operand provably non-empty at both later
      comparisons, so an empty other side can only compare unequal.
    - actor_json_to_model's server gate discharges it directly, since
      2026-08-29: it refuses an id with no host rather than comparing it.
      It used to rely instead on `server` being derived locally and
      non-empty at every call site, and that reliance was misplaced --
      create_actor_from_remote takes `server` from extract_domain_and_actor,
      which returns ('', '') on exactly the ValueError this function
      swallows, so an unparseable id compared equal to an unparseable server
      and the gate accepted. Registered as D32 and fixed there; the caller
      obligation is no longer load-bearing for that gate.
    - find_cross_host_actors, in app/cli.py, discharges it by DIRECTION
      rather than by a check: only one of its two operands comes from here,
      and the other is the row's own ap_domain, lowercased. An ap_profile_id
      this function refuses becomes '' and so compares UNEQUAL to any
      non-empty ap_domain -- the row is reported, which is the wanted
      outcome. The pair goes unreported only when ap_domain is empty too,
      and then the audit under-reports rather than over-reports. For a
      read-only report that is the safe direction: the failure mode is a
      missed row, never a truthful peer named as a suspect.
    """
    try:
        return urlparse(url_string).hostname or ''
    except ValueError:
        return ''


def authority_of(url_string: str) -> str:
    """host_of's twin that keeps the port: the lowercased `host[:port]` of a URL, userinfo dropped, or '' when it has
    no host or urlparse refuses it (a port out of range included). An IP-literal host (IPv6 or IPvFuture) is
    bracketed again.

    A server reached on a port other than the default is a different server, and a handle names it with the port
    (`name@host:port`): ap_domain, find_instance_id and extract_domain_and_actor all keep it. host_of's host-only
    answer is right for comparing who owns an id (D21/D32), not for asking a server or naming it."""
    try:
        parsed = urlparse(url_string)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ''
    if not host:
        return ''
    if '[' in parsed.netloc.rpartition('@')[2]:   # urlparse's own test; IPvFuture has no ':' to tell it by
        host = f'[{host}]'
    return f'{host}:{port}' if port is not None else host


def comparable_authority(url_string: str) -> str:
    """The authority of a URL as an origin compares it (RFC 6454): authority_of's `host[:port]` with the scheme's
    default port dropped, so `https://h:443` is `https://h`, while `h:8443` stays another server, and an
    internationalised host in its A-label form (RFC 5891), so `bücher.example` and `xn--bcher-kva.example` are one
    host. '' as authority_of's. The scheme itself is not compared, as host_of never compared it."""
    authority = authority_of(url_string)
    if not authority:
        return ''
    host, port = authority, None
    if not authority.endswith(']') and ':' in authority:
        host, _, port = authority.rpartition(':')
    if port is not None and (urlparse(url_string).scheme.lower(), port) in (('https', '443'), ('http', '80')):
        port = None
    try:
        host = host.encode('idna').decode('ascii')
    except UnicodeError:   # a label the IDNA codec refuses (too long, empty) stays as the peer wrote it
        pass
    return f'{host}:{port}' if port is not None else host


def shared_inbox_of(actor_json: dict) -> str | None:
    """The actor's shared inbox, or None when `endpoints` does not carry a usable one.

    The spec lets `endpoints` omit sharedInbox or be a URI string naming a document to fetch. Neither is an
    error: the caller falls back to the actor's own inbox. A string `endpoints` is fetched only on the actor's own
    host, and its sharedInbox is used only on that host too (interop C1 item 4). An inline sharedInbox is held to
    the same host: a peer cannot have us deliver an actor's mail to a host the actor does not speak for (owner
    ruling, 2026-10-11). The actor's host is the host of its `id`; an id with no host matches nothing."""
    actor_host = _actor_host(actor_json.get('id'))
    shared_inbox = _declared_shared_inbox(actor_json, actor_host)
    return shared_inbox if actor_host and shared_inbox is not None and inbox_trusted(shared_inbox, actor_host) else None


def _actor_host(actor_id) -> str:
    return host_of(actor_id) if isinstance(actor_id, str) else ''


# Hosted-blog platforms keep their users' inboxes on the platform's host, not the blog's (owner ruling 2026-10-19).
# The admin edits the list in Federation settings; this is the list before they do.
HOSTED_INBOX_HOSTS_DEFAULT = 'public-api.wordpress.com\nmicro.blog'


def hosted_inbox_hosts() -> frozenset[str]:
    """The hosts whose inboxes are trusted for an actor on any host: one per line in the hosted_inbox_hosts
    setting, each normalised as host_of reads a host (a pasted URL is reduced to its host)."""
    # One argument, so the admin save's delete_memoized(stored_setting, 'hosted_inbox_hosts') names this cache key
    setting = get_setting('hosted_inbox_hosts')
    lines = (HOSTED_INBOX_HOSTS_DEFAULT if setting is None else setting).split('\n')
    hosts = (host_of(line.strip() if '//' in line else f'//{line.strip()}') for line in lines if line.strip())
    return frozenset(host for host in hosts if host)


def inbox_trusted(url: str, actor_host: str) -> bool:
    """True when the inbox `url` may carry mail for an actor on `actor_host`: it is on that host (owner ruling
    2026-10-11), or, for an actor that has a host, on a listed hosting platform (owner ruling 2026-10-19)."""
    url_host = host_of(url)
    return url_host == actor_host or (bool(actor_host) and url_host in hosted_inbox_hosts())


def _declared_shared_inbox(actor_json: dict, actor_host: str) -> str | None:
    """The sharedInbox `endpoints` names, inline or in the endpoints document, before its host is checked."""
    endpoints = actor_json.get('endpoints')
    if isinstance(endpoints, str):
        return _shared_inbox_from_endpoints_document(endpoints, actor_host)
    if not isinstance(endpoints, dict):
        return None
    return _usable_shared_inbox(endpoints)


def _usable_shared_inbox(endpoints: dict) -> str | None:
    shared_inbox = endpoints.get('sharedInbox')
    return shared_inbox if isinstance(shared_inbox, str) and shared_inbox else None


def _shared_inbox_from_endpoints_document(endpoints_url: str, actor_host: str) -> str | None:
    """The sharedInbox of the endpoints document at `endpoints_url`, fetched once with fetch_object_capped (capped,
    no retry, no sleep). The URL must be on the actor's own host, so a peer cannot make us fetch from a host it
    does not speak for; the callers hold the sharedInbox it names to that host too. An actor with no host matches
    nothing, rather than '' matching ''.

    Worst case, accepted (C1 residual R1 item 5): a same-host endpoints URL that answers slowly costs one unsigned
    fetch and, on a 401, up to two signed ones, each with a 15 s deadline -- about 45 s inline on the inbox path."""
    if not actor_host or host_of(endpoints_url) != actor_host:
        return None
    document, _reason = fetch_object_capped(endpoints_url)
    if document is None:
        return None
    return _usable_shared_inbox(document)


def off_host_inbox(actor_json: dict) -> str | None:
    """The actor's `inbox` when it is a non-empty string on a host other than that of the actor's `id`, else None.
    actor_json_to_model refuses such an actor (owner ruling, 2026-10-11): it has no inbox this instance may use."""
    inbox = actor_json.get('inbox')
    if isinstance(inbox, str) and inbox and not inbox_trusted(inbox, _actor_host(actor_json.get('id'))):
        return inbox
    return None


# The width of ap_inbox_url on User, Community and Feed. A longer URL from a peer is not stored: it would be a
# DataError at commit, which aborts the refresh task and leaves the actor unrefreshable (the D1372 family).
INBOX_URL_MAX = 255


def delivery_inbox_of(actor_json: dict, actor_id: str) -> str | None:
    """The inbox to deliver to, as a refresh stores it: the shared inbox when `endpoints` carries a usable one, else
    the actor's own `inbox`. Each must be a non-empty string that fits the column. None when neither is usable, and
    the refresh then keeps the inbox it already holds (interop C1 item 2).

    Both are trusted only on the host of `actor_id`, the STORED actor's ap_profile_id, never the document's own
    `id`. A document naming either on another host keeps the stored inbox, and that is logged (owner ruling,
    2026-10-11): falling back from an off-host sharedInbox to the inbox would still let the peer change where the
    actor's mail goes."""
    actor_host = _actor_host(actor_id)
    if not actor_host:   # an id with no host matches nothing, rather than '' matching ''
        return None
    shared_inbox = _declared_shared_inbox(actor_json, actor_host)
    inbox = actor_json.get('inbox')
    off_host = [url for url in (shared_inbox, inbox)
                if isinstance(url, str) and url and not inbox_trusted(url, actor_host)]
    if off_host:
        current_app.logger.warning(f'Refresh of {actor_id} kept the stored inbox: {off_host} '
                                   f'is not on the actor\'s own host')
        return None
    for candidate in (shared_inbox, inbox):
        if isinstance(candidate, str) and candidate and len(candidate) <= INBOX_URL_MAX:
            return candidate
    return None


def own_inbox_of(actor_json: dict) -> str | None:
    """The actor's own `inbox`, where the Accept or Reject of its Follow goes (spec 2026-10-14 §10 A12): a non-empty
    string that fits the column, else None. Its host is not checked here: actor_json_to_model refuses an actor whose
    inbox is on another host (off_host_inbox), and a refresh stores it only when delivery_inbox_of found no inbox
    off the actor's host."""
    inbox = actor_json.get('inbox')
    return inbox if isinstance(inbox, str) and inbox and len(inbox) <= INBOX_URL_MAX else None


def follow_answer_inbox(follower: User) -> str:
    """Where the Accept or Reject of `follower`'s Follow goes: their own inbox (spec 2026-10-14 §10 A12).

    A remote follower stored before ap_own_inbox_url existed has none yet. Their actor document is fetched once,
    here and synchronously, so that the first answer after the upgrade reaches it: PeerTube ignores one at its
    shared inbox and the follow would stay pending. The document must name the follower and pass delivery_inbox_of's
    own-host rule. If the fetch or a check fails, the answer goes to the shared inbox, as it did before."""
    if follower.ap_own_inbox_url is None and not follower.is_local():
        document = remote_object_to_json(follower.ap_public_url, retry_delay=0)   # a request path: no sleep (D775)
        if isinstance(document, dict) and names_actor(document.get('id'), follower) \
                and delivery_inbox_of(document, follower.ap_profile_id):
            own_inbox = own_inbox_of(document)
            if own_inbox:
                follower.ap_own_inbox_url = own_inbox
                session = sa_object_session(follower) or db.session
                session.commit()
    return follower.follow_answer_inbox()


def names_actor(candidate, actor) -> bool:
    """Whether `candidate`, an id taken from a peer's document, names `actor`.

    Compared the way actor ids are stored and looked up everywhere else (actor_json_to_model stores
    `id.lower()`, find_actor_by_url strips and lowercases): stripped and lowercased, against the lowercased
    `ap_profile_id`. A missing actor, a non-string or an actor with no `ap_profile_id` names nothing
    (interop C1 item 2)."""
    if actor is None or not isinstance(candidate, str) or not actor.ap_profile_id:
        return False
    return candidate.strip().lower() == actor.ap_profile_id.lower()


# Every `type` the inbox dispatches on (process_inbox_request in routes.py and the handlers it calls), so an
# array-valued type resolves to the one this instance acts on rather than to an extension alias listed first.
DISPATCHED_AP_TYPES = frozenset({
    'Accept', 'Add', 'Announce', 'Block', 'ChooseAnswer', 'Create', 'Delete', 'Dislike', 'EmojiReact', 'Flag',
    'Follow', 'Like', 'Lock', 'Move', 'PollVote', 'QuoteRequest', 'Reject', 'Remove', 'Undo', 'Update',
    'Application', 'Article', 'Audio', 'ChatMessage', 'Document', 'Event', 'Feed', 'Group', 'Image', 'Link', 'Note',
    'OrderedCollection', 'Page', 'Person', 'Podcast', 'Question', 'Service', 'Tombstone', 'Video',
})

NO_STRING_TYPE_MESSAGE = 'Activity type has no single string value'


def _single_type(value):
    """`value` unchanged unless it is an array. For an array: its one type the inbox dispatches on, else its first
    string, else None. None too when it names more than one dispatched type: picking one would let a peer that picks
    another act on a type this instance never checked."""
    if not isinstance(value, list):
        return value
    strings = [entry for entry in value if isinstance(entry, str)]
    dispatched = {entry for entry in strings if entry in DISPATCHED_AP_TYPES}
    if len(dispatched) > 1:
        return None
    return (([entry for entry in strings if entry in dispatched]) or strings or [None])[0]


def _type_holders(activity: dict) -> list:
    """The dicts whose `type` the dispatcher reads: the activity, its object, and an Announce's announced object."""
    holders = [activity]
    obj = activity.get('object')
    if isinstance(obj, dict):
        holders.append(obj)
        if _single_type(activity.get('type')) == 'Announce' and isinstance(obj.get('object'), dict):
            holders.append(obj['object'])
    return holders


def normalise_activity_types(activity: dict) -> dict | None:
    """The activity with each array-valued `type` the dispatcher reads reduced to one string (interop C1 item 8).

    JSON-LD lets `type` be an array; the dispatcher compares it as a string. Returns `activity` itself when no type
    it covers is an array, else a deep copy with each array replaced by `_single_type`'s choice, so the original --
    what is stored, logged and LD-verified -- is never changed. Returns None when an array holds no string or names more than one dispatched type,
    and for a document that is not an object at all."""
    if not isinstance(activity, dict):
        return None
    if not any(isinstance(holder.get('type'), list) for holder in _type_holders(activity)):
        return activity
    normalised = copy.deepcopy(activity)
    for holder in _type_holders(normalised):
        if isinstance(holder.get('type'), list):
            single = _single_type(holder['type'])
            if single is None:
                return None
            holder['type'] = single
    return normalised


def on_owner_host(entry, owner_url: str) -> bool:
    """Whether a collection entry (a URL, or an object carrying one as 'id') is on the collection owner's host.

    Refresh tasks create unseen actors only for entries that pass this, so a peer's collection cannot make us fetch
    actors from other hosts. An owner whose host does not parse matches nothing, rather than '' matching ''."""
    entry_id = entry.get('id') if isinstance(entry, dict) else entry
    owner_host = host_of(owner_url)
    return bool(owner_host) and isinstance(entry_id, str) and host_of(entry_id) == owner_host


def extract_domain_and_actor(url_string: str):
    # Parse the URL
    if url_string.endswith('/'):  # WordPress
        url_string = url_string[:-1]
    try:
        parsed_url = urlparse(url_string)
    except ValueError:
        # The actor id is chosen by the REMOTE peer (validate_remote_actor on
        # the inbound federation path), so a broken or hostile one can send a
        # netloc urlparse refuses: an unbalanced IPv6 bracket, an address with
        # two '::' runs, or a host that fails its NFKC confusability check.
        # ('', '') is what urlparse already yields for a string with no
        # authority and no path, so nothing new is invented; every caller
        # degrades to "actor not found" from there.
        return '', ''

    # Extract the server domain name
    server_domain = parsed_url.netloc

    # Extract the part of the string after the last '/' character
    actor = parsed_url.path.split('/')[-1]

    return server_domain, actor


# The refresh tasks act on at most this many entries of a peer's collection, since the peer chooses its length (D225)
REFRESH_COLLECTION_LIMIT = 50


def refresh_person_pins(user, featured_url: str, session) -> None:
    """A remote person's pinned posts, from their actor's `featured` collection (modern UI P4, MU19): at most PINS_MAX
    of the posts this site already holds that are theirs, in their order. Nothing is fetched for a post we lack. The
    collection must be on the person's own host; an answer of any other shape changes nothing, and a failure never
    stops the refresh."""
    try:
        if urlparse(featured_url).hostname != urlparse(user.ap_profile_id or '').hostname:
            return
    except ValueError:   # a netloc urlparse refuses
        return
    try:
        answer = get_request(featured_url, headers={'Accept': AP_FETCH_ACCEPT})
        if answer.status_code != 200:
            return
        collection = answer.json()
        answer.close()
    except Exception:
        current_app.logger.info('featured of %s not read', user.id)
        return
    if not isinstance(collection, dict) or collection.get('type') not in ('OrderedCollection', 'Collection'):
        return
    items = collection.get('orderedItems', collection.get('items'))
    if not isinstance(items, list):
        return
    posts = []
    for item in items[:REFRESH_COLLECTION_LIMIT]:
        ap_id = item if isinstance(item, str) else item.get('id') if isinstance(item, dict) else None
        post = Post.get_by_ap_id(ap_id) if isinstance(ap_id, str) else None
        if post is not None and post.user_id == user.id and post not in posts:
            posts.append(post)
        if len(posts) == PINS_MAX:
            break
    session.query(ProfilePin).filter_by(user_id=user.id).delete()
    for position, post in enumerate(posts):
        session.add(ProfilePin(user_id=user.id, post_id=post.id, position=position))


def _signed_after_401(url: str, response):
    """`response` to a plain fetch of `url`, or, when it is a 401 (the peer serves actors only to a signed fetch:
    authorized-fetch mode, and Mastodon 5's default), the same fetch signed by our instance actor. None when the
    signed fetch fails: the refresh is best-effort and runs again on its next schedule."""
    if response.status_code != 401:
        return response
    response.close()
    try:
        private_key, key_id = instance_actor_signing(acting_domain())
        return signed_get_request(url, private_key, key_id)
    except Exception:  # not bare: a worker shutdown must propagate (D220)
        return None


def refresh_user_profile(user_id, activity_json=None):
    # several activities from one actor, processed at once, start one refresh; an Update that brings the actor with it
    # is never dropped, since the refresh under way may have read the old one
    if activity_json is None and not app_pkg.redis_client.set(f'refreshing_user_{user_id}', 1, ex=300, nx=True):
        return
    if current_app.debug:
        refresh_user_profile_task(user_id, activity_json)
    else:
        refresh_user_profile_task.apply_async(args=(user_id, activity_json), countdown=randint(1, 10))


@celery.task
def refresh_user_profile_task(user_id, activity_json=None):
    session = get_task_session()
    try:
        with patch_db_session(session):
            user: User = session.get(User, user_id)
            if user is not None and atproto_actors.is_atproto(user):   # read from its PDS, never over ActivityPub
                atproto_actors.refresh_task(user_id)
                return
            if user and user.instance_id and user.instance.online():
                if not activity_json:
                    try:
                        actor_data = get_request(user.ap_public_url, headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                    except httpx.HTTPError:  # get_request has already retried once (D224)
                        return
                    except Exception:  # not bare: a worker shutdown must propagate (D220)
                        try:
                            private_key, key_id = instance_actor_signing(acting_domain())
                            actor_data = signed_get_request(user.ap_public_url, private_key, key_id)
                        except Exception:
                            return
                    actor_data = _signed_after_401(user.ap_public_url, actor_data)
                    if actor_data is None:
                        return
                    if actor_data.status_code == 200:
                        try:
                            activity_json = actor_data.json()
                            actor_data.close()
                        except JSONDecodeError:
                            user.instance.failures += 1
                            session.commit()
                            return

                if activity_json:
                    # update indexible state on their posts, if necessary
                    new_indexable = activity_json['indexable'] if 'indexable' in activity_json else True
                    if new_indexable != user.indexable:
                        session.execute(text('UPDATE "post" set indexable = :indexable WHERE user_id = :user_id'),
                                        {'user_id': user.id,
                                         'indexable': new_indexable})

                    # fix ap_id for WordPress actors
                    if user.ap_id.startswith('@'):
                        server, address = extract_domain_and_actor(user.ap_profile_id)
                        user.ap_id = f"{address.lower()}@{server.lower()}"

                    # D1372. `activity_json['preferredUsername'].strip()`. Absent
                    # was KeyError and a non-string was AttributeError, and this
                    # task re-raises, so an actor whose document carried
                    # `preferredUsername: null` could never be refreshed again --
                    # their avatar, bio, indexable flag and rotated key all stopped
                    # being picked up. A peer that stops publishing a usable name
                    # has not renamed itself to nothing, so the name this instance
                    # already holds stays (public_key_pem's reasoning, D1354).
                    refreshed_name = actor_name_from_ap(activity_json)
                    if refreshed_name:
                        user.user_name = refreshed_name
                    if 'name' in activity_json:
                        user.title = actor_name_from_ap(activity_json, 'name',
                                                        limit=256) or ''
                    # the emoji of the name and bio (custom_emoji): learned whether or not there is a bio
                    emoji = remote_emoji(activity_json, user.instance_id)
                    if 'summary' in activity_json:
                        # D1355. `summary` is whatever the peer sent: a number, a
                        # list or an object was `AttributeError: ... has no
                        # attribute 'startswith'` out of this task, and the actor
                        # was then unrefreshable.
                        about_html = _as_text(activity_json['summary'])
                        if about_html is not None and not about_html.startswith('<'):  # PeerTube
                            about_html = '<p>' + about_html + '</p>'
                        user.about_html = allowlist_html(about_html, emoji=emoji)
                    else:
                        user.about_html = ''
                    source_markdown = markdown_source(activity_json)  # D1346
                    if source_markdown is not None:
                        user.about = source_markdown
                        user.about_html = markdown_to_html(user.about, emoji=emoji)  # prefer Markdown if provided, overwrite version obtained from HTML
                    else:
                        user.about = html_to_text(user.about_html)
                    if 'attachment' in activity_json:
                        # D1354. One reading of these entries, which skips an entry
                        # it cannot use rather than raising out of this task and
                        # leaving the actor unrefreshable.
                        # in the order sent (P4); an unchanged field keeps its check, a new link is checked (P8)
                        if received_fields(user, property_value_fields(activity_json['attachment'])):
                            queue_link_check(user)
                    if isinstance(activity_json.get('featured'), str):   # modern UI P4: their pinned posts (MU19)
                        refresh_person_pins(user, activity_json['featured'], session)
                    if 'type' in activity_json:
                        user.bot = is_bot_actor(activity_json)
                    if 'reposter' in activity_json:
                        user.reposter = activity_json['reposter']
                    user.ap_fetched_at = utcnow()
                    # D1354. A document with no readable `publicKey` leaves the
                    # key this instance already holds: an actor that stops
                    # publishing one has not rotated to nothing, and storing the
                    # string 'None' -- which is what `{'publicKeyPem': None}` used
                    # to do -- breaks every signature check against them.
                    refreshed_pem = public_key_pem(activity_json)
                    if refreshed_pem:
                        user.public_key = refreshed_pem
                    refreshed_inbox = delivery_inbox_of(activity_json, user.ap_profile_id)   # interop C1 item 2: absent or off-host keeps the old one
                    if refreshed_inbox:
                        user.ap_inbox_url = refreshed_inbox
                        if refreshed_inbox != own_inbox_of(activity_json):   # its shared inbox, so its instance's (P1)
                            learn_shared_inbox(user.instance_id, refreshed_inbox)
                        # an actor stored before ap_own_inbox_url existed gets it here, on its next refresh (A12)
                        user.ap_own_inbox_url = own_inbox_of(activity_json) or user.ap_own_inbox_url
                    user.accept_private_messages = activity_json['acceptPrivateMessages'] if 'acceptPrivateMessages' in activity_json else 3
                    user.indexable = new_indexable

                    if user.title and user.title.strip().lower() == '[deleted]':
                        user.title = ''

                    avatar_changed = cover_changed = False
                    if 'icon' in activity_json and activity_json['icon'] is not None:
                        icon_entry = image_url_from(activity_json['icon'], prefer_last=True)
                        if icon_entry:
                            if user.avatar_id and icon_entry != user.avatar.source_url:
                                user.avatar.delete_from_disk()
                            if not user.avatar_id or (user.avatar_id and icon_entry != user.avatar.source_url):
                                avatar = File(source_url=icon_entry)
                                user.avatar = avatar
                                session.add(avatar)
                                avatar_changed = True
                    if 'image' in activity_json and activity_json['image'] is not None:
                        cover_entry = image_url_from(activity_json['image'])
                        if cover_entry:
                            if user.cover_id and cover_entry != user.cover.source_url:
                                user.cover.delete_from_disk()
                            if not user.cover_id or (user.cover_id and cover_entry != user.cover.source_url):
                                cover = File(source_url=cover_entry)
                                user.cover = cover
                                session.add(cover)
                                cover_changed = True

                    session.commit()
                    featured_collections.read_remote_collections(user, activity_json)   # R7, bounded, never raises
                    if is_castopod_podcast(activity_json, user.instance):
                        ensure_podcast_community(user, activity_json)  # D24: a podcast known from before G1/D24
                    if user.avatar_id and avatar_changed and get_setting('cache_remote_images_locally', True):
                        make_image_sizes(user.avatar_id, 40, 250, 'users')
                    if user.cover_id and cover_changed and get_setting('cache_remote_images_locally', True):
                        make_image_sizes(user.cover_id, 700, 1600, 'users')
                        cache.delete_memoized(User.cover_image, user)
    except Exception:
        session.rollback()
        raise
    finally:
        app_pkg.redis_client.delete(f'refreshing_user_{user_id}')
        session.close()


def posting_warning_from_ap(activity_json):
    """The posting warning a peer publishes, sanitised, or None.

    D1377. `activity_json['postingWarning']` went into `Community.posting_warning`
    verbatim at both the refresh and the creation site, and
    `app/templates/post/post.html:91` renders it

        {{ post.community.posting_warning|safe }}

    on every post page in that community. `|safe` is deliberate -- a local
    moderator may format the warning -- but it means a REMOTE community's warning
    was peer-supplied HTML rendered unescaped. Measured: a Group document
    publishing `<img src=x onerror=alert(1)><script>alert(2)</script>` had exactly
    that stored, from both the refresh and the creation path.

    `allowlist_html` is what every other peer-sourced HTML field in this module
    goes through, so the affordance survives and the script does not. The value is
    also typed and bounded: `{}` was `ProgrammingError: can't adapt type 'dict'`
    and a 700-character warning was `DataError` on a String(512), either of which
    aborts the refresh task and leaves the community unrefreshable for ever
    (D1372's family). Sanitised before the final cut, and cut again after, because
    escaping can lengthen the string; a tag the cut splits is dropped by the
    browser, and nothing that survives the allowlist can execute.
    """
    warning = _as_text(activity_json.get('postingWarning'), 512)
    if warning is None:
        return None
    return sanitise_posting_warning(warning) or None


def refresh_community_profile(community_id, activity_json=None):
    # as refresh_user_profile: one refresh at a time, and an Update that brings the community with it is never dropped
    if activity_json is None and not app_pkg.redis_client.set(f'refreshing_community_{community_id}', 1, ex=300, nx=True):
        return
    if current_app.debug:
        refresh_community_profile_task(community_id, activity_json)
    else:
        refresh_community_profile_task.apply_async(args=(community_id, activity_json), countdown=randint(1, 10))


@celery.task
def refresh_community_profile_task(community_id, activity_json=None):
    session = get_task_session()
    try:
        with patch_db_session(session):
            community: Community = session.get(Community, community_id)
            # final review M3: a gone Group answers 410, and a pushed document from it is ignored upstream anyway
            if community and community.instance_id and community.instance.online() and not community.is_gone():
                if not activity_json:
                    try:
                        actor_data = get_request(community.ap_public_url, headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                    except httpx.HTTPError:  # get_request has already retried once (D224)
                        return
                    except Exception:  # a peer that requires signed fetches, as for users (D221)
                        try:
                            private_key, key_id = instance_actor_signing(acting_domain())
                            actor_data = signed_get_request(community.ap_public_url, private_key, key_id)
                        except Exception:
                            return
                    actor_data = _signed_after_401(community.ap_public_url, actor_data)
                    if actor_data is None:
                        return
                    if actor_data.status_code == 200:
                        try:
                            activity_json = actor_data.json()
                        except JSONDecodeError:
                            community.instance.failures += 1
                            session.commit()
                            return
                        actor_data.close()

                if activity_json:
                    # A LOCAL community's document is pushed by one of its moderators (a remote moderator's Group
                    # Update) or fetched from ourselves. Either way it may change only how the community is presented:
                    # title, description, icon, banner, nsfw, nsfl, languages and posting restriction. Its key, inbox,
                    # ids and collection URLs are this instance's; a pushed key would let the sender sign as the community
                    remote = not community.is_local()
                    if 'attributedTo' in activity_json and isinstance(activity_json['attributedTo'], str):  # lemmy and mbin
                        mods_url = activity_json['attributedTo']
                    elif _id_of(activity_json.get('moderators')):  # kbin
                        mods_url = _id_of(activity_json['moderators'])   # a URI or an embedded collection (AS2 §4.1)
                    else:
                        mods_url = None

                    community.nsfw = activity_json['sensitive'] if 'sensitive' in activity_json else False
                    if 'nsfl' in activity_json and activity_json['nsfl']:
                        community.nsfl = activity_json['nsfl']
                    if not remote:   # R203: its domain's switch wins, as on the local edit path (app/shared/community.py)
                        own = effective(domain_by_id(community.site_domain_id))
                        community.nsfw = bool(community.nsfw) and own['enable_nsfw'] is not False
                        community.nsfl = bool(community.nsfl) and own['enable_nsfl'] is not False
                    # D1374. `activity_json['name'].strip()`. Absent was KeyError,
                    # a non-string was AttributeError and a value wider than
                    # String(256) was DataError -- and this task re-raises after
                    # rolling back, so any of them left the community stale for
                    # ever: its name, icon, description, moderator list AND key all
                    # stopped being picked up. D1372's finding at the two refresh
                    # sites it did not reach. A peer that stops publishing a usable
                    # display name has not renamed itself to nothing, so the title
                    # this instance holds stays.
                    refreshed_title = actor_name_from_ap(activity_json, 'name', limit=256)
                    if refreshed_title:
                        community.title = refreshed_title
                    community.restricted_to_mods = activity_json['postingRestrictedToMods'] if 'postingRestrictedToMods' in activity_json else False
                    if remote:
                        community.posting_warning = posting_warning_from_ap(activity_json)  # D1377
                        community.new_mods_wanted = activity_json['newModsWanted'] if 'newModsWanted' in activity_json else False
                        community.private_mods = activity_json['privateMods'] if 'privateMods' in activity_json else False
                        community.question_answer = activity_json['questionAnswer'] if 'questionAnswer' in activity_json else False
                        # D1374. The guard read `'default_post_type'` and the value
                        # read `'defaultPostType'`: two different keys, so the guard
                        # could never be true for the key being fetched. This instance
                        # PUBLISHES `defaultPostType` (app/activitypub/routes.py:546),
                        # so between two PieFed instances the guard was always false and
                        # every refresh silently reset a remote community's setting to
                        # 'link' -- while a peer sending only the snake_case spelling
                        # was `KeyError: 'defaultPostType'` and aborted the task.
                        # `_as_text` carries the String(15) width with it; the
                        # else-'link' arm is unchanged, and matches the five settings
                        # around it that also take their default on a refresh.
                        community.default_post_type = _as_text(
                            activity_json.get('defaultPostType'), 15) or 'link'
                        community.default_hashtag = activity_json['defaultHashtag'] if 'defaultHashtag' in activity_json else ''
                        community.ap_moderators_url = mods_url
                        if 'followers' in activity_json:
                            community.ap_followers_url = activity_json['followers']
                        if 'featured' in activity_json:
                            community.ap_featured_url = activity_json['featured']
                        # Upstream's contentRetention (days a peer keeps a community's posts, -1 for ever). Only a whole
                        # number of days in [1, 36500] or -1 is stored: anything else is a DataError at commit, or an
                        # OverflowError where the retention task subtracts it from today.
                        retention = _as_int(activity_json.get('contentRetention'), None)
                        if retention is not None and (retention == -1 or 1 <= retention <= 36500):
                            community.content_retention = retention
                        community.ap_fetched_at = utcnow()
                        # D1355, D1354's twin: a community that cannot be refreshed keeps
                        # its stale name, icon, description, moderator list AND key.
                        refreshed_pem = public_key_pem(activity_json)
                        if refreshed_pem:
                            community.public_key = refreshed_pem
                        refreshed_inbox = delivery_inbox_of(activity_json, community.ap_profile_id)   # interop C1 item 2: absent or off-host keeps the old one
                        if refreshed_inbox:
                            community.ap_inbox_url = refreshed_inbox
                            if refreshed_inbox != own_inbox_of(activity_json):   # its shared inbox, so its instance's (P1)
                                learn_shared_inbox(community.instance_id, refreshed_inbox)

                        if 'postUrlType' in activity_json and activity_json['postUrlType']:
                            community.post_url_type = activity_json['postUrlType']

                    # D1355. Either key is whatever the peer sent, and a value that
                    # is not a string was `AttributeError: ... has no attribute
                    # 'startswith'` below -- out of this task, leaving the profile
                    # stale for ever. The first READABLE of the two is used, so an
                    # unusable `summary` falls back to `content` rather than
                    # shadowing it.
                    description_html = _as_text(activity_json.get('summary')) or \
                        _as_text(activity_json.get('content')) or ''

                    if description_html is not None and description_html != '':
                        if not description_html.startswith('<'):  # PeerTube
                            description_html = '<p>' + description_html + '</p>'
                        community.description_html = allowlist_html(description_html)
                        source_markdown = markdown_source(activity_json)  # D1346
                        if source_markdown is not None:
                            community.description = source_markdown
                            community.description_html = markdown_to_html(community.description)          # prefer Markdown if provided, overwrite version obtained from HTML
                        else:
                            community.description = html_to_text(community.description_html)
                   
                    if remote and received_theme(activity_json.get('theme')):
                        community.theme = received_theme(activity_json.get('theme'))   # shipped names only (§3.9)
                    icon_changed = cover_changed = False
                    pending_uploads = []
                    if 'icon' in activity_json:
                        icon_entry = image_url_from(activity_json['icon'], prefer_last=True)
                        if icon_entry and (remote or not served_by_us(icon_entry, community.icon)):
                            if not remote and community.icon_id and not community.icon.source_url:
                                # Residual R3 item 1: our own upload is replaced too, but only once the new image is
                                # fetched (replace_local_upload). An echo of our own URL never reaches here
                                pending_uploads.append(('icon', icon_entry))
                            else:
                                if community.icon_id and icon_entry != community.icon.source_url:
                                    community.icon.delete_from_disk()
                                if not community.icon_id or (community.icon_id and icon_entry != community.icon.source_url):
                                    icon = File(source_url=icon_entry)
                                    community.icon = icon
                                    session.add(icon)
                                    icon_changed = True
                    if 'image' in activity_json:
                        image_entry = image_url_from(activity_json['image'])
                        if image_entry and (remote or not served_by_us(image_entry, community.image)):
                            if not remote and community.image_id and not community.image.source_url:
                                # Residual R3 item 1: our own upload is replaced too, but only once the new image is
                                # fetched (replace_local_upload). An echo of our own URL never reaches here
                                pending_uploads.append(('image', image_entry))
                            else:
                                if community.image_id and image_entry != community.image.source_url:
                                    community.image.delete_from_disk()
                                if not community.image_id or (community.image_id and image_entry != community.image.source_url):
                                    image = File(source_url=image_entry)
                                    community.image = image
                                    session.add(image)
                                    cover_changed = True
                    if 'language' in activity_json and isinstance(activity_json['language'], list) and not community.ignore_remote_language:
                        for ap_language in activity_json['language']:
                            # D1355. An entry this instance cannot read is skipped
                            # rather than losing the whole refresh.
                            language = language_from_ap(ap_language)
                            if language is None:
                                continue
                            new_language = find_language_or_create(*language, session)
                            if new_language not in community.languages:
                                community.languages.append(new_language)
                    if remote and 'genAI' in activity_json and not community.ignore_remote_gen_ai:
                        community.ai_generated = activity_json['genAI']
                    instance = session.get(Instance, community.instance_id)
                    if instance and instance.software == 'peertube':
                        community.restricted_to_mods = True
                    session.commit()

                    if remote and 'lemmy:tagsForPosts' in activity_json and isinstance(activity_json['lemmy:tagsForPosts'], list) and "tag" not in activity_json:
                        if len(community.flair) == 0:  # for now, all we do is populate community flair if there is not yet any. simpler.
                            for flair in activity_json['lemmy:tagsForPosts']:
                                if not isinstance(flair, dict) or 'display_name' not in flair:
                                    # An entry that is not an object, or an object with no
                                    # 'display_name', has nothing to name the flair by: reading
                                    # flair['display_name'] used to raise TypeError and KeyError
                                    # respectively, AFTER the session.commit() above had written
                                    # the community's refreshed profile. This function's
                                    # `except Exception: session.rollback(); raise` cannot undo a
                                    # commit, so that left a refreshed community, no flair, an
                                    # exception at the caller and -- because the raise skips
                                    # log_incoming_ap -- nothing recording the half-ingest. Skip
                                    # the entry the way the three optional keys below it are
                                    # skipped, and say so, rather than dropping it silently.
                                    current_app.logger.warning(
                                        f"refresh_community_profile_task: skipping the "
                                        f"'lemmy:tagsForPosts' entry {flair!r} of "
                                        f"{community.ap_profile_id} -- it is not an object "
                                        f"carrying a 'display_name'")
                                    continue
                                flair_dict = {'display_name': flair['display_name']}
                                if 'text_color' in flair:
                                    flair_dict['text_color'] = flair['text_color']
                                if 'background_color' in flair:
                                    flair_dict['background_color'] = flair['background_color']
                                if 'blur_images' in flair:
                                    flair_dict['blur_images'] = flair['blur_images']
                                new_flair = find_flair_or_create(flair_dict, community.id, session)
                                if new_flair:
                                    community.flair.append(new_flair)
                            session.commit()
                    
                    if remote and "tag" in activity_json and isinstance(activity_json["tag"], list):
                        update_community_flair_from_tags(community, activity_json["tag"], session)
                        session.commit()

                    if community.icon_id and icon_changed:
                        make_image_sizes(community.icon_id, 60, 250, 'communities')
                    if community.image_id and cover_changed:
                        make_image_sizes(community.image_id, 700, 1600, 'communities')
                    for column, url in pending_uploads:
                        replacement = File(source_url=url)
                        session.add(replacement)
                        session.commit()
                        replace_local_upload(community.id, column, replacement.id)

                    if remote and community.ap_moderators_url:
                        mods_request = get_request(community.ap_moderators_url,
                                                   headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                        if mods_request.status_code == 200:
                            mods_data = mods_request.json()
                            mods_request.close()
                            # isinstance, not `in`: a string value iterated its characters (D234)
                            if mods_data and 'type' in mods_data and mods_data['type'] == 'OrderedCollection' and isinstance(mods_data.get('orderedItems'), list):
                                for actor in mods_data['orderedItems'][:REFRESH_COLLECTION_LIMIT]:
                                    if not isinstance(actor.get('id') if isinstance(actor, dict) else actor, str):
                                        continue  # a malformed entry is skipped, not fatal to the rest (D219)
                                    user = find_actor_or_create(actor, create_if_not_found=on_owner_host(actor, community.ap_profile_id),
                                                                retry=True)
                                    if user:
                                        existing_membership = session.query(CommunityMember).\
                                            filter_by(community_id=community.id, user_id=user.id).first()
                                        if existing_membership:
                                            existing_membership.is_moderator = True
                                            session.commit()
                                        else:
                                            new_membership = CommunityMember(community_id=community.id, user_id=user.id,
                                                                             is_moderator=True)
                                            session.add(new_membership)
                                            session.commit()

                                # Remove people who are no longer mods
                                for member in session.query(CommunityMember).filter_by(community_id=community.id, is_moderator=True).all():
                                    member_user = session.get(User, member.user_id)
                                    is_mod = False
                                    for actor in mods_data['orderedItems']:
                                        if isinstance(actor, dict):
                                            actor = actor.get('id')
                                        if isinstance(actor, str) and actor.lower() == member_user.profile_id().lower():  # D219
                                            is_mod = True
                                            break
                                    if not is_mod:
                                        session.query(CommunityMember).filter_by(community_id=community.id,
                                                                                 user_id=member_user.id,
                                                                                 is_moderator=True).delete()
                                        session.commit()

                    if remote and community.ap_followers_url:
                        followers_request = get_request(community.ap_followers_url, headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                        if followers_request.status_code == 200:
                            followers_data = followers_request.json()
                            followers_request.close()
                            if followers_data and 'type' in followers_data and followers_data['type'] == 'Collection' and 'totalItems' in followers_data:
                                community.total_subscriptions_count = followers_data['totalItems']
                                session.commit()

                    if remote and community.ap_featured_url:
                        featured_request = get_request(community.ap_featured_url, headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                        if featured_request.status_code == 200:
                            featured_data = featured_request.json()
                            featured_request.close()
                            if featured_data and 'type' in featured_data and featured_data['type'] == 'OrderedCollection' and isinstance(featured_data.get('orderedItems'), list):  # D234
                                session.execute(text('UPDATE post SET sticky = false WHERE community_id = :community_id AND sticky = true'),
                                                {'community_id': community.id})
                                session.commit()
                                for item in featured_data['orderedItems'][:REFRESH_COLLECTION_LIMIT]:
                                    # a malformed entry is skipped, so it cannot leave every sticky cleared (D219)
                                    if not isinstance(item, dict) or not isinstance(item.get('id'), str):
                                        continue
                                    post = Post.get_by_ap_id(item['id'])
                                    if post:
                                        post.sticky = True
                                        session.commit()

                    community.un_moderated = community.id in communities_run_by_inactive_mods()
                    session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        app_pkg.redis_client.delete(f'refreshing_community_{community_id}')
        session.close()


def refresh_feed_profile(feed_id, activity_json=None):
    # several activities from one actor, processed at once, start one refresh; an Update that brings the actor with it
    # is never dropped, since the refresh under way may have read the old one
    if activity_json is None and not app_pkg.redis_client.set(f'refreshing_feed_{feed_id}', 1, ex=300, nx=True):
        return
    if current_app.debug:
        refresh_feed_profile_task(feed_id, activity_json)
    else:
        refresh_feed_profile_task.apply_async(args=(feed_id, activity_json), countdown=randint(1, 10))


@celery.task
def refresh_feed_profile_task(feed_id, activity_json=None):
    session = get_task_session()
    try:
        with patch_db_session(session):
            feed: Feed = session.get(Feed, feed_id)
            if feed and feed.instance_id and feed.instance.online() and not feed.is_local():
                if not activity_json:
                    try:
                        actor_data = get_request(feed.ap_public_url, headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                    except httpx.HTTPError:  # get_request has already retried once (D224)
                        return
                    except Exception:  # a peer that requires signed fetches, as for users (D221)
                        try:
                            private_key, key_id = instance_actor_signing(acting_domain())
                            actor_data = signed_get_request(feed.ap_public_url, private_key, key_id)
                        except Exception:
                            return
                    actor_data = _signed_after_401(feed.ap_public_url, actor_data)
                    if actor_data is None:
                        return
                    if actor_data.status_code == 200:
                        try:
                            activity_json = actor_data.json()
                        except JSONDecodeError:
                            feed.instance.failures += 1
                            session.commit()
                            return
                        actor_data.close()

                if activity_json:
                    if 'attributedTo' in activity_json and isinstance(activity_json['attributedTo'], str):  # lemmy, mbin, and our feeds
                        owners_url = activity_json['attributedTo']
                    elif _id_of(activity_json.get('moderators')):  # kbin, and our feeds
                        owners_url = _id_of(activity_json['moderators'])   # a URI or an embedded collection (AS2 §4.1)
                    else:
                        owners_url = None

                    feed.nsfw = activity_json['sensitive'] if 'sensitive' in activity_json else False
                    if 'nsfl' in activity_json and activity_json['nsfl']:
                        feed.nsfl = activity_json['nsfl']
                    # D1374, as for the community refresh above.
                    refreshed_title = actor_name_from_ap(activity_json, 'name', limit=256)
                    if refreshed_title:
                        feed.title = refreshed_title
                    feed.ap_moderators_url = owners_url
                    feed.ap_fetched_at = utcnow()
                    refreshed_pem = public_key_pem(activity_json)  # D1355
                    if refreshed_pem:
                        feed.public_key = refreshed_pem
                    refreshed_inbox = delivery_inbox_of(activity_json, feed.ap_profile_id)   # interop C1 item 2: absent or off-host keeps the old one
                    if refreshed_inbox:
                        feed.ap_inbox_url = refreshed_inbox
                        if refreshed_inbox != own_inbox_of(activity_json):   # its shared inbox, so its instance's (P1)
                            learn_shared_inbox(feed.instance_id, refreshed_inbox)

                    description_html = ''
                    # D1355. Either key is whatever the peer sent, and a value that
                    # is not a string was `AttributeError: ... has no attribute
                    # 'startswith'` below -- out of this task, leaving the profile
                    # stale for ever. The first READABLE of the two is used, so an
                    # unusable `summary` falls back to `content` rather than
                    # shadowing it.
                    description_html = _as_text(activity_json.get('summary')) or \
                        _as_text(activity_json.get('content')) or ''

                    if description_html is not None and description_html != '':
                        if not description_html.startswith('<'):  # PeerTube
                            description_html = '<p>' + description_html + '</p>'
                        feed.description_html = allowlist_html(description_html)
                        source_markdown = markdown_source(activity_json)  # D1346
                        if source_markdown is not None:
                            feed.description = source_markdown
                            feed.description_html = markdown_to_html(feed.description)          # prefer Markdown if provided, overwrite version obtained from HTML
                        else:
                            feed.description = html_to_text(feed.description_html)

                    icon_changed = cover_changed = False
                    if 'icon' in activity_json:
                        icon_entry = image_url_from(activity_json['icon'], prefer_last=True)
                        if icon_entry:
                            if feed.icon_id and icon_entry != feed.icon.source_url:
                                feed.icon.delete_from_disk()
                            if not feed.icon_id or (feed.icon_id and icon_entry != feed.icon.source_url):
                                icon = File(source_url=icon_entry)
                                feed.icon = icon
                                session.add(icon)
                                icon_changed = True
                    if 'image' in activity_json:
                        image_entry = image_url_from(activity_json['image'])
                        if image_entry:
                            if feed.image_id and image_entry != feed.image.source_url:
                                feed.image.delete_from_disk()
                            if not feed.image_id or (feed.image_id and image_entry != feed.image.source_url):
                                image = File(source_url=image_entry)
                                feed.image = image
                                session.add(image)
                                cover_changed = True
                    session.commit()

                    if feed.icon_id and icon_changed:
                        make_image_sizes(feed.icon_id, 60, 250, 'feeds')
                    if feed.image_id and cover_changed:
                        make_image_sizes(feed.image_id, 700, 1600, 'feeds')

                    if feed.ap_moderators_url:
                        owners_request = get_request(feed.ap_moderators_url,
                                                     headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                        if owners_request.status_code == 200:
                            owners_data = owners_request.json()
                            owners_request.close()
                            if owners_data and 'type' in owners_data and owners_data['type'] == 'OrderedCollection' and isinstance(owners_data.get('orderedItems'), list):  # D234
                                for actor in owners_data['orderedItems'][:REFRESH_COLLECTION_LIMIT]:
                                    if not isinstance(actor.get('id') if isinstance(actor, dict) else actor, str):
                                        continue  # a malformed entry is skipped, not fatal to the rest (D219)
                                    user = find_actor_or_create(actor, create_if_not_found=on_owner_host(actor, feed.ap_profile_id),
                                                                retry=True)
                                    if user:
                                        existing_membership = session.query(FeedMember).filter_by(feed_id=feed.id,
                                                                                         user_id=user.id).first()
                                        if existing_membership:
                                            existing_membership.is_owner = True
                                            session.commit()
                                        else:
                                            new_membership = FeedMember(feed_id=feed.id, user_id=user.id,
                                                                        is_owner=True)
                                            session.add(new_membership)
                                            session.commit()

                                # Remove people who are no longer mods
                                # this should not get triggered as feeds just have the one owner
                                # right now, but that may change later so this is here for 
                                # future proofing
                                for member in session.query(FeedMember).filter_by(feed_id=feed.id, is_owner=True).all():
                                    member_user = session.get(User, member.user_id)
                                    is_owner = False
                                    for actor in owners_data['orderedItems']:
                                        if isinstance(actor, dict):
                                            actor = actor.get('id')
                                        if isinstance(actor, str) and actor.lower() == member_user.profile_id().lower():  # D219
                                            is_owner = True
                                            break
                                    if not is_owner:
                                        session.query(FeedMember).filter_by(feed_id=feed.id,
                                                                            user_id=member_user.id,
                                                                            is_owner=True).delete()
                                        session.commit()

                    # also make sure we have all the feeditems from the /following collection
                    if feed.ap_following_url:
                        res = get_request(feed.ap_following_url,
                                          headers={'Accept': AP_FETCH_ACCEPT}, retry=True)
                        if res.status_code == 200:
                            try:
                                following_collection = res.json()
                            except JSONDecodeError:
                                res.close()
                                return
                            res.close()

                            # for each of those get the communities and make feeditems
                            if isinstance(following_collection, dict) and following_collection.get('type') == 'Collection' and isinstance(following_collection.get('items'), list):  # D234, D228
                                for fci in following_collection['items'][:REFRESH_COLLECTION_LIMIT]:
                                    community_ap_id = fci
                                    community = find_actor_or_create(community_ap_id, community_only=True, retry=True,
                                                                     create_if_not_found=on_owner_host(community_ap_id, feed.ap_profile_id))
                                    if community and isinstance(community, Community):
                                        feed_item = FeedItem(feed_id=feed.id, community_id=community.id)
                                        session.add(feed_item)
                                        session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        app_pkg.redis_client.delete(f'refreshing_feed_{feed_id}')
        session.close()


# A handle's name part as a peer may publish it in preferredUsername: letters and digits of any script, '_', '.'
# and '-' (PeerTube and Friendica use the last two, Lemmy allows non-Latin letters). Nothing that is URL or handle
# syntax -- '@', '/', '?', '#', '%', ':' -- and no whitespace or control character, because the name goes into the
# reverse WebFinger lookup's URL, a log line and the stored handle (C1 item 9).
WEBFINGER_NAME_RE = re.compile(r'[\w.\-]+')
# The width of ap_id on User, Community and Feed, which stores name@host.
HANDLE_MAX = 255


def webfinger_self_href(address: str, server: str) -> str | None:
    """The href of the first `self` link `acct:address@server` resolves to, or None (C1 item 9).

    ONE GET through get_request_capped: at most FETCH_MAX_BYTES, a wall-clock deadline, no redirects -- and, unlike
    get_request, no sleep-and-retry on a transport error. It runs on request and inbox paths (D738/D775)."""
    resource = urllib.parse.quote(f'acct:{address}@{server}', safe=':@')
    try:
        status, body = get_request_capped(f'https://{server}/.well-known/webfinger?resource={resource}',
                                          FETCH_MAX_BYTES)
    except httpx.HTTPError:
        return None
    if status != 200 or body is None:
        return None
    try:
        document = json.loads(body)
    except ValueError:
        return None
    links = document.get('links') if isinstance(document, dict) else None
    for link in links if isinstance(links, list) else ():
        if isinstance(link, dict) and link.get('rel') == 'self' and isinstance(link.get('href'), str) and \
                is_activitypub_link_type(link.get('type')):
            return link['href']
    return None


def is_activitypub_link_type(value) -> bool:
    """Whether a JRD link's `type` names an ActivityPub document: `application/activity+json`, or
    `application/ld+json` with the ActivityStreams profile, as Mastodon requires of the `self` link it follows. A
    `self` link of another type (an HTML or Atom one) or none is not the actor."""
    if not isinstance(value, str):
        return False
    media_type, _, parameters = value.partition(';')
    media_type = media_type.strip().lower()
    return media_type == AP_MEDIA_TYPE or \
        (media_type == 'application/ld+json' and 'https://www.w3.org/ns/activitystreams' in parameters)


def _federates_with(host: str) -> bool:
    """validate_remote_actor's instance gate, for a host that gate never saw: the allowlist when it is on, else the
    ban list."""
    if get_setting('use_allowlist', False):
        return instance_allowed(host)
    return not instance_banned(host)


def webfinger_self_link_allowed(href, address: str, server: str) -> bool:
    """Whether a resolver may fetch the self link `address@server`'s WebFinger answered with (C1 residual R1 item 2).

    The caller gated `server`, the LOOKED-UP host, and nothing else; the self link may point anywhere. A link on
    `server`'s own host is fetched as before. A link elsewhere is fetched only when its host passes the same
    instance gate (_federates_with) -- the ban list, or the allowlist -- so an alias cannot make this instance ask
    a banned one for anything, even the actor canonical_handle would then refuse. No host, no fetch. A link on one of
    our own domains is never fetched (plan C4), whatever Accept the link's type would send."""
    if is_hosted_uri(href):
        current_app.logger.info(f'WebFinger self link {href!r} of {address}@{server} refused: hosted domain')
        return False
    host = host_of(href) if isinstance(href, str) else ''
    if host and (host == host_of(f'//{server}') or _federates_with(host)):
        return True
    current_app.logger.warning(f'WebFinger self link {href!r} of {address}@{server} refused: '
                               f'{host or "no host"} is not an instance this one federates with')
    return False


def _same_actor_id(one: str, other: str) -> bool:
    """canonical_handle's one id comparison, for both the reverse lookup's href and the refetched origin's id:
    stripped and lowercased, as names_actor compares and as ap_profile_id is stored."""
    return one.strip().lower() == other.strip().lower()


def canonical_handle(actor_json, address: str, server: str, prefix: str = '') -> tuple[str, str, dict] | None:
    """The (address, server, actor document) to store a WebFinger-resolved actor as, or None to refuse it (C1 item 9).

    The one check every WebFinger resolver makes (spec Amendment A): create_actor_from_remote, search_for_user,
    search_for_community and search_for_feed. The document names its own handle: preferredUsername @ the host of
    its id. When that is the handle we looked up (case-insensitively), nothing changes. Otherwise one
    webfinger_self_href lookup of the canonical handle must resolve to the same actor id, and the actor is stored
    under the canonical handle -- never under an alias some other server chose to answer for. A mismatch is
    refused and logged. `prefix` goes on the name in the reverse lookup only: '~' for a feed, whose WebFinger
    resource is acct:~name@host.

    Whether the canonical host is the looked-up one is a host comparison, port ignored, as actor_json_to_model's
    D32 gate compares. But the reverse lookup asks the id's authority (authority_of: host and port, userinfo
    dropped), and an actor that came through an alias is stored under that authority, so `https://host:8443/...`
    is confirmed by, and stored as, `name@host:8443`, as a ported server's handle is everywhere else.

    Both preferredUsername and the id are the peer's choice. The name must be a plain name (WEBFINGER_NAME_RE) and
    the handle must fit ap_id before either goes into a URL or is stored. The reverse lookup only ever asks the
    id's own host, which must exist; and because the caller gated the LOOKED-UP host, a different canonical host
    passes the same instance gate before it is asked anything, so an alias cannot carry in a banned instance's
    actor.

    The reverse check proves the canonical handle names the id. It proves nothing about the document the looked-up
    server served: evil.example may serve `id: https://mastodon.social/users/victim` with its own publicKey, and
    mastodon.social's WebFinger will truthfully confirm victim. So when the canonical host is not the looked-up
    host, the actor is refetched from its id (fetch_object_capped: capped, signed on a 401, no retry), and only that
    document is handed back -- nothing from the copy the alias served, the handle included. A failed refetch, or one
    answering another id (_same_actor_id, the comparison the reverse lookup's href gets too), another type or another
    preferredUsername, is refused. A same-host alias keeps the
    document it was given, as before. Callers store the document this returns, never their own.

    A document without a string preferredUsername and id is passed through untouched: actor_json_to_model already
    refuses it (D1372), and there is nothing to compare."""
    actor_id = actor_json.get('id') if isinstance(actor_json, dict) else None
    name = actor_json.get('preferredUsername') if isinstance(actor_json, dict) else None
    if not (isinstance(name, str) and name and isinstance(actor_id, str) and actor_id):
        return address, server, actor_json
    name = name.strip()   # stripped as actor_name_from_ap stores it
    id_host = host_of(actor_id)
    id_server = authority_of(actor_id)   # the id's server, port kept: asked and stored, never only compared
    if not id_host or not WEBFINGER_NAME_RE.fullmatch(name) or len(f'{prefix}{name}@{id_server}') > HANDLE_MAX:
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'preferredUsername {name!r} or id {actor_id!r} is unusable')
        return None
    same_host = id_host == host_of(f'//{server}')
    if same_host and name.lower() == address.lower():
        return address, server, actor_json
    if not _federates_with(id_host):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{id_host} is not an instance this one federates with')
        return None
    href = webfinger_self_href(f'{prefix}{name}', id_server)
    if href is None or not _same_actor_id(href, actor_id):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{prefix}{name}@{id_server} does not resolve to {actor_id!r}')
        return None
    if same_host:
        return name.lower(), id_server, actor_json
    origin, reason = fetch_object_capped(actor_id)
    if origin is None:
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'refetching {actor_id!r} from its own host failed: {reason}')
        return None
    origin_id = origin.get('id')
    if not isinstance(origin_id, str) or not _same_actor_id(origin_id, actor_id) \
            or origin.get('type') != actor_json.get('type'):
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{actor_id!r} answered as {origin_id!r} of type {origin.get("type")!r}')
        return None
    # The handle stored is the one the stored document states: read from the origin, never from the alias copy
    origin_name = origin.get('preferredUsername')
    origin_name = origin_name.strip() if isinstance(origin_name, str) else ''
    if origin_name.lower() != name.lower():
        current_app.logger.warning(f'WebFinger reverse check refused {address}@{server}: '
                                   f'{actor_id!r} names itself {origin.get("preferredUsername")!r}, not {name!r}')
        return None
    return origin_name.lower(), id_server, origin


def is_instance_or_relay_actor(activity_json) -> bool:
    """True for an actor that stands for a whole server: the actor at the domain root (Lemmy's site), one whose
    preferredUsername is its own domain (Mastodon's and PieFed's /actor), or a relay this instance subscribes to."""
    actor_id = activity_json.get('id')
    if not isinstance(actor_id, str):
        return False
    if urlparse(actor_id).path in ('', '/'):
        return True
    name = activity_json.get('preferredUsername')
    if isinstance(name, str) and name.lower() == host_of(actor_id):
        return True
    return db.session.query(Relay.id).filter(func.lower(Relay.actor_id) == actor_id.lower()).first() is not None


def is_user_actor(activity_json) -> bool:
    """An actor this instance keeps as a User. An Application is a bot account (owner ruling, 2026-10-12: RSS
    bots such as robot.villas publish as Application) unless it stands for a whole server."""
    if not isinstance(activity_json, dict):   # a peer's JSON body may be a list or a scalar
        return False
    # activity_is_type: a type may be a list of them (upstream's activity_is_type, ActivityStreams 2.0 "type")
    if activity_is_type(activity_json, ('Person', 'Service', 'Podcast')):
        return True
    return activity_is_type(activity_json, 'Application') and not is_instance_or_relay_actor(activity_json)


def is_bot_actor(activity_json) -> bool:
    return activity_is_type(activity_json, ('Service', 'Application'))

def actor_json_to_model(activity_json, address, server):
    if 'type' not in activity_json:  # some Akkoma instances return an empty actor?! e.g. https://donotsta.re/users/april
        return None
    # `server` is a locally derived authority string that may carry a port, so
    # both sides go through host_of: comparing a host against an authority is
    # the same class of mistake as the substring test this replaces. The '//'
    # prefix is what makes urlparse read `server` as an authority -- without it
    # the whole string parses as a path and the host comes back ''.
    #
    # `not id_host` refuses an id with no host rather than comparing it.
    # host_of degrades a string urlparse rejects to '', and '' == '' is True,
    # so before 2026-08-29 an id urlparse refused compared EQUAL to a server
    # urlparse also refused and the gate accepted. 'Neither of these is a host'
    # is not a reason to treat them as the same host.
    #
    # One operand, not two: `not server_host` was in the first version of this
    # fix and was removed because it does no work. If exactly one side is
    # empty, the inequality already refuses; both empty is the only case
    # needing a guard, and either guard alone catches it. Measured, not
    # reasoned -- with `not id_host` dropped the D32 test fails, and the
    # two-operand form left both single-operand mutants surviving.
    # Registered as D32, which filed the reachability as
    # unproven because it needed httpx to fetch a URL urlparse rejects; such a
    # URL exists -- a '[' or an NFKC-confusable in the USERINFO, which urlparse
    # rejects as part of the netloc while httpx strips userinfo and keeps the
    # real host, so httpx fetches 'banned.example' from
    # 'https://[@banned.example/u/alice' while every urlparse-derived value
    # here is ''. create_actor_from_remote is the caller that can deliver an
    # empty `server`: it takes it from extract_domain_and_actor, which returns
    # ('', '') on that ValueError, then fetches with a different variable.
    id_host = host_of(activity_json['id'])
    server_host = host_of(f'//{server}')
    if not id_host or id_host != server_host:
        return None
    # G1. Castopod's podcast actor has the custom type 'Podcast'; it authors Notes like a person. Castopod 1.13-1.15
    # publish it as a Person instead, which is_castopod_podcast recognises by the server's software (D12 workaround).
    if is_user_actor(activity_json):
        user = db.session.query(User).filter(User.ap_profile_id == activity_json['id'].lower()).first()
        if user:
            if is_castopod_podcast(activity_json, user.instance):
                ensure_podcast_community(user, activity_json)  # D24: a podcast is also a community
            return user
        # D1372. `except KeyError` below catches this value being absent and
        # nothing else, while the same untrusted value being a number or a list
        # raised AttributeError straight out of this function, and one wider than
        # the column was a DataError at the caller's commit. Refusing here gives
        # all three the outcome the guard already intended for one of them.
        actor_name = actor_name_from_ap(activity_json)
        if not actor_name:
            current_app.logger.error(
                f'No usable preferredUsername for {address}@{server} in ' + str(activity_json))
            return None
        # D1372. `activity_json['publicKey']['publicKeyPem']` by hand, guarded by
        # the same `except KeyError`: a `publicKey` that is a string or a number
        # raised TypeError past it, and `{'publicKeyPem': None}` stored the STRING
        # 'None' as the actor's key, which no signature can ever verify against --
        # D1354's finding, fixed then for the refresh tasks and not for creation.
        # An actor with no verifiable key is not an actor this instance can accept.
        actor_pem = public_key_pem(activity_json)
        if not actor_pem:
            current_app.logger.error(
                f'No usable publicKey for {address}@{server} in ' + str(activity_json))
            return None
        # The inbox is trusted only on the actor's own host (owner ruling, 2026-10-11). An off-host sharedInbox
        # falls back to the inbox in shared_inbox_of; an off-host inbox leaves nothing this instance may deliver to.
        if off_host_inbox(activity_json):
            current_app.logger.warning(
                f'An inbox on another host for {address}@{server} in ' + str(activity_json))
            return None
        user = User(user_name=actor_name,
                    title=actor_name_from_ap(activity_json, 'name', limit=256),
                    email=f"{address}_{gibberish(5)}@{server}",
                    matrix_user_id=activity_json['matrixUserId'] if 'matrixUserId' in activity_json else '',
                    indexable=activity_json['indexable'] if 'indexable' in activity_json else True,
                    searchable=activity_json['discoverable'] if 'discoverable' in activity_json else True,
                    # D1347. A peer's string straight into a DateTime column:
                    # `published: "whenever"` was a DataError at commit, so a
                    # remote actor whose actor document carries an unreadable
                    # `published` could never be created here -- and nothing
                    # they ever posted could land either.
                    created=parse_ap_timestamp(activity_json.get('published')) or utcnow(),
                    ap_id=f"{address.lower()}@{server.lower()}",
                    ap_public_url=activity_json['id'],
                    ap_profile_id=activity_json['id'].lower(),
                    ap_inbox_url=shared_inbox_of(activity_json) or activity_json.get('inbox') or '',
                    ap_own_inbox_url=own_inbox_of(activity_json),
                    ap_followers_url=activity_json['followers'] if 'followers' in activity_json else None,
                    ap_preferred_username=actor_name,
                    ap_manually_approves_followers=activity_json['manuallyApprovesFollowers'] if 'manuallyApprovesFollowers' in activity_json else False,
                    ap_fetched_at=utcnow(),
                    ap_domain=server.lower(),
                    public_key=actor_pem,
                    bot=is_bot_actor(activity_json),
                    instance_id=find_instance_id(server, shared_inbox=shared_inbox_of(activity_json)),
                    accept_private_messages=activity_json['acceptPrivateMessages'] if 'acceptPrivateMessages' in activity_json else 3
                    # language=community_json['language'][0]['identifier'] # todo: language
                    )

        emoji = remote_emoji(activity_json, user.instance_id)   # the name's and bio's (custom_emoji)
        if 'summary' in activity_json:
            about_html = _as_text(activity_json['summary'])  # D1355
            if about_html is not None and not about_html.startswith('<'):  # PeerTube
                about_html = '<p>' + about_html + '</p>'
            user.about_html = allowlist_html(about_html, emoji=emoji)
        else:
            user.about_html = ''
        source_markdown = markdown_source(activity_json)  # D1346
        if source_markdown is not None:
            user.about = source_markdown
            user.about_html = markdown_to_html(user.about, emoji=emoji)          # prefer Markdown if provided, overwrite version obtained from HTML
        else:
            user.about = html_to_text(user.about_html)

        if user.title and user.title.strip().lower() == '[deleted]':
            user.title = ''

        icon_entry = image_url_from(activity_json.get('icon'), prefer_last=True)
        if icon_entry:
            avatar = File(source_url=icon_entry)
            user.avatar = avatar
            db.session.add(avatar)
        # The list arm is bridgy-fed's, which sends `image` as a list.
        cover_entry = image_url_from(activity_json.get('image'))
        if cover_entry:
            cover = File(source_url=cover_entry)
            user.cover = cover
            db.session.add(cover)
        if 'attachment' in activity_json:
            # D1354, the second copy. `shorten_string` stays: this site shortens the
            # LABEL for display, which the refresh task does not, and that
            # difference is deliberate rather than a second reading of the key.
            check_links = received_fields(user, [(shorten_string(label), text)
                                                 for label, text in property_value_fields(activity_json['attachment'])])
        else:
            check_links = False

        if 'reposter' in activity_json:
            user.reposter = activity_json['reposter']
        try:
            db.session.add(user)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return db.session.query(User).filter_by(ap_profile_id=activity_json['id'].lower()).one()
        if check_links:   # now the person has an id (P8)
            queue_link_check(user)
        if user.avatar_id and get_setting('cache_remote_images_locally', True):
            make_image_sizes(user.avatar_id, 40, 250, 'users')
        if user.cover_id and get_setting('cache_remote_images_locally', True):
            make_image_sizes(user.cover_id, 878, None, 'users')
        if is_castopod_podcast(activity_json, user.instance):
            ensure_podcast_community(user, activity_json)  # D24: a podcast is also a community
        return user
    elif activity_is_type(activity_json, 'Group'):
        community = db.session.query(Community).filter(Community.ap_profile_id == activity_json['id'].lower()).first()
        if community:
            return community
        if 'attributedTo' in activity_json and isinstance(activity_json['attributedTo'], str):  # lemmy and mbin
            mods_url = activity_json['attributedTo']
        elif _id_of(activity_json.get('moderators')):  # kbin
            mods_url = _id_of(activity_json['moderators'])   # a URI or an embedded collection (AS2 §4.1)
        else:
            mods_url = None

        # only allow nsfw communities if enabled for this instance
        # stored when any domain shows them; each domain shows or hides them by its own switch (the storage rule)
        if 'sensitive' in activity_json and activity_json['sensitive'] and not any_domain('enable_nsfw'):
            return None
        if 'nsfl' in activity_json and activity_json['nsfl'] and not any_domain('enable_nsfl'):
            return None

        # Read before the try, for two reasons. It is the only argument below
        # that can raise and is NOT peer data, so catching it in a handler that
        # logs 'while parsing <the peer's JSON>' names the wrong party and
        # sends the reader to inspect a document that is fine. And config.py
        # always sets this key (with an `or -1` fallback), so a deployment
        # missing it is broken in a way its operator needs to see rather than
        # have swallowed into a None the caller reads as 'malformed peer'.
        # Registered as D33.
        content_retention = current_app.config['DEFAULT_CONTENT_RETENTION']

        # D1372, as for the Person branch above. `title` was read with no guard at
        # all, so a Group document carrying no `name` -- which the Person branch
        # treats as ordinary -- could not be created here either; it falls back to
        # the actor's own name rather than refusing the community.
        actor_name = actor_name_from_ap(activity_json)
        if not actor_name:
            current_app.logger.error(
                f'No usable preferredUsername for {address}@{server} in ' + str(activity_json))
            return None
        # D1372. `activity_json['publicKey']['publicKeyPem']` by hand, guarded by
        # the same `except KeyError`: a `publicKey` that is a string or a number
        # raised TypeError past it, and `{'publicKeyPem': None}` stored the STRING
        # 'None' as the actor's key, which no signature can ever verify against --
        # D1354's finding, fixed then for the refresh tasks and not for creation.
        # An actor with no verifiable key is not an actor this instance can accept.
        actor_pem = public_key_pem(activity_json)
        if not actor_pem:
            current_app.logger.error(
                f'No usable publicKey for {address}@{server} in ' + str(activity_json))
            return None
        # As for the Person branch above: the inbox is trusted only on the actor's own host.
        if off_host_inbox(activity_json):
            current_app.logger.warning(
                f'An inbox on another host for {address}@{server} in ' + str(activity_json))
            return None
        try:
            community = Community(name=actor_name,
                                  title=actor_name_from_ap(activity_json, 'name',
                                                           limit=256) or actor_name,
                                  nsfw=activity_json['sensitive'] if 'sensitive' in activity_json else False,
                                  ai_generated=activity_json['genAI'] if 'genAI' in activity_json else False,
                                  restricted_to_mods=activity_json['postingRestrictedToMods'] if 'postingRestrictedToMods' in activity_json else False,
                                  new_mods_wanted=activity_json['newModsWanted'] if 'newModsWanted' in activity_json else False,
                                  private_mods=activity_json['privateMods'] if 'privateMods' in activity_json else False,
                                  question_answer=activity_json['questionAnswer'] if 'questionAnswer' in activity_json else False,
                                  # D1374. The key is right here; the type and the
                                  # width were not. String(15).
                                  default_post_type=_as_text(
                                      activity_json.get('defaultPostType'), 15) or 'link',
                                  # D1347, on a community rather than an actor.
                                  created_at=parse_ap_timestamp(activity_json.get('published')) or utcnow(),
                                  last_active=parse_ap_timestamp(activity_json.get('updated')) or utcnow(),
                                  # D1377, as on the refresh path above.
                                  posting_warning=posting_warning_from_ap(activity_json),
                                  ap_id=f"{address[1:].lower()}@{server.lower()}" if address.startswith('!') else f"{address.lower()}@{server.lower()}",
                                  ap_public_url=activity_json['id'],
                                  ap_profile_id=activity_json['id'].lower(),
                                  ap_followers_url=activity_json['followers'] if 'followers' in activity_json else None,
                                  ap_inbox_url=shared_inbox_of(activity_json) or activity_json.get('inbox') or '',
                                  ap_outbox_url=activity_json['outbox'],
                                  ap_featured_url=activity_json['featured'] if 'featured' in activity_json else '',
                                  ap_moderators_url=mods_url,
                                  ap_fetched_at=utcnow(),
                                  ap_domain=server.lower(),
                                  public_key=actor_pem,
                                  # language=community_json['language'][0]['identifier'] # todo: language
                                  content_retention=content_retention,
                                  first_federated_at=utcnow(),
                                  post_url_type=activity_json['postUrlType'] if 'postUrlType' in activity_json else None,
                                  )
        except KeyError:
            current_app.logger.error(f'KeyError for {address}@{server} while parsing ' + str(activity_json))
            return None

        # Assigned after the construction rather than inside it. find_instance_id
        # COMMITS a sparse Instance row and spawns a new_instance_profile fetch
        # when the peer is new, and keyword arguments evaluate in source order,
        # so while it sat mid-list any later argument that raised into the
        # handler above left that row and that fetch behind for a peer no
        # Community was ever created for. Moving it here makes the side effect
        # unreachable until there IS a Community to attach it to, and keeps it
        # that way no matter what is added to the argument list later -- which
        # ordering alone would not. The Person and Feed branches carry the same
        # call in the same position and are unaffected today only because every
        # argument after theirs is a guarded read or a literal. Registered as
        # D33.
        community.instance_id = find_instance_id(server, shared_inbox=shared_inbox_of(activity_json))
        if get_setting('meme_comms_low_quality', False):
            community.low_quality = 'memes' in actor_name or 'shitpost' in actor_name
        description_html = ''
        description_html = _as_text(activity_json.get('summary')) or \
            _as_text(activity_json.get('content')) or ''  # D1355

        community.show_popular = db.session.get(Instance, community.instance_id).popular
        community.show_all = not db.session.get(Instance, community.instance_id).silenced

        if description_html is not None and description_html != '':
            if not description_html.startswith('<'):  # PeerTube
                description_html = '<p>' + description_html + '</p>'
            community.description_html = allowlist_html(description_html)
            source_markdown = markdown_source(activity_json)  # D1346
            if source_markdown is not None:
                community.description = source_markdown
                community.description_html = markdown_to_html(community.description)          # prefer Markdown if provided, overwrite version obtained from HTML
            else:
                community.description = html_to_text(community.description_html)

        if received_theme(activity_json.get('theme')):
            community.theme = received_theme(activity_json.get('theme'))   # shipped names only (custom themes §3.9)

        icon_entry = image_url_from(activity_json.get('icon'), prefer_last=True)
        if icon_entry:
            icon = File(source_url=icon_entry)
            community.icon = icon
            db.session.add(icon)
        image_entry = image_url_from(activity_json.get('image'))
        if image_entry:
            image = File(source_url=image_entry)
            community.image = image
            db.session.add(image)
        if 'language' in activity_json and isinstance(activity_json['language'], list):
            for ap_language in activity_json['language']:
                language = language_from_ap(ap_language)  # D1355
                if language is not None:
                    community.languages.append(find_language_or_create(*language))
        try:
            db.session.add(community)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return db.session.query(Community).filter_by(ap_profile_id=activity_json['id'].lower()).one()
        if 'tag' in activity_json and isinstance(activity_json['tag'], list):
            # New-style post flair
            community.flair = []
            for flair in activity_json["tag"]:
                if not isinstance(flair, dict) or "type" not in flair:
                    # An entry that is not an object, or an object with no
                    # 'type', has nothing for the test below to read: it used
                    # to raise TypeError and KeyError respectively, out of
                    # actor_json_to_model and after the Community above had
                    # already been committed. Skip it the way the sibling
                    # legacy loop skips an entry with no 'display_name'.
                    current_app.logger.warning(
                        f"actor_json_to_model: skipping a 'tag' entry of "
                        f"{activity_json['id']} -- it is not an object carrying "
                        f"a 'type'")
                    continue
                if flair["type"] == "CommunityPostTag":
                    flair_dict = flair
                    flair_obj = find_flair_or_create(flair_dict, community.id)
                    if flair_obj:
                        community.flair.append(flair_obj)
            db.session.commit()
        elif 'lemmy:tagsForPosts' in activity_json and isinstance(activity_json['lemmy:tagsForPosts'], list):
            # Legacy post flair
            community.flair = []
            for flair in activity_json['lemmy:tagsForPosts']:
                if not isinstance(flair, dict) or 'display_name' not in flair:
                    # An entry that is not an object, or an object with no
                    # 'display_name', has nothing to name the flair by: reading
                    # flair['display_name'] used to raise TypeError and KeyError
                    # respectively, out of actor_json_to_model and after the Community
                    # above had already been committed. Testing membership first is not
                    # enough, because `'display_name' not in flair` is itself a
                    # TypeError for a non-container and a plain substring test for a
                    # string, so the isinstance test has to come first and has to be
                    # here. Skip the entry the way the four optional keys below it are
                    # skipped, and say so, rather than dropping it silently.
                    current_app.logger.warning(
                        f"actor_json_to_model: skipping the 'lemmy:tagsForPosts' entry "
                        f"{flair!r} of {activity_json['id']} -- it is not an object "
                        f"carrying a 'display_name'")
                    continue
                flair_dict = {'display_name': flair['display_name']}
                if 'text_color' in flair:
                    flair_dict['text_color'] = flair['text_color']
                if 'background_color' in flair:
                    flair_dict['background_color'] = flair['background_color']
                if 'blur_images' in flair:
                    flair_dict['blur_images'] = flair['blur_images']
                if 'id' in flair:
                    flair_dict['id'] = flair['id']
                flair_obj = find_flair_or_create(flair_dict, community.id)
                if flair_obj:
                    community.flair.append(flair_obj)
            db.session.commit()
        if community.icon_id:
            make_image_sizes(community.icon_id, 60, 250, 'communities')
        if community.image_id:
            make_image_sizes(community.image_id, 700, 1600, 'communities')

        # Fire plugin hook for a new remote community
        plugins.fire_hook("new_remote_community", community)

        return community
    elif activity_is_type(activity_json, 'Feed'):
        feed = db.session.query(Feed).filter(Feed.ap_profile_id == activity_json['id'].lower()).first()
        if feed:
            return feed
        if 'attributedTo' in activity_json and isinstance(activity_json['attributedTo'], str):  # lemmy, mbin, and our feeds
            owners_url = activity_json['attributedTo']
        elif _id_of(activity_json.get('moderators')):  # kbin, and our feeds
            owners_url = _id_of(activity_json['moderators'])   # a URI or an embedded collection (AS2 §4.1)
        else:
            owners_url = None

        # only allow nsfw communities if enabled for this instance
        # stored when any domain shows them; each domain shows or hides them by its own switch (the storage rule)
        if 'sensitive' in activity_json and activity_json['sensitive'] and not any_domain('enable_nsfw'):
            return None
        if 'nsfl' in activity_json and activity_json['nsfl'] and not any_domain('enable_nsfl'):
            return None

        # get the owners list
        # these users will be added to feedmember db entries at the bottom of this function
        if owners_url is None:
            # The third arm of the owners_url choice above, taken also by a
            # 'moderators' key that is neither a string nor an embedded object
            # with a string id (D233, audit F4), leaves owners_url
            # as None. Passing
            # that to get_request used to be the only way this branch reported
            # the problem, and it reported it inconsistently: with DEBUG off
            # is_invalid_get_request_uri refused the uri and get_request raised
            # httpx.HTTPError, while with DEBUG on that check short-circuits to
            # False and the `in uri` membership test a line later raised
            # TypeError instead. Refusing here makes the outcome the same in
            # both modes, and the same shape as the branch's other refusals.
            current_app.logger.error(
                f"actor_json_to_model: {activity_json['id']} names no owners "
                f"collection -- it has neither a string attributedTo nor a "
                f"moderators url or object, so the feed has no owner to belong to")
            return None
        owner_users = []
        owners_data = get_request(owners_url, headers={'Accept': AP_FETCH_ACCEPT})
        if owners_data.status_code == 200:
            owners_json = owners_data.json()
            for owner in owners_json['orderedItems']:
                owner_user = find_actor_or_create(owner)
                if owner_user is None:
                    # The resolver refused this entry, so there is no user to
                    # own the feed or to build a FeedMember from. Skip it here
                    # rather than letting the None reach `owner_users[0].id`
                    # below, or `ou.id` in the FeedMember loop that runs after
                    # the Feed has been committed.
                    current_app.logger.warning(
                        f"actor_json_to_model: skipping {owner} in the owners "
                        f"collection of {activity_json['id']} -- it does not "
                        f"resolve to a user")
                    continue
                owner_users.append(owner_user)
        if not owner_users:
            # `user_id=owner_users[0].id` in the Feed() call below indexes this
            # list unconditionally. It is empty whenever the status guard above
            # took its false arm, whenever orderedItems was empty, and whenever
            # every entry in it was skipped. A feed with no owner cannot be
            # built, so refuse before anything is written -- nothing has been
            # committed at this point, so no partial row is left behind.
            current_app.logger.error(
                f"actor_json_to_model: the owners collection at {owners_url} "
                f"yielded no resolvable user for {activity_json['id']}")
            return None

        # also get the communities in the remote feed's /following list 
        feed_following = []
        try:
            following_data = get_request(activity_json['following'], headers={'Accept': AP_FETCH_ACCEPT})
        except KeyError:
            current_app.logger.error(f'KeyError for {address}@{server} while parsing ' + str(activity_json))
            return None
        if following_data.status_code == 200:
            following_json = following_data.json()
            for c_ap_id in following_json['items']:
                community = find_actor_or_create(c_ap_id, community_only=True)
                if community is None:
                    # The resolver refused this entry, so there is no community to
                    # build a FeedItem from. Skip it here rather than letting the
                    # None reach `c.id` in the FeedItem loop, which runs after the
                    # Feed above has already been committed.
                    current_app.logger.warning(
                        f"actor_json_to_model: skipping {c_ap_id} in the /following "
                        f"collection of {activity_json['id']} -- it does not resolve "
                        f"to a community")
                    continue
                feed_following.append(community)

        # D1372, as for the Person and Group branches. `machine_name` was the raw
        # value while `name` was stripped, and `/f/<name>` looks a feed up by
        # `machine_name` -- so a peer publishing ` news ` gave this instance a feed
        # it could not serve at its own address (fact 781).
        # `Feed.machine_name` is String(50) where `Feed.name` is String(256), and
        # both are written from this one value, so 50 is the width that fits. A peer
        # publishing a 60-character preferredUsername was a DataError at the commit
        # below -- no remote feed of that name could be created at all.
        actor_name = actor_name_from_ap(activity_json, limit=50)
        if not actor_name:
            current_app.logger.error(
                f'No usable preferredUsername for {address}@{server} in ' + str(activity_json))
            return None
        # D1372. `activity_json['publicKey']['publicKeyPem']` by hand, guarded by
        # the same `except KeyError`: a `publicKey` that is a string or a number
        # raised TypeError past it, and `{'publicKeyPem': None}` stored the STRING
        # 'None' as the actor's key, which no signature can ever verify against --
        # D1354's finding, fixed then for the refresh tasks and not for creation.
        # An actor with no verifiable key is not an actor this instance can accept.
        actor_pem = public_key_pem(activity_json)
        if not actor_pem:
            current_app.logger.error(
                f'No usable publicKey for {address}@{server} in ' + str(activity_json))
            return None
        # As for the Person branch above: the inbox is trusted only on the actor's own host.
        if off_host_inbox(activity_json):
            current_app.logger.warning(
                f'An inbox on another host for {address}@{server} in ' + str(activity_json))
            return None
        try:
            feed = Feed(name=actor_name,
                        user_id=owner_users[0].id,
                        title=actor_name_from_ap(activity_json, 'name',
                                                 limit=256) or actor_name,
                        nsfw=activity_json['sensitive'] if 'sensitive' in activity_json else False,
                        machine_name=actor_name,
                        # The real value is derived below, from `summary` or
                        # `content`, and put through allowlist_html. Assigning the
                        # peer's `summary` here as well read as the value being
                        # kept: for a non-string it WAS kept, because the branch
                        # below skips a value _as_text refuses, so a peer sending
                        # `summary: {}` left a dict in a Text column and the commit
                        # raised where no `except KeyError` could see it.
                        description_html='',
                        description=piefed_markdown_to_lemmy_markdown(
                            markdown_source(activity_json, require_media_type=False) or ''),  # D1346
                        # D1347, on a feed.
                        created_at=parse_ap_timestamp(activity_json.get('published')) or utcnow(),
                        last_edit=parse_ap_timestamp(activity_json.get('updated')) or utcnow(),
                        num_communities=0,
                        ap_id=f"{address[1:].lower()}@{server.lower()}" if address.startswith('~') else f"{address.lower()}@{server.lower()}",
                        ap_public_url=activity_json['id'],
                        ap_profile_id=activity_json['id'].lower(),
                        ap_followers_url=activity_json['followers'] if 'followers' in activity_json else None,
                        # Read unconditionally by the /following fetch above, so
                        # it is always present here (D18).
                        ap_following_url=activity_json['following'],
                        ap_inbox_url=shared_inbox_of(activity_json) or activity_json.get('inbox') or '',
                        ap_outbox_url=activity_json['outbox'],
                        ap_moderators_url=owners_url,
                        ap_fetched_at=utcnow(),
                        ap_domain=server.lower(),
                        public_key=actor_pem,
                        instance_id=find_instance_id(server, shared_inbox=shared_inbox_of(activity_json)),
                        public=True
                        )
        except KeyError:
            current_app.logger.error(f'KeyError for {address}@{server} while parsing ' + str(activity_json))
            return None

        description_html = ''
        description_html = _as_text(activity_json.get('summary')) or \
            _as_text(activity_json.get('content')) or ''  # D1355

        if description_html is not None and description_html != '':
            if not description_html.startswith('<'):  # PeerTube
                description_html = '<p>' + description_html + '</p>'
            feed.description_html = allowlist_html(description_html)
            source_markdown = markdown_source(activity_json)  # D1346
            if source_markdown is not None:
                feed.description = source_markdown
                feed.description_html = markdown_to_html(feed.description)  # prefer Markdown if provided, overwrite version obtained from HTML
            else:
                feed.description = html_to_text(feed.description_html)

        icon_entry = image_url_from(activity_json.get('icon'), prefer_last=True)
        if icon_entry:
            icon = File(source_url=icon_entry)
            feed.icon = icon
            db.session.add(icon)
        image_entry = image_url_from(activity_json.get('image'))
        if image_entry:
            image = File(source_url=image_entry)
            feed.image = image
            db.session.add(image)

        try:
            db.session.add(feed)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return db.session.query(Feed).filter_by(ap_profile_id=activity_json['id'].lower()).one()

        # add the owners as feedmembers
        for ou in owner_users:
            fm = FeedMember(feed_id=feed.id, user_id=ou.id, is_owner=True)
            db.session.add(fm)
            db.session.commit()

        # add the communities from the remote /following list as feeditems
        for c in feed_following:
            fi = FeedItem(feed_id=feed.id,
                        community_id=c.id)
            feed.num_communities += 1
            db.session.add(fi)
            db.session.commit()

        if feed.icon_id:
            make_image_sizes(feed.icon_id, 60, 250, 'feeds')
        if feed.image_id:
            make_image_sizes(feed.image_id, 700, 1600, 'feeds')

        if 'childFeeds' in activity_json:
            if isinstance(activity_json['childFeeds'], list):
                for child_feed in activity_json['childFeeds']:
                    populate_child_feed(feed.id, child_feed)
            else:
                # Only a list can be iterated as the collection of child feed
                # urls this loop means, and the three ways of getting that
                # wrong failed three different ways, all of them after the
                # Feed, its FeedMembers and its FeedItems had been committed.
                # null and any other scalar raised TypeError out of
                # actor_json_to_model. A string did not raise at all: it
                # iterated its own characters, and each single character
                # reached populate_child_feed, which resolves '~<char>@' and
                # reparents whatever feed answers to it -- in production N
                # failing celery tasks nobody reads, inline and visible only
                # under DEBUG. A mapping did not raise either: it iterated its
                # keys, so a peer could link child feeds through an object
                # this code never meant to accept. The isinstance test matches
                # the Group branch's `'tag' in activity_json and
                # isinstance(activity_json['tag'], list)`, and the warning is
                # here because the two silent cases would otherwise stay
                # silent.
                current_app.logger.warning(
                    f"actor_json_to_model: ignoring the 'childFeeds' of "
                    f"{activity_json['id']} -- it is a "
                    f"{type(activity_json['childFeeds']).__name__}, not a list, "
                    f"so no child feed is linked to this feed")
        return feed
    elif activity_is_type(activity_json, 'Blocklist'):
        blocklist = db.session.query(Blocklist).filter(Blocklist.ap_profile_id == activity_json['id'].lower()).first()
        if blocklist:
            return blocklist

        # find the owner. attributedTo is the owner's actor url, 'moderators' is a collection of them.
        owner = None
        if isinstance(activity_json.get('attributedTo'), str):
            owner = find_actor_or_create(activity_json['attributedTo'])
        elif _id_of(activity_json.get('moderators')):
            try:
                owners_data = get_request(_id_of(activity_json['moderators']), headers={'Accept': 'application/activity+json'})
                if owners_data.status_code == 200:
                    owners_json = owners_data.json()
                    if owners_json.get('orderedItems'):
                        owner = find_actor_or_create(owners_json['orderedItems'][0])
                owners_data.close()
            except Exception:
                owner = None
        if owner is None or not isinstance(owner, User):
            return None

        # `endpoints` may lack sharedInbox or be a URI (as for a Person, Group or Feed): read once, own inbox otherwise
        shared_inbox = shared_inbox_of(activity_json)
        blocklist = Blocklist(user_id=owner.id,
                              title=activity_json.get('name', activity_json['preferredUsername']).strip(),
                              machine_name=activity_json['preferredUsername'].strip().lower(),
                              created_at=activity_json['published'] if 'published' in activity_json else utcnow(),
                              last_edit=activity_json['updated'] if 'updated' in activity_json else utcnow(),
                              num_blocked=0,
                              subscriptions_count=0,
                              ap_id=f"{address[1:].lower()}@{server.lower()}" if address.startswith('%') else f"{address.lower()}@{server.lower()}",
                              ap_public_url=activity_json['id'],
                              ap_profile_id=activity_json['id'].lower(),
                              ap_preferred_username=activity_json['preferredUsername'],
                              ap_followers_url=activity_json.get('followers'),
                              ap_following_url=activity_json.get('following'),
                              ap_inbox_url=shared_inbox or activity_json['inbox'],
                              ap_outbox_url=activity_json.get('outbox'),
                              ap_moderators_url=_id_of(activity_json.get('moderators')) or None,
                              ap_fetched_at=utcnow(),
                              ap_domain=server.lower(),
                              public_key=activity_json['publicKey']['publicKeyPem'],
                              instance_id=find_instance_id(server, shared_inbox=shared_inbox)
                              )

        description_html = activity_json.get('summary') or ''
        if description_html:
            blocklist.description_html = allowlist_html(description_html)
            if 'source' in activity_json and activity_json['source'].get('mediaType') == 'text/markdown':
                blocklist.description = activity_json['source']['content']
                blocklist.description_html = markdown_to_html(blocklist.description)  # prefer Markdown if provided, overwrite version obtained from HTML
            else:
                blocklist.description = html_to_text(blocklist.description_html)

        try:
            db.session.add(blocklist)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return db.session.query(Blocklist).filter_by(ap_profile_id=activity_json['id'].lower()).one()

        # get the accounts on the list, from the remote blocklist's /following collection. Nobody here is subscribed
        # yet so this won't create any UserBlocks.

        from app.shared.blocklist import sync_remote_blocklist_items  # cycle: app.shared.blocklist reaches app.blocklist, whose routes import from this module
        sync_remote_blocklist_items(blocklist)

        return blocklist


MAX_GALLERY_IMAGES = 20  # extra images kept per post; a peer chooses how many it sends


def gallery_attachments(request_json: dict, primary_urls) -> list:
    """The image attachments of a peer's object other than the post's own image.

    Pixelfed and Mastodon send an album as several `attachment` entries
    (`Document` or `Image`, `mediaType` image/*, `name` the alt text). new_post
    keeps the first as post.url/post.image; the rest are returned here, in order,
    as {'url', 'alt_text', 'width', 'height'}. Only http(s) urls are kept.

    An object with a Link attachment is a link post. One image beside it is its
    preview (Mbin) and is not an album; two or more are (Friendica), and all of
    them are returned, the Link staying post.url.
    """
    attachments = request_json['object'].get('attachment')
    if isinstance(attachments, dict):
        attachments = [attachments]
    if not isinstance(attachments, list):
        return []
    attachments = attachments[:MAX_MEDIA_URL_ENTRIES]   # a peer chooses how many it sends
    has_link = any(_as_dict(attachment).get('type') == 'Link' for attachment in attachments)
    seen = {url for url in primary_urls if url}
    found = []
    for attachment in attachments:
        attachment = _as_dict(attachment)
        if attachment.get('type') not in ('Image', 'Document'):
            continue
        url = _as_url(attachment.get('url'), 1024)
        if not url or url in seen or not url_is_storable(url):
            continue
        # No is_image_url() fallback: it HEADs the peer for an extensionless url
        media_type = attachment.get('mediaType')
        if attachment['type'] != 'Image' and not (isinstance(media_type, str) and media_type.startswith('image/')):
            continue
        seen.add(url)
        alt_text = attachment.get('name')
        found.append({'url': url,
                      'alt_text': storable_alt_text(alt_text),
                      'width': _as_int(attachment.get('width'), None),
                      'height': _as_int(attachment.get('height'), None)})
    if has_link and len(found) < 2:
        return []  # a link post with its one preview image (Mbin): the image is not an album
    return found[:MAX_GALLERY_IMAGES]


def gallery_image_is_blocked(image: dict) -> bool:
    """Whether a gallery image (an entry of gallery_attachments) matches a blocked
    image, hashing it as new_post hashes the post's own image. The hash is kept in
    image['hash'] (None when no IMAGE_HASHING_ENDPOINT is configured or the
    endpoint gave none), so an image is hashed once."""
    if 'hash' not in image:
        image['hash'] = retrieve_image_hash(image['url']) if current_app.config['IMAGE_HASHING_ENDPOINT'] else None
    return bool(image['hash']) and hash_matches_blocked_image(image['hash'])


def set_post_gallery(post: Post, request_json: dict, low_quality: bool = False, images: list = None):
    """Make `post.gallery` the album `request_json` carries, replacing what it held (spec 2026-11-01).

    An image or gallery post with two or more pictures is a gallery post (G-1) whose gallery holds every picture,
    the first being the post's image, at post_file weights 0, 1, 2, ... (G-2); with one picture it is an image post
    with no gallery. A link post keeps the images beside its link (Friendica) at weights 1, 2, ... Each image is
    sized by make_image_sizes, as the post's own image is. `images` is gallery_attachments' answer when the caller
    already has it (new_post hashes them before the post exists). An image matching a blocked image is not stored:
    new_post refuses the whole post for one, so this only drops one an Update brings, remembering its url (a
    post_file row of GALLERY_BLOCKED_WEIGHT) so an unchanged album is not rebuilt.
    """
    first_weight = 1
    if post.type in (POST_TYPE_IMAGE, POST_TYPE_GALLERY) and post.image is not None and post.image.source_url:
        if images is None:
            images = gallery_attachments(request_json, [post.url, post.image.source_url])
        if images:
            first = post.image
            images = [{'url': first.source_url, 'alt_text': first.alt_text, 'width': first.width,
                       'height': first.height, 'hash': first.hash}] + images
            post.type = POST_TYPE_GALLERY
            first_weight = 0
        else:
            post.type = POST_TYPE_IMAGE
    elif post.type == POST_TYPE_LINK:
        if images is None:
            images = gallery_attachments(request_json, [post.url, post.image.source_url if post.image else None])
    else:
        images = []

    # Rows of an earlier blocked image weigh GALLERY_BLOCKED_WEIGHT: an image in that memory is not hashed
    # again, and an album that is otherwise unchanged is left alone
    rows = db.session.execute(post_file.select().where(post_file.c.post_id == post.id)).all()
    old_files = {file.id: file for file in File.query.filter(File.id.in_([row.file_id for row in rows])).all()}
    known_blocked = {old_files[row.file_id].source_url: old_files[row.file_id]
                     for row in rows if row.weight == GALLERY_BLOCKED_WEIGHT}
    incoming_urls = {extra['url'] for extra in images}
    wanted = [extra for extra in images if extra['url'] not in known_blocked]

    # The same images in the same order (an Update editing the text, or the alt
    # text): keep the files, which are already sized and hashed
    current = post.gallery.all()
    if [file.source_url for file in current] == [extra['url'] for extra in wanted]:
        for file, extra in zip(current, wanted):
            file.alt_text = extra['alt_text']
        for url in set(known_blocked) - incoming_urls:  # no longer in the album: forget it
            forget = known_blocked[url]
            db.session.execute(post_file.delete().where(post_file.c.file_id == forget.id))
            db.session.delete(forget)
        db.session.commit()
        return

    for row in rows:
        if row.weight != GALLERY_BLOCKED_WEIGHT or old_files[row.file_id].source_url not in incoming_urls:
            db.session.execute(post_file.delete().where(post_file.c.file_id == row.file_id))
            old_files[row.file_id].delete_from_disk()
            db.session.delete(old_files[row.file_id])

    kept = []
    for extra in wanted:
        if gallery_image_is_blocked(extra):
            blocked = File(source_url=extra['url'], hash=extra['hash'])
            db.session.add(blocked)
            db.session.flush()
            db.session.execute(post_file.insert().values(post_id=post.id, file_id=blocked.id, weight=GALLERY_BLOCKED_WEIGHT))
        else:
            kept.append(extra)
    images = kept
    for weight, extra in enumerate(images, start=first_weight):
        file = File(source_url=extra['url'], alt_text=extra['alt_text'],
                    width=extra['width'], height=extra['height'], hash=extra['hash'])
        db.session.add(file)
        db.session.flush()
        db.session.execute(post_file.insert().values(post_id=post.id, file_id=file.id, weight=weight))
        if get_setting('cache_remote_images_locally', True):
            make_image_sizes(file.id, 512, 1200, 'posts', low_quality)
    post.gallery_count = len(images)
    db.session.commit()


# Save two different versions of a File, after downloading it from file.source_url. Set a width parameter to None to avoid generating one of that size
def make_image_sizes(file_id, thumbnail_width=50, medium_width=120, directory='posts', toxic_community=False):
    if current_app.debug:
        make_image_sizes_async(file_id, thumbnail_width, medium_width, directory, toxic_community)
    else:
        make_image_sizes_async.apply_async(args=(file_id, thumbnail_width, medium_width, directory, toxic_community),
                                           countdown=randint(1, 10))  # Delay by up to 10 seconds so servers do not experience a stampede of requests all in the same second


LOCAL_UPLOAD_SIZES = {'icon': (60, 250), 'image': (700, 1600)}   # as refresh_community_profile_task sizes them


def replace_local_upload(community_id: int, column: str, file_id: int) -> None:
    if current_app.debug:
        replace_local_upload_task(community_id, column, file_id)
    else:
        replace_local_upload_task.apply_async(args=(community_id, column, file_id), countdown=randint(1, 10))


@celery.task
def replace_local_upload_task(community_id: int, column: str, file_id: int) -> None:
    """Replace a LOCAL community's uploaded `column` ('icon' or 'image') with File `file_id`, the remote image a
    moderator's pushed document named (residual R3 item 1), as replacing it through the web edit path does.

    R3 fix 1: the upload is replaced only once the new image has been fetched, and deleted from disk only after the
    swap is committed. A failed fetch leaves the upload on disk and referenced, and the new row is dropped."""
    try:
        make_image_sizes_async(file_id, *LOCAL_UPLOAD_SIZES[column], 'communities', False)
    except Exception as error:   # an unreadable image is a failed fetch, not a task failure
        current_app.logger.warning(f'replace_local_upload_task: fetching file {file_id} failed: {error!r}')
    session = get_task_session()
    try:
        with patch_db_session(session):
            community = session.get(Community, community_id)
            replacement = session.get(File, file_id)
            if replacement is None:
                return
            if community is None or not replacement.file_path:   # not fetched: the upload stays as it was
                session.delete(replacement)
                session.commit()
                return
            old = getattr(community, column)
            # a detached copy: delete-orphan drops the old row at the commit, and its paths are needed after it
            # it keeps the old row's name and marks, by which it is ours to remove (File._may_remove_written), and the
            # old row's id, so that the check for other records naming its files still runs once the row is gone
            doomed = File(id=old.id, file_path=old.file_path, thumbnail_path=old.thumbnail_path, file_name=old.file_name,
                          thumbnail_written_by_us=old.thumbnail_written_by_us,
                          file_written_by_us=old.file_written_by_us) \
                if old is not None else None
            setattr(community, column, replacement)
            session.commit()
            if doomed is not None:
                doomed.delete_from_disk()
    finally:
        session.close()   # rolls back anything uncommitted: an exception leaves the upload as it was


SKIPPED = 'skipped'   # an image the resizer leaves as it is, on purpose


@celery.task
def make_image_sizes_async(file_id, thumbnail_width, medium_width, directory, toxic_community):
    """Copy a peer's image at our sizes. When no copy came of it, other than on purpose (a GIF keeps its animation, an
    SVG needs no resizing), mark the image so feeds stop loading the original (File.local_copy_failed)."""
    try:
        outcome = _make_image_sizes(file_id, thumbnail_width, medium_width, directory, toxic_community)
    except Exception:
        _note_no_local_copy(file_id)
        raise
    if outcome != SKIPPED:
        _note_no_local_copy(file_id)


def _note_no_local_copy(file_id) -> None:
    session = get_task_session()
    try:
        session.execute(text('UPDATE "file" SET local_copy_failed = true WHERE id = :file_id AND source_url IS NOT NULL '
                             'AND file_path IS NULL AND thumbnail_path IS NULL'), {'file_id': file_id})
        session.commit()
    finally:
        session.close()


def _make_image_sizes(file_id, thumbnail_width, medium_width, directory, toxic_community):
    with current_app.app_context():
        original_directory = directory
        session = get_task_session()
        try:
            with patch_db_session(session):
                file: File = session.get(File, file_id)
                if file and file.source_url:
                    if file.source_url.endswith('.gif'):    # don't resize gifs, it breaks their animation (an avif is resized: v1.9.3's skip would keep its EXIF and skip the checks below)
                        return SKIPPED
                    try:
                        # a Celery task, off the request and inbox paths: a lost thumbnail is permanent, so retry
                        source_image_response = get_request(file.source_url, max_bytes=REMOTE_IMAGE_MAX_BYTES,
                                                            max_seconds=MEDIA_MAX_SECONDS, retry=True)
                    except:
                        pass
                    else:
                        if (source_image_response.status_code == 404 or source_image_response.status_code == 500) and '/api/v3/image_proxy' in file.source_url:
                            source_image_response.close()
                            # Lemmy failed to retrieve the image but we might have better luck. Example source_url: https://slrpnk.net/api/v3/image_proxy?url=https%3A%2F%2Fi.guim.co.uk%2Fimg%2Fmedia%2F24e87cb4d730141848c339b3b862691ca536fb26%2F0_164_3385_2031%2Fmaster%2F3385.jpg%3Fwidth%3D1200%26height%3D630%26quality%3D85%26auto%3Dformat%26fit%3Dcrop%26overlay-align%3Dbottom%252Cleft%26overlay-width%3D100p%26overlay-base64%3DL2ltZy9zdGF0aWMvb3ZlcmxheXMvdGctZGVmYXVsdC5wbmc%26enable%3Dupscale%26s%3D0ec9d25a8cb5db9420471054e26cfa63
                            # The un-proxied image url is the query parameter called 'url'
                            parsed_url = urlparse(file.source_url)
                            query_params = parse_qs(parsed_url.query)
                            if 'url' in query_params:
                                url_value = query_params['url'][0]
                                source_image_response = get_request(url_value, max_bytes=REMOTE_IMAGE_MAX_BYTES,
                                                                    max_seconds=MEDIA_MAX_SECONDS, retry=True)
                            else:
                                source_image_response = None
                        if source_image_response and source_image_response.status_code == 200:
                            content_type = source_image_response.headers.get('content-type')
                            if content_type:
                                if content_type.startswith('image') or (content_type == 'application/octet-stream' and file.source_url.endswith('.avif')):
                                    source_image = source_image_response.content
                                    source_image_response.close()

                                    # detect AI image posts
                                    if directory == 'posts':
                                        if ai_image := inspect_image_c2pa(source_image, content_type):
                                            if ai_image['c2pa']['ai_generated']:
                                                session.execute(text('UPDATE "post" SET ai_generated = true WHERE image_id = :file_id AND ai_generated is false'), {
                                                    'file_id': file.id
                                                })

                                    # content type headers often are just 'image/jpeg' but sometimes 'image/jpeg;charset=utf8'
                                    # `str.split('/')` always returns a
                                    # non-empty list, so the `if
                                    # content_type_parts:` that used to wrap
                                    # this -- with an `else` deriving the
                                    # extension from the url instead -- could
                                    # never take its second arm.

                                    # Remove ;charset=whatever
                                    main_part = content_type.split(';')[0]

                                    # Split the main part on the '/' character and take the second part
                                    file_ext = '.' + main_part.split('/')[1].lower()
                                    file_ext = file_ext.strip()  # just to be sure

                                    if file_ext == '.jpeg':
                                        file_ext = '.jpg'
                                    elif file_ext == '.svg+xml':
                                        return SKIPPED  # no need to resize SVG images
                                    elif file_ext == '.octet-stream':
                                        file_ext = '.avif'

                                    new_filename = gibberish(15)

                                    # set up the storage directory
                                    if store_files_in_s3():
                                        directory = 'app/static/tmp'
                                    else:
                                        directory = f'app/static/media/{directory}/' + new_filename[0:2] + '/' + new_filename[2:4]
                                    ensure_directory_exists(directory)

                                    # file path and names to store the resized images on disk
                                    final_place = os.path.join(directory, new_filename + file_ext)
                                    final_place_thumbnail = os.path.join(directory, new_filename + '_thumbnail.webp')

                                    # Load image data into Pillow
                                    image = Image.open(BytesIO(source_image))
                                    refuse_over_remote_thumbnail_cap(image)
                                    image = ImageOps.exif_transpose(image)
                                    img_width = image.width

                                    boto3_session = None
                                    s3 = None

                                    # Use environment variables to determine medium and thumbnail format and quality.
                                    # But for communities and users directories, preserve original file type.
                                    if original_directory in ['communities', 'users']:
                                        # Preserve original format by using the file extension
                                        if file_ext.lower() in ['.jpg', '.jpeg']:
                                            medium_image_format = 'JPEG'
                                            thumbnail_image_format = 'JPEG'
                                        elif file_ext.lower() == '.png':
                                            medium_image_format = 'PNG'
                                            thumbnail_image_format = 'PNG'
                                        elif file_ext.lower() == '.webp':
                                            medium_image_format = 'WEBP'
                                            thumbnail_image_format = 'WEBP'
                                        elif file_ext.lower() == '.avif':
                                            medium_image_format = 'AVIF'
                                            thumbnail_image_format = 'AVIF'
                                        else:
                                            # Default to PNG for other formats
                                            medium_image_format = 'PNG'
                                            thumbnail_image_format = 'PNG'
                                    else:
                                        medium_image_format = current_app.config['MEDIA_IMAGE_MEDIUM_FORMAT']
                                        thumbnail_image_format = current_app.config['MEDIA_IMAGE_THUMBNAIL_FORMAT']
                                    medium_image_quality = current_app.config['MEDIA_IMAGE_MEDIUM_QUALITY']
                                    thumbnail_image_quality = current_app.config['MEDIA_IMAGE_THUMBNAIL_QUALITY']

                                    final_ext = file_ext.lower()  # track file extension for conversion
                                    thumbnail_ext = file_ext.lower()

                                    # Resize the image to medium
                                    if medium_width:
                                        # `medium_image` is assigned here and
                                        # read unconditionally below. An image
                                        # already narrower than `medium_width`,
                                        # on an instance that has configured no
                                        # medium format, took neither arm and
                                        # the save was
                                        # `UnboundLocalError: cannot access
                                        # local variable 'medium_image'` -- so
                                        # no medium copy, no thumbnail and no
                                        # dimensions for any small image.
                                        medium_image = image.copy()
                                        if img_width > medium_width or medium_image_format:
                                            if (medium_image_format == 'JPEG' or final_ext in ['.jpg', '.jpeg']):
                                                medium_image = to_srgb(medium_image)
                                            else:
                                                medium_image = medium_image.convert('RGBA')
                                            medium_image.thumbnail((medium_width, sys.maxsize), resample=Image.LANCZOS)

                                        kwargs = {}
                                        if medium_image_format:
                                            kwargs['format'] = medium_image_format.upper()
                                            final_ext = '.' + medium_image_format.lower()
                                            final_place = os.path.splitext(final_place)[0] + final_ext
                                        if medium_image_quality:
                                            kwargs['quality'] = int(medium_image_quality)

                                        save_image_without_metadata(medium_image, final_place, optimize=True, **kwargs)

                                        if store_files_in_s3():
                                            content_type = guess_mime_type(final_place)
                                            extra_args = {'ContentType': content_type}
                                            if current_app.config.get('S3_STORAGE_CLASS'):
                                                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                                            if current_app.config.get('S3_PUBLIC_ACL'):
                                                extra_args['ACL'] = 'public-read'
                                            boto3_session = boto3.session.Session()
                                            s3 = boto3_session.client(
                                                service_name='s3',
                                                region_name=current_app.config['S3_REGION'],
                                                endpoint_url=current_app.config['S3_ENDPOINT'],
                                                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                                                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                                            )
                                            s3.upload_file(final_place, current_app.config['S3_BUCKET'],
                                                           original_directory + '/' +
                                                           new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext,
                                                           ExtraArgs=extra_args)
                                            os.unlink(final_place)
                                            final_place = f"https://{current_app.config['S3_PUBLIC_URL']}/{original_directory}/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                                          '/' + new_filename + final_ext

                                        file.file_path = final_place
                                        file.file_written_by_us = True   # our resizer wrote it (follow-up F3)
                                        file.width = medium_image.width
                                        file.height = medium_image.height

                                    # Resize the image to a thumbnail (webp)
                                    if thumbnail_width:
                                        thumbnail_image = image.copy()
                                        if thumbnail_image_format == 'JPEG':
                                            thumbnail_image = to_srgb(thumbnail_image)
                                        else:
                                            thumbnail_image = thumbnail_image.convert('RGBA')
                                        if img_width > thumbnail_width:
                                            thumbnail_image.thumbnail((thumbnail_width, thumbnail_width), resample=Image.LANCZOS)

                                        kwargs = {}
                                        if thumbnail_image_format:
                                            kwargs['format'] = thumbnail_image_format.upper()
                                            thumbnail_ext = '.' + thumbnail_image_format.lower()
                                            final_place_thumbnail = os.path.splitext(final_place_thumbnail)[0] + thumbnail_ext
                                        if thumbnail_image_quality:
                                            kwargs['quality'] = int(thumbnail_image_quality)

                                        save_image_without_metadata(thumbnail_image, final_place_thumbnail, optimize=True, **kwargs)

                                        if store_files_in_s3():
                                            content_type = guess_mime_type(final_place_thumbnail)
                                            extra_args = {'ContentType': content_type}
                                            if current_app.config.get('S3_STORAGE_CLASS'):
                                                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                                            if current_app.config.get('S3_PUBLIC_ACL'):
                                                extra_args['ACL'] = 'public-read'
                                            if boto3_session is None and s3 is None:
                                                boto3_session = boto3.session.Session()
                                                s3 = boto3_session.client(
                                                    service_name='s3',
                                                    region_name=current_app.config['S3_REGION'],
                                                    endpoint_url=current_app.config['S3_ENDPOINT'],
                                                    aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                                                    aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                                                )
                                            s3.upload_file(final_place_thumbnail, current_app.config['S3_BUCKET'],
                                                           original_directory + '/' +
                                                           new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + '_thumbnail' + thumbnail_ext,
                                                           ExtraArgs=extra_args)
                                            os.unlink(final_place_thumbnail)
                                            final_place_thumbnail = f"https://{current_app.config['S3_PUBLIC_URL']}/{original_directory}/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                                                    '/' + new_filename + '_thumbnail' + thumbnail_ext
                                        file.thumbnail_path = final_place_thumbnail
                                        file.thumbnail_written_by_us = True   # our thumbnailer wrote it (follow-up F3)
                                        # `thumbnail_image`, not `image`. These
                                        # recorded the SOURCE image's size, so
                                        # every thumbnail this instance made was
                                        # described with the dimensions of the
                                        # full-size original -- the medium
                                        # branch above reads its own copy.
                                        file.thumbnail_width = thumbnail_image.width
                                        file.thumbnail_height = thumbnail_image.height

                                    if s3:
                                        s3.close()
                                    session.commit()

                                    # Alert regarding fascist meme content: when any domain's admins asked for it
                                    if any_domain('enable_chan_image_filter') and toxic_community and img_width < 2000:  # images > 2000px tend to be real photos instead of 4chan screenshots.
                                        if os.environ.get('ALLOW_4CHAN', None) is None:
                                            if current_app.config['CHAN_DETECTION_ENDPOINT'] == '':
                                                try:
                                                    image_text = pytesseract.image_to_string(
                                                        Image.open(BytesIO(source_image)).convert('L'), timeout=30)
                                                except Exception:
                                                    image_text = ''
                                                if 'Anonymous' in image_text and ('No.' in image_text or ' N0' in image_text):  # chan posts usually contain the text 'Anonymous' and ' No.12345'
                                                    post = session.query(Post).filter_by(image_id=file.id).first()
                                                    targets_data = {'gen': '0',
                                                                    'post_id': post.id,
                                                                    'orig_post_title': post.title,
                                                                    'orig_post_body': post.body,
                                                                    'suspect_user_id': post.user_id,
                                                                    'suspect_user_user_name': (
                                                                        post.author.stored_link() if post.author else ''),
                                                                    }
                                                    notification = Notification(title='Review this',
                                                                                user_id=1,
                                                                                author_id=post.user_id,
                                                                                url=post.slug,
                                                                                notif_type=NOTIF_REPORT,
                                                                                subtype='post_with_suspicious_image',
                                                                                targets=targets_data)
                                                    session.add(notification)
                                                    session.commit()
                                            else:
                                                resp = get_request(f'{current_app.config["CHAN_DETECTION_ENDPOINT"]}?url={file.source_url}')
                                                result = resp.json()
                                                resp.close()
                                                if 'confidence' in result and result['confidence'] > 0.8 and result['label'] == 'greentext':
                                                    if post := session.query(Post).filter_by(image_id=file.id).first():
                                                        targets_data = {'gen': '0',
                                                                        'post_id': post.id,
                                                                        'orig_post_title': post.title,
                                                                        'orig_post_body': post.body,
                                                                        'suspect_user_id': post.user_id,
                                                                        'suspect_user_user_name': (
                                                                            post.author.stored_link() if post.author else ''),
                                                                        }
                                                        notification = Notification(title='Review this',
                                                                                    user_id=1,
                                                                                    author_id=post.user_id,
                                                                                    url=post.slug,
                                                                                    notif_type=NOTIF_REPORT,
                                                                                    subtype='post_with_suspicious_image',
                                                                                    targets=targets_data)
                                                        session.add(notification)
                                                        session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def find_reply_parent(in_reply_to: str) -> Tuple[int, int, int]:
    parent_comment = post = None
    post_id = parent_comment_id = root_id = None

    # 'comment' is hint that in_reply_to was another comment
    if 'comment' in in_reply_to:
        parent_comment = PostReply.get_by_ap_id(in_reply_to)
        if parent_comment:
            parent_comment_id = parent_comment.id
            post_id = parent_comment.post_id
            root_id = parent_comment.root_id

    # 'post' is hint that in_reply_to was a post
    if not parent_comment and 'post' in in_reply_to:
        post = Post.get_by_ap_id(in_reply_to)
        if post:
            post_id = post.id

    # no hint in in_reply_to, or it was misleading (e.g. replies to nodebb comments have '/post/' in them)
    if not parent_comment and not post:
        parent_comment = PostReply.get_by_ap_id(in_reply_to)
        if parent_comment:
            parent_comment_id = parent_comment.id
            post_id = parent_comment.post_id
            root_id = parent_comment.root_id
        else:
            post = Post.get_by_ap_id(in_reply_to)
            if post:
                post_id = post.id

    return post_id, parent_comment_id, root_id


@cache.memoize(timeout=1200)  # 20 minutes
def _find_liked_object_id(ap_id: str) -> Union[Tuple[int, str], None]:
    """Cache only the object ID and type, not the full SQLAlchemy model.

    Returns a tuple of (id, class_name) or None if not found.
    This avoids Redis serialization issues with SQLAlchemy models.
    """

    if '/comment/' in ap_id:
        post_reply = db.session.query(PostReply.id).filter(PostReply.ap_id == ap_id).first()
        if post_reply and post_reply[0]:
            return (post_reply[0], 'PostReply')
    else:
        post = db.session.query(Post.id, Post.archived).filter(Post.ap_id == ap_id).first()
        if post and post[0]:
            if post[1]:
                return None
            return (post[0], 'Post')
        else:
            post_reply = db.session.query(PostReply.id).filter(PostReply.ap_id == ap_id).first()
            if post_reply and post_reply[0]:
                return (post_reply[0], 'PostReply')
    return None


def find_liked_object(ap_id) -> Union[Post, PostReply, None]:
    """Find a post or comment by ActivityPub ID (cached).

    This function caches the object ID in Redis and then fetches the fresh
    model from the database using primary key lookup for better performance.
    """
    # `'/comment/' in ap_id` below is `TypeError: argument of type 'NoneType'
    # is not iterable` for anything that is not a string, and the id comes
    # from `core_activity['object']['object']` on an Undo -- whatever the peer
    # put there, including nothing and including an object.
    if not isinstance(ap_id, str):
        return None
    # Try to get cached ID and type
    result = _find_liked_object_id(ap_id)

    if result:
        obj_id, obj_type = result
        # Fetch fresh model from database using primary key lookup (very fast)
        if obj_type == 'Post':
            post = db.session.get(Post, obj_id)
            if post and post.archived:
                return None
            return post
        elif obj_type == 'PostReply':
            return db.session.get(PostReply, obj_id)
    else:
        cache.delete_memoized(_find_liked_object_id, ap_id)

    return None


def find_reported_object(named) -> Union[User, Post, PostReply, None]:
    """What a Flag's object reports: an id, or a list of them (Mastodon names the reported account, then the
    reported statuses). The first post or comment named, else the first actor; an entry may be an object with an id."""
    entries = named if isinstance(named, list) else [named]
    ap_ids = [_id_of(entry) for entry in entries]
    ap_ids = [ap_id for ap_id in ap_ids if isinstance(ap_id, str) and ap_id]
    for ap_id in ap_ids:
        content = Post.get_by_ap_id(ap_id) or PostReply.get_by_ap_id(ap_id)
        if content:
            return content
    for ap_id in ap_ids:
        actor = find_actor_or_create(ap_id, create_if_not_found=False)
        if actor:
            return actor
    return None


# The width of Instance.inbox and Instance.shared_inbox
INSTANCE_INBOX_MAX = 256


def usable_instance_inbox(shared_inbox, domain: str) -> str | None:
    """`shared_inbox`, the sharedInbox an actor on `domain` names, when deliveries to that instance may go there: a
    non-empty string that fits the column and is trusted for `domain` as the actor's own was (inbox_trusted)."""
    if isinstance(shared_inbox, str) and shared_inbox and len(shared_inbox) <= INSTANCE_INBOX_MAX \
            and inbox_trusted(shared_inbox, domain):
        return shared_inbox
    return None


def learn_shared_inbox(instance_id, shared_inbox) -> None:
    """Deliver to `instance_id` at `shared_inbox`, the sharedInbox one of its actors names, from now on (P1, Pixelfed
    spike 2026-10-28). The instance's /inbox is only find_instance_id's guess, and new_instance_profile_task keeps a
    learned one over its own. The caller commits."""
    instance = db.session.get(Instance, instance_id) if instance_id else None
    if instance is not None and usable_instance_inbox(shared_inbox, instance.domain):
        instance.inbox = instance.shared_inbox = shared_inbox


def find_instance_id(server, shared_inbox=None):
    """The id of `server`'s instance row, made sparse (and its details fetched in the background) when there is none
    yet. `shared_inbox` is the sharedInbox of the actor that brought `server` up, if it named one: deliveries to the
    instance go there rather than to the /inbox guess (P1). Every follower fan-out posts to `instance.inbox`, and a
    peer's shared inbox need not be /inbox: Pixelfed's is /f/inbox, behind an HTML homepage."""
    if not server:
        return None
    server = server.strip().lower()
    instance = db.session.query(Instance).filter_by(domain=server).first()
    if instance:
        learn_shared_inbox(instance.id, shared_inbox)
        return instance.id
    else:
        # Our instance does not know about {server} yet. Initially, create a sparse row in the 'instance' table and spawn a background
        # task to update the row with more details later
        learned = usable_instance_inbox(shared_inbox, server)
        new_instance = Instance(domain=server, software='unknown', inbox=learned or f'https://{server}/inbox',
                                shared_inbox=learned, created_at=utcnow())

        try:
            db.session.add(new_instance)
            db.session.commit()
        except IntegrityError:
            # D1425. This returned the Instance OBJECT while every other path in this function
            # returns an id -- so the one arm that fires when two inbox workers meet the same
            # new peer at once handed its caller something no caller expects. Every one of them
            # assigns the result to an `instance_id` and uses it as a foreign key or compares
            # it to `InstanceBan.instance_id`, which is a different value and a different type.
            db.session.rollback()
            return db.session.query(Instance).filter_by(domain=server).one().id

        # Spawn background task to fill in more details
        new_instance_profile(new_instance.id)

        return new_instance.id


def find_instance_by_domain(server):
    server = server.strip().lower()
    return db.session.query(Instance).filter_by(domain=server).first()


def new_instance_profile(instance_id: int):
    if instance_id:
        if current_app.debug:
            new_instance_profile_task(instance_id)
        else:
            new_instance_profile_task.apply_async(args=(instance_id,), countdown=randint(1, 10))


@celery.task
def new_instance_profile_task(instance_id: int):
    session = get_task_session()
    try:
        with patch_db_session(session):
            instance: Instance = session.get(Instance, instance_id)
            if instance_id in hosted_instance_ids():
                return   # one of our own domains: it has no inbox to learn, and is never fetched over HTTP
            protocol = 'https'
            try:
                # the root is often an HTML homepage, so it gets a page's cap, not an AP document's
                instance_data = get_request(f"{protocol}://{instance.domain}", headers={'Accept': AP_FETCH_ACCEPT},
                                            max_bytes=PAGE_MAX_BYTES, retry=True)
            except:
                try:
                    instance_data = get_request(f"http://{instance.domain}", headers={'Accept': AP_FETCH_ACCEPT},
                                                max_bytes=PAGE_MAX_BYTES, retry=True)
                    protocol = 'http'
                except:
                    return
            if instance_data.status_code == 200:
                try:
                    instance_json = instance_data.json()
                    instance_data.close()
                except Exception:
                    instance_json = {}
                if 'type' in instance_json and instance_json['type'] == 'Application':
                    instance.inbox = instance_json['inbox'] if 'inbox' in instance_json else f"{protocol}://{instance.domain}/inbox"
                    # An inbox on another host, or one that is not a string, is not the instance's to name (owner
                    # ruling, 2026-10-11, interop C1): its announces are delivered here. Its /inbox is assumed
                    # instead, as for a document naming none.
                    if not isinstance(instance.inbox, str) or host_of(instance.inbox) != host_of(f'//{instance.domain}'):
                        current_app.logger.warning(f'Instance {instance.domain} named an inbox on another host: '
                                                   f'{instance.inbox!r}')
                        instance.inbox = f"{protocol}://{instance.domain}/inbox"
                    # `'outbox' in instance_json`, as the line above already
                    # does for the inbox: this is another instance's actor
                    # document, and one without an outbox was a KeyError that
                    # killed the task -- so nothing about that instance was
                    # ever learned, not even its software.
                    if 'outbox' in instance_json:
                        instance.outbox = instance_json['outbox']
                else:  # it's pretty much always /inbox so just assume that it is for whatever this instance is running
                    instance.inbox = f"{protocol}://{instance.domain}/inbox"
                instance.inbox = instance.shared_inbox or instance.inbox   # what its actors name beats any guess (P1)
                instance.updated_at = utcnow()
                session.commit()

                # retrieve list of Admins from /api/v3/site, update InstanceRole
                try:
                    response = get_request(f'{protocol}://{instance.domain}/api/v3/site', retry=True)
                except:
                    response = None

                if response and response.status_code == 200:
                    try:
                        instance_data = response.json()
                    except:
                        instance_data = None
                    finally:
                        response.close()

                    if instance_data:
                        if 'admins' in instance_data:
                            admin_profile_ids = []
                            for admin in instance_data['admins']:
                                # Whatever /api/v3/site answered. An entry
                                # without a person, or a person without an
                                # actor_id, was a KeyError.
                                if not isinstance(admin, dict) or not isinstance(admin.get('person'), dict) \
                                        or not admin['person'].get('actor_id'):
                                    continue
                                admin_profile_ids.append(admin['person']['actor_id'].lower())
                                user = find_actor_or_create(admin['person']['actor_id'], retry=True)
                                if user and not instance.user_is_admin(user.id):
                                    new_instance_role = InstanceRole(instance_id=instance.id, user_id=user.id, role='admin')
                                    session.add(new_instance_role)
                                    session.commit()
                            # remove any InstanceRoles that are no longer part of instance-data['admins']
                            for instance_admin in session.query(InstanceRole).filter_by(instance_id=instance.id):
                                if instance_admin.user.profile_id() not in admin_profile_ids:
                                    session.query(InstanceRole).filter(
                                        InstanceRole.user_id == instance_admin.user.id,
                                        InstanceRole.instance_id == instance.id,
                                        InstanceRole.role == 'admin').delete()
                                    session.commit()
            elif instance_data.status_code == 406 or instance_data.status_code == 404:  # Mastodon and PeerTube do 406, a.gup.pe does 404
                instance.inbox = instance.shared_inbox or f"{protocol}://{instance.domain}/inbox"   # as above (P1)
                instance.updated_at = utcnow()
                session.commit()

            headers = {'Accept': 'application/activity+json'}
            try:
                nodeinfo = get_request(f"{protocol}://{instance.domain}/.well-known/nodeinfo", headers=headers, retry=True)
                if nodeinfo.status_code == 200:
                    nodeinfo_json = nodeinfo.json()
                    for links in nodeinfo_json['links']:
                        if isinstance(links, dict) and 'rel' in links and (
                                links['rel'] == 'http://nodeinfo.diaspora.software/ns/schema/2.0' or  # most platforms except KBIN and Lemmy v0.19.4
                                links['rel'] == 'https://nodeinfo.diaspora.software/ns/schema/2.0' or  # KBIN
                                links['rel'] == 'http://nodeinfo.diaspora.software/ns/schema/2.1'):  # Lemmy v0.19.4+ (no 2.0 back-compat provided here)
                            try:
                                time.sleep(0.1)
                                node = get_request(links['href'], headers=headers, retry=True)
                                if node.status_code == 200:
                                    node_json = node.json()
                                    if 'software' in node_json:
                                        instance.software = node_json['software']['name'].lower()
                                        instance.version = node_json['software']['version']
                                        instance.nodeinfo_href = links['href']
                                        session.commit()
                                        break  # most platforms (except Lemmy v0.19.4) that provide 2.1 also provide 2.0 - there's no need to check both
                            except:
                                return
            except:
                return
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def delete_post_or_comment(deletor, to_delete, store_ap_json, request_json, reason):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    community = to_delete.community
    if (to_delete.user_id == deletor.id or
            (deletor.instance_id == to_delete.author.instance_id and deletor.is_instance_admin()) or
            community.is_moderator(deletor) or
            community.is_instance_admin(deletor)):
        if isinstance(to_delete, Post):
            with app_pkg.redis_client.lock(f"lock:post:{to_delete.id}", timeout=20, blocking_timeout=20):
                to_delete.deleted = True
                to_delete.deleted_by = deletor.id
                db.session.commit()
                if to_delete.url and to_delete.cross_posts is not None:
                    to_delete.calculate_cross_posts(delete_only=True)
            with app_pkg.redis_client.lock(f"lock:community:{community.id}", timeout=10, blocking_timeout=6):
                community.post_count -= 1
                adjust_domain_post_count(to_delete, -1)  # D1362
            with app_pkg.redis_client.lock(f"lock:user:{to_delete.user_id}", timeout=10, blocking_timeout=6):
                to_delete.author.post_count -= 1
                db.session.commit()
            if to_delete.author.id != deletor.id:
                add_to_modlog('delete_post', actor=deletor, target_user=to_delete.author, reason=reason,
                              community=community, post=to_delete,
                              link_text=shorten_string(to_delete.title), link=f'post/{to_delete.id}')
            # remove any notifications about the post
            notifs = db.session.query(Notification).filter(Notification.targets.op("->>")("post_id").cast(Integer) == to_delete.id)
            for notif in notifs:
                if notif.notif_type in NOTIFS_KEPT_WHEN_POST_GOES:
                    continue
                db.session.delete(notif)
            db.session.commit()
        elif isinstance(to_delete, PostReply):
            with app_pkg.redis_client.lock(f"lock:post_reply:{to_delete.id}", timeout=10, blocking_timeout=6):
                to_delete.deleted = True
                to_delete.deleted_by = deletor.id
                if to_delete.path and len(to_delete.path) > 1:
                    db.session.execute(text('update post_reply set child_count = child_count - 1 where id in :parents'),
                                       {'parents': tuple(to_delete.path[:-1])})
                db.session.commit()
            with app_pkg.redis_client.lock(f"lock:user:{to_delete.user_id}", timeout=10, blocking_timeout=6):
                to_delete.author.post_reply_count -= 1
                db.session.commit()
                if not to_delete.author.bot:
                    with app_pkg.redis_client.lock(f"lock:post:{to_delete.post_id}", timeout=10, blocking_timeout=6):
                        to_delete.post.reply_count -= 1
                        if to_delete.post.reply_count_cross_posted:
                            to_delete.post.reply_count_cross_posted -= 1
                        db.session.commit()
            # D1361. `community.post_reply_count` used to be decremented out here,
            # outside the `if not ... .bot` gate -- but `new_reply` only
            # INCREMENTS it for a non-bot (app/models.py, `if not user.bot:`), and
            # `app/shared/reply.py`'s local delete keeps it inside the gate. So
            # every bot reply deleted through federation took one off a count it had
            # never been added to. Measured: a community at 0 went to -1.
            if not to_delete.author.bot:
                with app_pkg.redis_client.lock(f"lock:community:{community.id}", timeout=10, blocking_timeout=6):
                    community.post_reply_count -= 1
                    db.session.commit()

            if to_delete.author.id != deletor.id:
                add_to_modlog('delete_post_reply', actor=deletor, target_user=to_delete.author, reason=reason,
                              community=community, post=to_delete.post, reply=to_delete,
                              link_text=f'comment on {shorten_string(to_delete.post.title)}',
                              link=f'post/{to_delete.post.id}#comment_{to_delete.id}')
        log_incoming_ap(id, APLOG_DELETE, APLOG_SUCCESS, saved_json)
        return True
    else:
        log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Deletor did not have permisson')
        return False


def restore_post_or_comment(restorer, to_restore, store_ap_json, request_json, reason):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    community = to_restore.community
    if (to_restore.user_id == restorer.id or
            (restorer.instance_id == to_restore.author.instance_id and restorer.is_instance_admin()) or
            community.is_moderator(restorer) or
            community.is_instance_admin(restorer)):
        # The same locks delete_post_or_comment takes around the same counters (D202)
        if isinstance(to_restore, Post):
            with app_pkg.redis_client.lock(f"lock:post:{to_restore.id}", timeout=10, blocking_timeout=6):
                to_restore.deleted = False
                to_restore.deleted_by = None
                if to_restore.url:
                    to_restore.calculate_cross_posts()
                db.session.commit()
            with app_pkg.redis_client.lock(f"lock:community:{community.id}", timeout=10, blocking_timeout=6):
                community.post_count += 1
                adjust_domain_post_count(to_restore, 1)  # D1362
            with app_pkg.redis_client.lock(f"lock:user:{to_restore.user_id}", timeout=10, blocking_timeout=6):
                to_restore.author.post_count += 1
                db.session.commit()
            if to_restore.author.id != restorer.id:
                add_to_modlog('restore_post', actor=restorer, target_user=to_restore.author, reason=reason,
                              community=community, post=to_restore,
                              link_text=shorten_string(to_restore.title), link=f'post/{to_restore.id}')

        elif isinstance(to_restore, PostReply):
            with app_pkg.redis_client.lock(f"lock:post_reply:{to_restore.id}", timeout=10, blocking_timeout=6):
                to_restore.deleted = False
                to_restore.deleted_by = None
                if to_restore.path and len(to_restore.path) > 1:
                    db.session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                                       {'parents': tuple(to_restore.path[:-1])})
                db.session.commit()
            with app_pkg.redis_client.lock(f"lock:user:{to_restore.user_id}", timeout=10, blocking_timeout=6):
                to_restore.author.post_reply_count += 1
                db.session.commit()
                if not to_restore.author.bot:
                    with app_pkg.redis_client.lock(f"lock:post:{to_restore.post_id}", timeout=10, blocking_timeout=6):
                        to_restore.post.reply_count += 1
                        if to_restore.post.reply_count_cross_posted is not None:
                            to_restore.post.reply_count_cross_posted += 1
                        db.session.commit()
            if not to_restore.author.bot:
                with app_pkg.redis_client.lock(f"lock:community:{community.id}", timeout=10, blocking_timeout=6):
                    community.post_reply_count += 1  # D1361, as in the delete above
                    db.session.commit()
            if to_restore.author.id != restorer.id:
                add_to_modlog('restore_post_reply', actor=restorer, target_user=to_restore.author, reason=reason,
                              community=community, post=to_restore.post, reply=to_restore,
                              link_text=f'comment on {shorten_string(to_restore.post.title)}',
                              link=f'post/{to_restore.post_id}#comment_{to_restore.id}')
        log_incoming_ap(id, APLOG_UNDO_DELETE, APLOG_SUCCESS, saved_json)
        return True
    else:
        log_incoming_ap(id, APLOG_UNDO_DELETE, APLOG_FAILURE, saved_json, 'Restorer did not have permisson')
        return False


def site_ban_remove_data(blocker_id, blocked):
    replies = db.session.query(PostReply).filter_by(user_id=blocked.id, deleted=False)
    for reply in replies:
        reply.deleted = True
        reply.deleted_by = blocker_id
        if not blocked.bot:
            reply.post.reply_count -= 1
            if reply.post.reply_count_cross_posted:  # as delete_post_or_comment does (D206)
                reply.post.reply_count_cross_posted -= 1
        reply.community.post_reply_count -= 1
        if reply.path and len(reply.path) > 1:
            db.session.execute(text('update post_reply set child_count = child_count - 1 where id in :parents'),
                               {'parents': tuple(reply.path[:-1])})
    blocked.post_reply_count = 0
    db.session.commit()

    posts = db.session.query(Post).filter_by(user_id=blocked.id, deleted=False)
    for post in posts:
        post.deleted = True
        post.deleted_by = blocker_id
        post.community.post_count -= 1
        adjust_domain_post_count(post, -1)  # D1362
        if post.url and post.cross_posts is not None:
            post.calculate_cross_posts(delete_only=True)
    blocked.post_count = 0
    db.session.commit()

    # Delete all their images to save moderators from having to see disgusting stuff.
    # Images attached to posts can't be restored, but site ban reversals don't have a 'removeData' field anyway.
    files = db.session.query(File).join(Post).filter(Post.user_id == blocked.id).all()
    for file in files:
        file.delete_from_disk(purge_cdn=True, purge=True)   # a moderation purge: whatever else still names them
        file.source_url = ''
    if blocked.avatar_id:
        blocked.avatar.delete_from_disk(purge=True)
        blocked.avatar.source_url = ''
    if blocked.cover_id:
        blocked.cover.delete_from_disk(purge=True)
        blocked.cover.source_url = ''

    db.session.commit()


def community_ban_remove_data(blocker_id, community_id, blocked):
    replies = PostReply.query.filter_by(user_id=blocked.id, deleted=False, community_id=community_id)
    for reply in replies:
        reply.deleted = True
        reply.deleted_by = blocker_id
        if not blocked.bot:
            reply.post.reply_count -= 1
            if reply.post.reply_count_cross_posted:  # as delete_post_or_comment does (D206)
                reply.post.reply_count_cross_posted -= 1
        reply.community.post_reply_count -= 1
        blocked.post_reply_count -= 1
        if reply.path and len(reply.path) > 1:
            db.session.execute(text('update post_reply set child_count = child_count - 1 where id in :parents'),
                               {'parents': tuple(reply.path[:-1])})
    db.session.commit()

    posts = Post.query.filter_by(user_id=blocked.id, deleted=False, community_id=community_id)
    for post in posts:
        post.deleted = True
        post.deleted_by = blocker_id
        post.community.post_count -= 1
        adjust_domain_post_count(post, -1)  # D1362
        if post.url and post.cross_posts is not None:
            post.calculate_cross_posts(delete_only=True)
        blocked.post_count -= 1
    db.session.commit()

    # Delete attached images to save moderators from having to see disgusting stuff.
    files = File.query.join(Post).filter(Post.user_id == blocked.id, Post.community_id == community_id).all()
    for file in files:
        file.delete_from_disk(purge=True)   # a moderation purge: whatever else still names them
        file.source_url = ''
    db.session.commit()


def parse_ban_expiry(core_activity):
    """Turn a peer-supplied ban expiry into a timezone-aware datetime.

    Returns None when the activity carries no expiry, when the value cannot
    be parsed, or when it has already passed. None is the right answer in
    all three cases: a NULL expiry means a permanent ban everywhere in this
    codebase (see User.banned_until's own comment in app/models.py).

    Malformed input is treated as "no expiry" rather than allowed to raise.
    process_inbox_request wraps every arm in `except Exception: rollback;
    raise` (app/activitypub/routes.py), so letting a bad date propagate
    would discard the entire ban, not just its expiry.
    """
    raw = core_activity.get('expires') or core_activity.get('endTime')
    if not raw:
        return None
    try:
        expires = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        # pendulum accepts shapes fromisoformat rejects, e.g. the ISO
        # ordinal date '2099-001'. It raises ParserError (a ValueError) on
        # garbage, and TypeError on a non-string.
        try:
            expires = pendulum.parse(raw)
        except Exception:
            return None
        if not isinstance(expires, datetime):   # a Duration ('P1D') or an Interval ('a/b') is no moment
            return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires if expires > datetime.now(timezone.utc) else None


def ban_user(blocker, blocked, community, core_activity):
    if community is None:   # instance-wide ban
        target = core_activity['target']
        if 'summary' in core_activity:
            reason = core_activity['summary']
        else:
            reason = ''
        reason = shorten_string(reason, 255)

        instance_id = find_instance_id(furl(target).host)
        existing_ban = db.session.query(InstanceBan).filter(InstanceBan.user_id == blocked.id,
                                                            InstanceBan.instance_id == instance_id).first()
        # D205/D94 (owner ruling): a retransmitted Block for a ban already in force is a no-op - no second
        # notification or modlog entry - as in the community branch below
        if existing_ban:
            return
        instance_ban = InstanceBan(user_id=blocked.id, instance_id=instance_id)
        instance_ban.banned_until = parse_ban_expiry(core_activity)
        db.session.add(instance_ban)
        db.session.commit()

        if blocked.is_local():
            communities = instance_community_ids(instance_id)
            db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id.in_(communities),
                                                          CommunityJoinRequest.user_id == blocked.id).delete()

            # Notify banned person
            targets_data = {'gen': '0', 'instance_id': instance_id}
            notify = Notification(title=shorten_string('You have been banned from ' + target),
                                  url=f'/chat/ban_from_mod/{blocked.id}/{instance_id}', user_id=blocked.id,
                                  author_id=blocker.id, notif_type=NOTIF_BAN, subtype='user_banned_from_instance',
                                  targets=targets_data)
            db.session.add(notify)
            if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
                blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

            # Remove their notification subscription,  if any
            db.session.query(NotificationSubscription).filter(NotificationSubscription.entity_id.in_(communities),
                                                              NotificationSubscription.user_id == blocked.id,
                                                              NotificationSubscription.type == NOTIF_COMMUNITY).delete()
            db.session.commit()

            cache.delete_memoized(communities_banned_from, blocked.id)
            cache.delete_memoized(communities_banned_from_all_users)
            cache.delete_memoized(joined_communities, blocked.id)
            cache.delete_memoized(moderating_communities, blocked.id)
            cache.delete_memoized(banned_instances, blocked.id)
            cache.delete_memoized(blocked_or_banned_instances, blocked.id)

        add_to_modlog('ban_user', actor=blocker, target_user=blocked, reason=reason,
                      link_text=blocked.display_name(), link=f'u/{blocked.link()}',
                      remove_data=core_activity.get('removeData'))
    else:
        existing = CommunityBan.query.filter_by(community_id=community.id, user_id=blocked.id).first()
        if not existing:
            new_ban = CommunityBan(community_id=community.id, user_id=blocked.id, banned_by=blocker.id)
            if 'summary' in core_activity:
                reason = core_activity['summary']
            else:
                reason = ''
            new_ban.reason = shorten_string(reason, 255)

            new_ban.ban_until = parse_ban_expiry(core_activity)

            db.session.add(new_ban)

            community_membership_record = CommunityMember.query.filter_by(community_id=community.id,
                                                                          user_id=blocked.id).first()
            if community_membership_record:
                community_membership_record.is_banned = True
            db.session.commit()

            if blocked.is_local():
                db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id == community.id,
                                                              CommunityJoinRequest.user_id == blocked.id).delete()

                # Notify banned person
                if community.has_poster(blocked):   # ... but only if they have posted in there before (mods can use bans to harass)
                    targets_data = {'gen': '0', 'community_id': community.id}
                    notify = Notification(title=shorten_string('You have been banned from ' + community.title),
                                          url=f'/chat/ban_from_mod/{blocked.id}/{community.id}', user_id=blocked.id,
                                          author_id=blocker.id, notif_type=NOTIF_BAN, subtype='user_banned_from_community',
                                          targets=targets_data)
                    db.session.add(notify)
                    if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
                        blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

                # Remove their notification subscription,  if any
                db.session.query(NotificationSubscription).filter(NotificationSubscription.entity_id == community.id,
                                                                  NotificationSubscription.user_id == blocked.id,
                                                                  NotificationSubscription.type == NOTIF_COMMUNITY).delete()
                db.session.commit()

                cache.delete_memoized(communities_banned_from, blocked.id)
                cache.delete_memoized(communities_banned_from_all_users)
                cache.delete_memoized(joined_communities, blocked.id)
                cache.delete_memoized(moderating_communities, blocked.id)

            add_to_modlog('ban_user', actor=blocker, target_user=blocked, reason=reason,
                          community=community, link_text=blocked.display_name(), link=f'u/{blocked.link()}',
                          remove_data=core_activity.get('removeData'))


def unban_user(blocker, blocked, community, core_activity):
    if 'object' in core_activity and 'summary' in core_activity['object']:
        reason = core_activity['object']['summary']
    else:
        reason = ''
    if community is None:   # instance unban
        target = core_activity['object']['target']
        instance_id = find_instance_id(furl(target).host)
        db.session.query(InstanceBan).filter(InstanceBan.instance_id == instance_id, InstanceBan.user_id == blocked.id).delete()
        db.session.commit()
        if blocked.is_local():
            # Notify unbanned person
            targets_data = {'gen': '0', 'instance_id': instance_id}
            notify = Notification(title=shorten_string('You have been unbanned from ' + target),
                                  url=f'/chat/unban_from_mod/{blocked.id}/{instance_id}', user_id=blocked.id,
                                  author_id=blocker.id, notif_type=NOTIF_UNBAN,
                                  subtype='user_unbanned_from_instance',
                                  targets=targets_data)
            db.session.add(notify)
            if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
                blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

            db.session.commit()

            cache.delete_memoized(communities_banned_from, blocked.id)
            cache.delete_memoized(communities_banned_from_all_users)
            cache.delete_memoized(joined_communities, blocked.id)
            cache.delete_memoized(moderating_communities, blocked.id)
            cache.delete_memoized(banned_instances, blocked.id)
            cache.delete_memoized(blocked_or_banned_instances, blocked.id)

        add_to_modlog('unban_user', actor=blocker, target_user=blocked, reason=reason,
                      link_text=blocked.display_name(), link=f'u/{blocked.link()}')
    else:
        db.session.query(CommunityBan).filter(CommunityBan.community_id == community.id,
                                              CommunityBan.user_id == blocked.id).delete()
        community_membership_record = CommunityMember.query.filter_by(community_id=community.id, user_id=blocked.id).first()
        if community_membership_record:
            community_membership_record.is_banned = False
        db.session.commit()

        if blocked.is_local():
            # Notify unbanned person
            if community.has_poster(blocked):
                targets_data = {'gen': '0', 'community_id': community.id}
                notify = Notification(title=shorten_string('You have been unbanned from ' + community.display_name()),
                                      url=f'/chat/ban_from_mod/{blocked.id}/{community.id}', user_id=blocked.id,
                                      author_id=blocker.id, notif_type=NOTIF_UNBAN,
                                      subtype='user_unbanned_from_community',
                                      targets=targets_data)
                db.session.add(notify)
                if not current_app.debug:  # user.unread_notifications += 1 hangs app if 'user' is the same person
                    blocked.unread_notifications += 1  # who pressed 'Re-submit this activity'.

                db.session.commit()

            cache.delete_memoized(communities_banned_from, blocked.id)
            cache.delete_memoized(communities_banned_from_all_users)
            cache.delete_memoized(joined_communities, blocked.id)
            cache.delete_memoized(moderating_communities, blocked.id)

        add_to_modlog('unban_user', actor=blocker, target_user=blocked, reason=reason,
                      community=community, link_text=blocked.display_name(), link=f'u/{blocked.link()}')


def create_post_reply(store_ap_json, community: Community, in_reply_to, request_json: dict, user: User,
                      announce_id=None) -> Union[PostReply, None]:
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    if community.local_only:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Community is local only, reply discarded')
        return None
    visibility = activitypub_visibility(request_json.get('object'))
    if visibility == 'direct':
        log_incoming_ap(id, APLOG_CREATE, APLOG_IGNORED, saved_json,
                        f'Non-public reply refused: {visibility}')
        return None
    # D1406, as create_post below: the object's id becomes `PostReply.ap_id`, which
    # app/templates/post/post_reply_options.html:194 renders as an `href`, and the
    # announced path checked nothing. Measured:
    #
    #     PROBE announced replies: [(1, 'javascript:alert(document.domain)')]
    #     PROBE announced log:     [('success', None)]
    if _as_url(request_json.get('object', {}).get('id')
               if isinstance(request_json.get('object'), dict) else None) is None:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json,
                        'Object id is not an http(s) url')
        return None
    post_id, parent_comment_id, root_id = find_reply_parent(in_reply_to)

    if post_id or parent_comment_id or root_id:
        # set depth to +1 of the parent depth
        if parent_comment_id:
            parent_comment = db.session.get(PostReply, parent_comment_id)
            if parent_comment.author.has_blocked_user(user.id) or parent_comment.author.has_blocked_instance(user.instance_id):
                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Parent comment author blocked replier')
                return None
            if not parent_comment.replies_enabled:
                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Parent comment is locked')
                return None
        else:
            parent_comment = None
        if post_id is None:
            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Could not find parent post')
            return None
        post = db.session.get(Post, post_id)

        if post.archived:
            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Post is archived')
            return None

        if post.author.has_blocked_user(user.id) or post.author.has_blocked_instance(user.instance_id):
            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Post author blocked replier')
            return None

        body = body_html = ''
        if 'content' in request_json['object'] and request_json['object']['content'] is not None:  # Kbin, Mastodon, etc provide their posts as html
            # A local, not request_json['object']['content']: that dict is the caller's (D139)
            content = request_json['object']['content']
            if not (content.startswith('<p>') or content.startswith('<blockquote>')):
                content = '<p>' + content + '</p>'
            emoji = remote_emoji(request_json['object'], user.instance_id)   # spec 2026-12-10-mastodon-custom-emoji
            body_html = strip_quote_fallback(allowlist_html(content, emoji=emoji), quote_id_from(request_json['object']))
            source_markdown = markdown_source(request_json['object'])  # D1346
            if source_markdown is not None:
                body = source_markdown
                body_html = markdown_to_html(body, emoji=emoji)  # prefer Markdown if provided, overwrite version obtained from HTML
            elif request_json['object'].get('mediaType') == 'text/markdown':
                # G2. PeerTube sends a comment as markdown `content` with no `source`
                body = request_json['object']['content']
                body_html = markdown_to_html(body, emoji=emoji)
            else:
                body = html_to_text(body_html)

        # Language - Lemmy uses 'language' while Mastodon uses 'contentMap'
        # Language: C3 takes contentMap's default (the key whose text is `content`) as well as Lemmy's 'language'
        language_id = None
        map_code = language_variants_from(request_json['object'], titles=False)[0]
        language = object_language(request_json['object'], map_code)
        if language is not None:
            if language.id is None:
                # A newly created Language is only add()ed, and under autoflush=False its id
                # stays None until a flush, so the reply was created with no language (D260).
                db.session.flush()
            language_id = language.id
        elif map_code is None:
            language_id = site_language_id()

        distinguished = request_json['object']['distinguished'] if 'distinguished' in request_json['object'] else False
        #answer = request_json['object']['answer'] if 'answer' in request_json['object'] else False

        if 'attachment' in request_json['object']:
            attachment_list = []
            if isinstance(request_json['object']['attachment'], dict):
                attachment_list.append(request_json['object']['attachment'])
            elif isinstance(request_json['object']['attachment'], list):
                attachment_list = request_json['object']['attachment']
            for attachment in attachment_list:
                # D1397. A peer's `attachment` array may hold a bare url string,
                # and `'href' in <string>` is a substring test whose subscript is
                # a TypeError.
                attachment = _as_dict(attachment)
                url = alt_text = ''
                if 'href' in attachment:
                    url = attachment['href']
                if 'url' in attachment:
                    url = attachment['url']
                if 'name' in attachment:
                    alt_text = attachment['name']
                if url:
                    body = body + f"\n\n![{alt_text}]({url})"
            if attachment_list:
                body_html = markdown_to_html(body)

        # Check for Mentions of local users
        reply_parent = parent_comment if parent_comment else post
        local_users_to_notify = []
        if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
            for json_tag in request_json['object']['tag']:
                # D1397. `'type' in json_tag` over a STRING element is a substring
                # test, and `json_tag['type']` then raises -- one `tag` entry of
                # `"#prototype"` stopped the whole activity.
                json_tag = _as_dict(json_tag)
                if 'type' in json_tag and json_tag['type'] == 'Mention':
                    profile_id = json_tag['href'] if 'href' in json_tag else None
                    if is_federating_url(profile_id):
                        profile_id = profile_id.lower()
                        # once per recipient: a repeated Mention tag notified twice (D262)
                        if profile_id != reply_parent.author.ap_profile_id and profile_id not in local_users_to_notify:
                            local_users_to_notify.append(profile_id)

        try:
            from app.shared.new_content import new_reply   # cycle: app.shared.new_content imports this module
            post_reply = new_reply(user, post, parent_comment, notify_author=False, body=body, body_html=body_html,
                                       language_id=language_id, distinguished=distinguished, answer=False, request_json=request_json,
                                       announce_id=announce_id)
            # The object's own repliesEnabled, stored as update_post_reply_from_activity does (D269)
            if 'repliesEnabled' in request_json['object']:
                post_reply.replies_enabled = request_json['object']['repliesEnabled']
                db.session.commit()
            # The replier's flair, applied only once the reply is accepted: a refused reply changes nothing.
            # A non-string flair is skipped, and both branches strip (D273)
            if isinstance(request_json['object'].get('flair'), str) and request_json['object']['flair'].strip():
                existing_flair = UserFlair.query.filter(UserFlair.user_id == user.id,
                                                        UserFlair.community_id == community.id).first()
                if existing_flair:
                    existing_flair.flair = request_json['object']['flair'].strip()
                else:
                    db.session.add(UserFlair(user_id=user.id, community_id=community.id,
                                             flair=request_json['object']['flair'].strip()))
                db.session.commit()
            for lutn in local_users_to_notify:
                recipient = db.session.query(User).filter_by(ap_profile_id=lutn, ap_id=None).first()
                if not recipient or not can_view(post_reply, recipient.id):
                    continue
                if post_reply.instance.software == 'mbin' or post_reply.instance.software in MICROBLOG_APPS:
                    # ignore Mention of post author from microblog apps
                    # (direct replies will generate a different kind of Notification)
                    if recipient.id == post.user_id:
                        continue

                    # ignore Mentions in comments from MBIN if they're just mirroring a Mention made in a post body
                    notifs = db.session.query(Notification).filter(Notification.user_id == recipient.id,
                                                                   Notification.notif_type == NOTIF_MENTION,
                                                                   Notification.subtype == "post_mention",
                                                                   Notification.targets.op("->>")("post_id").cast(Integer) == post_reply.post_id).first()
                    if notifs:
                        continue

                    # ignore Mentions in comments from MBIN if they're just mirroring a Mention someone else made in the comment chain
                    ids = []
                    for element in post_reply.path:
                        if element == 0 or element == post_reply.id:
                            continue
                        ids.append(element)
                    notifs = db.session.query(Notification).filter(Notification.user_id == recipient.id,
                                                                   Notification.notif_type == NOTIF_MENTION,
                                                                   Notification.subtype == "comment_mention",
                                                                   Notification.targets.op("->>")("comment_id").cast(Integer).in_(ids)).first()
                    if notifs:
                        continue

                    # ignore Mentions in comments from MBIN if they're just there because a local user authored a comment further up in the comment chain
                    # (direct replies will generate a different kind of Notification)
                    # note: can't just check for any Notifications (reply or mention) 'cos local users could conceivably have turned inbox replies off
                    if len(ids):
                        ids = tuple(ids)
                        user_ids = db.session.execute(text('SELECT user_id FROM "post_reply" WHERE id IN :ids'), {'ids': ids}).scalars()
                        if recipient.id in user_ids:
                            continue

                    # if checking for previous comments seems overly-involved, a cheaper solution is perhaps to just be to reject Mentions from MBIN in comments with a depth > 0

                blocked_senders = blocked_users(recipient.id)
                if post_reply.user_id not in blocked_senders and \
                        post_reply.instance_id not in blocked_or_banned_instances(recipient.id) and \
                        not ThreadMute.muted(recipient.id, post_reply.post_id):   # R4: the thread muted
                    author = db.session.get(User, post_reply.user_id)
                    targets_data = {'gen': '0',
                                    'post_id': post_reply.post_id,
                                    'comment_id': post_reply.id,
                                    'comment_body': post_reply.body,
                                    'author_id': author.id,
                                    'author_user_name': author.stored_link()
                                    }
                    with force_locale(get_recipient_language(recipient.id)):
                        notification = Notification(user_id=recipient.id, title=gettext(
                            f"You have been mentioned in comment {post_reply.id}"),
                                                    url=f"{current_app.config['SERVER_URL']}/comment/{post_reply.id}",
                                                    author_id=user.id, notif_type=NOTIF_MENTION,
                                                    subtype='comment_mention',
                                                    targets=targets_data)
                        recipient.unread_notifications += 1
                        db.session.add(notification)
                        db.session.commit()

            return post_reply
        except PostReplyValidationError as ex:  # new_reply's refusals, this function's normal refusal path
            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, str(ex))
            return None
        except Exception as ex:
            # D263. Anything else is a real failure, not a refusal: roll back first so the log row is not written
            # into a transaction the error has aborted, then re-raise rather than return a None that looks like one.
            db.session.rollback()
            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, str(ex))
            raise
    else:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Unable to find parent post/comment')
        return None


def create_post(store_ap_json, community: Community, request_json: dict, user: User, announce_id=None,
                backfill=False) -> Union[Post, None]:
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    if community.local_only:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Community is local only, post discarded')
        return None
    visibility = activitypub_visibility(request_json.get('object'))
    if visibility == 'direct':
        log_incoming_ap(id, APLOG_CREATE, APLOG_IGNORED, saved_json,
                        f'Non-public post refused: {visibility}')
        return None
    # D1406. `request_json['object']['id']` becomes `Post.ap_id`, which is a LOOKUP
    # KEY (`Post.get_by_ap_id`), a FETCH TARGET (`resolve_remote_post`) and an
    # `href`: app/templates/post/post_options.html:234 renders it as "view on
    # remote instance". Nothing on the ANNOUNCED path checked it --
    # `ensure_domains_match` sits inside `if not announced and not community:`
    # (app/activitypub/routes.py:1246), which an Announce skips, and an Announce is
    # the ordinary way a Lemmy community relays a post. Measured, through the
    # dispatcher:
    #
    #     PROBE announced posts: [(1, 'javascript:alert(document.domain)', 'A post')]
    #     PROBE announced log:   [('success', None)]
    #
    # An ActivityPub id is an https URL by specification, and this instance signs
    # requests to it, so http(s) is an allowlist with nothing to audit -- the same
    # argument as an image url (D1405) rather than a link a person clicks (D1404).
    # Refused rather than dropped, because ap_id is not an optional field: a post
    # with no id cannot be deduplicated, updated or deleted by its author later.
    if _as_url(request_json.get('object', {}).get('id')
               if isinstance(request_json.get('object'), dict) else None) is None:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json,
                        'Object id is not an http(s) url')
        return None
    try:
        from app.shared.new_content import new_post   # cycle: app.shared.new_content imports this module
        post = new_post(user, community, request_json, announce_id, backfill=backfill)
    except Exception as ex:
        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, str(ex))
        return None
    if post is not None:
        queue_video_thumbnail(post)   # a video that came without a picture (spec 2026-12-12)
    return post


# C1. A Castopod episode is announced as a plain Note whose content opens with a link to the episode page
# (`https://pod.example/@mypod/episodes/ep-1`). The Note carries no attachment: the audio lives on the
# `PodcastEpisode` object served at that url, so ingest fetches it afterwards.
_CASTOPOD_EPISODE_PATH = re.compile(r'/@[^/]+/episodes/[^/]+/?')
_CASTOPOD_EPISODE_LINK = re.compile(r'^\s*(?:<p>\s*)?<a\s[^>]*?href="([^"]+)"', re.IGNORECASE)


def castopod_episode_url(note: dict, actor_ap_id: str):
    """The episode page url a Castopod announcement Note opens with, or None.

    The link must be on the author's own host, which stops a Note from naming some third party's url as
    the thing this instance should fetch.
    """
    if not isinstance(note, dict) or note.get('type') != 'Note' or note.get('inReplyTo'):
        return None
    content = note.get('content')
    if not isinstance(content, str):
        return None
    match = _CASTOPOD_EPISODE_LINK.match(content)
    if not match:
        return None
    href = _as_url(html.unescape(match.group(1)), 1024)
    if not href:
        return None
    try:
        parsed = urlparse(href)
    except ValueError:   # an unbalanced IPv6 bracket, a host failing NFKC: no episode
        return None
    if not _CASTOPOD_EPISODE_PATH.fullmatch(parsed.path or '') or parsed.query or not actor_ap_id:
        return None
    if not parsed.hostname or parsed.hostname != host_of(actor_ap_id):
        return None
    return href


POST_TITLE_LIMIT = 255   # Post.title is String(255)


def _note_urls(note: dict) -> set:
    """The Note's own `url` values: a string, a Link's href, or a list of either."""
    value = note.get('url')
    values = value if isinstance(value, list) else [value]
    urls = set()
    for entry in values:
        href = entry.get('href') if isinstance(entry, dict) else entry
        if isinstance(href, str) and href:
            urls.add(href)
    return urls


def podcast_episode_title(note: dict, user, community) -> str | None:
    """D24: the title of a podcast's own episode Note going to its twin community: the text of the first link in the
    content that points to the episode -- the Note's `url`, or a link on the podcast's host under its
    `/@handle/episodes/` path -- whitespace collapsed and capped like other titles. None for any other Note, or when
    there is no such link (the caller keeps its own title rule). Castopod's Note is just that link, and the text up to
    its first period ('208. Martin Connor - ...') made the title '208'."""
    if user is None or community is None or user.is_local() or not user.ap_profile_id or \
            community.user_id != user.id or community.ap_profile_id != user.ap_profile_id:
        return None
    if not isinstance(note, dict) or not isinstance(note.get('content'), str):
        return None
    own_host = host_of(user.ap_profile_id)
    episodes = urlparse(user.ap_public_url or user.ap_profile_id).path.rstrip('/').lower() + '/episodes/'
    note_urls = _note_urls(note)
    for anchor in BeautifulSoup(note['content'], 'html.parser').find_all('a', href=True):
        href = anchor['href']
        try:
            on_episode_path = host_of(href) == own_host and urlparse(href).path.lower().startswith(episodes)
        except ValueError:
            on_episode_path = False
        if href in note_urls or on_episode_path:
            text = ' '.join(anchor.get_text(' ').split())
            if text:
                return shorten_string(text, POST_TITLE_LIMIT)
    return None


def fetch_castopod_episode_audio(post: Post, episode_url: str, background: bool = False):
    """Fetch the episode's audio and credits. A backfilled episode (`background`) still needs both, but its remote
    fetches go to the background queue so a backfill never queues ahead of the inbox."""
    if current_app.debug:
        fetch_castopod_episode_audio_task(post.id, episode_url)
    elif background:
        fetch_castopod_episode_audio_task.apply_async(args=(post.id, episode_url), queue='background')
    else:
        fetch_castopod_episode_audio_task.delay(post.id, episode_url)
    discovery_credits.fetch_episode_credits(post, episode_url, background=background)  # D24: hosts and guests


@celery.task
def fetch_castopod_episode_audio_task(post_id, episode_url):
    """Fetch the PodcastEpisode object and give the post its audio and episode image.

    remote_object_to_json goes through get_request (the SSRF guard) and falls back to a signed GET on a 401.
    Any failure leaves the post as the Note made it.
    """
    with current_app.app_context():
        episode = remote_object_to_json(episode_url)
        if not isinstance(episode, dict) or episode.get('type') != 'PodcastEpisode':
            return
        audio = _as_dict(episode.get('audio'))
        link = _as_dict(audio.get('url'))
        audio_url = _as_url(link.get('href'), 1024)
        if not audio_url or not str(link.get('mediaType', '')).startswith('audio/') or not url_is_storable(audio_url):
            return
        # R-b: the audio may be on any https host (a CDN, S3, an OP3 prefix): we store a url for the browser and never
        # fetch the audio ourselves
        if urlparse(audio_url).scheme != 'https':
            return
        session = get_task_session()
        try:
            with patch_db_session(session):
                post = session.get(Post, post_id)
                if post is None or post.deleted:
                    return
                domain = domain_from_url(audio_url)
                if domain is None or domain.banned:
                    return
                url_changed = post.url != audio_url
                if post.domain_id != domain.id:
                    adjust_domain_post_count(post, -1)
                    domain.post_count += 1
                    post.domain = domain
                post.url = audio_url
                post.type = POST_TYPE_LINK
                image_url = image_url_from(episode.get('image'))
                if image_url and post.image_id is None:
                    post.image = File(source_url=image_url)
                session.commit()
                if url_changed:
                    post.calculate_cross_posts(url_changed=True)
                if post.image_id and get_setting('cache_remote_images_locally', True):
                    make_image_sizes(post.image_id, 170, 512, 'posts', post.community.low_quality)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def notify_about_post(post: Post):
    if current_app.debug:
        notify_about_post_task(post.id)
    else:
        notify_about_post_task.delay(post.id)


@celery.task
def notify_about_post_task(post_id):
    session = get_task_session()
    try:
        with patch_db_session(session):
            # get the post by id
            post = session.get(Post, post_id)

            # get the author
            author = session.get(User, post.user_id)

            # get the community
            community = session.get(Community, post.community_id)

            # Send notifications based on subscriptions. A retried task skips anyone an earlier
            # attempt already notified about this post, as the fan-out commits per recipient (D278)
            notifications_sent_to = {row.user_id for row in session.query(Notification.user_id).filter(
                Notification.url == f"/post/{post.id}")}

            # NOTIF_USER 
            user_send_notifs_to = notification_subscribers(post.user_id, NOTIF_USER)
            for notify_id in user_send_notifs_to:
                blocked_senders = blocked_users(notify_id)  # D276
                blocked_comms = blocked_communities(notify_id)
                blocked_ints = blocked_or_banned_instances(notify_id)
                if notify_id != post.user_id and notify_id not in notifications_sent_to and \
                        post.user_id not in blocked_senders and \
                        post.community_id not in blocked_comms and \
                        post.instance_id not in blocked_ints and \
                        can_view(post, notify_id):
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
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):  # D279
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            # NOTIF_COMMUNITY
            community_send_notifs_to = notification_subscribers(post.community_id, NOTIF_COMMUNITY)
            for notify_id in community_send_notifs_to:
                blocked_senders = blocked_users(notify_id)
                blocked_comms = blocked_communities(notify_id)  # D277
                blocked_ints = blocked_or_banned_instances(notify_id)
                if notify_id != post.user_id and notify_id not in notifications_sent_to and \
                        post.user_id not in blocked_senders and post.community_id not in blocked_comms and \
                        post.instance_id not in blocked_ints and \
                        can_view(post, notify_id):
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
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):  # D279
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            # NOTIF_TOPIC    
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
                        can_view(post, notify_id):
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
                    with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):  # D279
                        session.add(new_notification)
                        user = session.get(User, notify_id)
                        user.unread_notifications += 1
                        session.commit()
                    notifications_sent_to.add(notify_id)

            # NOTIF_FEED
            # Get all the feeds that the post's community is in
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
                            can_view(post, notify_id) and \
                            feed_open_to(feed, notify_id):   # not one who may no longer read it (task 7, review I3)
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
                        with app_pkg.redis_client.lock(f"lock:user:{notify_id}", timeout=10, blocking_timeout=6):  # D279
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
    """`user_ids` but those who muted the thread of `post_id` (R4)."""
    wanted = set(user_ids)
    if not wanted:
        return wanted
    muted = {user_id for user_id, in db.session.query(ThreadMute.user_id).filter(ThreadMute.post_id == post_id,
                                                                                  ThreadMute.user_id.in_(wanted))}
    return wanted - muted


def notify_about_post_reply(parent_reply: Union[PostReply, None], new_reply: PostReply):
    if parent_reply is None:  # This happens when a new_reply is a top-level comment, not a comment on a comment
        send_notifs_to = _thread_unmuted(notification_subscribers(new_reply.post.id, NOTIF_POST), new_reply.post_id)
        post = db.session.get(Post, new_reply.post.id)
        community = db.session.get(Community, post.community_id)
        author = db.session.get(User, new_reply.user_id)
        for notify_id in send_notifs_to:
            if new_reply.user_id != notify_id and can_view(new_reply, notify_id):
                post_title = post_title_for(post, notify_id)  # the reply may be visible where its post is not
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
        # Set notifications about parent_reply to read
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

        # Send notifications based on subscriptions
        send_notifs_to = _thread_unmuted(notification_subscribers(parent_reply.id, NOTIF_REPLY), new_reply.post_id)
        for notify_id in send_notifs_to:
            if new_reply.user_id != notify_id and can_view(new_reply, notify_id):
                author = db.session.get(User, new_reply.user_id)
                targets_data = {'gen': '0',
                                'post_id': parent_reply.post.id,
                                'parent_comment_id': new_reply.parent_id,
                                'parent_reply_body': parent_reply.body if can_view(parent_reply, notify_id) else '',
                                'comment_id': new_reply.id,
                                'comment_body': new_reply.body,
                                'author_id': new_reply.user_id,
                                'author_user_name': author.stored_link(), }
                with force_locale(get_recipient_language(notify_id)):
                    new_notification = Notification(
                        title=shorten_string(gettext('Reply to comment on %(post_title)s',
                                                     post_title=post_title_for(parent_reply.post, notify_id)), 150),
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


def update_post_reply_from_activity(reply: PostReply, request_json: dict):
    """Apply another server's edit to `reply`. Answers False, with the reply left as it was, for an edit holding a blocked
    phrase: the caller must not pass that one on."""
    # the same lock, content and language rules as update_post_from_activity (D249, D250, D252, D253)
    with app_pkg.redis_client.lock(f"lock:post_reply:{reply.id}", timeout=120, blocking_timeout=60):
        reply.quote_ap_id = quote_id_from(request_json['object'])  # C2: an Update sets, changes or clears the quote
        if 'content' in request_json['object'] and request_json['object']['content'] is not None:   # Kbin, Mastodon, etc provide their posts as html
            # prefer Markdown in 'source' in provided
            emoji = remote_emoji(request_json['object'], reply.author.instance_id)   # custom_emoji
            source_markdown = markdown_source(request_json['object'])  # D1346
            if source_markdown is not None:
                reply.body = source_markdown
                reply.body_html = markdown_to_html(reply.body, emoji=emoji)
            elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/html':
                reply.body_html = strip_quote_fallback(allowlist_html(request_json['object']['content'], emoji=emoji),
                                                       reply.quote_ap_id)
                reply.body = html_to_text(reply.body_html)
            elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/markdown':
                reply.body = request_json['object']['content']
                reply.body_html = markdown_to_html(reply.body, emoji=emoji)
            else:
                # A local, not request_json['object']['content']: that dict is the caller's (D139)
                content = request_json['object']['content']
                if not (content.startswith('<p>') or content.startswith('<blockquote>')):
                    content = '<p>' + content + '</p>'
                reply.body_html = strip_quote_fallback(allowlist_html(content, emoji=emoji), reply.quote_ap_id)
                reply.body = html_to_text(reply.body_html)
        reply.content_warning = content_warning_from(request_json['object'])
        # Language
        old_language_id = reply.language_id
        map_code, reply.language_variants = language_variants_from(request_json['object'], reply.quote_ap_id, titles=False)  # C3
        new_language = object_language(request_json['object'], map_code)
        # find_language_or_create() can return a row it has only add()ed, whose id is
        # still None (the app factory sets autoflush=False). Assign the relationship
        # and let SQLAlchemy resolve the id at flush, as the tag and flair arms do.
        if new_language and (new_language.id is None or new_language.id != old_language_id):
            reply.language = new_language

        # Distinguished
        if 'distinguished' in request_json['object']:
            reply.distinguished = request_json['object']['distinguished']

        if 'repliesEnabled' in request_json['object']:
            reply.replies_enabled = request_json['object']['repliesEnabled']

        reply.edited_at = utcnow()

        if 'attachment' in request_json['object']:
            attachment_list = []
            if isinstance(request_json['object']['attachment'], dict):
                attachment_list.append(request_json['object']['attachment'])
            elif isinstance(request_json['object']['attachment'], list):
                attachment_list = request_json['object']['attachment']
            for attachment in attachment_list:
                # D1397. A peer's `attachment` array may hold a bare url string,
                # and `'href' in <string>` is a substring test whose subscript is
                # a TypeError.
                attachment = _as_dict(attachment)
                url = alt_text = ''
                if 'href' in attachment:
                    url = attachment['href']
                if 'url' in attachment:
                    url = attachment['url']
                if 'name' in attachment:
                    alt_text = attachment['name']
                if url:
                    reply.body = reply.body + f"\n\n![{alt_text}]({url})"
            if attachment_list:
                reply.body_html = markdown_to_html(reply.body)

        # An edit is held to the phrases a new reply is (new_reply), before any of it is stored
        texts = [html_to_text(variant['body_html']) for variant in (reply.language_variants or {}).values()]
        if request_json['object'].get('content') is not None or request_json['object'].get('attachment'):
            texts.append(reply.body)
        if holds_blocked_phrase(texts):
            db.session.expire(reply)    # drops what was set on it above
            return False

        try:
            reply.ap_updated = datetime.fromisoformat(request_json['object']['updated']) if 'updated' in request_json['object'] else utcnow()
        except (ValueError, TypeError):
            reply.ap_updated = utcnow()

        # Check for Mentions of local users (that weren't in the original)
        if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
            # under autoflush=False the query below cannot see this call's own pending
            # notifications, so a repeated Mention tag notified twice (D242)
            notified_ids = set()
            for json_tag in request_json['object']['tag']:
                # D1397. `'type' in json_tag` over a STRING element is a substring
                # test, and `json_tag['type']` then raises -- one `tag` entry of
                # `"#prototype"` stopped the whole activity.
                json_tag = _as_dict(json_tag)
                if 'type' in json_tag and json_tag['type'] == 'Mention':
                    profile_id = json_tag['href'] if 'href' in json_tag else None
                    if is_federating_url(profile_id):
                        profile_id = profile_id.lower()
                        if reply.parent_id:
                            reply_parent = db.session.get(PostReply, reply.parent_id)
                        else:
                            reply_parent = reply.post
                        if reply_parent and profile_id != reply_parent.author.ap_profile_id:
                            recipient = User.query.filter_by(ap_profile_id=profile_id, ap_id=None).first()
                            if recipient and can_view(reply, recipient.id):
                                if reply.instance.software == 'mbin' or reply.instance.software in MICROBLOG_APPS:
                                    # ignore Mention of post author
                                    if recipient.id == reply.post.user_id:
                                        continue

                                    # ignore Mentions mirroring a Mention made in a post body
                                    notifs = db.session.query(Notification).filter(Notification.user_id == recipient.id,
                                                                                   Notification.notif_type == NOTIF_MENTION,
                                                                                   Notification.subtype == "post_mention",
                                                                                   Notification.targets.op("->>")("post_id").cast(Integer) == reply.post_id).first()
                                    if notifs:
                                        continue

                                    # ignore Mentions mirroring a Mention someone else made in the comment chain
                                    ids = []
                                    for element in reply.path:
                                        if element == 0 or element == reply.id:
                                            continue
                                        ids.append(element)
                                    notifs = db.session.query(Notification).filter(Notification.user_id == recipient.id,
                                                                                   Notification.notif_type == NOTIF_MENTION,
                                                                                   Notification.subtype == "comment_mention",
                                                                                   Notification.targets.op("->>")("comment_id").cast(Integer).in_(ids)).first()
                                    if notifs:
                                        continue

                                    # ignore Mentions generated because a local user authored a comment further up in the comment chain
                                    if len(ids):
                                        ids = tuple(ids)
                                        user_ids = db.session.execute(text('SELECT user_id FROM "post_reply" WHERE id IN :ids'), {'ids': ids}).scalars()
                                        if recipient.id in user_ids:
                                            continue

                                blocked_senders = blocked_users(recipient.id)
                                if reply.user_id not in blocked_senders and reply.instance_id not in blocked_or_banned_instances(recipient.id) \
                                        and not ThreadMute.muted(recipient.id, reply.post_id):   # R4: the thread muted
                                    existing_notification = Notification.query.filter(Notification.user_id == recipient.id,
                                                                                      Notification.url == f"{current_app.config['SERVER_URL']}/comment/{reply.id}").first()
                                    if not existing_notification and recipient.id not in notified_ids:
                                        notified_ids.add(recipient.id)
                                        author = db.session.get(User, reply.user_id)
                                        targets_data = {'gen': '0',
                                                        'post_id': reply.post_id,
                                                        'comment_id': reply.id,
                                                        'comment_body': reply.body,
                                                        'author_id': author.id,
                                                        'author_user_name': author.stored_link()
                                                        }
                                        with force_locale(get_recipient_language(recipient.id)):
                                            notification = Notification(user_id=recipient.id, title=gettext(f"You have been mentioned in comment {reply.id}"),
                                                                        url=f"{current_app.config['SERVER_URL']}/comment/{reply.id}",
                                                                        author_id=reply.user_id, notif_type=NOTIF_MENTION,
                                                                        subtype='comment_mention',
                                                                        targets=targets_data)
                                            recipient.unread_notifications += 1
                                            db.session.add(notification)

        db.session.commit()


def _is_vote_count(value) -> bool:
    """A poll choice's totalItems as a peer should send it: a non-negative int (bool excluded) (D291)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def drop_stale_audio_marker(post: Post, attachment: dict, url: str):
    """An Update whose attachment sets the post's url and is no longer audio ends the post's life as an episode: the
    A17.3 marker a Create or an earlier Update set goes. An attachment with no mediaType is audio only by its url's
    extension. (A Create never clears anything: it has no marker yet.)"""
    if (post.extensions or {}).get('media_type') != 'audio':
        return
    media_type = attachment.get('mediaType')
    if not isinstance(media_type, str) or not media_type:
        media_type = mimetype_from_url(url) or ''
    if not media_type.startswith('audio/'):
        post.extensions = {key: value for key, value in post.extensions.items() if key != 'media_type'}


def attachments_of(obj: dict) -> list:
    """The entries of a peer object's `attachment` list as dicts, and none when it is not a list."""
    attachments = obj.get('attachment')
    return [_as_dict(attachment) for attachment in attachments] if isinstance(attachments, list) else []


def audio_title_from(attachment: dict) -> str | None:
    """The title an Audio attachment gives its post, cut to what the title holds, or None when it gives none."""
    name = _as_text(attachment.get('name'), 255) if attachment.get('type') == 'Audio' else None
    return name if name and name.strip() else None


def update_post_from_activity(post: Post, request_json: dict):
    """Apply another server's edit to `post`. Answers False, with the post left as it was, for an edit holding a blocked
    phrase: the caller must not pass that one on."""
    try:
        with app_pkg.redis_client.lock(f"lock:post:{post.id}", timeout=120, blocking_timeout=60):
            object_type = request_json['object'].get('type')
            stored_url = post.url   # what the post keeps when the edit's link is refused
            post.quote_ap_id = quote_id_from(request_json['object'])  # C2: an Update sets, changes or clears the quote
            # C1. A Castopod episode Note carries no attachment: the url (audio) and image the post holds came from the
            # PodcastEpisode it links to. While the Note still opens with that link, the Update keeps them.
            episode_audio_url = None
            if post.type == POST_TYPE_LINK and post.url and post.author and not post.author.is_local():
                episode_url = castopod_episode_url(request_json['object'], post.author.ap_profile_id)
                if episode_url and post.url != episode_url:
                    episode_audio_url = post.url

            # redo body without checking if it's changed
            if 'content' in request_json['object'] and request_json['object']['content'] is not None:
                # prefer Markdown in 'source' in provided
                emoji = remote_emoji(request_json['object'], post.author.instance_id)   # custom_emoji
                source_markdown = markdown_source(request_json['object'])  # D1346
                if source_markdown is not None:
                    post.body = source_markdown
                    post.body_html = markdown_to_html(post.body, emoji=emoji)
                elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/html':
                    post.body_html = strip_quote_fallback(allowlist_html(request_json['object']['content'], emoji=emoji),
                                                          post.quote_ap_id)
                    post.body = html_to_text(post.body_html)
                elif 'mediaType' in request_json['object'] and request_json['object']['mediaType'] == 'text/markdown':
                    post.body = request_json['object']['content']
                    post.body_html = markdown_to_html(post.body, emoji=emoji)
                else:
                    # A local, not request_json['object']['content']: that dict is the caller's (D139)
                    content = request_json['object']['content']
                    if not (content.startswith('<p>') or content.startswith('<blockquote>')):
                        content = '<p>' + content + '</p>'
                    post.body_html = strip_quote_fallback(allowlist_html(content, emoji=emoji), post.quote_ap_id)
                    post.body = html_to_text(post.body_html)

            # title
            old_title = post.title
            # A null name means no title, like an absent one: None.upper() below would raise (D258)
            name = request_json['object'].get('name')
            if name is not None and not (object_type in MEDIA_URL_KIND and isinstance(name, str) and not name.strip()):  # C4: a blank name is no name
                new_title = request_json['object']['name']
                if object_type in MEDIA_OBJECT_TYPES:  # C4: Post.title holds 255 characters
                    new_title = shorten_string(new_title, 255)
                post.microblog = False
            else:
                autogenerated_title, link = microblog_content_to_title(post.body_html or '')  # a media object may hold no body
                episode_title = podcast_episode_title(request_json['object'], post.author, post.community)  # D24
                if episode_title:
                    new_title = episode_title
                elif len(autogenerated_title) < 20:
                    new_title = '[Microblog] ' + autogenerated_title.strip()
                else:
                    new_title = autogenerated_title.strip()
                if object_type in MEDIA_URL_KIND and \
                        new_title.replace('[Microblog]', '').strip() in ('', '(content in post body)'):
                    new_title = object_type  # C4: a bare media object is titled by its type
                if object_type not in MEDIA_URL_KIND and link != '' and link != post.quote_ap_id:  # C4: a media object's url is its media url, never a body link
                    # C2: the quoted post is shown as a card, not as the url
                    # `link` is the href of an anchor in a REMOTE peer's content.
                    # It has already been through allowlist_html, which blanks an
                    # unsafe scheme, so the scheme half of url_is_storable is
                    # defence in depth here rather than the live hole it closes at
                    # the attachment sites (D1404). One predicate at all four.
                    # Store nothing rather than an unparseable string: the render
                    # path re-parses post.url, and refusing the whole Update over
                    # it would hand peers a way to make us drop their content.
                    # None, not '', because None is what Post.url holds for every
                    # post that has no url, and post_to_page (this file, ~line 170)
                    # is the one consumer that can tell None from '': it gates the
                    # outbound attachment on `post.url is not None`, so '' would
                    # federate {"href": ""} back out.
                    # A refused domain's link is not taken: a Video or an Event reaches no other check of it.
                    if not url_is_storable(link):
                        post.url = None
                    elif not link_refused(link):
                        post.url = link
                elif post.type == POST_TYPE_EVENT and post.url is not None and post.url == post.quote_ap_id:
                    # C2: a row ingested before quotes were read took the quote's fallback link as its url. The link arm
                    # below clears that url on other posts, turning them into discussions; an event keeps the url it
                    # holds there, so it is cleared here, before that arm reads it, and the event keeps its banner.
                    post.url = stored_url = None
                post.microblog = True
                if warning := content_warning_from(request_json['object']):
                    new_title = shorten_string(warning, 255)  # a warning hides the body, so the body must not become the title

            if episode_audio_url:
                post.url = episode_audio_url  # not the episode page link the microblog branch above took from the content

            # An edit is held to the phrases a new post is (new_post), before any of it is stored
            texts = [new_title] + [audio_title_from(attachment) for attachment in attachments_of(request_json['object'])]
            if request_json['object'].get('content') is not None:
                texts.append(post.body)
            for variant in (language_variants_from(request_json['object'], post.quote_ap_id)[1] or {}).values():
                texts += [variant['title'], html_to_text(variant['body_html'])]
            if holds_blocked_phrase(texts):
                db.session.expire(post)     # drops what was set on it above
                return False

            if old_title != new_title:
                post.title = new_title
                if '[NSFL]' in new_title.upper() or '(NSFL)' in new_title.upper() or '[COMBAT]' in new_title.upper():
                    post.nsfl = True
                if '[NSFW]' in new_title.upper() or '(NSFW)' in new_title.upper():
                    post.nsfw = True
            if 'sensitive' in request_json['object']:
                post.nsfw = request_json['object']['sensitive']
            if post.author.sensitized:   # an admin marks everything the account sends sensitive (account_state)
                post.nsfw = True
            post.content_warning = content_warning_from(request_json['object'])
            if 'nsfl' in request_json['object']:
                post.nsfl = request_json['object']['nsfl']

            # Language
            old_language_id = post.language_id
            map_code, post.language_variants = language_variants_from(request_json['object'], post.quote_ap_id)  # C3
            new_language = object_language(request_json['object'], map_code)
            # find_language_or_create() can return a row it has only add()ed, whose id is still
            # None (the app factory sets autoflush=False), so `id is None` means "brand new" and
            # not "same as a post that has no language". Assign the relationship and let
            # SQLAlchemy resolve the id at flush, as the tag and flair arms do.
            if new_language and (new_language.id is None or new_language.id != old_language_id):
                post.language = new_language

            # Tags
            if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
                post.tags.clear()
                # change back when lemmy supports flairs
                # post.flair.clear()
                flair_tags = []
                notified_ids = set()  # a repeated Mention tag notifies once (D242), as in the reply update
                for json_tag in request_json['object']['tag']:
                    # D1397, as the two reply tag loops.
                    json_tag = _as_dict(json_tag)
                    # a Hashtag with no name has nothing to attach, so skip it rather than raise after tags were cleared
                    if 'type' in json_tag and json_tag['type'] == 'Hashtag' and isinstance(json_tag.get('name'), str):
                        if json_tag['name'][
                           1:].lower() != post.community.name.lower():  # Lemmy adds the community slug as a hashtag on every post in the community, which we want to ignore
                            hashtag = find_hashtag_or_create(json_tag['name'])
                            if hashtag:
                                post.tags.append(hashtag)
                    if 'type' in json_tag and json_tag['type'] == 'lemmy:CommunityTag':
                        # change back when lemmy supports flairs
                        # flair = find_flair_or_create(json_tag, post.community_id)
                        # if flair:
                        #    post.flair.append(flair)
                        flair_tags.append(json_tag)
                    if 'type' in json_tag and json_tag['type'] == 'Mention':
                        profile_id = json_tag['href'] if 'href' in json_tag else None
                        if is_federating_url(profile_id):
                            profile_id = profile_id.lower()
                            recipient = User.query.filter_by(ap_profile_id=profile_id, ap_id=None).first()
                            # the reply path's suppression rules that mean anything on a post: the author
                            # mentioning themselves, a block, and a notification already sent (D254)
                            if recipient and recipient.id != post.user_id and can_view(post, recipient.id):
                                blocked_senders = blocked_users(recipient.id)
                                if post.user_id not in blocked_senders and post.instance_id not in blocked_or_banned_instances(recipient.id):
                                    existing_notification = Notification.query.filter(Notification.user_id == recipient.id,
                                                                                      Notification.url == f"{current_app.config['SERVER_URL']}/post/{post.id}").first()
                                    if not existing_notification and recipient.id not in notified_ids:
                                        notified_ids.add(recipient.id)
                                        author = db.session.get(User, post.user_id)
                                        targets_data = {'gen': '0',
                                                        'post_id': post.id,
                                                        'post_title': post.title,
                                                        'post_body': post.body,
                                                        'author_id': author.id,
                                                        'author_user_name': author.stored_link()
                                                        }
                                        # in the recipient's language, as the reply path does (D248)
                                        with force_locale(get_recipient_language(recipient.id)):
                                            notification = Notification(user_id=recipient.id,
                                                                        title=gettext(f"You have been mentioned in post {post.id}"),
                                                                        url=f"{current_app.config['SERVER_URL']}/post/{post.id}",
                                                                        author_id=post.user_id, notif_type=NOTIF_MENTION,
                                                                        subtype='post_mention',
                                                                        targets=targets_data)
                                        recipient.unread_notifications += 1
                                        db.session.add(notification)
                # remove when lemmy supports flairs
                # for now only clear tags if there's new ones or if maybe another PieFed instance is trying to remove them
                if len(flair_tags) > 0 or (post.instance.software == 'piefed' or post.instance.software == 'pylova'):
                    post.flair.clear()
                    for ft in flair_tags:
                        flair = find_flair_or_create(ft, post.community_id)
                        if flair:
                            post.flair.append(flair)

            post.comments_enabled = request_json['object']['commentsEnabled'] if 'commentsEnabled' in request_json['object'] else True
            try:
                post.ap_updated = datetime.fromisoformat(request_json['object']['updated']) if 'updated' in request_json['object'] else utcnow()
            except (ValueError, TypeError):
                post.ap_updated = utcnow()
            post.edited_at = utcnow()

            # D1397. `request_json['object']['type']` -- a peer key read with no
            # membership test, and the inbox's own `object_has_missing_fields` checks
            # the ACTIVITY's keys, not the object's. An Update whose object carries no
            # `type` was a KeyError here, after the function had already written the
            # title, the tags and the flair.
            if request_json['object'].get('type') == 'Video':
                # fetching individual user details to attach to votes is probably too convoluted, so take the instance's word for it
                upvotes = 1  # from OP
                downvotes = 0
                endpoints = ['likes', 'dislikes']
                for endpoint in endpoints:
                    if endpoint in request_json['object']:
                        try:   # the inbox: one attempt, no sleep (D775)
                            object_request = get_request(request_json['object'][endpoint], headers={'Accept': AP_FETCH_ACCEPT})
                        except httpx.HTTPError:
                            object_request = None
                        if object_request and object_request.status_code == 200:
                            try:
                                object = object_request.json()
                            except:
                                object_request.close()
                                object = None
                            object_request.close()
                            if object and 'totalItems' in object:
                                if endpoint == 'likes':
                                    upvotes += object['totalItems']
                                if endpoint == 'dislikes':
                                    downvotes += object['totalItems']

                multiplier = 1.0
                post.up_votes = upvotes * multiplier
                post.down_votes = downvotes
                post.score = upvotes - downvotes
                post.ranking = post.post_ranking(post.score + post.reply_count, post.posted_at)
                post.ranking_scaled = int(post.ranking + post.community.scale_by())
                # return now for PeerTube, otherwise rest of this function breaks the post
                db.session.commit()
                return

            if request_json['object'].get('type') == 'Question':  # D1397, as :3495
                # an Update is probably just informing us of new totals, but it could be an Edit to the Poll itself (totalItems for all choices will be 0)
                mode = 'single'
                if 'oneOf' in request_json['object']:
                    votes = request_json['object']['oneOf']
                elif 'anyOf' in request_json['object']:
                    votes = request_json['object']['anyOf']
                    mode = 'multiple'
                else:
                    return

                total_vote_count = 0
                for vote in votes:
                    # D1397. `vote` and `vote['replies']` are both peer values and
                    # neither was checked: a string element made `'name' in vote` a
                    # substring test, and `vote['replies']` a TypeError.
                    vote = _as_dict(vote)
                    if not 'name' in vote:
                        continue
                    if not 'replies' in vote:
                        continue
                    if not 'totalItems' in _as_dict(vote['replies']):
                        continue
                    # D291. A count is a non-negative int, and anything else is treated as no count, like a missing
                    # totalItems: a negative could cancel another to the 0 that routes into the destructive Edit path
                    # below, and a non-number raised TypeError here.
                    if not _is_vote_count(vote['replies']['totalItems']):
                        continue

                    total_vote_count += vote['replies']['totalItems']

                if total_vote_count == 0:  # Edit, not a totals update
                    poll = Poll.query.filter_by(post_id=post.id).first()
                    if poll:
                        # D1330's other half. The membership test was here already;
                        # the string still went straight into a DateTime column, so a
                        # peer sending `endTime: "not a date"` was a DataError that
                        # took the whole edit with it.
                        end_poll = parse_ap_timestamp(request_json['object'].get('endTime'))
                        if end_poll is None:
                            return
                        poll.end_poll = end_poll
                        poll.mode = mode

                        db.session.execute(text('DELETE FROM "poll_choice_vote" WHERE post_id = :post_id'),
                                           {'post_id': post.id})
                        db.session.execute(text('DELETE FROM "poll_choice" WHERE post_id = :post_id'), {'post_id': post.id})

                        i = 1
                        for vote in votes:
                            # D1397, as the two totals loops around this one.
                            vote = _as_dict(vote)
                            if not 'name' in vote:
                                continue
                            new_choice = PollChoice(post_id=post.id, choice_text=vote['name'], sort_order=i)
                            db.session.add(new_choice)
                            i += 1
                        db.session.commit()
                    return

                # totals Update
                for vote in votes:
                    # D1397. `vote` and `vote['replies']` are both peer values and
                    # neither was checked: a string element made `'name' in vote` a
                    # substring test, and `vote['replies']` a TypeError.
                    vote = _as_dict(vote)
                    if not 'name' in vote:
                        continue
                    if not 'replies' in vote:
                        continue
                    if not 'totalItems' in _as_dict(vote['replies']):
                        continue
                    if not _is_vote_count(vote['replies']['totalItems']):  # D291, as the counting loop
                        continue
                    choice = PollChoice.query.filter_by(post_id=post.id, choice_text=vote['name']).first()
                    if choice:
                        choice.num_votes = vote['replies']['totalItems']
                db.session.commit()
                # no URLs in Polls to worry about, so return now
                return

            old_db_entry_to_delete = None

            if request_json['object'].get('type') == 'Event':  # D1397, as :3495
                event = Event.query.filter_by(post_id=post.id).first()
                if event:
                    # D1353, which is D1339 on the UPDATE side. Round 150 repaired the
                    # same thirteen reads in `new_post`'s Event branch and left this
                    # copy alone: every one of them was `request_json['object'][...]`,
                    # so an Event edit missing ANY key was a KeyError, and nine of
                    # these are optional in the vocabulary. The two timestamps went
                    # into `datetime.fromisoformat` directly, which is `ValueError:
                    # Invalid isoformat string` for anything else -- and both raise out
                    # of the inbox, so the edit was simply lost.
                    #
                    # Every field keeps its previous value when the peer does not send
                    # a usable one, because an Update carries the whole object: a key
                    # this instance cannot read is not the same as the peer clearing
                    # the field, and guessing wrong in that direction silently erases
                    # an event's details.
                    event_json = request_json['object']
                    start = parse_ap_timestamp(event_json.get('startTime'))
                    if start is not None:
                        event.start = start
                    end = parse_ap_timestamp(event_json.get('endTime'))
                    if end is not None:
                        event.end = end
                    if 'timezone' in event_json:
                        event.timezone = _as_text(event_json.get('timezone'), 30) or event.timezone
                    if 'maximumAttendeeCapacity' in event_json:
                        event.max_attendees = _as_int(event_json.get('maximumAttendeeCapacity'),
                                                      event.max_attendees or 0)
                    if 'participantCount' in event_json:
                        event.participant_count = _as_int(event_json.get('participantCount'),
                                                          event.participant_count or 0)
                    if 'onlineLink' in event_json:
                        # D1403, as new_post: a peer's url needs its scheme checked
                        # before a template makes it an href.
                        event.online_link = _as_url(event_json.get('onlineLink'), 1024)
                    if 'joinMode' in event_json:
                        event.join_mode = _as_text(event_json.get('joinMode'), 10) or 'free'
                    if 'externalParticipationUrl' in event_json:
                        event.external_participation_url = _as_url(
                            event_json.get('externalParticipationUrl'), 1024)
                    if 'anonymousParticipation' in event_json:
                        event.anonymous_participation = bool(event_json.get('anonymousParticipation'))
                    if 'isOnline' in event_json:
                        event.online = bool(event_json.get('isOnline'))
                    if 'buyTicketsLink' in event_json:
                        event.buy_tickets_link = _as_url(event_json.get('buyTicketsLink'), 1024)
                    if isinstance(event_json.get('attachment'), list):  # R223: absent from the list = removed
                        event.more_info_url = more_info_url_from(event_json.get('attachment'))
                    if 'feeCurrency' in event_json:
                        event.event_fee_currency = _as_text(event_json.get('feeCurrency'), 4)
                    if 'feeAmount' in event_json:
                        event.event_fee_amount = _as_float(event_json.get('feeAmount'),
                                                           event.event_fee_amount or 0)
                    if post.image:
                        post.image.delete_from_disk()
                        old_db_entry_to_delete = post.image_id
                    # D1352. `'url' in request_json['object']['image']` is a guard that
                    # subscripts what it guards: on a bare-string `image` it is a
                    # SUBSTRING test, so `image: "https://peer.test/url.png"` passed it
                    # and the subscript below was then `TypeError: string indices must
                    # be integers`; `image: 5` failed the guard itself with `argument
                    # of type 'int' is not iterable`.
                    image_url = image_url_from(request_json['object'].get('image'))
                    if image_url:
                        image = File(source_url=image_url)
                        db.session.add(image)
                        db.session.commit()
                        post.image = image
                        if get_setting('cache_remote_images_locally', True):
                            make_image_sizes(image.id, 170, 512, 'posts')
                    else:
                        post.image_id = None
                    db.session.commit()

            # Links
            old_url = post.url
            # An Event with no Link attachment must compare EQUAL to what it already
            # holds, so the "this url has changed" arm below does not run: that arm's
            # `else` sets POST_TYPE_ARTICLE and clears image_id, silently turning an
            # event into a discussion and deleting its banner on an Update that
            # touched neither. This used to be the literal '' -- new_post()'s Event
            # branch's own "no url" value -- which only matched events created that
            # way. app/shared/post.py:613 stores None for a locally created event
            # with a banner image, and new_post() now does too (None is the column's
            # value for "no url", and post_to_page gates the outbound attachment on
            # `post.url is not None`, so '' federated `{"href": ""}` to peers).
            # Comparing old_url with itself matches whichever sentinel is stored,
            # including the '' in rows written before that change -- which is what
            # makes it safe without a migration. An attachment in this Update still
            # overwrites new_url below, so a real url change is still detected.
            new_url = old_url if post.type == POST_TYPE_EVENT or episode_audio_url else None
            # D1397. The `'type' in ...[0]` guard checked ONE element -- as a
            # membership test over whatever that element is, so a string element
            # containing 'type' passed it -- and then every element was subscripted
            # unguarded: `attachment['type']` is a KeyError for a dict without it and a
            # TypeError for a string. `_as_dict(...).get('type')` answers None for both,
            # which matches none of the arms. Every element is scanned, not only the
            # first, so a junk first entry cannot hide the attachments behind it (R202).
            chosen_attachment = None   # the attachment whose url the Update sets, if one does
            if ('attachment' in request_json['object'] and
                    isinstance(request_json['object']['attachment'], list) and
                    len(request_json['object']['attachment']) > 0 and
                    any('type' in _as_dict(attachment) for attachment in request_json['object']['attachment'])):

                for attachment in request_json['object']['attachment']:
                    attachment = _as_dict(attachment)
                    if attachment.get('type') == 'Link' and not is_more_info_link(attachment):  # R223: an event's own
                        if 'href' in attachment:
                            new_url = attachment['href']  # Lemmy < 0.19.4
                        elif 'url' in attachment:
                            new_url = attachment['url']  # NodeBB
                        if new_url:
                            chosen_attachment = attachment
                            break
                    elif attachment.get('type') == 'Document':
                        new_url = attachment['url']  # Mastodon
                        mark_audio_attachment(post, attachment)
                        if new_url:
                            chosen_attachment = attachment
                            break
                    elif attachment.get('type') == 'Audio':  # WordPress podcast
                        new_url = attachment['url']
                        mark_audio_attachment(post, attachment)
                        if audio_title := audio_title_from(attachment):
                            post.title = audio_title
                        if new_url:
                            chosen_attachment = attachment
                            break
                # Lastly, check for image posts. Mbin sends link posts with both image and link and we want to ignore the image in that case.
                if not new_url:
                    for attachment in request_json['object']['attachment']:
                        attachment = _as_dict(attachment)
                        if attachment.get('type') == 'Image':
                            new_url = attachment['url']  # PixelFed, PieFed, Lemmy >= 0.19.4
                            chosen_attachment = attachment
                            if new_url:   # the first image is the post's own, as a Create takes it: a gallery's
                                break     # url is its first picture and set_post_gallery keeps the rest in order (G-3)

            if 'attachment' in request_json['object'] and isinstance(request_json['object']['attachment'],
                                                                     dict):  # Mastodon / a.gup.pe
                # D1397. A dict `attachment` without `url` was a KeyError here, and
                # the Update went with it; None falls through to the parse guard below.
                new_url = request_json['object']['attachment'].get('url')
                chosen_attachment = request_json['object']['attachment'] if new_url else None
            if chosen_attachment is not None and object_type not in MEDIA_URL_KIND:
                drop_stale_audio_marker(post, chosen_attachment, new_url)
            if object_type in MEDIA_URL_KIND:  # C4: the media URL replaces the stored one only when it is usable
                new_url = media_url_from(request_json['object'], MEDIA_URL_KIND[object_type]) or old_url
                if object_type == 'Audio':
                    post.extensions = {**(post.extensions or {}), 'media_type': 'audio'}
            if new_url and not url_is_storable(new_url):
                # A peer-supplied attachment url urlparse refuses, or one naming a
                # scheme an href may not carry -- D1404, where an Update replaced an
                # already-stored https url with javascript:. Keep the url the post
                # already has (R213): clearing it would let a peer wipe a link by
                # naming a scheme we will not store, and rejecting the Update would
                # hand peers a way to make us drop their content. Also the only thing
                # standing between here and an AttributeError two lines down: since
                # the urlparse guard landed, domain_from_url returns None for these
                # rather than raising, and `new_domain.banned` would then be
                # 'NoneType' object has no attribute 'banned'.
                new_url = old_url
            new_domain = None
            if new_url:
                # `if new_domain and` for the same reason app/models.py's new_post and
                # the three sites in app/shared/post.py use it: domain_from_url returns
                # None for a url whose host it cannot determine, and the parse guard
                # above does not cover the hostless-but-parseable case ('https:///x'
                # parses, .hostname is None). new_url is peer-supplied.
                new_domain = domain_from_url(new_url)
                if new_domain and domain_refused(new_domain):
                    post.url = stored_url
                    db.session.commit()
                    return  # reject change to url if new domain is banned
            if old_url != new_url:
                if post.image:
                    post.image.delete_from_disk()
                    old_db_entry_to_delete = post.image_id
                if new_url:
                    thumbnail_url, embed_url = fixup_url(new_url)
                    post.url = embed_url
                    image = None
                    # C4: Audio and Document never reach is_image_url, which fetches a url with no image extension
                    if object_type == 'Image' or (object_type not in ('Audio', 'Document') and is_image_url(new_url)):
                        post.type = POST_TYPE_IMAGE
                        image = File(source_url=new_url)
                        attachment_list = request_json['object'].get('attachment')
                        # _as_dict: element 0 may be a junk entry now that it does not gate the loop above (R202)
                        if isinstance(attachment_list, list) and attachment_list and \
                                _as_dict(attachment_list[0]).get('name') is not None:
                            image.alt_text = storable_alt_text(attachment_list[0]['name'])
                        elif object_type == 'Image' and isinstance(request_json['object'].get('name'), str):
                            image.alt_text = storable_alt_text(request_json['object']['name'])
                    else:
                        image_url = image_url_from(request_json['object'].get('image'))  # D1352
                        preview = video_preview(request_json['object']) if is_video_url(new_url) else None
                        if image_url:
                            image = File(source_url=image_url)
                        elif preview:   # Loops' thumbnail of the new video, as new_post takes it (I1, I2)
                            preview_url, preview_name, width, height = preview
                            attachment_list = request_json['object'].get('attachment')
                            name = _as_dict(attachment_list[0]).get('name') if isinstance(attachment_list, list) and \
                                attachment_list else None
                            image = File(source_url=preview_url, alt_text=storable_alt_text(name or preview_name),
                                         width=width, height=height)
                        elif object_type not in ('Audio', 'Document'):  # C4 R2: that would fetch the media file itself
                            # Let's see if we can do better than the source instance did!
                            opengraph = opengraph_parse(thumbnail_url)
                            if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                                # D1405, as app/models.py: `og:image` reaches
                                # `File.source_url`, which is rendered as an href.
                                filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                                if filename:
                                    image = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                        if object_type in ('Audio', 'Document'):
                            post.type = POST_TYPE_LINK  # C4: a media file is a link post, never probed
                        elif is_video_hosting_site(embed_url) or is_video_url(new_url):
                            post.type = POST_TYPE_VIDEO
                        else:
                            post.type = POST_TYPE_LINK
                    if image:
                        db.session.add(image)
                        db.session.commit()
                        post.image = image
                        if get_setting('cache_remote_images_locally', True):
                            make_image_sizes(image.id, 170, 512, 'posts')  # the 512 sized image is for masonry view
                    else:
                        old_db_entry_to_delete = None

                    # url domain
                    old_domain = domain_from_url(old_url) if old_url else None
                    if new_domain and old_domain != new_domain:
                        # notify about links to banned websites.
                        already_notified = set()  # often admins and mods are the same people - avoid notifying them twice
                        # D1391. `post.domain` here is the OLD Domain object -- the
                        # new one is assigned below -- and `Notification.targets` is a
                        # db.JSON column, so this could not be stored at all.
                        # Measured: `StatementError (builtins.TypeError) Object of
                        # type Domain is not JSON serializable`, which a peer reaches
                        # by editing a post's link to a domain whose `notify_mods` or
                        # `notify_admins` an admin has set.
                        #
                        # `suspect_user_user_name` is what
                        # app/templates/user/notifs/20.html:110 reads for this
                        # subtype; no producer wrote it.
                        targets_data = {'gen': '0',
                                        'post_id': post.id,
                                        'orig_post_title': post.title,
                                        'orig_post_body': post.body,
                                        'orig_post_domain': new_domain.name,
                                        'suspect_user_id': post.user_id,
                                        'suspect_user_user_name': (
                                            post.author.stored_link() if post.author else ''),
                                        }
                        if new_domain.notify_mods:
                            for community_member in post.community.moderators():
                                # local moderators only, as edit_post does: a remote one never sees the row (D288)
                                if community_member.user.is_local():
                                    notify = Notification(title='Suspicious content', url=post.ap_id,
                                                          user_id=community_member.user_id,
                                                          author_id=1, notif_type=NOTIF_REPORT,
                                                          subtype='post_from_suspicious_domain',
                                                          targets=targets_data)
                                    db.session.add(notify)
                                    already_notified.add(community_member.user_id)
                        if new_domain.notify_admins:
                            for admin in recipients_for('moderate all communities', on=post):
                                if admin.id not in already_notified:
                                    # D1391. Rebuilt per admin with `post.domain`, the
                                    # same unserialisable object as above; the dict
                                    # built once before the loop already holds
                                    # everything this needs.
                                    notify = Notification(title='Suspicious content',
                                                          url=post.ap_id, user_id=admin.id,
                                                          author_id=1, notif_type=NOTIF_REPORT,
                                                          subtype='post_from_suspicious_domain',
                                                          targets=targets_data)
                                    db.session.add(notify)
                        new_domain.post_count += 1
                        post.domain = new_domain

                    # Fix-up cross posts (Posts which link to the same url as other posts)
                    if post.cross_posts is not None:
                        post.calculate_cross_posts(url_changed=True)

                else:
                    post.type = POST_TYPE_ARTICLE
                    # None, not '': Post.url is nullable with no default, so None is
                    # what the column holds for a post that has no url, and it is what
                    # the other peer-supplied write in this function (the microblog
                    # branch, ~line 2902) already stores. Every consumer in app/ and in
                    # the templates either reads post.url for truth ('if post.url:',
                    # '{% if post.url %}'), which cannot tell '' from None, or is gated
                    # on a post type this branch cannot produce -- it sets
                    # POST_TYPE_ARTICLE on the line above. '' additionally made this
                    # branch non-idempotent: new_url is initialised to None for every
                    # non-Event type (~line 3111), so a stored '' made `old_url !=
                    # new_url` true again on the NEXT Update and re-ran this whole arm
                    # -- clearing image_id and recalculating cross posts -- every time.
                    post.url = None
                    post.image_id = None
                    if post.cross_posts is not None:  # unlikely, but not impossible
                        post.calculate_cross_posts(delete_only=True)

            db.session.commit()
            if old_db_entry_to_delete:
                File.query.filter_by(id=old_db_entry_to_delete).delete()
                db.session.commit()

            # An Update that carries attachments replaces the album, as it replaces the image
            if 'attachment' in request_json['object']:
                set_post_gallery(post, request_json, post.community.low_quality)
    except LockNotOwnedError:
        pass


def _users_vote(voted_on, user):
    """`user`'s vote row on the Post or PostReply `voted_on`, or None."""
    if isinstance(voted_on, Post):
        return PostVote.query.filter_by(user_id=user.id, post_id=voted_on.id).first()
    return PostReplyVote.query.filter_by(user_id=user.id, post_reply_id=voted_on.id).first()


def _take_back_vote(voted_on, existing_vote):
    """Delete `existing_vote` from `voted_on`, moving the counters and the author's reputation back.

    A deleted vote that carried an emoji was counted in the target's `emoji_reactions` cache, so the cache is
    rebuilt (interop C1 item 3). It used to be left stale, which showed an undone reaction forever."""
    had_emoji = existing_vote.emoji is not None
    with db.session.begin_nested():
        db.session.execute(text('UPDATE "user" SET reputation = reputation - :effect WHERE id = :user_id'),
                           {'effect': existing_vote.effect, 'user_id': voted_on.user_id})
    if existing_vote.effect < 0:  # Lemmy sends 'like' for upvote and 'dislike' for down votes. Cool! When it undoes an upvote it sends an 'Undo Like'. Fine. When it undoes a downvote it sends an 'Undo Like' - not 'Undo Dislike'?!
        voted_on.down_votes -= 1
    else:
        voted_on.up_votes -= 1
    voted_on.score -= existing_vote.effect
    db.session.delete(existing_vote)
    db.session.commit()
    if had_emoji:
        voted_on.update_reaction_cache()
        db.session.commit()


def vote_state(voted_on, user) -> tuple | None:
    """`user`'s vote on the Post or PostReply `voted_on` as (effect, emoji), or None: compared before and after
    Post.vote, which can create, turn, take back or leave a vote (R-UNDORELEASE, review M3)."""
    vote = _users_vote(voted_on, user)
    return None if vote is None else (vote.effect, vote.emoji)


def held_vote_direction(target_ap_id, user) -> int | None:
    """Which way `user`'s vote on the post or comment at `target_ap_id` points: 1 up, -1 down, None for no vote."""
    voted_on = find_liked_object(target_ap_id)
    vote = _users_vote(voted_on, user) if isinstance(voted_on, (Post, PostReply)) else None
    if vote is None:
        return None
    return -1 if vote.effect < 0 else 1


def undo_vote(comment, post, target_ap_id, user):
    """Take back `user`'s vote on the post or comment at `target_ap_id`, and return that post or comment.

    Returns None when `target_ap_id` names neither. A target with no vote from this user still returns the
    target: a repeated Undo is a successful no-op. `comment` and `post` are unused and kept for the callers."""
    voted_on = find_liked_object(target_ap_id)
    if not isinstance(voted_on, (Post, PostReply)):
        return None
    with vote_lock(voted_on):   # as Post.vote and PostReply.vote: the vote is read and taken back by one of them at a time
        existing_vote = _users_vote(voted_on, user)
        if existing_vote:
            # Upstream 877cc1d19 (ban from voting): an account that may not cast a vote of this kind here may not take
            # one back either. As process_downvote asks it, a peer's downvote is weighed by the storage rule.
            if existing_vote.effect < 0:
                if not can_downvote(user, voted_on.community, incoming=True):
                    return None
            elif not can_upvote(user, voted_on.community):
                return None
            _take_back_vote(voted_on, existing_vote)
    return voted_on


def undo_reaction(target_ap_id, user, emoji) -> tuple[Post | PostReply | None, bool]:
    """Take back `user`'s EmojiReact on the post or comment at `target_ap_id`: (that post or comment, whether a
    reaction was taken back). The target is None when `target_ap_id` names neither.

    An EmojiReact is stored as the user's one vote row with the emoji in its `emoji` column (process_upvote), so
    only a vote carrying an emoji is a reaction; a plain vote is never taken back. When the Undo names an emoji
    (`emoji` set), the vote must still carry that one: a user who has switched to another reaction since keeps
    the new one. With no emoji named, any reaction of the user on the target is the one undone (interop C1 item 3)."""
    voted_on = find_liked_object(target_ap_id)
    if not isinstance(voted_on, (Post, PostReply)):
        return None, False
    with vote_lock(voted_on):
        existing_vote = _users_vote(voted_on, user)
        if existing_vote is None or existing_vote.emoji is None or (emoji is not None and existing_vote.emoji != emoji):
            return voted_on, False
        _take_back_vote(voted_on, existing_vote)
    return voted_on, True


def undo_boost(target_ap_id: str, user: User) -> Union[Post, None]:
    """Remove `user`'s boost of the post at `target_ap_id`.

    Returns the post so the caller can log a result, mirroring undo_vote().
    A post with no boost from this user still returns the post: a repeated Undo
    is a successful no-op, not a failure.

    This function does not log; the routes.py call site is the sole logger.
    This mirrors undo_vote() and is intentionally opposite to
    process_announce_of_uri(), which self-logs on all paths.
    """
    if not target_ap_id:
        return None
    post = Post.get_by_ap_id(target_ap_id)
    if not post:
        return None
    remove_boost(post, user)
    return post


def process_report(user, reported, request_json, session) -> bool:
    """Record a peer's Flag, and say whether it was recorded.

    D1401. The return value is new. `find_reported_object` resolves the flagged id
    through `find_actor_or_create`, whose own signature is
    `Union[User, Community, Feed, None]` -- so a peer flagging one of our COMMUNITIES
    reaches the `elif isinstance(reported, Community): ...` arm below, which is a bare
    ellipsis, and a peer flagging a Feed matches no arm at all. Either way this
    function did nothing and said nothing, and the caller went on to log
    `APLOG_REPORT, APLOG_SUCCESS` and fan the Flag out to the moderators' instances.

    Measured:

        find_reported_object(<a community actor url>)  ->  Community
        process_report(reporter, community, ...)       ->  0 Report rows
                                                           0 Notifications

    So a report about a community was accepted, announced to other instances, logged
    as a success, and recorded nowhere: no row in `/admin/reports`, no notification,
    nothing a local admin could ever see. The log said the opposite of what happened,
    which is worse than the missing feature -- an operator reading it has no reason to
    look.

    The Community and Conversation arms are still unimplemented. Implementing them is
    a feature, not a repair: a community report needs the `targets` dict D1393 defined
    for `community_report.html` (`suspect_community_name`, `reporter_user_name`) and a
    notification subtype, and a conversation report needs the same for
    `conversation_report.html`. What this change fixes is the claim, so the caller can
    log a report it dropped as dropped.
    """
    # Report.ap_id lets an Undo of this Flag find the report (interop C1 item 3). An id too long for the
    # column is not truncated: a truncated id matches no Undo, and the reporter-and-target fallback still does.
    # The id is the sender's choice, so it is kept only when it is on the host of the actor who signed the Flag.
    flag_id = request_json.get('id')
    ap_id = None
    if isinstance(flag_id, str) and len(flag_id) <= 255 and host_of(flag_id) and \
            host_of(flag_id) == host_of(user.ap_profile_id or ''):
        ap_id = flag_id

    # The reason is the summary (Lemmy), else the content (PeerTube has no summary); Mbin sends both null when the
    # reporter gave none, which was a TypeError below (contracts §6). Only text is a reason.
    reasons = next((value for value in (request_json.get('summary'), request_json.get('content'))
                    if isinstance(value, str)), '')
    description = ''

    if isinstance(reported, User):
        if reported.reports == -1:
            # `-1` means this target is exempt from reports. Nothing is recorded, so
            # the caller must not log a success either (D1401).
            return False
        type = REPORT_TYPE_USER
        source_instance = session.get(Instance, user.instance_id)
        targets_data = {'gen': '0',
                        'suspect_user_id': reported.id,
                        'suspect_user_user_name': reported.stored_link(),
                        'reporter_id': user.id,
                        'reporter_user_name': user.stored_link(),
                        'source_instance_id': user.instance_id,
                        'source_instance_domain': source_instance.domain if source_instance else '',
                        'reasons': reasons,
                        'description': description
                        }
        report = Report(reasons=reasons[:255], description=description[:255],
                        type=type, reporter_id=user.id, suspect_user_id=reported.id,
                        source_instance_id=user.instance_id, targets=targets_data, ap_id=ap_id)
        session.add(report)
        session.commit()  # Need to commit to get an id
        
        # Add the report id to the targets data
        targets_data['report_id'] = report.id
        report.targets = targets_data

        # Notify site admin
        already_notified = set()
        for admin in recipients_for('administer all users', on=reported):
            if admin.id not in already_notified:
                notify = Notification(title='Reported user', url='/admin/reports', user_id=admin.id,
                                      author_id=user.id, notif_type=NOTIF_REPORT,
                                      subtype='user_reported',
                                      targets=targets_data)
                session.add(notify)
                admin.unread_notifications += 1
        reported.reports += 1
        session.commit()
        return True
    elif isinstance(reported, Post):
        if reported.reports == -1:
            # `-1` means this target is exempt from reports. Nothing is recorded, so
            # the caller must not log a success either (D1401).
            return False
        type = REPORT_TYPE_POST
        suspect_author = session.get(User, reported.author.id)
        source_instance = session.get(Instance, user.instance_id)
        targets_data = {'gen': '0',
                        'suspect_post_id': reported.id,
                        'suspect_user_id': reported.author.id,
                        'suspect_user_user_name': suspect_author.stored_link(),
                        'reporter_id': user.id,
                        'reporter_user_name': user.stored_link(),
                        'source_instance_id': user.instance_id,
                        'source_instance_domain': source_instance.domain if source_instance else '',
                        'orig_post_title': reported.title,
                        'orig_post_body': reported.body
                        }
        report = Report(reasons=reasons[:255], description=description[:255], type=type, reporter_id=user.id,
                        suspect_user_id=reported.author.id, suspect_post_id=reported.id,
                        suspect_community_id=reported.community.id, in_community_id=reported.community.id,
                        source_instance_id=user.instance_id, targets=targets_data, ap_id=ap_id)
        session.add(report)
        session.commit()  # Need to commit to get an id
                
        # Add the report id to the targets data
        targets_data['report_id'] = report.id
        report.targets = targets_data

        already_notified = set()
        for mod in reported.community.moderators():
            notification = Notification(user_id=mod.user_id, title=_('A post has been reported'),
                                        url=f"{current_app.config['SERVER_URL']}/post/{reported.id}",
                                        author_id=user.id, notif_type=NOTIF_REPORT,
                                        subtype='post_reported',
                                        targets=targets_data)
            session.add(notification)
            already_notified.add(mod.user_id)

        if reported.community.is_local() and reported.community.un_moderated:
            # Notify site admin if community is un-moderated
            already_notified = set()
            for admin in recipients_for('moderate all communities', on=reported):
                if admin.id not in already_notified:
                    # D1392. This is the POST branch, and the moderators above
                    # are told `post_reported` for the same report -- the admin
                    # was told `user_reported`, so
                    # app/templates/user/notifs/20.html rendered them the block
                    # for a reported USER: the wrong heading, and no post title
                    # or body, though `targets_data` carries both. That block
                    # reads `targets.reasons` and `targets.description`, which a
                    # post report's dict does not have, so its detail panel
                    # could not render either.
                    notify = Notification(title=_('A post has been reported'), url='/admin/reports', user_id=admin.id,
                                          author_id=user.id, notif_type=NOTIF_REPORT,
                                          subtype='post_reported',
                                          targets=targets_data)
                    session.add(notify)
                    admin.unread_notifications += 1
                    session.commit()

        reported.reports += 1
        session.commit()
        return True
    elif isinstance(reported, PostReply):
        if reported.reports == -1:
            # `-1` means this target is exempt from reports. Nothing is recorded, so
            # the caller must not log a success either (D1401).
            return False
        type = REPORT_TYPE_REPLY
        post = session.get(Post, reported.post_id)
        suspect_author = session.get(User, reported.author.id)
        source_instance = session.get(Instance, user.instance_id)
        targets_data = {'gen': '0',
                        'suspect_comment_id': reported.id,
                        'suspect_user_id': reported.author.id,
                        'suspect_user_user_name': suspect_author.stored_link(),
                        'reporter_id': user.id,
                        # `user_name`, not `name`: `User` has no `name`, so a
                        # reporter with no ap_id -- which is what a LOCAL actor
                        # is -- was an AttributeError here and the report was
                        # never filed. The two branches above spell it
                        # correctly.
                        'reporter_user_name': user.stored_link(),
                        'source_instance_id': user.instance_id,
                        'source_instance_domain': source_instance.domain if source_instance else '',
                        'orig_comment_body': reported.body
                        }
        report = Report(reasons=reasons[:255], description=description[:255], type=type, reporter_id=user.id,
                        suspect_post_id=post.id,
                        suspect_community_id=post.community.id,
                        suspect_user_id=reported.author.id, suspect_post_reply_id=reported.id,
                        in_community_id=post.community.id,
                        source_instance_id=user.instance_id,
                        targets=targets_data, ap_id=ap_id)
        session.add(report)
        session.commit()  # Need to commit to get an id
                
        # Add the report id to the targets data
        targets_data['report_id'] = report.id
        report.targets = targets_data
        
        # Notify moderators
        already_notified = set()
        for mod in post.community.moderators():
            notification = Notification(user_id=mod.user_id, title=_('A comment has been reported'),
                                        url=f"{current_app.config['SERVER_URL']}/comment/{reported.id}",
                                        author_id=user.id, notif_type=NOTIF_REPORT,
                                        subtype='comment_reported',
                                        targets=targets_data)
            session.add(notification)
            already_notified.add(mod.user_id)

        if reported.community.is_local() and reported.community.un_moderated:
            # Notify site admin if community is un-moderated
            already_notified = set()
            for admin in recipients_for('moderate all communities', on=reported):
                if admin.id not in already_notified:
                    # D1392, the same mislabelling in the PostReply branch: the
                    # moderators above get `comment_reported`, the admin got
                    # `user_reported`.
                    notify = Notification(title=_('A comment has been reported'), url='/admin/reports', user_id=admin.id,
                                          author_id=user.id, notif_type=NOTIF_REPORT,
                                          subtype='comment_reported',
                                          targets=targets_data)
                    session.add(notify)
                    admin.unread_notifications += 1
                    session.commit()

        reported.reports += 1
        session.commit()
        return True
    elif isinstance(reported, Community):
        # D1401. Unimplemented, and now honest about it -- see this function's
        # docstring for why implementing it is a feature rather than a repair.
        return False
    elif isinstance(reported, Conversation):
        return False
    # Anything else `find_reported_object` can hand us, which today means a Feed:
    # `find_actor_or_create` returns one and no arm above matches it.
    return False


# What a report is about, by the type find_reported_object resolves: the Report column naming it, and the
# Report.type process_report gives it. Communities and conversations are not recorded (process_report, D1401).
REPORT_SUSPECT = {Post: ('suspect_post_id', REPORT_TYPE_POST),
                  PostReply: ('suspect_post_reply_id', REPORT_TYPE_REPLY),
                  User: ('suspect_user_id', REPORT_TYPE_USER)}


def withdraw_report(report: Report, session) -> None:
    """Delete an open report and correct what it raised.

    process_report added one to the suspect's `reports` counter and sent NOTIF_REPORT notifications, authored
    by the reporter and carrying the suspect's id in `targets`. Withdrawing takes the one back (never below 0:
    a moderator resolving another report on the same suspect resets the counter to 0, and -1 means exempt),
    deletes those notifications while unread, and recounts each recipient's `unread_notifications`.

    The moderators' Ignore (community_moderate_report_ignore) is not reused: it keeps the report as discarded
    and sets the counter to -1, which exempts the suspect from all future reports. A withdrawn report is one
    that should never have been filed, not one a moderator judged."""
    if report.suspect_post_reply_id:
        suspect = session.get(PostReply, report.suspect_post_reply_id)
        subtype, target_key, column = 'comment_reported', 'suspect_comment_id', 'suspect_post_reply_id'
    elif report.suspect_post_id:
        suspect = session.get(Post, report.suspect_post_id)
        subtype, target_key, column = 'post_reported', 'suspect_post_id', 'suspect_post_id'
    else:
        suspect = session.get(User, report.suspect_user_id)
        subtype, target_key, column = 'user_reported', 'suspect_user_id', 'suspect_user_id'
    target_id = getattr(report, column)
    if suspect.reports > 0:
        suspect.reports -= 1
    # A notification does not name the report that raised it. While another open report by the same reporter on
    # the same target remains, its notifications cannot be told apart from this one's, so all are kept
    another_open = session.query(Report.id).filter_by(reporter_id=report.reporter_id, type=report.type,
                                                      status=REPORT_STATE_NEW, **{column: target_id}).\
        filter(Report.id != report.id).first() is not None
    notifications = [] if another_open else session.query(Notification).\
        filter_by(notif_type=NOTIF_REPORT, subtype=subtype, author_id=report.reporter_id, read=False).\
        filter(Notification.targets[target_key].as_integer() == target_id).all()
    recipient_ids = {notification.user_id for notification in notifications}
    for notification in notifications:
        session.delete(notification)
    session.delete(report)
    session.flush()
    for recipient_id in recipient_ids:
        recipient = session.get(User, recipient_id)
        recipient.unread_notifications = session.query(Notification).filter_by(user_id=recipient_id,
                                                                                read=False).count()
    session.commit()


def withdraw_flag(user: User, flag: dict, session) -> tuple:
    """An Undo of a Flag by `user`, the signed actor. Returns (aplog_result, message) for the caller to log.

    Owner ruling (interop C1, 2026-10-11): withdraw the report if it is still open; if moderators already
    acted on it (escalated, appealed, resolved or discarded) keep it and log the Undo. Only the reporter may
    undo: an Undo naming another reporter's Flag id changes nothing and logs a failure.

    The report is found by the Flag's id (Report.ap_id) among `user`'s own reports: the id is the sender's
    choice and not unique, so another reporter's Flag under the same id must neither be withdrawn nor stand
    in the way. Failing that -- a report filed before the column existed, or a Flag without an id -- the
    newest report by `user` about the same target that has no ap_id; a report with an id is withdrawn only
    by an Undo naming it. The target is resolved without fetching (find_reported_object never creates an
    actor).

    The report row is locked (FOR UPDATE) from the status check to the delete, so a moderator acting on it
    at the same moment is not lost."""
    report = None
    flag_id = flag.get('id')
    if isinstance(flag_id, str):
        report = session.query(Report).filter_by(ap_id=flag_id, reporter_id=user.id).\
            order_by(Report.id.desc()).with_for_update().first()
    if report is None:
        target = flag.get('object')
        reported = find_reported_object(target) if isinstance(target, str) else None
        suspect = REPORT_SUSPECT.get(type(reported))
        if suspect is not None:
            column, report_type = suspect
            report = session.query(Report).filter_by(reporter_id=user.id, type=report_type,
                                                     **{column: reported.id}).\
                filter(Report.ap_id.is_(None)).\
                order_by(Report.created_at.desc(), Report.id.desc()).with_for_update().first()
    if report is None:
        if isinstance(flag_id, str) and session.query(Report.id).filter_by(ap_id=flag_id).first() is not None:
            # someone else's report: nothing changes, but an attempt to withdraw it is worth a distinct line
            return APLOG_FAILURE, 'Undo Flag: only the reporter may withdraw a report'
        return APLOG_IGNORED, 'Undo Flag: no matching report'
    if report.status != REPORT_STATE_NEW:
        session.commit()  # release the row lock
        return APLOG_IGNORED, f'Undo Flag: report {report.id} was already acted on and is kept'
    withdraw_report(report, session)
    return APLOG_SUCCESS, None


QUOTE_KEYS = ('quote', 'quoteUrl', 'quoteUri', '_misskey_quote')  # FEP-044f first, then Fedibird/Misskey legacy


_URL_FORBIDDEN = frozenset('"<>\\^`{|}')  # RFC 3986: never unencoded in a URI


def _valid_quote_id(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > 255 or not value.isascii():
        return False
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f or c in _URL_FORBIDDEN for c in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname)


def quote_id_from(obj: dict) -> str | None:
    """The id `obj` quotes (C2): the first valid value of QUOTE_KEYS, as a string or an object's `id`; None for
    none, or for a self-quote. An invalid value is skipped, so a later key still counts."""
    for key in QUOTE_KEYS:
        value = obj.get(key)
        if isinstance(value, dict):
            value = value.get('id')
        if _valid_quote_id(value):
            return None if value == obj.get('id') else value
    return None


def process_quote_boost(core_activity: dict, post_ap: str, their_post_ap: str):
    post = Post.get_by_ap_id(post_ap)
    if post is None:
        post = PostReply.get_by_ap_id(post_ap)
    # Amendment B (S7.4): a followers-only object publishes canQuote: [author] -- nobody else is authorized to quote it
    if post is not None and post.author.is_local() and is_open(post):
        # R205: the decision is recorded, so /quote_boost_auth vouches for this quote and no other
        quoted = {'post_id': post.id} if isinstance(post, Post) else {'post_reply_id': post.id}
        if QuoteAuthorization.query.filter_by(quoting_uri=their_post_ap, **quoted).first() is None:
            db.session.add(QuoteAuthorization(quoting_uri=their_post_ap, **quoted))
            db.session.commit()

        accept_activity = {
          "@context": [
            "https://www.w3.org/ns/activitystreams",
            {
              "QuoteRequest": "https://w3id.org/fep/044f#QuoteRequest"
            }
          ],
          "type": "Accept",
          "to": core_activity['actor'],
          "id": f"{owner_base(post)}/activities/{gibberish(15)}",
          "actor": post.author.public_url(),
          "object": core_activity,
          "result": f"{owner_base(post)}/quote_boost_auth?stamp={urllib.parse.quote(post.public_url(), safe='')};{urllib.parse.quote(their_post_ap, safe='')}"
        }
        to = find_actor_or_create_cached(core_activity['actor'])
        if to and to.instance.inbox:
            send_post_request(to.instance.inbox, accept_activity, post.author.private_key, post.author.public_url() + '#main-key')


def announcer_is_followed(user_id: int) -> bool:
    """True if at least one local user follows the remote user with this id.

    Called before any outbound fetch, so that an unfollowed remote party cannot
    make this instance request a URL of their choosing.

    A follow the remote side has explicitly rejected (is_accepted is False) does
    not open the gate. A pending (is_accepted is None) or accepted (True) follow
    does: Mastodon follows can sit pending indefinitely and those users still
    expect their timeline to work. `isnot(False)` (rather than `!= False`) is
    required so NULL (pending) rows are not excluded by SQL's NULL comparison
    semantics.
    """
    return db.session.query(UserFollower.id).filter(
        UserFollower.remote_user_id == user_id,
        UserFollower.is_inward == False,
        UserFollower.is_accepted.isnot(False)).first() is not None


def announcer_follows_author(user_id: int, post: Union[Post, None]) -> bool:
    """True when `user_id` is an accepted follower of the local author of `post`.

    A boost of a local post by someone who follows its author is what a Mastodon follower's boost looks like: the
    announcer follows us, and no local user follows the announcer, so announcer_is_followed does not apply.
    Only an accepted follow counts, and it can only exist for a local author (UserFollower.is_inward).
    """
    return post is not None and db.session.query(UserFollower.id).filter(
        UserFollower.local_user_id == post.user_id,
        UserFollower.remote_user_id == user_id,
        UserFollower.is_inward == True,
        UserFollower.is_accepted == True).first() is not None


def record_boost(post: Post, user: User) -> None:
    """Record that `user` boosted `post`, idempotently, and refresh the cache.

    Idempotent by query-then-insert: the same Announce can be redelivered after
    the 90 second Redis duplicate window in routes.py has expired.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing:
        return
    db.session.add(PostBoost(user_id=user.id, post_id=post.id))
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


def remove_boost(post: Post, user: User) -> None:
    """Remove `user`'s boost of `post` and refresh the cache.

    A missing row is a successful no-op, not a failure — remote instances re-send.
    """
    existing = db.session.query(PostBoost).filter_by(user_id=user.id, post_id=post.id).first()
    if existing is None:
        return
    db.session.delete(existing)
    db.session.commit()
    post.update_boost_cache()
    db.session.commit()


AS_PUBLIC = ('https://www.w3.org/ns/activitystreams#Public', 'as:Public', 'Public')


def _addressing_list(obj: dict, field: str) -> list:
    """Normalise one ActivityPub addressing field to a list of strings.

    `to` and `cc` are each independently a string, a list, or absent.
    """
    if not isinstance(obj, dict):
        return []
    value = obj.get(field)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str)]
    return []


def activitypub_visibility(obj: dict) -> str:
    """Classify an object's audience as 'public', 'unlisted', 'followers' or 'direct'.

    Pass the OBJECT, never the wrapping activity. In the boost path
    create_resolved_object() synthesises {'id': ..., 'object': post_data} with no
    addressing at the activity level, so reading the activity would see nothing and
    classify everything as public.

    Note that Post.private does NOT mean "not public": new_post() sets it for any
    titleless object, i.e. every microblog post, making it an unlisted marker.
    PostReply.private is no longer read or written: a reply's visibility column
    carries followers-only.

    Also note new_post() clears that private flag whenever the ACTIVITY-level
    'to' or 'cc' contains Public (app/models.py ~1802-1807), including via 'cc' --
    i.e. for a genuinely unlisted post. This classifier reads the OBJECT's own
    'to'/'cc' instead. So a directly-delivered unlisted Mastodon post ends up
    stored with private=False (new_post's activity-level check) even though this
    classifier would call it 'unlisted' (the object-level check): two sources of
    truth for addressing, five hundred lines apart. Do not conflate them.
    """
    to = _addressing_list(obj, 'to')
    cc = _addressing_list(obj, 'cc')

    if any(addr in AS_PUBLIC for addr in to):
        return 'public'
    if any(addr in AS_PUBLIC for addr in cc):
        return 'unlisted'
    if any(addr.endswith('/followers') for addr in to + cc):
        return 'followers'
    return 'direct'


def announce_target_uri(activity: dict) -> Union[str, None]:
    """Return the URI of the object an Announce (or Undo/Announce) refers to.

    Mastodon sends the object as a bare URI string. Some platforms embed the
    object, in which case its 'id' is the URI. Returns None if neither is usable.
    """
    if not isinstance(activity, dict):
        return None
    obj = activity.get('object')
    if isinstance(obj, str):
        return obj if obj else None
    if isinstance(obj, dict):
        obj_id = obj.get('id')
        return obj_id if isinstance(obj_id, str) and obj_id else None
    return None


def is_top_level(post_data: dict) -> bool:
    """True if a fetched object is a top-level post rather than a reply."""
    if not isinstance(post_data, dict):
        return False
    return not post_data.get('inReplyTo')


def _unserved_boost_reason(post) -> str:
    """Why a boost of `post` is refused, for the log only: `post_served_to_any_peer` has already said no."""
    community = post.community
    if community is not None and (community.private or community.local_only):
        return 'Boosted post belongs to a private or local_only community'
    if post_withheld_from_peers(post) is not None:   # local-only or unpublished: our post route refuses it
        return 'Boosted post is not served to other servers'
    if post.deleted:
        return 'Boosted post is deleted'
    return 'Boosted post is not public'


def process_microblog_announce(request_json, id, store_ap_json) -> Union[Post, None]:
    """Ingest a boost of a microblog post from an account a local user follows.

    Top-level posts only. Boosted replies are ignored: backfilling absent
    ancestors would mean unbounded recursion against untrusted hosts.
    """
    saved_json = request_json if store_ap_json else None

    uri = announce_target_uri(request_json)
    if not uri:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announce has no object URI')
        return None

    # Trust gate. Must stay above every network call in this function.
    actor = request_json.get('actor') if isinstance(request_json, dict) else None
    if not actor or not isinstance(actor, (str, dict)):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announce has no usable actor')
        return None
    announcer = find_actor_or_create_cached(actor, create_if_not_found=False)
    if not announcer or not isinstance(announcer, User):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Announce actor is not a known user')
        return None
    # Defence in depth, not the primary defence: find_actor_or_create_cached()
    # already rejects a banned actor, on a cache miss and on a cache hit alike.
    if announcer.banned:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, f'{announcer.ap_id} is banned')
        return None
    # Local posts carry a full ap_id from Post.generate_ap_id(), so this resolves
    # both already-ingested remote posts and posts authored on this instance.
    # A database lookup, so it may sit above the trust gate's refusal.
    post = Post.get_by_ap_id(uri)
    # A post on one of our own domains is looked up, never fetched (plan C4): by its path when its ap_id is not stored
    hosted = post is None and is_hosted_uri(uri)
    if hosted:
        found = local_object_for_url(uri)
        post = found if isinstance(found, Post) else None
    if not announcer_is_followed(announcer.id) and not announcer_follows_author(announcer.id, post):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Announce from unfollowed actor')
        return None

    if post:
        # Local ap_ids are guessable (https://<server>/post/<id>), so any remote
        # actor a single local user follows could otherwise Announce an arbitrary
        # local post URI into a post_boost row -- including one in a private
        # (invite-only) or local_only community the announcer was never a member
        # of. Refuse before recording rather than trusting the community's own
        # federation gate, which this path never goes through.
        # Only a post our post route serves to any peer is boosted: not withheld, not deleted, and public or unlisted
        # (spec 2026-10-14 §10 A12). can_view is no test here: it admits the author and the users the post Mentions,
        # and a boost of a followers-only post would widen its audience. The helper decides; the log names why.
        if not post_served_to_any_peer(post):
            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, _unserved_boost_reason(post))
            return None
        # A block outlives the follow it was made after: the accepted UserFollower row is still there
        if post.author.has_blocked_user(announcer.id) or post.author.has_blocked_instance(announcer.instance_id):
            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json,
                            'Boosted post author has blocked the announcer or its instance')
            return None
        record_boost(post, announcer)
        remember_undoable(request_json)   # audit F3: an Undo may name the boost by its id alone
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_SUCCESS, saved_json)
        return post
    if hosted:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json,
                        f'Boosted object is on a domain of ours and not here: {uri}')
        return None

    post_data = remote_object_to_json(uri, retry_delay=0)   # inbox processing: no sleep, no retry (D775)
    if not post_data:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Could not fetch boosted object ' + uri)
        return None

    if not is_top_level(post_data):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Boosted object is a reply')
        return None

    # create_resolved_object performs the attributedTo / domain-match impersonation
    # check. Do not duplicate it here.
    resolved = create_resolved_object(uri, post_data, host_of(uri),
                                      find_microblogging_community(), id, store_ap_json)
    if not isinstance(resolved, Post):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Boosted object did not resolve to a post')
        return None
    if not is_open(resolved):   # stored with the visibility its audience gives, which may be followers-only (A12)
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Boosted post is not public')
        return None

    record_boost(resolved, announcer)
    remember_undoable(request_json)   # audit F3
    return resolved


def process_announce_of_uri(request_json, community, id, store_ap_json) -> Union[Post, None]:
    """Route an Announce whose object is a bare URI.

    With no community, this is a microblog boost. Its object may be local content,
    in which case process_microblog_announce records the boost without fetching or
    creating anything -- which is why the local-content short-circuit below applies
    only to the community path.

    This function logs its own outcome on every path -- the caller must not log
    anything of its own on top of it. On the microblog path that means deferring
    entirely to process_microblog_announce, which already logs a distinct reason
    on every exit path itself, a boost of a post already held here included. On the community path, this function logs
    success/failure itself, using the same log type, result, and message strings
    routes.py used to log at its call site before this function existed.
    (Note: Undo handlers like undo_boost() follow the opposite contract --
    they do not log, delegating to the caller instead.)
    """
    if community is None:
        return process_microblog_announce(request_json, id, store_ap_json)

    uri = announce_target_uri(request_json)
    if not uri:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, request_json if store_ap_json else None,
                        'Announce has no object URI')
        return None

    if is_federating_url(uri):   # any federating domain's post is ours, not only the primary's (plan C3)
        log_incoming_ap(id, APLOG_DUPLICATE, APLOG_IGNORED, request_json if store_ap_json else None,
                        'Activity about local content which is already present')
        return None

    post = resolve_remote_post(uri, community, id, store_ap_json)
    if post:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_SUCCESS, request_json)
    else:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, request_json, 'Could not resolve post')
    return post


def custom_emoji_view(emoji, base, published: str) -> dict:
    """Lemmy's CustomEmojiView of `emoji`, its image on `base`: the site document's and custom_emoji's answer."""
    shortcode = emoji.token.strip(':') if emoji.token else ''   # the token without its colons
    keywords = [{"custom_emoji_id": emoji.id, "keyword": alias} for alias in (emoji.aliases or '').split()]
    return {
        "custom_emoji": {
            "id": emoji.id,
            "local_site_id": 1,
            "shortcode": shortcode,
            "image_url": link_on(emoji.url, base),
            "alt_text": shortcode,
            "category": emoji.category if emoji.category else "",
            "published": published
        },
        "keywords": keywords
    }


def lemmy_site_data(domain: DomainInfo):
    """The Lemmy site document `domain` answers /api/v3/site with: its URLs, its name (`domain_site_name`), its
    instance actor's key, its own counts and the admins and staff whose accounts are on it. The description, sidebar
    and icon are a sister domain's own where it set them (per-domain branding, spec §3.3), else the site's; the
    settings are the site's, shared by every domain."""
    site = g.site
    base = domain_base_url(domain)
    logo = own_value(domain, 'logo') or (site.logo if site.logo else '/static/images/piefed_logo_icon_t_75.png')
    registration_mode = registration_mode_on(domain, site)   # C3: this domain's own
    if registration_mode == 'RequireApplication' or registration_mode == 'Open':  # spammers crawl /api/v3/site looking for open instances
        registration_mode = 'RequireApplication'                                  # so never identify ourselves as open
    data = {
        "site_view": {
            "site": {
                "id": 1,
                "name": domain_site_name(domain, site),
                "sidebar": own_value(domain, 'sidebar') or site.sidebar,
                "published": utc_z(site.created_at, 'microseconds'),
                "updated": utc_z(site.updated, 'microseconds'),
                "icon": f"{base}{logo}",
                "banner": "",
                "description": own_value(domain, 'description') or site.description,
                "actor_id": f"{base}/",
                "last_refreshed_at": utc_z(site.updated, 'microseconds'),
                "inbox_url": f"{base}/inbox",
                "public_key": instance_actor_public_key(domain),
                "instance_id": 1
            },
            "local_site": {
                "id": 1,
                "site_id": 1,
                "site_setup": True,
                "enable_downvotes": site.enable_downvotes,
                "enable_nsfw": site.enable_nsfw,
                "enable_nsfl": site.enable_nsfl,
                "community_creation_admin_only": site.community_creation_admin_only,
                "require_email_verification": True,
                "application_question": site.application_question,
                "private_instance": False,
                "default_theme": "browser",
                "default_post_listing_type": "All",
                "hide_modlog_mod_names": True,
                "application_email_admins": True,
                "actor_name_max_length": 20,
                "federation_enabled": True,
                "captcha_enabled": captcha_enabled(),
                "captcha_difficulty": "medium",
                "published": utc_z(site.created_at, 'microseconds'),
                "updated": utc_z(site.updated, 'microseconds'),
                "registration_mode": registration_mode,
                "reports_email_admins": site.reports_email_admins,
                # what Lemmy 0.19.11's model requires, which Jerboa decodes this with (spec 2026-11-10-lemmy-v3-design)
                "federation_signed_fetch": True,
                "default_post_listing_mode": "List",
                "default_sort_type": "Hot"
            },
            "local_site_rate_limit": {
                "id": 1,
                "local_site_id": 1,
                "message": 999,
                "message_per_second": 60,
                "post": 50,
                "post_per_second": 600,
                "register": 20,
                "register_per_second": 3600,
                "image": 100,
                "image_per_second": 3600,
                "comment": 100,
                "comment_per_second": 600,
                "search": 999,
                "search_per_second": 600,
                "import_user_settings": 1,
                "import_user_settings_per_second": 86400,
                "published": utc_z(site.created_at, 'microseconds'),
            },
            "counts": {
                "id": 1,
                "site_id": 1,
                "users": users_total(federated=True, instance_id=domain.instance_id),
                "posts": local_posts(federated=True, instance_id=domain.instance_id),
                "comments": local_comments(federated=True, instance_id=domain.instance_id),
                "communities": local_communities(federated=True, instance_id=domain.instance_id),
                "users_active_day": active_day(federated=True, instance_id=domain.instance_id),
                "users_active_week": active_week(federated=True, instance_id=domain.instance_id),
                "users_active_month": active_month(federated=True, instance_id=domain.instance_id),
                "users_active_half_year": active_half_year(federated=True, instance_id=domain.instance_id)
            }
        },
        "admins": [],
        "version": current_app.config['VERSION'],
        "all_languages": [],
        "discussion_languages": [],
        "taglines": [],
        "custom_emojis": [],
        "blocked_urls": []
    }

    # Languages
    discussion_languages = []
    for language in Language.query.all():
        # hardcode English as the site language, for now. This will need to be an admin setting, soon.
        if language.code == 'und' or language.code == 'en':
            discussion_languages.append(language.id)
        data['all_languages'].append({
            'id': language.id,
            'code': language.code,
            'name': language.name
        })
    data['discussion_languages'] = discussion_languages

    # Custom emojis (only local instance emojis). They are the site's, every domain's (row 1), and every host serves
    # the same files, so a sister domain names ours on itself (plan C3)
    local_emojis = Emoji.query.filter_by(instance_id=1).all()
    for emoji in local_emojis:
        data['custom_emojis'].append(custom_emoji_view(emoji, base, utc_z(site.created_at, 'microseconds')))

    # Admins, and the holders of roles listed publicly, whose accounts are on this domain: another domain's would name
    # that domain. Once each, admin first: someone may be both.
    admins = Site.admins()
    shown = shown_as_admin_ids(domain.id)   # whoever is shown as an admin of this domain is named here, wherever homed
    others = User.query.filter(User.id.in_(shown)).order_by(User.id).all() if shown else []
    seen = {user.id for user in admins}
    for admin in admins + [user for user in Site.listed_role_holders() + others
                           if user.id not in seen and not seen.add(user.id)]:
        home = owner_domain(admin)
        if admin.id not in shown and (home is None or home.domain != domain.domain):
            continue
        person = {
            "id": admin.id,
            "name": admin.user_name,
            "display_name": admin.display_name(),
            "avatar": 'https://' + domain_authority(domain) + admin.avatar_image(),
            "banned": admin.banned,
            "published": utc_z(admin.created),
            "updated": utc_z(admin.created),
            "actor_id": admin.public_url(),
            "local": True,
            "deleted": admin.deleted,
            "matrix_user_id": admin.matrix_user_id,
            "admin": True,
            "bot_account": admin.bot,
            "instance_id": 1
        }
        counts = {
            "id": admin.id,
            "person_id": admin.id,
            "post_count": 0,
            "post_score": 0,
            "comment_count": 0,
            "comment_score": 0
        }
        data['admins'].append({'person': person, 'counts': counts, 'is_admin': True})
    return data


def ensure_domains_match(activity: dict) -> bool:
    if 'id' in activity:
        note_id = activity['id']
    else:
        note_id = None

    note_actor = None
    if 'actor' in activity:
        note_actor = activity['actor']
    elif 'attributedTo' in activity:
        attributed_to = activity['attributedTo']
        if isinstance(attributed_to, str):
            note_actor = attributed_to
        elif isinstance(attributed_to, list):
            for a in attributed_to:
                if isinstance(a, dict) and a.get('type') in ('Person', 'Podcast'):
                    note_actor = a.get('id')
                    break
                elif isinstance(a, str):
                    note_actor = a
                    break

    if isinstance(note_id, str) and isinstance(note_actor, str) and note_id and note_actor:   # peer JSON: any type
        id_domain = host_of(note_id)
        actor_domain = host_of(note_actor)

        if id_domain and id_domain == actor_domain:
            return True

    return False


# The largest object document fetch_object_capped reads (both fetches, unsigned and signed). Mastodon caps the JSON
# it fetches at 1 MB too; an AP object is a few kilobytes.
OBJECT_MAX_BYTES = FETCH_MAX_BYTES


def _not_json_answer(body: bytes) -> str:
    """What a body that is not JSON looks like, for the incoming-activity log: a web page (by its title, which tells a
    bot check from a post that is gone), nothing, or so many bytes. The title is the peer's: the first 100 printable
    characters of it, since PostgreSQL refuses a NUL."""
    start = body[:20000].removeprefix(b'\xef\xbb\xbf').lstrip()
    if not start:
        return 'an empty body'
    if not start.startswith(b'<'):
        return f'{len(body)} bytes of something else'
    title = re.search(rb'<title(?:\s[^<>]{0,200})?>([^<]{0,1000})', start, re.IGNORECASE)
    words = ' '.join(title.group(1).decode('utf-8', 'replace').split()) if title else ''
    shown = ''.join(character for character in words if character.isprintable())[:100]
    return f'a web page titled "{shown}"' if shown else 'a web page without a title'


def fetch_object_capped(uri: str, retry_delay: float = 0) -> Tuple[Union[dict, None], Union[str, None]]:
    """GET the ActivityPub object at `uri`: unsigned first, then signed (signed_get_capped) when the origin answers
    401. Every attempt goes through get_request_capped -- at most OBJECT_MAX_BYTES of body, a wall-clock deadline,
    no redirects -- so a hostile origin cannot pin the process with a huge or slow-drip body.

    Returns `(object, None)` when the answering fetch was a 200 whose body is a JSON object, and `(None, reason)`
    otherwise; a signed non-200 is refused, its body never parsed. With retry_delay, a transport error on either
    fetch sleeps that long and tries that fetch once more (remote_object_to_json's long-standing retry); without it,
    no fetch is retried and nothing sleeps (verify_object_from_source, R-NORETRY). An object on one of our own
    domains is never fetched over HTTP (plan C4): `(None, 'hosted domain')`."""
    if is_hosted_uri(uri):
        current_app.logger.info(f'hosted domain, not fetched: {uri}')
        return None, 'hosted domain'

    def attempt(fetch):
        try:
            return fetch()
        except httpx.HTTPError:
            if not retry_delay:
                raise
            time.sleep(retry_delay)
            return fetch()

    try:
        status, body = attempt(lambda: get_request_capped(uri, OBJECT_MAX_BYTES,
                                                          headers={'Accept': AP_FETCH_ACCEPT}))
    except httpx.HTTPError:
        return None, 'the object could not be fetched'
    prefix = 'the object'
    if status == 401:
        try:
            private_key, key_id = instance_actor_signing(acting_domain())
        except MissingInstanceKey:
            return None, 'the object needs a signed fetch and there is no instance key to sign it'
        try:
            status, body = attempt(lambda: signed_get_capped(uri, private_key, key_id, OBJECT_MAX_BYTES))
        except httpx.HTTPError:
            return None, 'the object could not be fetched with a signed request'
        prefix = 'the signed object'
    if status != 200:
        return None, f'{prefix} fetch returned HTTP {status}'
    if body is None:
        return None, f'{prefix} response was over the size or time limit'
    try:
        object = json.loads(body)
    except (ValueError, RecursionError):   # JSONDecodeError, UnicodeDecodeError; RecursionError: deep nesting
        return None, f'{prefix} response was not JSON: {uri[:500]} answered with {_not_json_answer(body)}'
    if not isinstance(object, dict):
        return None, 'the fetched object is not a JSON object'
    return object, None


def remote_object_to_json(uri, retry_delay: float = 3):
    """The ActivityPub object at `uri` as a dict, or None (fetch_object_capped; a transport error is retried once
    after retry_delay seconds). A request path passes retry_delay=0: one attempt, no sleep (D738/D775)."""
    return fetch_object_capped(uri, retry_delay=retry_delay)[0]


# called from incoming activitypub, when the object in an Announce is just a URL
# despite the name, it works for both posts and replies
def resolve_remote_post(uri: str, community, announce_id, store_ap_json, nodebb=False) -> Union[Post, PostReply, None]:
    # Hosts, not authorities (D21): a community host with a capital or an
    # explicit port is the same host. host_of turns a URI urlparse rejects into
    # '', which is refused here rather than compared -- '' == '' is True.
    uri_domain = host_of(uri)
    if not uri_domain:
        return None
    announce_actor_domain = host_of(community.ap_profile_id)
    if announce_actor_domain != 'ovo.st' and not nodebb and announce_actor_domain != uri_domain:
        return None

    post_data = remote_object_to_json(uri, retry_delay=0)   # inbox processing: no sleep, no retry (D775)
    if not post_data:
        return None

    return create_resolved_object(uri, post_data, uri_domain, community, announce_id, store_ap_json)


def create_resolved_object(uri, post_data, uri_domain, community, announce_id, store_ap_json):
    # find the author. Make sure their domain matches the site hosting it to mitigate impersonation attempts
    # Hosts, not authorities (D22). uri_domain is an authority from the caller -- the alpha API's may carry a
    # port -- so it is normalised too, and '//' makes urlparse read it as one. An empty host is refused below
    # rather than compared, because host_of degrades what urlparse rejects to '' and '' == '' is True.
    uri_domain = host_of(f'//{uri_domain}') if uri_domain else ''
    actor_domain = None
    actor = None
    if 'attributedTo' in post_data:
        attributed_to = post_data['attributedTo']
        if isinstance(attributed_to, dict):  # a single embedded actor is walked like a one-element list (D38)
            attributed_to = [attributed_to]
        if isinstance(attributed_to, str):
            actor = attributed_to
            actor_domain = host_of(actor)
        elif isinstance(attributed_to, list):
            for a in attributed_to:
                if isinstance(a, dict) and a.get('type') in ('Person', 'Podcast'):
                    actor = a.get('id')
                    if isinstance(actor, str):  # Ensure `actor` is a valid string
                        actor_domain = host_of(actor)
                    break
                elif isinstance(a, str):
                    actor = a
                    actor_domain = host_of(actor)
                    break
    if not uri_domain or uri_domain != actor_domain:
        return None

    user = find_actor_or_create(actor)
    # A peer can attribute a document to a Group; the posting gates below read User-only fields.
    if isinstance(user, User) and community and post_data:
        activity = 'update' if 'updated' in post_data else 'create'
        # make a fake activity, to feed in to the usual content creation functions
        request_json = {'id': f"https://{uri_domain}/activities/{activity}/{gibberish(15)}", 'object': post_data}
        for field in ('to', 'cc'):      # to / cc are used to determine if a post is private
            if field in post_data:
                request_json[field] = post_data[field] if isinstance(post_data[field], list) else [post_data[field]]
        if 'inReplyTo' in request_json['object'] and request_json['object']['inReplyTo']:
            # PERM-3: the gate an inbound Create or Update of a reply passes (process_new_content)
            if not can_create_post_reply(user, community):
                return None
            if activity == 'update':
                post_reply = PostReply.get_by_ap_id(uri)
                if post_reply:
                    if post_reply.user_id != user.id:  # PERM-3: only the owner edits, as an inbox Update
                        return None
                    update_post_reply_from_activity(post_reply, request_json)
                else:
                    activity = 'create'
            if activity == 'create':
                post_reply = create_post_reply(store_ap_json, community, request_json['object']['inReplyTo'], request_json, user)
                if post_reply:
                    # D1340's third and fourth sites. Same shape as the tail of
                    # `resolve_remote_post`: a peer's string into a DateTime
                    # column, which is a DatatypeMismatch or a DataError at
                    # commit -- `UPDATE post SET posted_at=5` measured -- and the
                    # comment that had just been created goes with it.
                    published = parse_ap_published(post_data.get('published'))
                    if published is not None:
                        post_reply.posted_at = published
                        post_reply.post.last_active = published
                        post_reply.community.last_active = utcnow()
                        db.session.commit()
            if post_reply:
                return post_reply
        else:
            if not can_create_post(user, community):  # PERM-3, as for a reply above
                return None
            if activity == 'update':
                post = Post.get_by_ap_id(uri)
                if post:
                    if post.user_id != user.id:  # PERM-3, as for a reply above
                        return None
                    update_post_from_activity(post, request_json)
                else:
                    activity = 'create'
            if activity == 'create':
                post = create_post(store_ap_json, community, request_json, user, announce_id)
                if post:
                    published = parse_ap_published(post_data.get('published'))
                    if published is not None:
                        post.posted_at = published
                        post.last_active = published
                        post.community.last_active = utcnow()
                        db.session.commit()
            if post:
                return post

    return None


@celery.task
def get_nodebb_replies_in_background(replies_uri_list, community_id):
    """Fetch the first few replies of a NodeBB topic.

    D1340. `replies_uri_list` comes from a peer's `orderedItems`, sliced, and was
    iterated without being looked at. Measured:

      * a string -- `orderedItems: "https://..."` -- iterates its CHARACTERS, so
        this asked the peer for ten single-letter "uris";
      * None or a number is `TypeError: 'NoneType' object is not iterable`, which
        the `except` below re-raises;
      * a dict iterates its keys.

    And one reply that failed abandoned the rest, because the raise left the loop:
    nine good replies were dropped for one bad one. A reply that cannot be
    resolved is skipped now, and the exception is logged rather than lost.
    """
    try:
        max = 10 if not current_app.debug else 2  # magic number alert
        community = db.session.get(Community, community_id)
        if not community:
            return
        if not isinstance(replies_uri_list, list):
            return
        reply_count = 0
        for uri in replies_uri_list:
            if not isinstance(uri, str) or not uri:
                continue
            reply_count += 1
            try:
                resolve_remote_post(uri, community, None, False, nodebb=True)
            except Exception as e:
                current_app.logger.info(f'Could not resolve nodebb reply {uri}: {e}')
            if reply_count >= max:
                break
    except Exception:
        db.session.rollback()
        raise
    finally:
        db.session.remove()


def populate_child_feed(feed_id, child_feed):
    if current_app.debug:
        populate_child_feed_worker(feed_id, child_feed)
    else:
        populate_child_feed_worker.delay(feed_id, child_feed)


@celery.task
def populate_child_feed_worker(feed_id, child_feed):
    try:
        from app.feed.util import search_for_feed  # cycle: importing app.feed runs app.feed.routes, which imports from this module
        server, feed = extract_domain_and_actor(child_feed)
        # a worker has no session: the primary domain's signed-in reader, who is never shown an onion feed
        new_feed = search_for_feed('~' + feed + '@' + server, retry=True, signed_in=True)
        new_feed.parent_feed_id = feed_id
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    finally:
        db.session.remove()


# called from UI, via 'search' option in navbar, or 'Retrieve a post from the original server' in community sidebar,
# and from the Move activity handler with a peer-supplied URI
def resolve_remote_post_from_search(uri: str) -> Union[Post, None]:
    post = Post.get_by_ap_id(uri)
    if post:
        # a post of ours stores its canonical URL, so this spelling is gated as the hosted branch below gates the rest
        return post if not post.is_local() or post_served_to_any_peer(post) else None
    if is_hosted_uri(uri):   # one of our own domains: the post is in the database or nowhere, never fetched (C4)
        found = local_object_for_url(uri)
        # and found only if our own post route would have served it to the fetch this replaces
        return found if isinstance(found, Post) and post_served_to_any_peer(found) else None

    # Hosts, not authorities (D24), as in create_resolved_object: an empty host is refused at the gate below
    # rather than compared, because host_of degrades what urlparse rejects to '' and '' == '' is True.
    uri_domain = host_of(uri)
    actor_domain = None
    actor = None

    # Reached from the search page, the discovery view and an inbox Move: no sleep, no retry (D738/D775)
    post_data = remote_object_to_json(uri, retry_delay=0)
    if not post_data:
        return None

    # nodebb. the post is the first entry in orderedItems of a topic, and the replies are the remaining entries
    # just gets orderedItems[0] to retrieve the post, and then replies are retrieved in the background
    topic_post_data = post_data
    nodebb = False
    ordered_items = None
    total_items = None
    if ('type' in post_data and post_data['type'] == 'Conversation' and
            'posts' in post_data and isinstance(post_data['posts'], str)):
        post_data = remote_object_to_json(post_data['posts'], retry_delay=0)
        if not post_data:
            return None
        topic_post_data = post_data
    # `isinstance(..., int)` rather than `'totalItems' in post_data`: the membership
    # test let a STRING through to `> 0`, which is `TypeError: '>' not supported
    # between instances of 'str' and 'int'` -- the same reason the sibling read
    # further down needed guarding (D1340).
    if ('type' in post_data and post_data['type'] == 'OrderedCollection' and
            isinstance(post_data.get('totalItems'), int) and post_data['totalItems'] > 0 and
            isinstance(post_data.get('orderedItems'), list) and post_data['orderedItems']):
        nodebb = True
        # Read both here, where the gate above has just established that one is a
        # list and the other an int. The tail of this function needed its own copy
        # of those two isinstance() tests as long as it re-read the keys itself,
        # and a guard that can never fail is a guard nothing can test (D1340).
        ordered_items = post_data['orderedItems']
        total_items = post_data['totalItems']
        uri = ordered_items[0]
        uri_domain = host_of(uri)
        post_data = remote_object_to_json(uri, retry_delay=0)
        if not post_data:
            return None

    # check again that it doesn't already exist (can happen with different but equivalent URLs)
    if not post_data.get('id'):  # a document with no id is refused, not a KeyError (D39)
        return None
    post = Post.get_by_ap_id(post_data['id'])
    if post:
        return post

    # find the author of the post. Make sure their domain matches the site hosting it to mitigate impersonation attempts
    if 'attributedTo' in post_data:
        attributed_to = post_data['attributedTo']
        if isinstance(attributed_to, dict):  # a single embedded actor is walked like a one-element list (D38)
            attributed_to = [attributed_to]
        if isinstance(attributed_to, str):
            actor = attributed_to
            actor_domain = host_of(actor)
        elif isinstance(attributed_to, list):
            for a in attributed_to:
                if isinstance(a, dict) and a.get('type') in ('Person', 'Podcast'):
                    actor = a.get('id')
                    if isinstance(actor, str):  # Ensure `actor` is a valid string
                        actor_domain = host_of(actor)
                    break
                elif isinstance(a, str):
                    actor = a
                    actor_domain = host_of(actor)
                    break
    if not uri_domain or uri_domain != actor_domain:
        return None

    # find the community the post was submitted to
    community = find_community(post_data, author=actor)  # actor: attributedTo, on the fetched object's own host
    if not community and nodebb:
        community = find_community(topic_post_data, author=actor)  # use 'audience' from topic if post has no info for how it got there
    # find the post's author
    user = find_actor_or_create(actor)
    # A peer can attribute a document to a Group; the posting gates below read User-only fields.
    if isinstance(user, User) and community and post_data:
        request_json = {'id': f"https://{uri_domain}/activities/create/{gibberish(15)}", 'object': post_data}
        # not really what this function is intended for, but get comment or fail if comment URL is searched for
        if 'inReplyTo' in post_data and post_data['inReplyTo'] is not None:
            in_reply_to = post_data['inReplyTo']
            # PERM-4: the gate an inbound Create passes (process_new_content), as in create_resolved_object
            if not can_create_post_reply(user, community):
                return None
            object = create_post_reply(False, community, in_reply_to, request_json, user)
        else:
            in_reply_to = None
            if not can_create_post(user, community):  # PERM-4
                return None
            object = create_post(False, community, request_json, user)
        if object:
            if 'published' in post_data:
                # D1340. The peer's string went straight into `posted_at`, a
                # DateTime column -- and `last_active`, which round 141 made NOT
                # NULL -- so `published: "whenever"` was a DataError at commit that
                # poisoned the transaction and lost the post it had just created.
                published = parse_ap_published(post_data['published'])
                if published is not None:
                    object.posted_at = published
                    if not in_reply_to:
                        object.last_active = published
                    else:
                        # D1342. This used to set nothing at all for a reply, so
                        # the parent kept the local now that `new_reply` gave
                        # it -- and `last_active` is what orders a community's
                        # listings, so resolving a two-year-old reply from search
                        # promoted its whole thread to the top of the community.
                        # `create_resolved_object`, which handles the very same
                        # document when it arrives in an inbox instead, has always
                        # used the reply's `published` here.
                        object.post.last_active = published
                    db.session.commit()
            # These two keys used to be re-read here, unguarded, seventy lines
            # after the careful read above: a topic without `totalItems` was a
            # KeyError, and a `totalItems` that is a string was `TypeError: '>'
            # not supported between instances of 'str' and 'int'`. They are now
            # carried down from the gate that vetted them (D1340).
            if nodebb and total_items > 1:
                if current_app.debug:
                    get_nodebb_replies_in_background(ordered_items[1:], community.id)
                else:
                    get_nodebb_replies_in_background.delay(ordered_items[1:], community.id)
            return object if not in_reply_to else object.post

    return None


# called from activitypub/routes if something is posted to us without any kind of signature (typically from PeerTube)
def verify_object_from_source(request_json) -> Tuple[Union[dict, None], Union[str, None]]:
    """Decide whether the object URI an unsigned activity names really belongs
    to the peer that announced it, and on success replace request_json's
    'object' with the fetched document.

    Returns `(request_json, None)` on success and `(None, reason)` on every
    refusal, where the reason names which check refused. The caller writes it
    into the incoming-activity log: without it every one of these paths logged
    the same sentence, and an operator holding that log could not tell a
    malformed URI from an impersonation attempt from a peer that was simply
    unreachable.

    HOSTS, NOT AUTHORITIES. Both comparisons go through host_of, so a peer
    that is inconsistent about the port between 'actor', 'object' and the
    fetched 'attributedTo' is no longer falsely refused -- the port and any
    userinfo are not part of who the peer is. host_of degrades an unparseable
    URL to '', and '' == '' is true, so an empty host must never be allowed to
    satisfy either comparison. Nothing here compares two possibly-empty hosts:
    the `not uri_domain` guard below returns before either comparison runs, so
    uri_domain is non-empty at both of them and an empty create_domain or
    actor_domain can only ever compare unequal. Any later edit that weakens or
    reorders that first guard has to restore the emptiness check explicitly.
    """
    uri = request_json['object']
    uri_domain = host_of(uri)
    if not uri_domain:
        return None, 'the object URI has no host'

    create_domain = host_of(request_json['actor'])
    if create_domain != uri_domain:
        return None, 'the announcing actor is on a different host than the object URI'

    object, reason = fetch_object_capped(uri)
    if object is None:
        return None, reason
    if not 'id' in object or not 'type' in object or not 'attributedTo' in object:
        return None, 'the fetched object has no id, type or attributedTo'

    actor_domain = ''
    if isinstance(object['attributedTo'], str):
        actor_domain = host_of(object['attributedTo'])
    elif isinstance(object['attributedTo'], dict) and 'id' in object['attributedTo']:
        actor_domain = host_of(object['attributedTo']['id'])
    elif isinstance(object['attributedTo'], list):
        for a in object['attributedTo']:
            if isinstance(a, str):
                actor_domain = host_of(a)
                break
            elif isinstance(a, dict) and a.get('type') in ('Person', 'Podcast'):
                actor = a.get('id')
                if isinstance(actor, str):
                    actor_domain = host_of(actor)
                break
    else:
        return None, 'the fetched object has an attributedTo of an unusable type'

    if uri_domain != actor_domain:
        return None, 'the fetched object is attributed to a different host than its URI'

    request_json['object'] = object
    return request_json, None


def _id_of(value) -> str:
    """The id an activity field names: the string itself, or a dict's string 'id'; '' for anything else."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get('id'), str):
        return value['id']
    return ''


def _attributed_ids(attributed_to) -> List[str]:
    """Every actor id an object's attributedTo names: a string, a dict's string 'id', or either as a list member."""
    members = attributed_to if isinstance(attributed_to, list) else [attributed_to]
    return [actor_id for actor_id in (_id_of(member) for member in members) if actor_id]


def _verify_announced_content(inner: dict, inner_host: str) -> Tuple[Union[dict, None], Union[str, None]]:
    """A cross-origin Announced Create or Update: its object must be on the activity's host, and is then replaced
    by the copy its origin serves, which must carry the id asked for and be attributed to the activity's actor.

    Any inner LD signature is ignored (ruling R-NOLDSHORTCUT): RsaSignature2017 signs the normalized graph, not the
    JSON this instance reads, so unmapped terms and inline @context remaps change stored content without
    invalidating it.

    Only 'object' is replaced: the activity keeps its own 'actor', which the dispatcher reads next, even when the
    origin's document names its author only by 'attributedTo'."""
    object_id = _id_of(inner.get('object'))
    if not object_id:
        return None, 'Announced object has no id'
    if host_of(object_id) != inner_host:
        return None, 'Announced object is on a different host than its activity'
    actor_id = _id_of(inner.get('actor'))
    verified, reason = verify_object_from_source({'actor': actor_id, 'object': object_id})
    if verified is None:
        return None, reason
    # interop C1 item 8: the origin's copy may carry an array type; the dispatcher reads one string
    fetched = normalise_activity_types({'object': verified['object']})
    if fetched is None:
        return None, 'the fetched object has no single usable type'
    fetched = fetched['object']
    if _id_of(fetched['id']) != object_id:
        return None, 'the fetched object id does not match the Announced object id'
    if actor_id not in _attributed_ids(fetched['attributedTo']):
        return None, 'the fetched object is not attributed to the Announced activity actor'
    return {**inner, 'object': fetched}, None


CROSS_ORIGIN_DELETE_DELAY_DEFAULT = 90
ANNOUNCED_DELETE_DEFERRED = 'Announced Delete by a moderator: deferred'


def cross_origin_delete_delay() -> int:
    """Seconds a moderator's Announced cross-origin Delete waits for the home server's own Delete (spec Amendment A).

    An admin setting (admin federation form). Anything that is not a whole number from 0 to 3600 falls back to the
    default, with a warning, so a bad stored value can never schedule a negative or day-long countdown."""
    value = get_setting('cross_origin_delete_delay', CROSS_ORIGIN_DELETE_DELAY_DEFAULT)
    try:
        delay = int(value)
    except (TypeError, ValueError):
        delay = -1
    if not 0 <= delay <= 3600:
        current_app.logger.warning(f'cross_origin_delete_delay is {value!r}; using {CROSS_ORIGIN_DELETE_DELAY_DEFAULT}')
        return CROSS_ORIGIN_DELETE_DELAY_DEFAULT
    return delay


def _may_remove_from(actor_id: str, community) -> bool:
    """True when `actor_id` is a stored moderator or owner of `community`, or an admin of the instance hosting it.

    Lookup only: an actor not stored here is never fetched. Local admins are not considered: the inbox gate drops
    every Announce whose inner actor is local before it is dispatched (R:746)."""
    if community is None:
        return False
    user = find_actor_or_create_cached(actor_id, create_if_not_found=False)
    if not isinstance(user, User):
        return False
    return community.is_moderator(user) or community.is_instance_admin(user)


def _stored_elsewhere(object_id: str, community) -> bool:
    """True when the post or reply `object_id` is stored here in a community other than `community`.

    Lookup only. A Group's moderators have authority over its own content (ruling R-SAMECOMMUNITY): a Group host
    controls its moderator list, so naming someone a moderator there must not reach a post in another community."""
    stored = (db.session.query(Post.community_id).filter_by(ap_id=object_id).first() or
              db.session.query(PostReply.community_id).filter_by(ap_id=object_id).first())
    return stored is not None and stored.community_id != community.id


ANNOUNCED_GROUP_DELETE_REFUSED = 'Announced Delete of a Group not announced by that Group'


def _announced_group_delete(inner: dict, object_id: str, community) -> Union[Tuple[Union[dict, None], Union[str, None]], None]:
    """None when `object_id` names no stored Group; else the verdict on an Announced Delete of one (interop C1 item
    10). Only the Group itself vouches for a Delete of itself (Lemmy's shape: the Group Announces its moderator's
    Delete). It is passed on with no deferral (apply_delayed_delete knows only posts and comments) and no plain
    404/410 check: the dispatcher asks may_delete_group, then the origin (410/Tombstone). Any other announcer is
    refused before anything is fetched, since nothing vouches for the inner actor it names."""
    if db.session.query(Community.id).filter_by(ap_profile_id=object_id.lower()).first() is None:
        return None
    if community is not None and object_id.lower() == community.profile_id():
        return inner, None
    return None, ANNOUNCED_GROUP_DELETE_REFUSED


def _verify_announced_delete(inner: dict, community) -> Tuple[Union[dict, None], Union[str, None]]:
    """A cross-origin Announced Delete (spec S4 item 4, Amendment A).

    From the announcing community's moderator or owner, or an admin of its host, the Delete is deferred: the
    dispatcher schedules apply_delayed_delete so the home server's own Delete can win. That applies only to an
    object not stored here in another community (R-SAMECOMMUNITY). From anyone else, or for such an object, it is
    processed only once the object's origin no longer serves it (404 or 410; for a stored private object, 410 or
    a Tombstone): an unreachable origin, or any other answer, drops the Delete (_origin_refusal_of_delete)."""
    object_id = _id_of(inner.get('object'))
    if not object_id:
        return None, 'Announced Delete names no object'
    group_verdict = _announced_group_delete(inner, object_id, community)
    if group_verdict is not None:
        return group_verdict
    if _may_remove_from(_id_of(inner.get('actor')), community) and not _stored_elsewhere(object_id, community):
        return None, ANNOUNCED_DELETE_DEFERRED
    refusal = _origin_refusal_of_delete(object_id, 'Announced Delete')
    return (inner, None) if refusal is None else (None, refusal)


# The most of a 200 answer read to see whether it is a Tombstone (a stored private object's Delete only)
TOMBSTONE_MAX_BYTES = 64 * 1024


def _stored_private(object_id: str) -> bool:
    """True when the post or reply `object_id` is stored here and is not open (followers-only or direct). Lookup only."""
    stored = (db.session.query(Post.visibility).filter_by(ap_id=object_id).first() or
              db.session.query(PostReply.visibility).filter_by(ap_id=object_id).first())
    return stored is not None and not is_open(stored)


def _same_id(one: str, other: str) -> bool:
    """Whether two ids name the same object: scheme and host compared without case (RFC 3986 section 6.2.2.1), the
    rest exactly, since an origin's paths may be case-sensitive (final review M6). An id with no host, or one
    urlsplit refuses, names nothing."""
    try:
        one_parts, other_parts = urlsplit(one), urlsplit(other)
    except ValueError:
        return False
    return bool(one_parts.netloc) and \
        (one_parts.scheme.lower(), one_parts.netloc.lower()) == (other_parts.scheme.lower(), other_parts.netloc.lower()) and \
        one_parts[2:] == other_parts[2:]


def _is_tombstone(body: Union[bytes, None], object_id: str) -> bool:
    """True when `body` is a Tombstone for `object_id` itself (_same_id). A Group is asked at the id as its origin
    served it, not the lowercased one stored here (interop C1 item 10, final review M6)."""
    try:
        document = json.loads(body) if body else None
    except (ValueError, RecursionError):   # JSONDecodeError, UnicodeDecodeError; RecursionError: deep nesting
        return False
    return isinstance(document, dict) and document.get('type') == 'Tombstone' and \
        _same_id(_id_of(document.get('id')), object_id)


def _origin_refusal_of_delete(object_id: str, label: str, tombstone_required: bool = False) -> Union[str, None]:
    """None when the object's origin no longer serves it (404 or 410), else why the Delete is dropped.

    One unsigned fetch and no sleep or transport retry (D775). get_request_capped, not get_request: get_request
    sleeps and retries on every transport error, and only the status matters here, so no body is read.

    A stored object that is not open (followers-only or direct) is the exception (owner ruling): origins answer 404
    to a fetch they may not show, so a 404 does not prove it deleted. For it only a 410, or a 200 serving a
    Tombstone (read up to TOMBSTONE_MAX_BYTES), counts.

    R-DELSIGNED: GoToSocial and authorized-fetch Mastodon/Akkoma answer 401/403 to every unsigned GET, even for an
    object they deleted, so a 401/403 is asked again exactly once, signed as the instance actor (as
    verify_object_from_source does; signed_get_capped's double knock is the one sanctioned extra attempt), status
    only: signed_get_capped reads no body, follows no redirect and has a deadline. With no Site key to sign with,
    the unsigned answer stands.

    `tombstone_required` holds the object to that private rule whatever is stored here: a remote Group's Delete of
    itself (interop C1 item 10, owner ruling) counts only on a 410 or a Tombstone, since a 404 does not prove a
    Group deleted either."""
    private = tombstone_required or _stored_private(object_id)
    max_bytes = TOMBSTONE_MAX_BYTES if private else 0
    try:
        status, body = get_request_capped(object_id, max_bytes, headers={'Accept': AP_FETCH_ACCEPT})
    except httpx.HTTPError:
        return f'{label}: the object could not be fetched'
    suffix = ''
    if status in (401, 403):
        try:
            private_key, key_id = instance_actor_signing(acting_domain())
            status, body = signed_get_capped(object_id, private_key, key_id, max_bytes)
            suffix = ' to a signed fetch'
        except MissingInstanceKey:   # no key to sign with: the unsigned answer stands
            pass
        except httpx.HTTPError:
            return f'{label}: the object could not be fetched with a signed request'
    if private:
        if status == 410 or (status == 200 and _is_tombstone(body, object_id)):
            return None
        if status == 404:
            return f"{label}: origin 404 does not prove {'it' if tombstone_required else 'a private object'} deleted"
    elif status in (404, 410):
        return None
    if status == 200:
        return f'{label} of an object that still exists'
    return f'{label}: the object answers HTTP {status}{suffix}'


GROUP_DELETED_MESSAGE = 'Community was deleted on its home server'


def may_delete_group(actor_id, community: Community) -> bool:
    """Who may delete a remote Group (interop C1 item 10, spec Amendment A): the Group itself, one of its stored
    moderators or owners, or an admin of the instance hosting it -- the security track's Group-host rule,
    _may_remove_from. Lemmy sends a community's deletion with a moderator as the actor. Lookup only: an actor not
    stored here is never fetched. Authority alone never deletes: delete_remote_group still asks the origin."""
    if not isinstance(actor_id, str) or not actor_id.strip():
        return False
    if actor_id.strip().lower() == community.profile_id():
        return True
    return _may_remove_from(actor_id, community)


def mark_community_gone(community: Community) -> None:
    """Record that a remote Group's home server deleted it (interop C1 item 10); the caller verified it there.

    Its posts and comments stay. Local members are unsubscribed WITHOUT an Undo Follow -- there is no Group left to
    tell -- and their pending join requests go with them. Rows of remote users (moderators read from the Group's
    moderators collection) are the Group's own record, not local subscriptions, and are kept."""
    community.ap_deleted_at = utcnow()
    local_members = db.session.query(User).join(CommunityMember, CommunityMember.user_id == User.id).filter(
        CommunityMember.community_id == community.id, User.ap_id.is_(None)).all()
    local_ids = [member.id for member in local_members]
    db.session.query(CommunityMember).filter(CommunityMember.community_id == community.id,
                                             CommunityMember.user_id.in_(local_ids)).delete(synchronize_session=False)
    db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id == community.id,
                                                  CommunityJoinRequest.user_id.in_(local_ids)).delete(
        synchronize_session=False)
    # Task 8 review: recounted as app/shared/tasks/maintenance.py counts it (no bots, no banned members), not
    # decremented by every local member removed, which subtracted bots and banned members it never counted
    community.subscriptions_count = db.session.query(func.count(CommunityMember.user_id)).join(
        User, User.id == CommunityMember.user_id).filter(CommunityMember.community_id == community.id,
                                                         CommunityMember.is_banned == False,
                                                         User.bot == False).scalar()
    db.session.commit()
    for member in local_members:
        cache.delete_memoized(community_membership, member, community)
        cache.delete_memoized(joined_communities, member.id)
        cache.delete_memoized(moderating_communities, member.id)
        cache.delete_memoized(moderating_communities_ids, member.id)
    # A local moderator's row went with the other local members: the community's moderator lists are stale
    cache.delete_memoized(community_moderators, community.id)
    cache.delete_memoized(Community.moderators, community)
    cache.delete_memoized(moderating_communities_ids_all_users)


def delete_remote_group(community: Community, activity_id: str, saved_json) -> None:
    """A Delete of a remote Group (interop C1 item 10) by an actor may_delete_group accepts. Applied only once the
    Group's origin no longer serves it: one capped fetch, and only a 410 or a Tombstone counts
    (_origin_refusal_of_delete, tombstone_required). A 404, a Group still served or an unreachable origin is logged
    and changes nothing. No retry (D775)."""
    if community.is_local():
        log_incoming_ap(activity_id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Delete of a local community is not accepted')
        return
    # final review M6: ap_profile_id is stored lowercased, which an origin with case-sensitive paths answers 404
    refusal = _origin_refusal_of_delete(community.ap_public_url or community.ap_profile_id, 'Group Delete',
                                        tombstone_required=True)
    if refusal is not None:
        log_incoming_ap(activity_id, APLOG_DELETE, APLOG_FAILURE, saved_json, refusal)
        return
    mark_community_gone(community)
    log_incoming_ap(activity_id, APLOG_DELETE, APLOG_SUCCESS, saved_json)


ADDRESSING_FIELDS = ('to', 'cc', 'audience', 'target')


def _with_object_addressing(activity: dict) -> dict:
    """The activity with its addressing taken from its (refetched) object, not the LD-signed wrapper: find_community
    and the microblog private flag read the activity's to/cc/audience/target."""
    addressed = {key: value for key, value in activity.items() if key not in ADDRESSING_FIELDS}
    addressed.update({key: activity['object'][key] for key in ADDRESSING_FIELDS if key in activity['object']})
    return addressed


# Interop C1 item 2: an Update of one of these refreshes the signer from the pushed document. 'Podcast' is
# Castopod's custom actor type, which actor_json_to_model already treats as a user (G1).
ACTOR_UPDATE_TYPES = ('Person', 'Service', 'Application', 'Podcast')
LD_ACTOR_UPDATE_REFUSED = 'an actor Update is taken only HTTP-signed by the actor itself'


def verify_ld_accepted_activity(activity: dict) -> Tuple[Union[dict, None], Union[str, None]]:
    """An activity the inbox accepted on an LD signature (ruling R-LDDOWNGRADE): returns `(activity, None)` to
    process -- its object possibly replaced -- or `(None, reason)` to drop.

    RsaSignature2017 signs the normalized graph, not the JSON this instance reads, and some graph-preserving
    edits survive LDSignature.verify_signature's checks (node merging, ordering, aliases between unknown terms).
    So the signature is trusted only for who sent what kind of activity about which object id:
    - Create or Update with an embedded object: the object is replaced by the copy its origin serves, which must
      be on the actor's host, carry the same id and be attributed to the activity's actor (as for announced
      content, Task 16), and the activity's addressing (to, cc, audience, target) is taken from that copy;
    - Delete: processed only once the object's origin no longer serves it (404 or 410; for a stored private
      object, 410 or a Tombstone), as for a cross-origin Announced Delete (Task 17);
    - an Announce keeps the verified document here; the dispatcher's verify_announced_inner, told ld_signed,
      refetches every inner Create, Update or Delete (ruling R-LDANNOUNCE);
    - an Update of an actor (ACTOR_UPDATE_TYPES) is refused without a fetch: the origin's actor document is
      attributed to nobody, so it could never pass the Create/Update check (final review M8);
    - anything else keeps the verified, stripped document."""
    activity_type = activity.get('type')
    if not isinstance(activity_type, str):   # an array type would skip the checks below; callers normalise first
        return None, 'LD-signed activity type is not a string'
    if activity_type == 'Update' and isinstance(activity.get('object'), dict) and \
            activity['object'].get('type') in ACTOR_UPDATE_TYPES:
        return None, LD_ACTOR_UPDATE_REFUSED
    if activity_type in ('Create', 'Update') and isinstance(activity.get('object'), dict):
        verified, reason = _verify_announced_content(activity, host_of(_id_of(activity.get('actor'))))
        return (_with_object_addressing(verified), None) if verified is not None else (None, reason)
    if activity_type == 'Delete':
        object_id = _id_of(activity.get('object'))
        if not object_id:
            return None, 'LD-signed Delete names no object'
        refusal = _origin_refusal_of_delete(object_id, 'LD-signed Delete')
        return (activity, None) if refusal is None else (None, refusal)
    return activity, None


def _announced_group_update(inner: dict, group_id: str) -> Tuple[Union[dict, None], Union[str, None]]:
    """An Update of the Group that Announces it, from another host: a moderator on another server edited the Group
    (federation contracts §6; Lemmy sends it so). The Group vouches only for its own document, so the object is
    replaced by the copy the Group's server serves, whatever the moderator's server sent; the dispatcher still
    applies it only to that Group."""
    group, reason = fetch_object_capped(group_id)
    if group is None:
        return None, reason
    if _id_of(group.get('id')) != group_id:
        return None, 'the fetched Group is not the Group that Announced its Update'
    fetched = normalise_activity_types({'object': group})
    if fetched is None:
        return None, 'the fetched object has no single usable type'
    return {**inner, 'object': fetched['object']}, None


def verify_announced_inner(announce: dict, community=None,
                           ld_signed: bool = False) -> Tuple[Union[dict, None], Union[str, None]]:
    """Decide whether the activity a Group's Announce wraps may be processed (security track, phase S4).

    `community` is the announcing Community, or None for a feed or a podcast twin; it is consulted only for a
    cross-origin Delete, whose moderators' Deletes are deferred rather than fetched (Amendment A). Returns
    `(inner, None)` to process, `(None, ANNOUNCED_DELETE_DEFERRED)` to schedule apply_delayed_delete, or
    `(None, reason)` to drop.

    The Group's HTTP signature proves only that the Group sent the Announce. An inner activity published on the
    Group's own host by an actor on that host (or naming no actor) is the Group's to vouch for; any inner activity
    that names an actor must name one on the inner id's own host. Returns `(inner, None)` to process -- `inner` may be replaced by what its origin serves -- or
    `(None, reason)` to drop, the reason going into the incoming-activity log.

    An inner activity without a usable id is refused here, before its actor is looked up (ruling R-INNERID): the
    dispatcher's own D127 check tests only that the key is present, after the lookup. A missing id keeps D127's
    log text.

    `ld_signed` (ruling R-LDANNOUNCE): the Announce was accepted on an LD signature, which does not bind the JSON
    this instance reads, so every inner Create, Update or Delete is treated as cross-origin even on the Group's own
    host: content is refetched from its origin, and a Delete needs the origin to answer 404 or 410 -- never a
    moderator's deferral.
    """
    inner = announce['object']
    if 'id' not in inner:
        return None, 'Announce object has no id or type'
    inner_id = inner['id']
    if not isinstance(inner_id, str) or not inner_id:
        return None, 'Announced activity id is not a non-empty string'
    inner_host = host_of(inner_id)
    if not inner_host:
        return None, 'Announced activity id has no host'
    content_activity = inner.get('type') in ('Create', 'Update', 'Delete')
    if inner_host == host_of(_id_of(announce['actor'])):
        # the Group's host vouches only for its own actors' activities (audit F1): no peer gives an activity an id on
        # the Group's host and an actor elsewhere, so that shape is a Group speaking for an account it does not host
        if 'actor' in inner and host_of(_id_of(inner['actor'])) != inner_host:
            return None, 'Announced activity host does not match its actor'
        if not (ld_signed and content_activity):
            return inner, None
    if 'actor' not in inner:
        return None, 'Announced activity from another host has no actor'
    # inner_host is non-empty here, so an actor whose host cannot be parsed ('') can only compare unequal
    if host_of(_id_of(inner['actor'])) != inner_host:
        return None, 'Announced activity host does not match its actor'
    if inner.get('type') in ('Create', 'Update'):
        group_id = _id_of(announce['actor'])
        if inner['type'] == 'Update' and _id_of(inner.get('object')) == group_id:
            verified, reason = _announced_group_update(inner, group_id)
        else:
            verified, reason = _verify_announced_content(inner, inner_host)
        if ld_signed and verified is not None:
            verified = _with_object_addressing(verified)
        return verified, reason
    if inner.get('type') == 'Delete':
        if ld_signed:
            object_id = _id_of(inner.get('object'))
            if not object_id:
                return None, 'Announced Delete names no object'
            group_verdict = _announced_group_delete(inner, object_id, community)
            if group_verdict is not None:
                return group_verdict
            refusal = _origin_refusal_of_delete(object_id, 'Announced Delete')
            return (inner, None) if refusal is None else (None, refusal)
        return _verify_announced_delete(inner, community)
    return inner, None


# R-LDDOWNGRADE: rows logged while processing a delivery accepted on an LD signature carry this prefix, and the admin
# replay refuses them -- replay re-runs the stored JSON without the origin refetch the LD path depends on.
LD_SIGNED_LOG_PREFIX = 'LD-signed'
current_ld_signed: ContextVar = ContextVar('current_ld_signed', default=False)
# Interop C1 item 8: (dispatched copy, document as sent) while process_inbox_request handles a delivery whose type was
# an array. Handlers log the copy they were handed; log_incoming_ap stores what was sent in its place. Logging only.
# Matched by identity: it works only when a handler logs the exact object it was handed, not a copy or a part of it.
current_as_sent: ContextVar = ContextVar('current_as_sent', default=None)


def log_incoming_ap(id, aplog_type, aplog_result, saved_json, message=None, session=None):
    aplog_in = APLOG_IN
    if current_ld_signed.get() and not (message or '').startswith(LD_SIGNED_LOG_PREFIX):
        message = f'{LD_SIGNED_LOG_PREFIX}: {message}' if message else LD_SIGNED_LOG_PREFIX
    as_sent = current_as_sent.get()
    if as_sent is not None and saved_json is as_sent[0]:
        saved_json = as_sent[1]

    if aplog_in and aplog_type[0] and aplog_result[0]:
        if current_app.config['LOG_ACTIVITYPUB_TO_DB']:
            activity_log = ActivityPubLog(direction='in', activity_id=id, activity_type=aplog_type[1], result=aplog_result[1])
            if message:
                activity_log.exception_message = message
            if saved_json:
                activity_log.activity_json = json.dumps(saved_json)
            if session:
                session.add(activity_log)
                session.commit()
            else:
                db.session.add(activity_log)
                db.session.commit()

        if current_app.config['LOG_ACTIVITYPUB_TO_FILE']:
            current_app.logger.info(f'piefed.social activity: {id} Type: {aplog_type[1]}, Result: {aplog_result[1]}, {message}')


def find_community(request_json, author=None):
    # author: the verified sender (a User) or the actor id of an object fetched from its own host; D24 R2
    # Create/Update from platform that included Community in 'audience', 'cc', or 'to' in outer or inner object
    # Also works for manually retrieved posts
    locations = ['audience', 'cc', 'to', 'target']
    if 'object' in request_json and isinstance(request_json['object'], dict):
        rjs = [request_json, request_json['object']]
    else:
        rjs = [request_json]
    for rj in rjs:
        for location in locations:
            if location in rj:
                potential_id = rj[location]
                if isinstance(potential_id, str):
                    if not potential_id.startswith('https://www.w3.org') and not potential_id.endswith('/followers'):
                        potential_community = db.session.query(Community).filter_by(ap_profile_id=potential_id.lower()).first()
                        if potential_community and not podcast_twin_named_by_other(potential_community, author):  # D24 R2
                            return potential_community
                if isinstance(potential_id, list):
                    for c in potential_id:
                        if isinstance(c, str) and not c.startswith('https://www.w3.org') and not c.endswith('/followers'):
                            potential_community = db.session.query(Community).filter_by(ap_profile_id=c.lower()).first()
                            if potential_community and not podcast_twin_named_by_other(potential_community, author):  # D24 R2
                                return potential_community

    # D1397. `request_json['object'] if 'object' in request_json` -- unguarded,
    # although the `rjs` list eleven lines above takes the same value only
    # `isinstance(..., dict)`. So a peer whose `object` is a string put a string in
    # `rj`, and `rj.get('type')` below is
    # `AttributeError: 'str' object has no attribute 'get'`. Measured:
    #
    #     find_community({'type': 'Create', 'object': 'https://peer.test/p/1'})
    #         AttributeError: 'str' object has no attribute 'get'
    #     ... 'object': 'https://peer.test/inReplyTo/1'
    #         TypeError: string indices must be integers   (substring test above)
    #     ... 'object': 42  /  None
    #         TypeError: argument of type 'int' is not iterable
    #     ... 'object': ['a']
    #         AttributeError: 'list' object has no attribute 'get'
    #
    # A string `object` is not an edge case: Lemmy's `Add` and `Remove` name their
    # object by url, and `app/activitypub/routes.py:1428` and `:1501` call this
    # with the whole activity whenever one arrives unannounced.
    #
    # Falling back to the outer activity is what the `else` arm already did for an
    # activity with no `object` at all, and the two checks below -- `inReplyTo` and
    # `type == 'Video'` -- are as meaningful there.
    rj = request_json['object'] if isinstance(request_json.get('object'), dict) else request_json

    # Create/Update Note from platform that didn't include the Community in 'audience', 'cc', or 'to' (e.g. Mastodon reply to Lemmy post)
    if 'inReplyTo' in rj and rj['inReplyTo'] is not None:
        post_being_replied_to = Post.get_by_ap_id(rj['inReplyTo'])
        if post_being_replied_to:
            return post_being_replied_to.community
        else:
            comment_being_replied_to = PostReply.get_by_ap_id(rj['inReplyTo'])
            if comment_being_replied_to:
                return comment_being_replied_to.community

    # Update / Video from PeerTube (possibly an edit, more likely an invite to query Likes / Replies endpoints)
    if activity_is_type(rj, 'Video'):
        if 'attributedTo' in rj and isinstance(rj['attributedTo'], list):
            for a in rj['attributedTo']:
                if isinstance(a, str):
                    potential_community = Community.query.filter_by(ap_profile_id=a.lower()).first()
                    if potential_community:
                        return potential_community
                # D1397. `a['type']` after the `isinstance(a, str)` arm above, so
                # `a` is not a string -- but a dict without `type`, or a number, or
                # a nested list, was a KeyError or a TypeError out of the inbox.
                elif activity_is_type(_as_dict(a), 'Group') and isinstance(_as_dict(a).get('id'), str):
                    potential_community = db.session.query(Community).filter_by(ap_profile_id=a['id'].lower()).first()
                    if potential_community:
                        return potential_community

    return None


def microblogs_home(domain: DomainInfo | None = None) -> DomainInfo:
    """The domain whose microblogs community `domain`'s is (spec 2026-12-09-per-domain-microblogs-design.md PM1, PM2):
    its own for a federating domain, the primary's for None and for a domain that does not federate (the onion)."""
    if domain is None or not (domain.is_primary or domain.federates):
        return primary_domain()
    return domain


def _local_microblogs(home: DomainInfo):
    return db.session.query(Community).filter(Community.kind == COMMUNITY_KIND_MICROBLOGS, Community.ap_id.is_(None),
                                              on_domain(home, Community)).order_by(Community.id).first()


def find_microblogging_community(domain: DomainInfo | None = None):
    """The local community microblogs without a community of their own are filed in: `domain`'s (PM1), or the primary
    domain's for None and for a domain that does not federate (PM2). Made on first use. A sister domain that already
    has a local community of another kind named `microblogs` gets the primary's, with a warning (PM7)."""
    home = microblogs_home(domain)
    community = _local_microblogs(home)
    if community is not None:
        return community
    if home.is_primary:
        # the primary's row from before its kind was marked (migration d4a7c1e9b3f6), found as it always was
        legacy = db.session.query(Community).filter(local_named(Community, MICROBLOGS_COMMUNITY_NAME, home),
                                                    Community.user_id == 1).first()
        if legacy is not None:
            return legacy
    if not home.is_primary and db.session.query(Community.id).filter(
            local_named(Community, MICROBLOGS_COMMUNITY_NAME, home),
            Community.kind != COMMUNITY_KIND_MICROBLOGS).first() is not None:
        current_app.logger.warning(f'{home.domain} has a local community named {MICROBLOGS_COMMUNITY_NAME} that is not '
                                   f'its microblogs community: rename it so the domain can have one; its microblogs '
                                   f'go to the primary domain\'s')
        return find_microblogging_community()
    private_key, public_key = RsaKeys.generate_keypair()
    base_url = domain_base_url(home)
    community = Community(title=_('Microblogs'), name=MICROBLOGS_COMMUNITY_NAME,
                          description=_('Microblog posts from around the fediverse.'),
                          nsfw=False, private_key=private_key,
                          public_key=public_key, description_html=markdown_to_html(_('Microblog posts from around the fediverse.')),
                          local_only=False, show_popular=False, show_all=False,
                          ap_profile_id=f'{base_url}/c/{MICROBLOGS_COMMUNITY_NAME}',
                          ap_public_url=f'{base_url}/c/{MICROBLOGS_COMMUNITY_NAME}',
                          ap_followers_url=f'{base_url}/c/{MICROBLOGS_COMMUNITY_NAME}/followers',
                          ap_moderators_url=f'{base_url}/c/{MICROBLOGS_COMMUNITY_NAME}/moderators',
                          ap_domain=domain_authority(home), site_domain_id=home.id,
                          subscriptions_count=0, instance_id=instance_id_of(home), user_id=1, ai_generated=False,
                          first_federated_at=utcnow(), kind=COMMUNITY_KIND_MICROBLOGS)
    try:
        with db.session.begin_nested():   # another request may make it first (ix_community_domain_lower_name)
            db.session.add(community)
        db.session.commit()
    except IntegrityError:
        community = _local_microblogs(home)
        if community is None:
            raise
    return community


def normalise_actor_string(actor: str) -> Tuple[str, str]:
    # Turns something like whatever@server.tld into tuple(whatever, server.tld).
    # Anything that is not exactly that shape is ('', ''), which every caller
    # already tests for: `actor[0]` on an empty string was IndexError, and
    # `parts[1]` on `a@b@c` answered ('a', 'b') -- a lookup against a server
    # nobody named.
    if not actor:
        return '', ''
    actor = actor.strip()
    if actor and (actor[0] == '@' or actor[0] == '!' or actor[0] == '~'):
        actor = actor[1:]

    parts = actor.split('@')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return '', ''
    return parts[0].lower(), parts[1].lower()


def process_banned_message(banned_json, instance_domain: str, session):
    """Record that a peer has told us one of our users is banned from it.

    Reached from app/activitypub/signature.py when a delivery of ours comes back
    `400` with `person_is_banned_from_site` in the body. Both the status and the
    body are the peer's choice, so everything here is untrusted input.

    D1379. `banned_json['message']` was read by hand: absent was `KeyError` and a
    non-string was `AttributeError: ... has no attribute 'strip'` from inside
    `find_actor_or_create`. The caller catches both -- into a logged failure --
    but its `result.close()` sits after this branch, so a raise here leaked the
    HTTP response, on every delivery to a peer that chose to answer this way.
    D1372's family at a fifth site.
    """
    actor = _as_text(banned_json.get('message') if isinstance(banned_json, dict)
                     else None)
    if actor is None:
        return
    if banned_person := find_actor_or_create(actor, create_if_not_found=False):
        instance = session.query(Instance).filter(Instance.domain == instance_domain.lower()).first()
        if instance:
            session.execute(text(
                '''
                INSERT INTO "instance_ban" (user_id, instance_id, banned_until)
                VALUES (:user_id, :instance_id, :banned_until)
                ON CONFLICT (user_id, instance_id)
                DO UPDATE SET banned_until = EXCLUDED.banned_until
                WHERE instance_ban.auto_ban IS NOT TRUE
                '''
            ), {
                "user_id": banned_person.id,
                "instance_id": instance.id,
                "banned_until": utcnow() + timedelta(days=1)
            })
            session.commit()


def is_vote(activity: dict) -> bool:
    try:
        if 'type' in activity:
            if activity['type'] == 'Announce':
                if 'object' in activity and isinstance(activity['object'], dict) and (activity['object']['type'] == 'Like' or activity['object']['type'] == 'Dislike'):
                    return True
            elif activity['type'] == 'Like' or activity['type'] == 'Dislike':
                return True
    except Exception:
        return False

    return False


def proactively_delete_content(community: Community, ap_id: str):
    return  # disable for now, seems buggy
    deletor = None
    # Try to find a local moderator to send the Delete
    for moderator in community.moderators():
        moderator_account = db.session.get(User, moderator.user_id)
        if moderator_account.is_local():
            deletor = moderator_account
            break
    # Use admin account if there is not one.
    if deletor is None:
        deletor = db.session.get(User, 1)
    if deletor:

        delete_id = activity_id('delete', deletor)
        to = ["https://www.w3.org/ns/activitystreams#Public"]
        cc = [community.public_url()]
        delete = {
          'id': delete_id,
          'type': 'Delete',
          'actor': deletor.public_url(),
          'object': ap_id,
          'audience': community.public_url(),
          'to': to,
          'cc': cc,
          'summary': 'Automatic deletion due to block'
        }

        announce_id = activity_id('announce', community)
        actor = community.public_url()
        cc = [community.ap_followers_url]
        to = ["https://www.w3.org/ns/activitystreams#Public"]
        announce = {
            'id': announce_id,
            'type': 'Announce',
            'actor': actor,
            'object': delete,
            '@context': default_context(),
            'to': to,
            'cc': cc
        }
        domain = furl(ap_id).host
        instance = find_instance_by_domain(domain)
        if instance and instance.inbox:
            send_post_request(instance.inbox, announce, community.private_key, community.public_url() + '#main-key')


def object_has_missing_fields(object):
    # Validate the 'object' part of an Activity
    if 'type' in object and object['type'] == 'OrderedCollection':
        return not 'id' in object  # a collection has no actor/object, but the inbox still reads its id (D42)
    return not 'id' in object or not 'type' in object or not 'actor' in object or not 'object' in object


def _local_blocklist_or_404(actor: str) -> Blocklist:
    actor = actor.strip().lower()
    if '@' in actor:
        abort(400)  # don't provide activitypub info for remote blocklists
    blocklist = db.session.query(Blocklist).filter_by(machine_name=actor, ap_id=None).first()
    if blocklist is None:
        abort(404)
    return blocklist


def _activitypub_response(data, max_age=10):
    resp = jsonify(data)
    resp.content_type = 'application/activity+json'
    resp.headers.set('Cache-Control', f'public, max-age={max_age}')
    return resp


def _https_origin(url) -> tuple | None:
    """(host, port) of an https URL, the default port spelled out; None for any other URL or one that does not parse."""
    try:
        parts = urlsplit(url)
        port = parts.port or 443
    except ValueError:      # an unparseable netloc or a port out of range
        return None
    if parts.scheme.lower() != 'https' or not parts.hostname:
        return None
    return parts.hostname, port


def learn_relayed_reaction_emoji(reaction, user, emoji, relay, session=None) -> dict:
    """A custom-emoji reaction relayed in an Announce (a community passing its members' votes on): the relay's copy
    teaches nothing (custom_emoji), so when the reactor's instance has no image for `emoji` yet, the reaction is fetched from the
    reactor's own server and its tags are learned from that copy (learn_emoji). Fetched only when its id is on the
    reactor's origin (https, the same host and port as their actor id), and learned only when the fetched object is that reaction: the same id, a Like or EmojiReact by
    `user` with `emoji` as its content. What learn_emoji returns, or {} when nothing was fetched or it did not match.
    An emoji the instance already has is never fetched again; after a failed fetch, what the same relay (`relay`,
    the Announce's actor) relays from that instance is not fetched until the backoff ends (relayed_fetch_waiting).
    An Announce that names no actor gets no fetch."""
    session = session or db.session
    if not isinstance(emoji, str) or not _SHORTCODE_RE.fullmatch(emoji) or not emoji.startswith(':') \
            or not _learns_for(user.instance_id, session):
        return {}
    known = session.query(Emoji.id).filter(Emoji.instance_id == user.instance_id,
                                           func.lower(Emoji.token) == emoji.lower()).first()
    if known is not None:
        return {}
    reaction_id = _id_of(reaction)
    actor_id = (user.ap_profile_id or '').lower()
    reactor_origin = _https_origin(actor_id)
    if not reaction_id or reactor_origin is None or _https_origin(reaction_id) != reactor_origin:
        return {}
    relay_host = host_of(_id_of(relay))
    if not relay_host or relayed_fetch_waiting(relay_host, user.instance_id):
        return {}
    fetched, _ = fetch_object_capped(reaction_id)   # inbox processing: one attempt, no sleep (D775)
    if fetched is None or fetched.get('id') != reaction_id or fetched.get('type') not in ('Like', 'EmojiReact') \
            or _id_of(fetched.get('actor')).lower() != actor_id or fetched.get('content') != emoji:
        _relayed_fetch_failed(relay_host, user.instance_id)
        return {}
    app_pkg.redis_client.delete(_relayed_fetch_key(relay_host, user.instance_id))
    # stored in a session of its own and committed there: the vote may already be recorded (an earlier relay of it,
    # whose fetch failed), and then the caller returns without a commit and the image the origin confirmed would be
    # lost; committing the caller's session instead would also commit whatever it had pending
    own = get_task_session()
    try:
        learned = learn_emoji(fetched, user.instance_id, own)
        own.commit()
    finally:
        own.close()
    return learned
