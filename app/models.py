from __future__ import annotations

import base64
import hashlib
import math
import os
import uuid
import re
import secrets
import unicodedata
from contextlib import suppress
from functools import cache as cache_function
from datetime import datetime, timedelta, date
from hashlib import sha256
from time import time
from typing import List, Union
from urllib.parse import urlparse, urlsplit, parse_qs, urlencode, unquote
from zoneinfo import ZoneInfo

import pendulum
import jwt
from flask import current_app, g, has_request_context, json, request
from flask_babel import _, lazy_gettext as _l
from flask_login import UserMixin, current_user
from flask_sqlalchemy.query import Query
from furl import furl
from redis.exceptions import LockNotOwnedError
from slugify import slugify
from sqlalchemy import or_, text, desc, Index, func, and_, event, inspect, select, case
from sqlalchemy.orm import Session, validates, with_loader_criteria
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.dialects.postgresql import BIT, insert as postgresql_insert
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy_searchable import search as fulltext_search
from sqlalchemy_utils.types import \
    TSVectorType  # https://sqlalchemy-searchable.readthedocs.io/en/latest/installation.html
from cryptography.fernet import Fernet
from werkzeug.security import generate_password_hash, check_password_hash

from app import constants
from app.extensions import db, login, cache, celery, httpx_client, app_bcrypt, shaped_memo_name
from app.permission_cache import permission_version
from app.permissions import holds_any_grant, user_access
from app.oauth_scopes import covers
from app.constants import MICROBLOGS_COMMUNITY_NAME, SUBSCRIPTION_NONMEMBER, SUBSCRIPTION_MEMBER, SUBSCRIPTION_MODERATOR, SUBSCRIPTION_OWNER, \
    SUBSCRIPTION_BANNED, SUBSCRIPTION_PENDING, NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_POST, NOTIF_REPLY, \
    NOTIF_FEED, NOTIF_DEFAULT, POST_STATUS_REVIEWING, \
    POST_STATUS_PUBLISHED, POST_TYPE_VIDEO, INVITE_MEMBERS_ONLY, INVITE_MODS_ONLY, INVITE_OWNER_ONLY, POST_TYPE_GALLERY, \
    POST_TYPE_IMAGE, VISIBILITY_PUBLIC, VISIBILITY_UNLISTED
import app.extensions as app_pkg
# The module, not the name: app.storefront reads SiteDomain from this module.
import app.storefront as storefront
import app.local_only as local_only
import app.email_address as email_address
from app.clock import utcnow  # noqa: F401  (re-exported: callers import it from here)
from app.keyword_filters import AnywhereKeyword, matching_filter
from app.onion import is_onion_request, stamp_activity
from app.onion_store import onion_store_needed, onion_store_optional, read_other_store, request_redis
from app.rsa_keys import RsaKeys
from app.model_helpers import boost_cache_entries, guess_mime_type, has_unsafe_url_scheme, html_to_text, \
    humanize_number, recently_downvoted_post_replies, recently_downvoted_posts, recently_upvoted_post_replies, \
    recently_upvoted_posts, wilson_confidence_lower_bound
from app.media_paths import MEDIA_DIRECTORY, MEDIA_ROOT, RENDITION_SIDES, VIDEO_FILE_EXTENSIONS, _STORED_NAME, hls_directory, \
    hls_names, jpeg_rendition_path, media_of, rendition_name, s3_key_from_url, served_path
from app.tables import admin_messages, connections, delivery, discovery, gpodder  # noqa: F401  (registers their tables)
from app.tables import domain_check, member_sites  # noqa: F401  (registers their tables)
from app.tables.payments import Referral
from app.tables.themes import TokenAsset, TokenSet
from app.tables.email_blocks import user_email_refused
import app.shared.tasks.s3 as s3_tasks


def federation_base(obj) -> str:
    """The origin a post's or comment's URLs are named on: the author's domain when the author is ours, else the
    local community's, else the primary domain's; a local-only domain stands for the primary
    (`storefront.federating_base`). Never the storefront a request came in on: a Celery task has none.
    `federation_urls.object_base` returns this (that module imports this one)."""
    for actor in (obj.author, obj.community):
        if actor is not None and actor.is_local():
            return storefront.federating_base(actor.home_domain())  # a local-only domain's: the primary's
    return storefront.domain_base_url(storefront.primary_domain())


def media_local_path(post) -> str | None:
    """The local file behind `post.url`, when it is media this server stored for this post, else None.

    `post.url` is not trusted: a link post can name any URL, including another post's media or a traversal. So the
    post must be local and have a media record, and the URL must be exactly a name store_uploaded_media writes,
    resolving inside the media tree."""
    if media_of(post) is None or not post.is_local() or not isinstance(post.url, str):
        return None
    name = ''
    # the post's domain names a new upload; an older one is on SERVER_URL
    for base in (federation_base(post), current_app.config['SERVER_URL']):
        prefix = base + served_path(MEDIA_DIRECTORY) + '/'
        if post.url.startswith(prefix):
            name = post.url[len(prefix):]
            break
    match = _STORED_NAME.fullmatch(name)
    if match is None or match[1] + match[2] != match[3][:4]:
        return None
    path = f'{MEDIA_DIRECTORY}/{name}'
    root = os.path.realpath(MEDIA_DIRECTORY)
    if os.path.commonpath([root, os.path.realpath(path)]) != root:
        return None
    return path


def is_local_url(url) -> bool:
    """True when `url` is on the primary domain: SERVER_URL itself, or SERVER_URL then '/' (a bare prefix would match
    https://piefed.example.evil.com).

    The primary domain only, on purpose: it backs User/Community/Feed.is_local. Use `is_hosted_url` for
    any hosted domain's URL, and `storefront.is_federating_url` for federation's inbound "is it ours"."""
    base = current_app.config['SERVER_URL']
    return isinstance(url, str) and (url == base or url.startswith(base + '/'))


def _hosted_bases() -> tuple[str, ...]:
    """Every hosted domain's base URL, read once per request; every time outside one, as a worker's `g` never ends."""
    if has_request_context() and '_hosted_bases' in g:
        return g._hosted_bases
    bases = tuple(storefront.domain_base_url(row) for row in storefront.domain_rows())
    if has_request_context():
        g._hosted_bases = bases
    return bases


def is_hosted_url(url) -> bool:
    """`is_local_url` for any hosted domain: a post, comment or private message is named on its owner's domain."""
    return is_local_url(url) or (isinstance(url, str) and
                                 any(url == base or url.startswith(base + '/') for base in _hosted_bases()))


def votes_cast_key(user_id: int) -> str:
    """The redis key counting the votes `user_id` cast today."""
    return f'votes_cast_{date.today()}_{user_id}'


def votes_cast_today(user_id: int, needed: bool = True) -> int:
    """Votes `user_id` cast today, clearnet and onion (app/onion_store.py) added up, so neither path has its own
    quota. A quota check is `needed`: an onion request that finds its store down is answered 503. With needed=False
    it reads 0."""
    total = 0
    with onion_store_needed() if needed else onion_store_optional():
        total = int(request_redis().get(votes_cast_key(user_id)) or 0) \
            + int(read_other_store(lambda redis: redis.get(votes_cast_key(user_id)), None) or 0)
    return total


def count_vote_cast(user_id: int) -> None:
    """One more vote cast today by `user_id`, counted in this request's own store only."""
    with onion_store_needed():
        redis = request_redis()
        if not redis.get(votes_cast_key(user_id)):
            redis.set(votes_cast_key(user_id), 1, ex=86400)
        else:
            redis.incr(votes_cast_key(user_id))


def recent_ai_detections(user_id: int, detection: dict, now: float) -> list:
    """Add `detection` (scored by `now`) to this request's own store, and return the user's AI-detection results of
    the last 24 hours from both stores (app/onion_store.py). An onion request that finds its store down records
    nothing and gets an empty list, so the post or reply still goes in."""
    redis_key = f'ai_detection:user:{user_id}'
    detections = []
    with onion_store_optional():
        redis = request_redis()
        redis.zadd(redis_key, {json.dumps(detection): now})
        redis.zremrangebyscore(redis_key, 0, now - 86400)
        if is_onion_request():
            # the onion store's tally is gone after a day, not only when the user posts again
            redis.expire(redis_key, 86400)
        detections = redis.zrange(redis_key, 0, -1) + read_other_store(
            lambda other: other.zrangebyscore(redis_key, now - 86400, '+inf'), [])  # not pruned there: read-only
    return detections


def ai_verdict(response):
    """The AI-detection endpoint's answer as `(detection_result, confidence)`, or None when it is not usable.

    A `bool` confidence is refused: `True` is an `int` and would count as certainty."""
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    confidence = payload.get('confidence')
    detection = payload.get('detection_result')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    if not isinstance(detection, str):
        return None
    return detection, confidence


def adjust_domain_post_count(post, delta):
    """Move `Domain.post_count` by `delta` for the domain this post's url belongs to, never below 0.

    No nightly job recounts domains, and the domain page's feed link and the feed's ETag both depend on the count."""
    if not post.domain_id:
        return
    domain = db.session.get(Domain, post.domain_id)
    if domain is None:
        return
    domain.post_count = max((domain.post_count or 0) + delta, 0)


def markdown_source(document, require_media_type=True):
    """The markdown a peer offered in an object's `source`, or None if it offered none usable.

    `source` is optional in ActivityPub and its shape is the peer's choice. On None, callers use the HTML in `content`.
    An empty string is markdown the peer really sent, so it is returned.

    `require_media_type=False` also accepts a `source` with no `mediaType`, for a caller with no HTML to fall back to.
    """
    if not isinstance(document, dict):
        return None
    source = document.get('source')
    if not isinstance(source, dict):
        return None
    media_type = source.get('mediaType')
    if media_type != 'text/markdown' and (require_media_type or media_type is not None):
        return None
    content = source.get('content')
    return content if isinstance(content, str) else None


def s3_object_is_referenced_elsewhere(url, file_id=None, post_id=None):
    """Whether any row other than this one still names the bucket object `url` names.

    A peer can put this instance's S3 URL in its own post, and cross-posts share a `Post.url`, so deleting one row must
    not take the file from the others. Compared by the key each value resolves to (`s3_key_from_url`), as one object's
    URL has many spellings."""
    key = s3_key_from_url(url)
    if key is None:
        return False
    written, by_url, authors, unsure = _records_naming(key, file_id, any_author=True, in_s3=True, post_id=post_id)
    return bool(unsure or written or by_url or authors)


def _locally_owned_files(file_ids):
    """Of the File ids given, those a local record owns: made by our upload code (`file_name`), in a media library
    (`user_file`), or the avatar, cover, icon, banner or image of a local account, community, feed, post or
    comment."""
    hosted = storefront.hosted_instance_ids()
    local_users = select(User.id).where(User.instance_id.in_(hosted))
    owners = [select(File.id).where(File.id.in_(file_ids), File.file_name.isnot(None)),
              select(user_file.c.file_id).where(user_file.c.file_id.in_(file_ids)),
              select(User.avatar_id).where(User.avatar_id.in_(file_ids), User.instance_id.in_(hosted)),
              select(User.cover_id).where(User.cover_id.in_(file_ids), User.instance_id.in_(hosted)),
              select(Post.image_id).where(Post.image_id.in_(file_ids), Post.user_id.in_(local_users)),
              select(PostReply.image_id).where(PostReply.image_id.in_(file_ids), PostReply.user_id.in_(local_users))]
    for model in (Community, Feed):
        owners += [select(model.icon_id).where(model.icon_id.in_(file_ids), model.instance_id.in_(hosted)),
                   select(model.image_id).where(model.image_id.in_(file_ids), model.instance_id.in_(hosted))]
    return {row for query in owners for row in db.session.execute(query).scalars()}


def _local_owners(file_ids) -> dict[int, set[int]]:
    """The local accounts that own each of the File ids given: whose media library, avatar, cover, community or
    feed icon or banner, or post (image or album) or comment image it is. A peer's File is not in the result."""
    hosted = storefront.hosted_instance_ids()
    local_users = select(User.id).where(User.instance_id.in_(hosted))
    pairs = [select(user_file.c.file_id, user_file.c.user_id).where(user_file.c.file_id.in_(file_ids),
                                                                    user_file.c.user_id.in_(local_users)),
             select(User.avatar_id, User.id).where(User.avatar_id.in_(file_ids), User.instance_id.in_(hosted)),
             select(User.cover_id, User.id).where(User.cover_id.in_(file_ids), User.instance_id.in_(hosted)),
             select(Post.image_id, Post.user_id).where(Post.image_id.in_(file_ids), Post.user_id.in_(local_users)),
             select(post_file.c.file_id, Post.user_id).join(Post, Post.id == post_file.c.post_id).where(
                 post_file.c.file_id.in_(file_ids), Post.user_id.in_(local_users)),
             select(PostReply.image_id, PostReply.user_id).where(PostReply.image_id.in_(file_ids),
                                                                 PostReply.user_id.in_(local_users))]
    for model in (Community, Feed):
        pairs += [select(column, model.user_id).where(column.in_(file_ids), model.instance_id.in_(hosted),
                                                      model.user_id.isnot(None))
                  for column in (model.icon_id, model.image_id)]
    owners = {}
    for query in pairs:
        for owned, owner in db.session.execute(query).all():
            owners.setdefault(owned, set()).add(owner)
    return owners


# Bounds on the retention lookup, against denial of service. A name is looked up only when its stem has NAME_STEM_MIN
# characters (ours have 15), as a peer's `.../a` would mean LIKE '%a%'. A select that reaches RETENTION_CANDIDATES
# rows is unsure, which keeps the file.
NAME_STEM_MIN = 12
RETENTION_CANDIDATES = 200


def _too_vague(path: str) -> bool:
    """Whether `path`'s name is too short to be ours or to be looked up (`NAME_STEM_MIN`): its file is never removed."""
    return len(os.path.splitext(os.path.basename(path))[0]) < NAME_STEM_MIN


def _records_naming(path: str, file_id: int | None, any_author: bool = False, in_s3: bool = False,
                    post_id: int | None = None) -> tuple[list[int], list[int], set[int], bool]:
    """The records other than File `file_id` that name the local media file at `path` (a resolved path), or with
    `in_s3` the bucket object of that key, as (written, by_url, authors, unsure).

    `written`: ids of Files naming it by a path only we write. `by_url`: ids of Files naming it by URL. `authors`: the
    local authors (with `any_author`, all) of posts linking it, other than post `post_id` and the post whose own image
    this File is. `unsure`: the name is too vague to look up or a select reached RETENTION_CANDIDATES; keep the file.

    Compared by what each value resolves to, not its spelling; the LIKE on the file's name only narrows the
    candidates."""
    if _too_vague(path):
        return [], [], set(), True
    if in_s3:
        def resolves(value, written=False):
            return s3_key_from_url(value) == path
    else:
        def resolves(value, written=False):
            if written:
                return not value.startswith('http') and os.path.realpath(value) == path
            return File.local_path_for_url(value) == path
    name = f'%{os.path.basename(path)}%'
    candidates = db.session.query(File.id, File.file_path, File.thumbnail_path, File.source_url).filter(
        File.id != file_id, or_(File.file_path.like(name), File.thumbnail_path.like(name),
                                File.source_url.like(name))).limit(RETENTION_CANDIDATES + 1).all()
    if len(candidates) > RETENTION_CANDIDATES:
        return [], [], set(), True
    written = [candidate.id for candidate in candidates
               if any(value and resolves(value, written=True) for value in (candidate.file_path,
                                                                            candidate.thumbnail_path))]
    by_url = [candidate.id for candidate in candidates if candidate.source_url and resolves(candidate.source_url)]
    posts = db.session.query(Post.user_id, Post.url, Post.archived).filter(
        or_(Post.url.like(name), Post.archived.like(name)), or_(Post.image_id.is_(None), Post.image_id != file_id))
    if post_id is not None:
        posts = posts.filter(Post.id != post_id)
    if not any_author:
        posts = posts.filter(Post.user_id.in_(select(User.id).where(User.instance_id.in_(
            storefront.hosted_instance_ids()))))
    posts = posts.limit(RETENTION_CANDIDATES + 1).all()
    if len(posts) > RETENTION_CANDIDATES:
        return written, by_url, set(), True
    authors = {post.user_id for post in posts
               if any(value and resolves(value) for value in (post.url, post.archived))}
    return written, by_url, authors, False


def local_file_is_referenced_elsewhere(path: str, file_id: int, in_s3: bool = False) -> bool:
    """Whether a record other than File `file_id`, our upload at `path` (with `in_s3`, a bucket key), keeps that file.

    Kept by a File naming it by a path only we write, or by another record of the uploader's own (`_local_owners`).
    Another account's reference does not keep it, nor a peer's. An upload no account owns is kept by any locally owned
    record."""
    written, by_url, authors, unsure = _records_naming(path, file_id, in_s3=in_s3)
    if unsure or written:
        return True
    uploader = _local_owners([file_id]).get(file_id, set())
    if not uploader:
        return bool(authors or (by_url and _locally_owned_files(by_url)))
    owners = set(authors)
    for owned in _local_owners(by_url).values():
        owners |= owned
    return bool(owners & uploader)


def named_by_any_other_record(path: str, file_id: int, in_s3: bool = False) -> bool:
    """Whether any record other than File `file_id`, whoever owns it, names the local media file at `path` (with
    `in_s3`, the bucket object of that key). True when unsure."""
    written, by_url, authors, unsure = _records_naming(path, file_id, any_author=True, in_s3=in_s3)
    return bool(unsure or written or by_url or authors)


def reputation_delta(old_effect: float, new_effect: float, low_quality: bool) -> float:
    """What a change of vote does to the author's reputation. Effects are 0 for no vote, +1 up and -1 down.

    In a low-quality community an upvote earns nothing and a downvote still costs. The delta is the new vote's
    worth less the old one's, so withdrawing a vote gives back exactly what it gave.
    """

    def earned(effect: float) -> float:
        return 0.0 if low_quality and effect > 0 else float(effect)

    return earned(new_effect) - earned(old_effect)


def _linkable(url: str | None, ap_id: str | None, path: str) -> str | None:
    """An actor's stored `url` as a page may link to it, for the actors' public_url(). One that would run script, stored
    before actor_json_to_model refused such ids, becomes this site's own page of the actor. None when there is no url."""
    if url and has_unsafe_url_scheme(url):
        return f"{current_app.config['SERVER_URL']}/{path}/{ap_id}"
    return url or None


class PostReplyValidationError(Exception):
    """Custom exception for PostReply validation errors"""
    pass


class FullTextSearchQuery(Query):
    """A legacy Query with `.search()`, through SQLAlchemy-Searchable's module-level search()."""

    def search(self, search_query, vector=None, regconfig=None, sort=False):
        """Narrows the query to the rows whose search vector matches `search_query`."""
        return fulltext_search(self, search_query, vector=vector, regconfig=regconfig, sort=sort)


class BannedInstances(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(256), index=True)
    reason = db.Column(db.String(256))
    initiator = db.Column(db.String(256))
    created_at = db.Column(db.DateTime, default=utcnow)
    subscription_id = db.Column(db.Integer, db.ForeignKey('defederation_subscription.id'), index=True)  # is None when the ban was done by a local admin


class AllowedInstances(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(256), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class DefederationSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(256), index=True)


class Instance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(256), index=True, unique=True)
    inbox = db.Column(db.String(256))
    shared_inbox = db.Column(db.String(256))
    outbox = db.Column(db.String(256))
    software = db.Column(db.String(50))
    version = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow)
    last_seen = db.Column(db.DateTime, default=utcnow)  # When an Activity was received from them
    last_successful_send = db.Column(db.DateTime)  # When we successfully sent them an Activity
    failures = db.Column(db.Integer, default=0)  # How many days that we have been unable to send (reset to 0 after every successful send)
    most_recent_attempt = db.Column(db.DateTime)  # When the most recent failure was
    dormant = db.Column(db.Boolean, default=False)  # True once this instance is considered offline and not worth sending to any more (5 days offline)
    start_trying_again = db.Column(db.DateTime)  # When to start trying again.
    gone_forever = db.Column(db.Boolean, default=False)  # True once this instance is considered offline forever - never start trying again (12 days offline)
    ip_address = db.Column(db.String(50))
    trusted = db.Column(db.Boolean, default=False, index=True)
    defederated = db.Column(db.Boolean, default=False, index=True)
    defederated_reason = db.Column(db.String(150), default='')
    silenced = db.Column(db.Boolean, default=False, index=True)
    liability = db.Column(db.Boolean, default=False, index=True)
    posting_warning = db.Column(db.String(512))
    nodeinfo_href = db.Column(db.String(100))
    admin_note = db.Column(db.Text)
    popular = db.Column(db.Boolean, default=True)  # New communities from here have their popular flag set
    active_6mo = db.Column(db.Integer, default=0)
    active_1mo = db.Column(db.Integer, default=0)
    # 'cavage' or 'rfc9421', learned by double-knocking
    signature_format = db.Column(db.String(16), nullable=False, server_default='cavage')
    # The server's own actor (Lemmy's site actor, Mastodon's /actor) and its key, learned when it signed a fetch under
    # secure mode. Never a User: it stands for the server.
    server_actor_id = db.Column(db.String(512))
    server_actor_public_key = db.Column(db.Text)
    server_actor_key_at = db.Column(db.DateTime)

    __table_args__ = (
        Index('ix_instance_created_at_active', created_at.desc(),
              postgresql_where=text('gone_forever = false AND dormant = false')),
    )

    posts = db.relationship('Post', backref='instance', lazy='dynamic')
    post_replies = db.relationship('PostReply', backref='instance', lazy='dynamic')
    communities = db.relationship('Community', backref='instance', lazy='dynamic')

    def online(self):
        return not (self.dormant or self.gone_forever)

    def user_is_admin(self, user_id):
        role = InstanceRole.query.filter_by(instance_id=self.id, user_id=user_id).first()
        return role and role.role == 'admin'

    def votes_are_public(self):
        if self.trusted is True:  # only vote privately with untrusted instances
            return False
        return self.software.lower() == 'lemmy' or self.software.lower() == 'mbin' or self.software.lower() == 'kbin' or self.software.lower() == 'guppe groups'

    def post_count(self):
        return db.session.execute(text('SELECT count(*) as c FROM "post" WHERE instance_id = :instance_id'),
                                  {'instance_id': self.id}).scalar()

    def post_replies_count(self):
        return db.session.execute(text('SELECT COUNT(*) as c FROM "post_reply" WHERE instance_id = :instance_id'),
                                  {'instance_id': self.id}).scalar()

    def known_communities_count(self):
        return db.session.execute(text('SELECT COUNT(*) as c FROM "community" WHERE instance_id = :instance_id'),
                                  {'instance_id': self.id}).scalar()

    def known_users_count(self):
        return db.session.execute(text('SELECT COUNT(*) as c FROM "user" WHERE instance_id = :instance_id'),
                                  {'instance_id': self.id}).scalar()

    def update_dormant_gone(self):
        """Call after counting a failed request in `failures`: makes the instance dormant, or gone forever if it was
        dormant already. A new dormancy starts with no wait, as one left from an earlier dormancy would make maintenance
        mark the instance gone forever at once."""
        if self.failures > 7 and self.dormant == True:
            self.gone_forever = True
        elif self.failures > 2 and self.dormant == False:
            self.dormant = True
            self.start_trying_again = None

    def wake(self):
        """Call when the instance has shown that it is alive, by sending to us or answering a health check, so that
        deliveries to it resume. Clears the whole record of its dormancy, `start_trying_again` too. The caller
        commits."""
        self.dormant = False
        self.gone_forever = False
        self.failures = 0
        self.start_trying_again = None

    def can_gallery(self):
        return self.software != 'lemmy'

    def can_poll(self):
        return self.software != 'lemmy'

    def can_event(self):
        return self.software != 'lemmy'

    def can_contact(self):
        return self.software == 'piefed' or self.software == 'pylova' or self.software == 'lemmy' and not (self.dormant or self.gone_forever)

    def __repr__(self):
        return '<Instance {}>'.format(self.domain)

    @classmethod
    def unique_software_names(cls):
        return list(db.session.execute(text('SELECT DISTINCT software FROM instance ORDER BY software')).scalars())


class InstanceRole(db.Model):
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    role = db.Column(db.String(50), default='admin')

    user = db.relationship('User', lazy='joined')


# Instances that this user has blocked
class InstanceBlock(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow)


# Instances that have banned this user
class InstanceBan(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), primary_key=True)
    banned_until = db.Column(db.DateTime)
    auto_ban = db.Column(db.Boolean, default=False)


class Conversation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    reported = db.Column(db.Boolean, default=False)
    read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow)

    initiator = db.relationship('User', backref=db.backref('conversations_initiated', lazy='dynamic'),
                                foreign_keys=[user_id])
    messages = db.relationship('ChatMessage', backref=db.backref('conversation'), cascade='all,delete',
                               lazy='dynamic')

    def member_names(self, user_id):
        retval = []
        for member in self.members:
            if member.id != user_id:
                retval.append(member.display_name())
        return ', '.join(retval)

    def is_member(self, user):
        for member in self.members:
            if member.id == user.id:
                return True
        return False

    def instances(self):
        retval = []
        hosted = storefront.hosted_instance_ids()
        for member in self.members:
            if member.instance.id not in hosted and member.instance not in retval:
                retval.append(member.instance)
        return retval

    def delete_if_abandoned(self):
        # Delete the conversation if all the participants are either remote or have left the conversation
        keep_convo = False
        for member in self.members:
            if member.is_local():
                joined = db.session.execute(text("SELECT joined FROM conversation_member WHERE user_id = :person_id AND conversation_id = :conversation_id"),
                                            {"person_id": member.id, "conversation_id": self.id}).first()

                # Returns None or a tuple, need to make it into a bool
                if joined and any(joined):
                    # There is still a local user joined to this conversation, just break and don't delete the convo
                    keep_convo = True
                    break

        if not keep_convo:
            # Delete the conversation
            Report.query.filter(Report.suspect_conversation_id == self.id).delete()
            db.session.delete(self)
            db.session.commit()

    def last_ap_id(self, sender_id):
        for message in self.messages.filter(ChatMessage.sender_id == sender_id).order_by(
                desc(ChatMessage.created_at)).limit(50):
            if message.ap_id:
                return message.ap_id
        return ''
        # most_recent_message = self.messages.order_by(desc(ChatMessage.created_at)).first()
        # if most_recent_message and most_recent_message.ap_id:
        #    return f"{current_app.config.server_name()}/private_message/{most_recent_message.id}"
        # else:
        #    return ''

    @staticmethod
    def find_existing_conversation(recipient, sender):
        sql = """SELECT
                    c.id AS conversation_id,
                    c.created_at AS conversation_created_at,
                    c.updated_at AS conversation_updated_at,
                    cm1.user_id AS user1_id,
                    cm2.user_id AS user2_id
                FROM
                    public.conversation AS c
                JOIN
                    public.conversation_member AS cm1 ON c.id = cm1.conversation_id
                JOIN
                    public.conversation_member AS cm2 ON c.id = cm2.conversation_id
                WHERE
                    cm1.user_id = :user_id_1 AND
                    cm2.user_id = :user_id_2 AND
                    cm1.user_id <> cm2.user_id;"""
        ec = db.session.execute(text(sql), {'user_id_1': recipient.id, 'user_id_2': sender.id}).fetchone()
        return db.session.get(Conversation, ec[0]) if ec else None


conversation_member = db.Table('conversation_member',
                               db.Column('user_id', db.Integer, db.ForeignKey('user.id')),
                               db.Column('conversation_id', db.Integer, db.ForeignKey('conversation.id')),
                               db.Column('joined', db.Boolean, default=True),
                               # each member's own: 'active', or 'request' until a recipient who does not follow the
                               # sender accepts or answers; hidden until the next message; muted (no notifications)
                               db.Column('state', db.String(10), nullable=False, default='active',
                                         server_default='active'),
                               db.Column('hidden', db.Boolean, nullable=False, default=False, server_default='false'),
                               db.Column('muted', db.Boolean, nullable=False, default=False, server_default='false'),
                               db.PrimaryKeyConstraint('user_id', 'conversation_id')
                               )


# a message's pictures, in order: uploaded first, or a peer's attachment; deleted with the message
chat_message_file = db.Table('chat_message_file',
                             db.Column('chat_message_id', db.Integer,
                                       db.ForeignKey('chat_message.id', ondelete='CASCADE')),
                             db.Column('file_id', db.Integer, db.ForeignKey('file.id', ondelete='CASCADE'),
                                       index=True),
                             db.Column('weight', db.Integer, nullable=False, default=0),
                             db.PrimaryKeyConstraint('chat_message_id', 'file_id'))


class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversation.id'), index=True)
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    reported = db.Column(db.Boolean, default=False)
    read = db.Column(db.Boolean, default=False)
    encrypted = db.Column(db.String(15))
    created_at = db.Column(db.DateTime, default=utcnow)
    edited_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    deleted = db.Column(db.Boolean, default=False)

    ap_id = db.Column(db.String(255), index=True, unique=True)

    sender = db.relationship('User', foreign_keys=[sender_id])
    files = db.relationship('File', secondary=chat_message_file, order_by=chat_message_file.c.weight,
                            passive_deletes=True)


class Tag(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(256), index=True)  # lowercase version of tag, e.g. solarstorm
    display_as = db.Column(db.String(256))  # Version of tag with uppercase letters, e.g. SolarStorm
    post_count = db.Column(db.Integer, default=0)
    banned = db.Column(db.Boolean, default=False, index=True)


class Licence(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50))


class Language(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(10), index=True)
    name = db.Column(db.String(50))


class CommunityInvitation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(25), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    inviter_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=utcnow)

class CommunityThemeAllowed(db.Model):
    community_id = db.Column(db.Integer,db.ForeignKey('community.id'),primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'),primary_key=True)
    allowed = db.Column(db.Boolean, default=False)

community_language = db.Table('community_language',
                              db.Column('community_id', db.Integer, db.ForeignKey('community.id')),
                              db.Column('language_id', db.Integer, db.ForeignKey('language.id')),
                              db.PrimaryKeyConstraint('community_id', 'language_id')
                              )

post_tag = db.Table('post_tag', db.Column('post_id', db.Integer, db.ForeignKey('post.id')),
                    db.Column('tag_id', db.Integer, db.ForeignKey('tag.id')),
                    db.PrimaryKeyConstraint('post_id', 'tag_id')
                    )

post_flair = db.Table('post_flair', db.Column('post_id', db.Integer, db.ForeignKey('post.id')),
                      db.Column('flair_id', db.Integer, db.ForeignKey('community_flair.id')),
                      db.PrimaryKeyConstraint('post_id', 'flair_id')
                      )


post_file = db.Table('post_file', db.Column('post_id', db.Integer, db.ForeignKey('post.id')),
                      db.Column('file_id', db.Integer, db.ForeignKey('file.id')),
                      db.Column('weight', db.Integer),
                      db.PrimaryKeyConstraint('post_id', 'file_id')
                      )
# A post_file row of this weight is not part of the album: it remembers a gallery image an Update brought that matched a
# blocked image, so an unchanged album is recognised and not rebuilt (and rehashed) every time.
GALLERY_BLOCKED_WEIGHT = -1  # any other weight (even none) is an album image


user_file = db.Table('user_file',
                     db.Column('user_id', db.Integer, db.ForeignKey('user.id')),
                     db.Column('file_id', db.Integer, db.ForeignKey('file.id')),
                     db.Column('size', db.Integer),
                     db.PrimaryKeyConstraint('user_id', 'file_id')
                     )


ALT_TEXT_MAX = 1500  # the width of File.alt_text


def storable_alt_text(value) -> str | None:
    """A peer's alt text as File.alt_text can hold it: a non-empty string, cut to the column, else None."""
    return value[:ALT_TEXT_MAX] if isinstance(value, str) and value else None


class File(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    file_path = db.Column(db.String(255))
    # True when our server wrote the file at file_path. Set only by the code that writes the file, never from what a
    # peer, an API caller or a form supplies.
    file_written_by_us = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    file_name = db.Column(db.String(255))
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    alt_text = db.Column(db.String(ALT_TEXT_MAX))
    source_url = db.Column(db.String(1024))
    thumbnail_path = db.Column(db.String(255))
    # The same for thumbnail_path. False on older rows: a path shaped like our thumbnailer's is no proof.
    thumbnail_written_by_us = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    thumbnail_width = db.Column(db.Integer)
    thumbnail_height = db.Column(db.Integer)
    hash = db.Column(BIT(256), index=True)
    # True once our resizer failed to copy a peer's image. Feeds then show no preview rather than load the peer's
    # original, which may be many megabytes; the post page still loads it.
    local_copy_failed = db.Column(db.Boolean, nullable=False, default=False, server_default='false')

    user = db.relationship('User', lazy='dynamic', secondary=user_file)

    @staticmethod
    def _origin(canonical: bool, base: str | None = None) -> str:
        """Where a local file is served from: `base` when given (the domain federating it), else the visitor's
        storefront, or with `canonical` the federation origin, for what a peer receives."""
        if base is not None:
            return base
        return storefront.canonical_url() if canonical else storefront.storefront_url()

    def stored_here(self) -> bool:
        """Whether the picture is ours: on disk, or in our media storage at a hosted domain's address, rather than
        a peer's. Only the bare media path counts: a page shows ours as an <img>, whose request carries the
        reader's cookies."""
        if self.file_path:
            return True
        if not is_hosted_url(self.source_url):
            return False
        parts = urlsplit(self.source_url)
        return parts.path.startswith('/static/media/') and '..' not in parts.path and not parts.query and \
            not parts.fragment

    def poster_url(self, canonical=False, base=None) -> str:
        """The picture a <video> shows before it plays, and a search engine's thumbnail of it: our own copy only,
        else ''. A peer's address would have readers' browsers and crawlers ask the peer for it. A video file (a
        Loops post's) is no picture."""
        if self.file_path:
            url = self.medium_url(canonical, base)
        elif self.thumbnail_path and self.thumbnail_written_by_us:
            url = self.thumbnail_url(canonical, base)
        elif self.stored_here():
            url = self.source_url
        else:
            return ''
        return '' if urlsplit(url).path.lower().endswith(VIDEO_FILE_EXTENSIONS) else url

    def view_url(self, resize=False, canonical=False, base=None):
        if self.source_url:
            if resize and '/pictrs/' in self.source_url and '?' not in self.source_url:
                return f'{self.source_url}?thumbnail=1024'
            else:
                return self.source_url
        elif self.file_path:
            if self.file_path.startswith('http'):
                return self.file_path
            return f"{self._origin(canonical, base)}{served_path(self.file_path)}"
        else:
            return ''

    def preview_available(self) -> bool:
        """Whether a feed may show this image as a preview: we have a copy of it, or have not yet given up making one
        (it is still queued, or the site does not cache remote images). Not when our resizer could not copy it."""
        return bool(self.file_path or self.thumbnail_path) or not self.local_copy_failed

    def medium_url(self, canonical=False, base=None):
        if self.file_path is None:
            return self.thumbnail_url(canonical, base)
        if self.file_path.startswith('http'):
            return self.file_path
        return f"{self._origin(canonical, base)}{served_path(self.file_path)}"

    def thumbnail_url(self, canonical=False, base=None):
        if self.thumbnail_path is None:
            if self.source_url:
                return self.source_url
            else:
                return ''
        if self.thumbnail_path.startswith('http'):
            return self.thumbnail_path
        # with the fqdn, not just a leading /, because apps request it from outside
        return f"{self._origin(canonical, base)}{served_path(self.thumbnail_path)}"

    def thumb_width(self):
        if self.thumbnail_width:
            return self.thumbnail_width
        if self.width:
            return self.width
        return ''

    def thumb_height(self):
        if self.thumbnail_height:
            return self.thumbnail_height
        if self.width:
            return self.height
        return ''

    def is_image(self):
        # `thumbnail_url()` falls back to `source_url`, which a peer or an API client supplied. For a `javascript:` URL
        # the path is whatever follows the colon, so an extension proves nothing; `admin/media.html` gates a link on
        # this.
        common_image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.webp', '.avif', '.svg+xml',
                                   '.svg+xml; charset=utf-8']
        url = self.thumbnail_url()
        if has_unsafe_url_scheme(url):
            return False
        parsed_url = urlparse(url)
        path = parsed_url.path.lower()
        return any(path.endswith(extension) for extension in common_image_extensions)

    @staticmethod
    def local_path_for_url(url: str):
        """The file this URL names on this server's disk, or None if it names none.

        A peer supplies `source_url`, so the host must equal this server's (SERVER_NAME, or a hosted domain's origin),
        the path is unquoted before it is resolved (`%2e%2e` is `..`), and the result must be inside the media folders:
        inside `app/` would let a peer name the application's own code."""
        try:
            parsed = urlparse(url)
            if parsed.hostname != current_app.config['SERVER_NAME'] and \
                    parsed.netloc != current_app.config['SERVER_NAME'] and not is_hosted_url(url):
                return None
            relative = unquote(parsed.path).lstrip('/')
            if not relative:
                return None
            media_root = os.path.realpath(MEDIA_ROOT)
            candidate = os.path.realpath(os.path.join(os.path.realpath('app'), relative))
            if not candidate.startswith(media_root + os.sep):
                return None
            return candidate
        # a peer's URL that urlparse cannot read ('https://[abc/x.png'), or a NUL in its path
        except ValueError:
            return None

    def wrote_its_source(self) -> bool:
        """Whether our upload code wrote the local file `source_url` names: only our upload sites set `file_name`.
        A peer's record has none, nor has a media-library row for a URL someone typed."""
        return bool(self.file_name)

    @staticmethod
    def _in_the_media_folders(value) -> str | None:
        """The resolved path of `value`, a local path, when it is inside the media folders (`MEDIA_ROOT`), else
        None. Nothing outside them is ever unlinked."""
        if not value or value.startswith('http'):
            return None
        resolved = os.path.realpath(value)
        return resolved if resolved.startswith(os.path.realpath(MEDIA_ROOT) + os.sep) else None

    def _may_remove_written(self, path: str, in_s3: bool = False, written_by_us: bool = False) -> bool:
        """Whether this record may unlink `path`, its own `file_path` or `thumbnail_path` (resolved, in the media
        folders; with `in_s3`, a bucket key).

        Our upload's record (`file_name`) may. Any other may only when no other record names the path, and then
        only when our server marked the file as its own (`written_by_us`) or a local account, community or feed
        owns the record. A path on our disk is no proof by itself: a peer's attachment could once set `file_path`."""
        if _too_vague(path):
            return False
        if self.file_name:
            return True
        if written_by_us:
            return self.id is not None and not named_by_any_other_record(path, self.id, in_s3=in_s3)
        return self.id is not None and bool(_local_owners([self.id])) and \
            not named_by_any_other_record(path, self.id, in_s3=in_s3)

    def _left_on_disk(self, path: str) -> None:
        """Log a local file that a delete left in place: the caller may blank the record, and an admin may still
        need to find an abusive original and remove it by hand."""
        current_app.logger.info(f'delete_from_disk: File {self.id} left {path} on disk: its record cannot prove the '
                                f'file is ours to remove')

    def delete_from_disk(self, purge_cdn=True, cache_urls=None, purge=False):
        """Remove this record's files from disk or the bucket, and purge the CDN copies of any of ours.

        A file named by `source_url` goes only when our upload code wrote it (`wrote_its_source`) and no record that
        keeps it still names it (`local_file_is_referenced_elsewhere`); a moderation or admin purge (`purge`) skips the
        second test, never the first. `file_path` and `thumbnail_path` follow `_may_remove_written`.

        `cache_urls`, when given, receives the URLs to purge, so a caller deleting many files flushes once.
        `purge_cdn=False` skips the CDN."""
        purge_from_cache = []
        s3_files_to_delete = []
        if self.file_path:
            s3_key = s3_key_from_url(self.file_path) if _store_files_in_s3() else None
            if s3_key:  # the bucket follows the disk's rule: only a record that is ours removes it
                if self._may_remove_written(s3_key, in_s3=True, written_by_us=self.file_written_by_us):
                    s3_files_to_delete.append(s3_key)
                purge_from_cache.append(self.file_path)
            else:
                # purged even when the local file is already gone: an edge may still hold it
                written = self._in_the_media_folders(self.file_path)
                if written and os.path.isfile(written):
                    if self._may_remove_written(written, written_by_us=self.file_written_by_us):
                        try:
                            os.unlink(written)
                        except FileNotFoundError:
                            ...
                    else:
                        self._left_on_disk(written)
                purge_from_cache.append(self.file_path.replace('app/', f"{current_app.config['SERVER_URL']}/"))

        if self.thumbnail_path:
            s3_key = s3_key_from_url(self.thumbnail_path) if _store_files_in_s3() else None
            if s3_key:
                if self._may_remove_written(s3_key, in_s3=True, written_by_us=self.thumbnail_written_by_us):
                    s3_files_to_delete.append(s3_key)
                purge_from_cache.append(self.thumbnail_path)
            else:
                written = self._in_the_media_folders(self.thumbnail_path)
                if written and os.path.isfile(written):
                    if self._may_remove_written(written, written_by_us=self.thumbnail_written_by_us):
                        try:
                            os.unlink(written)
                        except FileNotFoundError:
                            ...
                    else:
                        self._left_on_disk(written)
                purge_from_cache.append(
                    self.thumbnail_path.replace('app/', f"{current_app.config['SERVER_URL']}/"))
        if self.source_url:
            # a peer writes `source_url`, so naming an object in our bucket is no proof this row owns it
            s3_key = s3_key_from_url(self.source_url) if _store_files_in_s3() else None
            # as on disk: only our upload's record, and only while nothing keeps the object
            if s3_key:
                if self.wrote_its_source() and not _too_vague(s3_key) and \
                        (purge or not local_file_is_referenced_elsewhere(s3_key, self.id, in_s3=True)):
                    s3_files_to_delete.append(s3_key)
                purge_from_cache.append(self.source_url)
            elif self.source_url.startswith('http'):
                local_path = self.local_path_for_url(self.source_url)
                if local_path:
                    purge_from_cache.append(self.source_url)  # whoever wrote it: the edge refetches
                    # only our upload's record removes it, purge or not: a peer or a typed URL can name anyone's file
                    if self.wrote_its_source() and not _too_vague(local_path):
                        if purge or not local_file_is_referenced_elsewhere(local_path, self.id):
                            try:
                                os.unlink(local_path)
                            except FileNotFoundError:
                                ...
                    elif os.path.isfile(local_path):
                        self._left_on_disk(local_path)

        # the JPEG app/jpeg converted this record's upload to, if anyone asked for one
        if self.id is not None and os.path.isfile(jpeg_rendition_path(self.id)):
            purge_from_cache.append(f"{current_app.config['SERVER_URL']}/media/jpeg/{self.id}.jpg")
            try:
                os.unlink(jpeg_rendition_path(self.id))
            except FileNotFoundError:  # another worker removed it first
                ...

        if len(s3_files_to_delete) > 0:
            if current_app.debug:
                s3_tasks.delete_from_s3(s3_files_to_delete)
            else:
                s3_tasks.delete_from_s3.delay(s3_files_to_delete)

        if not purge_cdn:
            return
        if cache_urls is not None:
            cache_urls.extend(purge_from_cache)
        elif purge_from_cache:
            flush_cdn_cache(purge_from_cache)

    def evict_local_copies(self, cache_urls: list) -> None:
        """Drop our copies of a peer's image, so pages load it from `source_url` (`app/media_cap.py`).

        A value that is not a path inside `media/posts` is left alone, as the column can name anyone's file. The
        file is unlinked only when no other record names it. The URLs to purge are added to `cache_urls`."""
        posts_root = os.path.realpath(os.path.join(MEDIA_ROOT, 'posts')) + os.sep
        for column in ('file_path', 'thumbnail_path'):
            value = getattr(self, column)
            written = self._in_the_media_folders(value)
            if not written or not written.startswith(posts_root):
                continue
            setattr(self, column, None)
            db.session.flush()
            if not named_by_any_other_record(written, self.id):
                with suppress(FileNotFoundError):
                    os.unlink(written)
            cache_urls.append(value.replace('app/', f"{current_app.config['SERVER_URL']}/"))
            if column == 'thumbnail_path':
                self.thumbnail_width = self.thumbnail_height = None
        with suppress(FileNotFoundError):
            os.unlink(jpeg_rendition_path(self.id))

    def filesize(self, total=True):
        size = 0
        if self.file_path and os.path.exists(self.file_path):
            size += os.path.getsize(self.file_path)
        if total is False:
            return size
        if self.thumbnail_path and os.path.exists(self.thumbnail_path):
            size += os.path.getsize(self.thumbnail_path)
        return size


def flush_cdn_cache(url: Union[str, List[str]]):
    zone_id = current_app.config['CLOUDFLARE_ZONE_ID']
    token = current_app.config['CLOUDFLARE_API_TOKEN']
    if zone_id and token:
        if current_app.debug:
            flush_cdn_cache_task(url)
        else:
            flush_cdn_cache_task.delay(url)


@celery.task
def flush_cdn_cache_task(to_purge: Union[str, List[str]]):
    with current_app.app_context():
        zone_id = current_app.config['CLOUDFLARE_ZONE_ID']
        token = current_app.config['CLOUDFLARE_API_TOKEN']
        if zone_id and token:
            headers = {
                'Authorization': f"Bearer {token}",
                'Content-Type': 'application/json'
            }
            # url can be a string or a list of strings
            body = ''
            if isinstance(to_purge, str) and to_purge == 'all':
                body = {
                    'purge_everything': True
                }
            else:
                if isinstance(to_purge, str):
                    body = {
                        'files': [to_purge]
                    }
                elif isinstance(to_purge, list):
                    body = {
                        'files': to_purge
                    }

            if body:
                # Cloudflare's purge_cache takes at most 30 files per request and answers 400 for more.
                batches = [{'purge_everything': True}] if 'purge_everything' in body \
                    else [{'files': body['files'][index:index + 30]}
                          for index in range(0, len(body['files']), 30)]
                for batch in batches:
                    response = httpx_client.request(
                        'POST',
                        f'https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache',
                        headers=headers,
                        json=batch,
                        timeout=5,
                    )
                    if response.status_code != 200:
                        current_app.logger.warning(
                            'CDN purge refused: %s %s', response.status_code,
                            response.text[:200])


class Topic(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    machine_name = db.Column(db.String(50), index=True)
    name = db.Column(db.String(50))
    num_communities = db.Column(db.Integer, default=0)
    parent_id = db.Column(db.Integer)
    show_posts_in_children = db.Column(db.Boolean, default=False)
    countries = db.Column(MutableList.as_mutable(ARRAY(db.String(15))))
    communities = db.relationship('Community', lazy='dynamic', backref='topic', cascade="all, delete-orphan")

    def path(self):
        return_value = [self.machine_name]
        # `seen` ends the walk when topics name each other in a cycle: the form refuses new ones, but a database can
        # already hold one.
        seen = {self.id}
        parent_id = self.parent_id
        while parent_id is not None and parent_id not in seen:
            seen.add(parent_id)
            parent_topic = db.session.get(Topic, parent_id)
            if parent_topic is None:
                break
            return_value.append(parent_topic.machine_name)
            parent_id = parent_topic.parent_id
        return_value = list(reversed(return_value))
        return '/'.join(return_value)

    def notify_new_posts(self, user_id: int) -> bool:
        existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == self.id,
                                                                      NotificationSubscription.user_id == user_id,
                                                                      NotificationSubscription.type == NOTIF_TOPIC).first()
        return existing_notification is not None


class Community(db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    icon_id = db.Column(db.Integer, db.ForeignKey('file.id'))
    image_id = db.Column(db.Integer, db.ForeignKey('file.id'))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    name = db.Column(db.String(256), index=True)
    title = db.Column(db.String(256))
    kind = db.Column(db.String(20), nullable=False, server_default='discussion')  # COMMUNITY_KIND_*
    podcast_category = db.Column(db.String(64))  # APPLE_PODCAST_CATEGORIES
    description = db.Column(db.Text)  # markdown
    description_html = db.Column(db.Text)  # html equivalent of above markdown
    theme = db.Column(db.String(20), default='')
    rules = db.Column(db.Text)  # this is unused but do not remove, it breaks everything
    content_warning = db.Column(db.Text)  # "Are you sure you want to view this community?"
    subscriptions_count = db.Column(db.Integer, default=0)  # Local subscribers
    total_subscriptions_count = db.Column(db.Integer, default=0)  # Local AND remote
    post_count = db.Column(db.Integer, default=0)
    post_reply_count = db.Column(db.Integer, default=0)
    nsfw = db.Column(db.Boolean, default=False)
    nsfl = db.Column(db.Boolean, default=False)
    ai_generated = db.Column(db.Boolean, default=False, index=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id'))  # NULL for remote rows
    low_quality = db.Column(db.Boolean, default=False)  # upvotes earned in low quality communities don't improve reputation
    created_at = db.Column(db.DateTime, default=utcnow)
    last_active = db.Column(db.DateTime, default=utcnow)
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    content_retention = db.Column(db.Integer, default=-1)
    topic_id = db.Column(db.Integer, db.ForeignKey('topic.id'), index=True)
    default_layout = db.Column(db.String(15))
    default_sort = db.Column(db.String(25))  # the modern page's sort when the URL names none
    default_mode = db.Column(db.String(12))  # community, microblog or tube
    appearance = db.Column(JSONB)  # its shape: app/community_look.py
    default_post_type = db.Column(db.String(15))
    posting_warning = db.Column(db.String(512))
    posting_warning_override = db.Column(db.String(512))
    downvote_accept_mode = db.Column(db.Integer, default=0)  # -1 = None, 0 = All, 2 = Community members, 4 = This instance, 6 = Trusted instances
    rss_url = db.Column(db.String(2048))
    can_be_archived = db.Column(db.Boolean, default=True, index=True)
    always_translate = db.Column(db.Boolean)
    post_url_type = db.Column(db.String(15))
    question_answer = db.Column(db.Boolean, default=False)     # if this is a stackoverflow-style question and answer community
    first_federated_at = db.Column(db.DateTime, index=True, default=utcnow)
    default_hashtag = db.Column(db.String(75), default='')

    ap_id = db.Column(db.String(255), index=True)
    ap_profile_id = db.Column(db.String(255), index=True, unique=True)
    ap_followers_url = db.Column(db.String(255))
    ap_preferred_username = db.Column(db.String(255))
    ap_discoverable = db.Column(db.Boolean, default=False)
    ap_public_url = db.Column(db.String(255))
    ap_fetched_at = db.Column(db.DateTime)
    ap_deleted_at = db.Column(db.DateTime)
    ap_inbox_url = db.Column(db.String(255))
    ap_outbox_url = db.Column(db.String(255))
    ap_featured_url = db.Column(db.String(255))
    ap_moderators_url = db.Column(db.String(255))
    ap_domain = db.Column(db.String(255))

    banned = db.Column(db.Boolean, default=False)
    restricted_to_mods = db.Column(db.Boolean, default=False)
    local_only = db.Column(db.Boolean, default=False)  # only users on this instance can post. no federation.
    private = db.Column(db.Boolean, default=False)     # only members can view. no federation.
    encrypted = db.Column(db.Boolean, default=False)
    invitations = db.Column(db.Integer, default=0)     # 0 = anyone can join, 1 = apply to join, 2 = must be invited by a member, 3 = must be invited by a mod, 4 = must be invited by owner
    new_mods_wanted = db.Column(db.Boolean, default=False)
    searchable = db.Column(db.Boolean, default=True)
    private_mods = db.Column(db.Boolean, default=False)
    un_moderated = db.Column(db.Boolean, default=False)

    active_daily = db.Column(db.Integer, default=0)
    active_weekly = db.Column(db.Integer, default=0)
    active_monthly = db.Column(db.Integer, default=0)
    active_6monthly = db.Column(db.Integer, default=0)

    # Which feeds posts from this community show up in
    show_popular = db.Column(db.Boolean, default=True)
    show_all = db.Column(db.Boolean, default=True)

    ignore_remote_language = db.Column(db.Boolean, default=False)
    ignore_remote_gen_ai = db.Column(db.Boolean, default=False)

    search_vector = db.Column(TSVectorType('name', 'title', 'description', 'rules', auto_index=False))

    posts = db.relationship('Post', lazy='dynamic', cascade="all, delete-orphan")
    replies = db.relationship('PostReply', lazy='dynamic', cascade="all, delete-orphan")
    wiki_pages = db.relationship('CommunityWikiPage', lazy='dynamic', backref='community', cascade="all, delete-orphan")
    icon = db.relationship('File', lazy='joined', foreign_keys=[icon_id], single_parent=True, backref='community',
                           cascade="all, delete-orphan")
    image = db.relationship('File', foreign_keys=[image_id], single_parent=True, cascade="all, delete-orphan")
    languages = db.relationship('Language', lazy='dynamic', secondary=community_language,
                                backref=db.backref('communities', lazy='dynamic'))
    flair = db.relationship('CommunityFlair', backref=db.backref('community'), cascade="all, delete-orphan")
    rss_feeds = db.relationship('RssFeed', backref=db.backref('community'), cascade="all, delete-orphan")
    modlog = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.community_id", back_populates='community')

    __table_args__ = (
        db.Index(
            'idx_community_fts',
            'search_vector',
            postgresql_using='gin'
        ),
        # a local community name is unique per hosted domain, ignoring case; remote rows are not held to it
        db.Index(
            'ix_community_domain_lower_name',
            'site_domain_id',
            db.text('lower(name)'),
            unique=True,
            postgresql_where=db.text('ap_id IS NULL')
        ),
    )

    def home_domain(self):
        """The hosted domain this community belongs to (the primary domain when it has none)."""
        return storefront.domain_by_id(self.site_domain_id)

    def language_ids(self):
        return [language.id for language in self.languages.all()]

    def language_names(self):
        return [language.name for language in self.languages.filter(Language.code != 'und').all()]

    def icon_image(self, size='default') -> str:
        if self.icon_id is not None:
            if size == 'default':
                if self.icon.file_path is not None:
                    return served_path(self.icon.file_path)
                if self.icon.source_url is not None:
                    return served_path(self.icon.source_url)
            elif size == 'tiny':
                if self.icon.thumbnail_path is not None:
                    return served_path(self.icon.thumbnail_path)
                if self.icon.source_url is not None:
                    return served_path(self.icon.source_url)
        return '/static/images/1px.gif'

    @cache.memoize(timeout=500)
    def header_image(self) -> str:
        if self.image_id is not None:
            if self.image.file_path is not None:
                return served_path(self.image.file_path)
            if self.image.source_url is not None:
                return served_path(self.image.source_url)
        return ''

    def display_name(self) -> str:
        if self.ap_id is None:
            return self.title
        if has_request_context() and g.get('_plain_hide_domains'):  # app.plain_names.HIDE_DOMAINS_FLAG
            return self.title
        return f"{self.title}@{self.ap_domain}"

    def link(self) -> str:
        return storefront.path_name(self.name, self.site_domain_id) if self.ap_id is None else self.ap_id.lower()

    def stored_link(self) -> str:
        """`link()` for stored data (a notification's or report's targets): the same on any storefront and outside
        a request, a local community's name bare on the primary domain and `name@domain` on another."""
        return storefront.stored_path_name(self.name, self.site_domain_id) if self.ap_id is None else self.ap_id.lower()

    def lemmy_link(self) -> str:
        if self.ap_id is None:
            return f"!{self.name}@{storefront.link_host(self.home_domain())}"
        else:
            return f"!{self.ap_id.lower()}"

    @cache.memoize(timeout=300, make_name=shaped_memo_name)  # CommunityMember rows, each with its User
    def moderators(self):
        return CommunityMember.query.filter((CommunityMember.community_id == self.id) &
                                            (or_(
                                                CommunityMember.is_owner,
                                                CommunityMember.is_moderator
                                            ))
                                            ).filter(CommunityMember.is_banned == False).all()

    def is_member(self, user):
        if user.is_anonymous:
            return False
        return CommunityMember.query.filter(CommunityMember.user_id == user.id,
                                            CommunityMember.community_id == self.id,
                                            CommunityMember.is_banned == False).all()

    def is_moderator(self, user=None):
        if user is None:
            return any(moderator.user_id == current_user.get_id() for moderator in self.moderators())
        else:
            return any(moderator.user_id == user.id for moderator in self.moderators())

    def is_owner(self, user=None):
        if user is None:
            return any(moderator.user_id == current_user.get_id() and moderator.is_owner for moderator in
                       self.moderators())
        else:
            return any(moderator.user_id == user.id and moderator.is_owner for moderator in self.moderators())

    def can_invite(self, user=None):
        if user is None and current_user.is_anonymous:
            return False
        else:
            u = current_user if user is None else user
            if self.invitations == INVITE_MEMBERS_ONLY and not self.is_member(u):
                return False
            elif self.invitations == INVITE_MODS_ONLY and not self.is_moderator(u):
                return False
            elif self.invitations == INVITE_OWNER_ONLY and not self.is_owner(u):
                return False
            return True

    def num_owners(self):
        result = 0
        for moderator in self.moderators():
            if moderator.is_owner:
                result += 1
        return result

    def is_instance_admin(self, user):
        if self.instance_id:
            instance_role = InstanceRole.query.filter(InstanceRole.instance_id == self.instance_id,
                                                      InstanceRole.user_id == user.id,
                                                      InstanceRole.role == 'admin').first()
            return instance_role is not None
        else:
            return False

    # A local community with no stored URL is named on its home domain. home_domain, not owner_base: is_local reads
    # profile_id, so asking whether the community is local here would never return.
    def profile_id(self):
        retval = self.ap_profile_id if self.ap_profile_id else \
            f"{storefront.domain_base_url(self.home_domain())}/c/{self.name}"
        return retval.lower()

    def public_url(self):
        return _linkable(self.ap_public_url, self.ap_id, 'c') or \
            f"{storefront.domain_base_url(self.home_domain())}/c/{self.name}"

    def is_local(self):
        return self.ap_id is None or is_local_url(self.profile_id())

    def is_gone(self) -> bool:
        """A remote Group whose home server deleted it, as verified there (delete_remote_group). It stays readable and
        searchable, but nothing is posted, replied, voted, joined or delivered there. There is no undelete."""
        return self.ap_deleted_at is not None

    def local_url(self):
        if self.is_local():
            return self.ap_profile_id
        else:
            return f"{current_app.config['SERVER_URL']}/c/{self.ap_id}"

    def count_subscriber(self, user, change: int):
        """Add `change` to the subscriber counts for `user`: 1 when the caller has just made their membership row, and
        minus the number of rows its delete removed, so 0 changes nothing. Call it before the commit. Someone with an
        account here counts in subscriptions_count. A local community's total counts everyone, starting from the local
        count while it is 0, as humanize_subscribers reads it; a remote one's comes from its own server. A bot is
        never counted, as in recount_subscribers."""
        if change == 0 or user.bot:
            return
        if self.is_local():
            total = self.total_subscriptions_count or self.subscriptions_count or 0
            self.total_subscriptions_count = max(total + change, 0)
        if user.ap_id is None:
            self.subscriptions_count = max((self.subscriptions_count or 0) + change, 0)

    def humanize_subscribers(self, total=True, **kwargs):
        """Return an abbreviated, human readable number of followers (e.g. 1.2k instead of 1215)"""

        if "value" in kwargs:
            subscribers = kwargs.get("value")
        else:
            if total:
                subscribers = self.total_subscriptions_count if self.total_subscriptions_count else self.subscriptions_count
            else:
                subscribers = self.subscriptions_count

        return humanize_number(subscribers)

    def has_poster(self, user) -> bool:
        post_reply_count = 0
        post_count = db.session.execute(text('SELECT count(*) as c FROM "post" WHERE community_id = :community_id AND user_id = :user_id'),
                                        {'community_id': self.id, 'user_id': user.id}).scalar_one_or_none()
        if not post_count:
            post_reply_count = db.session.execute(text('SELECT count(*) as c FROM "post_reply" WHERE community_id = :community_id AND user_id = :user_id'),
                                                  {'community_id': self.id, 'user_id': user.id}).scalar_one_or_none()
        return post_count or post_reply_count

    def notify_new_posts(self, user_id: int) -> bool:
        existing_notification = db.session.query(NotificationSubscription).\
            filter(NotificationSubscription.entity_id == self.id,
                   NotificationSubscription.user_id == user_id,
                   NotificationSubscription.type == NOTIF_COMMUNITY).first()
        return existing_notification is not None

    # ids of all the users who want to be notified when there is a post in this community
    def notification_subscribers(self):
        return list(db.session.execute(
            text('SELECT user_id FROM "notification_subscription" WHERE entity_id = :community_id AND type = :type '),
            {'community_id': self.id, 'type': NOTIF_COMMUNITY}).scalars())


    def following_instances(self, include_dormant=False, mod_hosts_only=False) -> List[Instance]:
        # The membership-derived instance ids are cached; dormant/gone_forever are checked fresh on every call
        instance_ids = _community_following_instance_ids(self.id, mod_hosts_only)
        if not instance_ids:
            return []
        instances = db.session.query(Instance).filter(Instance.id.in_(instance_ids), Instance.gone_forever == False)
        if not include_dormant:
            instances = instances.filter(Instance.dormant == False)
        # asked again on the fresh ids: a domain hosted since the ids were cached is local too
        instances = instances.filter(Instance.id.not_in(storefront.hosted_instance_ids()))
        return instances.all()

    def invalidate_following_instances(self):
        cache.delete_memoized(_community_following_instance_ids, self.id, False)
        cache.delete_memoized(_community_following_instance_ids, self.id, True)


    def has_followers_from_domain(self, domain: str) -> bool:
        instances = db.session.query(Instance).join(User, User.instance_id == Instance.id).join(CommunityMember,
                                                                                    CommunityMember.user_id == User.id)
        instances = instances.filter(CommunityMember.community_id == self.id, CommunityMember.is_banned == False)
        for instance in instances:
            if instance.domain == domain:
                return True
        return False

    def loop_videos(self) -> bool:
        return 'gifs' in self.name

    def scale_by(self) -> int:
        """The boost this community's posts get in `ranking_scaled`: 0 to 4, bigger for a smaller community, so a large
        one does not drown the feed.

        At one subscriber or none it returns the largest boost without the cached query."""
        if self.subscriptions_count <= 1:
            return 4
        largest_community = _large_community_subscribers()
        if largest_community is None or largest_community == 0:
            return 0
        influence = self.subscriptions_count / int(largest_community)
        if influence < 0.05:
            return 4
        if influence < 0.25:
            return 3
        elif influence < 0.60:
            return 2
        elif influence < 1.0:
            return 1
        else:
            return 0

    def flair_tag_id(self, flair, base_if_remote: str) -> str:
        """The `lemmy:CommunityTag` id of one of this community's flairs: on the community's own domain when it is
        ours, else on `base_if_remote`, the domain of whoever names our copy of it."""
        if self.is_local():
            return f'{storefront.domain_base_url(self.home_domain())}/c/{self.name}/tag/{flair.id}'
        return f'{base_if_remote}/c/{self.link()}/tag/{flair.id}'

    def flair_for_ap(self, version=1):
        result = []

        if version == 1:
            default_base = storefront.domain_base_url(storefront.primary_domain())  # a remote community has no home domain here
            for flair in self.flair:
                result.append({'type': 'lemmy:CommunityTag',
                            'id': self.flair_tag_id(flair, default_base),
                            'display_name': flair.flair,
                            'text_color': flair.text_color,
                            'background_color': flair.background_color,
                            'blur_images': flair.blur_images
                            })
        elif version == 2:
            for flair in self.flair:
                result.append({
                    "type": "CommunityPostTag",
                    "id": flair.get_ap_id(),
                    "preferredUsername": flair.flair,
                    "textColor": flair.text_color,
                    "backgroundColor": flair.background_color,
                    "blurImages": flair.blur_images,
                })

        return result

    def delete_dependencies(self):
        # its token set, history and uploads: the owner columns name no foreign key
        db.session.query(TokenSet).filter_by(owner_kind='community', owner_id=self.id).delete()
        for asset in db.session.query(TokenAsset).filter_by(owner_kind='community', owner_id=self.id):
            db.session.delete(asset)  # its file goes once this commits (app.tokens.assets, a delete event)
        cache_urls = []
        for rss_feed in self.rss_feeds:
            rss_feed.delete_dependencies()
            db.session.delete(rss_feed)
            db.session.commit()
        for post in db.session.query(Post).filter_by(community_id=self.id):
            try:
                with app_pkg.redis_client.lock(f"lock:post:{post.id}", timeout=30, blocking_timeout=30):
                    post.delete_dependencies(cache_urls=cache_urls)
                    db.session.delete(post)
                    db.session.commit()
            except LockNotOwnedError:
                pass
        if cache_urls:
            flush_cdn_cache(cache_urls)
        for feed in db.session.query(Feed).join(FeedItem, FeedItem.feed_id == Feed.id).filter(
                FeedItem.community_id == self.id).order_by(Feed.id):
            feed.num_communities = max((feed.num_communities or 0) - 1, 0)
        db.session.query(FeedItem).filter(FeedItem.community_id == self.id).delete()
        db.session.query(CommunityBan).filter(CommunityBan.community_id == self.id).delete()
        db.session.query(CommunityBlock).filter(CommunityBlock.community_id == self.id).delete()
        db.session.query(CommunityFlairBlock).filter(CommunityFlairBlock.community_id == self.id).delete()
        db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id == self.id).delete()
        db.session.query(CommunityMember).filter(CommunityMember.community_id == self.id).delete()
        db.session.query(CommunityFavorite).filter(CommunityFavorite.community_id == self.id).delete()
        db.session.query(Report).filter(Report.suspect_community_id == self.id).delete()
        db.session.query(UserFlair).filter(UserFlair.community_id == self.id).delete()
        # the entries outlive the community, and with it who may read them: a private one's stay with the staff
        db.session.query(ModLog).filter(ModLog.community_id == self.id).update(
            {ModLog.community_id: None} | ({ModLog.public: False} if self.private else {}))
        db.session.query(ActivityBatch).filter(ActivityBatch.community_id == self.id).delete()
        db.session.query(CommunityThemeAllowed).filter(CommunityThemeAllowed.community_id == self.id).delete()
        db.session.commit()


@cache.memoize(timeout=30)
def _holds_built_in_role(user_id: int, version: int) -> bool:
    """`version` only keys the cache (app/permission_cache.py), so a grant or revoke is seen at once."""
    return db.session.execute(
        select(role_grant.c.id).join(Role, Role.id == role_grant.c.role_id)
        .where(role_grant.c.user_id == user_id, Role.built_in.is_(True),
               unexpired_grant()).limit(1)).first() is not None


class RoleGrant(db.Model):
    """A user holds a role, until `expires_at` if it is set. Which domains that reaches is the role's own permissions'
    to say (RolePermission). Only Admin makes or revokes grants."""
    __tablename__ = 'role_grant'
    __table_args__ = (
        Index('uq_role_grant_user_role', 'user_id', 'role_id', unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_role_grant_user_id', ondelete='CASCADE'),
                        nullable=False, index=True)
    role_id = db.Column(db.Integer, db.ForeignKey('role.id', name='fk_role_grant_role_id', ondelete='RESTRICT'),
                        nullable=False, index=True)
    granted_by = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_role_grant_granted_by', ondelete='SET NULL'))
    granted_at = db.Column(db.DateTime, nullable=False, default=utcnow, server_default=text("timezone('utc', now())"))
    expires_at = db.Column(db.DateTime)
    # Held through a subscription tier: app.tier_roles grants it and ends it, never an admin.
    via_tier = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())


role_grant = RoleGrant.__table__


def unexpired_grant(table=role_grant):
    """A grant with no expiry, or one still ahead. Dates are stored as naive UTC, as utcnow() writes them."""
    return or_(table.c.expires_at.is_(None), table.c.expires_at > func.timezone('utc', func.now()))

# table to hold users' read post ids
read_posts = db.Table('read_posts',
                      db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True, nullable=False),
                      db.Column('read_post_id', db.Integer, db.ForeignKey('post.id'), primary_key=True, nullable=False),
                      db.Column('interacted_at', db.DateTime, index=True, default=utcnow),
                      db.Index('ix_read_posts_user_post', 'user_id', 'read_post_id')
                      )


class StoryView(db.Model):
    """A story (a microblog post with a picture, of the last day) its viewer has seen, which greys it out for them
    alone. Written only by Pixelfed's app's stories `seen`. Rows older than two days are pruned as new ones are written.
    """
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class StoryExpiry(db.Model):
    """A story its author expired early: no longer in any carousel, still a post. Pruned as StoryView."""
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)


# table to hold users' hidden post ids
hidden_posts = db.Table('hidden_posts',
                      db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True, nullable=False),
                      db.Column('hidden_post_id', db.Integer, db.ForeignKey('post.id'), primary_key=True, nullable=False),
                      db.Column('interacted_at', db.DateTime, index=True, default=utcnow),
                      db.Index('ix_hidden_posts_user_post', 'user_id', 'hidden_post_id')
                      )


class Passkey(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    passkey_id = db.Column(db.String(256))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    public_key = db.Column(db.LargeBinary)  # Store the raw binary public key
    created = db.Column(db.DateTime, default=utcnow)
    used = db.Column(db.DateTime, default=utcnow)
    device = db.Column(db.String(50))
    counter = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f"<Passkey {self.id} {self.device}>"


@cache_function
def dummy_password_hash() -> str:
    """A hash of a random password nobody knows, made on first use. A login for an account that does not exist or
    has no password is checked against it, so its time does not tell which names have accounts."""
    return generate_password_hash(secrets.token_urlsafe(32))


def verify_password_hash(password_hash, password) -> tuple[bool, bool]:
    """(whether `password` matches `password_hash`, whether that was against a legacy bcrypt hash). No side effects.

    Total: a malformed stored hash is a non-match, never an exception. An onion login refused in hidden backoff
    runs this too and ignores the answer, so that a refusal costs what a wrong password costs.
    """
    if not password_hash:
        # An account with no password (OAuth or LDAP only) must take as long as a wrong password, or the time tells
        # which names are such accounts.
        verify_password_hash(dummy_password_hash(), password)
        return False, False
    if isinstance(password, str):
        password = password.strip()  # as set_password stores it
    try:
        return check_password_hash(password_hash, password), False
    except ValueError:
        # Caused when invalid hash method used, check bcrypt as a fallback
        pass
    except Exception:
        return False, False

    try:
        return bool(app_bcrypt.check_password_hash(password_hash, password)), True
    except Exception:
        # usable by neither werkzeug nor bcrypt: a failed login, not an error
        return False, False


class User(UserMixin, db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    user_name = db.Column(db.String(255), index=True)
    alt_user_name = db.Column(db.String(255), index=True)
    title = db.Column(db.String(256))
    email = db.Column(db.String(255), index=True)
    password_hash = db.Column(db.String(165))
    # NOT NULL: guards read `not user.verified`
    verified = db.Column(db.Boolean, default=False, server_default='false', nullable=False)
    verification_token = db.Column(db.String(16), index=True)
    banned = db.Column(db.Boolean, default=False, index=True)
    banned_until = db.Column(db.DateTime)  # null == permanent ban
    ban_posts = db.Column(db.Boolean, default=False)
    ban_comments = db.Column(db.Boolean, default=False)
    ban_votes = db.Column(db.Boolean, default=False)
    deleted = db.Column(db.Boolean, default=False)
    deleted_by = db.Column(db.Integer, index=True)
    about = db.Column(db.Text)  # markdown
    about_html = db.Column(db.Text)  # html
    keywords = db.Column(db.String(256))
    matrix_user_id = db.Column(db.String(256))
    hide_nsfw = db.Column(db.Integer, default=1)
    hide_nsfl = db.Column(db.Integer, default=1)
    hide_gen_ai = db.Column(db.Integer, default=2)      # 0 = show, 1 = hide, 2 = label, 3 = semi-transparent
    created = db.Column(db.DateTime, default=utcnow)
    last_seen = db.Column(db.DateTime, default=utcnow, index=True)
    avatar_id = db.Column(db.Integer, db.ForeignKey('file.id'), index=True)
    cover_id = db.Column(db.Integer, db.ForeignKey('file.id'), index=True)
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    newsletter = db.Column(db.Boolean, default=True)
    email_unread = db.Column(db.Boolean, default=True)  # True if they want to receive 'unread notifications' emails
    email_unread_sent = db.Column(db.Boolean)  # True after a 'unread notifications' email has been sent. None for remote users
    receive_message_mode = db.Column(db.String(20), default='Closed')  # possible values: Open, TrustedOnly, Closed. Seem used, see user.accept_private_messages
    bounces = db.Column(db.SmallInteger, default=0)
    timezone = db.Column(db.String(30))
    reputation = db.Column(db.Float, default=0.0)
    attitude = db.Column(db.Float, default=None)  # (upvotes cast - downvotes cast) / (upvotes + downvotes). A number between 1 and -1 is the ratio between up and down votes they cast
    post_count = db.Column(db.Integer, default=0)
    post_reply_count = db.Column(db.Integer, default=0)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id'))  # NULL for remote rows
    # an ATProto account's !no-unauthenticated label
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    stripe_customer_id = db.Column(db.String(50))
    stripe_subscription_id = db.Column(db.String(50))
    donor_until = db.Column(db.DateTime)  # kept by app/payments/core.py; DONOR_WHILE_SUBSCRIBED while subscribed
    registration_pending_since = db.Column(db.DateTime)  # a paid domain's signup that hasn't paid: can't log in
    access_lapsed_at = db.Column(db.DateTime)  # when what paid for a paid domain ran out; grace counts from here
    searchable = db.Column(db.Boolean, default=True)        # whether their profile is visible in profile list
    indexable = db.Column(db.Boolean, default=True)         # whether posts appear in search results
    # robots.txt allows search engines this profile
    profile_in_search = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    bot = db.Column(db.Boolean, default=False, index=True)
    bot_override = db.Column(db.Boolean, default=False, index=True)
    reposter = db.Column(db.Boolean, default=False, index=True)
    reposter_override = db.Column(db.Boolean, default=False, index=True)
    suppress_crossposts = db.Column(db.Boolean, default=False, index=True)
    vote_privately = db.Column(db.Boolean, default=False)
    can_send_pm = db.Column(db.Boolean, default=True)
    finished_onboarding = db.Column(db.Boolean, default=False)
    ignore_bots = db.Column(db.Integer, default=0)
    ignore_reposters = db.Column(db.Integer, default=0)
    # NOT NULL: read as `+= 1` everywhere
    unread_notifications = db.Column(db.Integer, default=0, server_default='0', nullable=False)
    ip_address = db.Column(db.String(50))
    ip_address_country = db.Column(db.String(50))
    ip_address_at = db.Column(db.DateTime)  # when ip_address was recorded; cleared a year on (privacy policy)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    reports = db.Column(db.Integer, default=0)  # how many times this user has been reported.
    default_sort = db.Column(db.String(25), default='hot')
    default_comment_sort = db.Column(db.String(10), default='hot')
    default_filter = db.Column(db.String(25), default='subscribed')
    theme = db.Column(db.String(20), default='')
    font = db.Column(db.String(25), default='')
    ui = db.Column(db.String(10), nullable=False, default='', server_default='')  # '' = the domain's default UI
    allow_community_themes = db.Column(db.Boolean, default=True, server_default="1")
    # Single-key shortcuts can be turned off: WCAG 2.1.4, speech input types letters.
    keyboard_shortcuts = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    timeline_seen_at = db.Column(db.DateTime)  # the top of the Following timeline
    home_seen_at = db.Column(db.DateTime)  # the top of the Community home's New list
    # 'standard' or 'calm': no Live, and the home page's side cards start closed
    reading_style = db.Column(db.String(10), nullable=False, default='standard', server_default='standard')
    # its shape: app/profile_style.py, which reads it defensively
    profile_style = db.Column(JSONB)
    profiles_layout = db.Column(db.String(12), nullable=False, default='', server_default='')  # '' = each owner's
    # off hides instance details from the web view (plain community names)
    show_instance_details = db.Column(db.Boolean, default=False, server_default="0")
    # what Mastodon and other microblog software see of this user (app.microblog_feed)
    microblog_feed = db.Column(db.String(16), nullable=False, default='microblog', server_default='microblog')
    # a new microblog post is local_only unless the author says otherwise
    microblogs_private = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # What other people see on this user's profile (app.profile_privacy): microblog posts always, community posts and
    # comments only when opted in, and their followers as a list, a count or not at all.
    profile_community_posts = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    profile_comments = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    profile_followers = db.Column(db.String(8), nullable=False, default='list', server_default='list')
    # NULL for the domain's order (app/sidebar.py)
    home_sidebar = db.Column(db.Text)
    community_sidebar = db.Column(db.Text)
    # 'all' or 'subscribed'
    sidebar_live_feed = db.Column(db.String(16), nullable=False, default='all', server_default='all')
    community_keyword_filter = db.Column(db.String(150))
    referrer = db.Column(db.String(256))
    # NULL until the user generates one; regenerating replaces both (app/referral.py)
    referral_nonce = db.Column(db.String(64))
    referral_code = db.Column(db.String(36), unique=True, index=True)
    # The tier a pending account chose at /register, which logging in again goes back to paying for.
    pending_offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL', name='fk_user_pending_offer'))
    # A discount code typed at /register, which its checkout applies. use_alter: promo_code.owner_id names user, so the
    # two tables' keys form a cycle SQLAlchemy can't sort otherwise.
    pending_promo_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='SET NULL', name='fk_user_pending_promo_code',
                                                                use_alter=True))
    markdown_editor = db.Column(db.Boolean, default=True)
    interface_language = db.Column(db.String(10))  # a locale that the translation system understands e.g. 'en' or 'en-us'. If empty, use browser default
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'))  # the default choice in the language dropdown when composing posts & comments. NOT UI language
    read_language_ids = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))
    # The actor URLs of this account's other accounts (ActivityPub `alsoKnownAs`). A local user lists an old account
    # here before moving from it, as Mastodon requires of a Move's target.
    also_known_as = db.Column(MutableList.as_mutable(ARRAY(db.String(512))))
    reply_collapse_threshold = db.Column(db.Integer, default=-10)
    reply_hide_threshold = db.Column(db.Integer, default=-20)
    feed_auto_follow = db.Column(db.Boolean, default=True)  # does the user want to auto-follow feed communities
    feed_auto_leave = db.Column(db.Boolean, default=False)
    accept_private_messages = db.Column(db.Integer, default=3)  # None or 0 = do not accept, 1 = This instance, 2 = Trusted instances, 3 = All instances
    google_oauth_id = db.Column(db.String(64), unique=True, index=True)
    hide_low_quality = db.Column(db.Boolean, default=False)
    show_subscribed_communities = db.Column(db.Boolean, default=False)
    additional_css = db.Column(db.Text)
    mastodon_oauth_id = db.Column(db.String(64), unique=True, index=True)
    discord_oauth_id = db.Column(db.String(64), unique=True, index=True)
    password_updated_at = db.Column(db.DateTime, default=utcnow)
    code_style = db.Column(db.String(25), default='fruity')
    admin_note = db.Column(db.Text)
    page_length = db.Column(db.Integer)
    num_following = db.Column(db.Integer, default=0)    # number of users being followed, not number of communities
    num_followers = db.Column(db.Integer, default=0)    # number of users that follow this user
    rss_token = db.Column(db.String(20), index=True)
    # An admin's states short of a ban (Mastodon's admin actions; app.shared.account_state): no sign-in of any kind
    # while `login_disabled`, and every post they make or send marked sensitive while `sensitized`.
    login_disabled = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    sensitized = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # `email` in the one normal form (app.email_address), kept by `_email_normal_forms` on every change, which every
    # check of an address against a block reads (user_email_refused, app.shared.sign_up_blocks).
    email_normal_domain = db.Column('email_domain', db.String(255), index=True)  # (email_domain() is the raw one)
    email_canonical_hash = db.Column(db.String(64), index=True)

    avatar = db.relationship('File', lazy='joined', foreign_keys=[avatar_id], single_parent=True, cascade="all, delete-orphan")
    cover = db.relationship('File', lazy='joined', foreign_keys=[cover_id], single_parent=True, cascade="all, delete-orphan")
    instance = db.relationship('Instance', lazy='joined', foreign_keys=[instance_id])
    conversations = db.relationship('Conversation', lazy='dynamic', secondary=conversation_member,
                                    backref=db.backref('members', lazy='joined'))
    user_notes = db.relationship('UserNote', lazy='dynamic', foreign_keys="UserNote.target_id")

    ap_id = db.Column(db.String(255), index=True)  # e.g. username@server
    ap_profile_id = db.Column(db.String(255), index=True, unique=True)  # e.g. https://server/u/username
    ap_public_url = db.Column(db.String(255))  # e.g. https://server/u/UserName
    ap_fetched_at = db.Column(db.DateTime)
    ap_followers_url = db.Column(db.String(255))
    ap_preferred_username = db.Column(db.String(255))
    ap_manually_approves_followers = db.Column(db.Boolean, default=False)
    ap_deleted_at = db.Column(db.DateTime)
    ap_inbox_url = db.Column(db.String(255))  # where activities are delivered: the shared inbox if any
    ap_own_inbox_url = db.Column(db.String(255))  # the actor's own `inbox`, where a Follow is answered
    ap_domain = db.Column(db.String(255))

    search_vector = db.Column(TSVectorType('user_name', 'about', 'keywords', auto_index=False))
    activity = db.relationship('ActivityLog', backref='account', lazy='dynamic', cascade="all, delete-orphan")
    posts = db.relationship('Post', lazy='dynamic', cascade="all, delete-orphan", foreign_keys='Post.user_id')
    post_replies = db.relationship('PostReply', lazy='dynamic', cascade="all, delete-orphan")
    extra_fields = db.relationship('UserExtraField', lazy='dynamic', cascade="all, delete-orphan",
                                   order_by='(UserExtraField.position, UserExtraField.id)')
    # The roles held instance-wide and not expired. A domain-scoped grant is not here: it is checked against the object
    # acted on. Appending adds an instance-wide grant.
    roles = db.relationship('Role', secondary=role_grant, lazy='dynamic',
                            primaryjoin=lambda: and_(User.id == role_grant.c.user_id, unexpired_grant()),
                            secondaryjoin=lambda: Role.id == role_grant.c.role_id)
    passkeys = db.relationship('Passkey', lazy='dynamic', cascade="all, delete-orphan")
    totp_secrets = db.relationship('UserTotpSecret', lazy='dynamic', cascade="all, delete-orphan")
    trusted_devices = db.relationship('UserTrustedDevice', lazy='dynamic', cascade="all, delete-orphan")
    modlog_target = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.target_user_id", back_populates='target_user', cascade="all, delete-orphan")
    modlog_actor = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.user_id", back_populates='author', cascade="all, delete-orphan")

    hide_read_posts = db.Column(db.Boolean, default=False)
    # followed hashtags in the web home
    home_followed_tags = db.Column(db.Boolean, default=False, server_default=db.text('false'), nullable=False)
    # db relationship tracked by the "read_posts" table
    # this is the User side, so its referencing the Post side
    # read_by is the corresponding Post object variable
    read_post = db.relationship('Post', secondary=read_posts, back_populates='read_by', lazy='dynamic')
    hidden_post = db.relationship('Post', secondary=hidden_posts, back_populates='hidden_by', lazy='dynamic')

    __table_args__ = (
        db.Index(
            'idx_user_user_name_lower',
            db.text('lower(user_name)')
        ),
        # Counts of active local users (nodeinfo, site stats). postgresql_where must match the where part of those queries exactly.
        db.Index(
            'idx_user_local_active_last_seen',
            'last_seen',
            postgresql_where=db.text('ap_id is null AND verified is true AND banned is false AND deleted is false')
        ),
        db.Index(
            'idx_user_email_lower',
            db.text('lower(email)')
        ),
        # a local user name is unique per hosted domain, ignoring case; remote rows are not held to it
        db.Index(
            'ix_user_domain_lower_name',
            'site_domain_id',
            db.text('lower(user_name)'),
            unique=True,
            postgresql_where=db.text('ap_id IS NULL')
        ),
        db.Index(
            'idx_user_ap_profile_id_lower',
            db.text('lower(ap_profile_id)')
        ),
    )

    def __repr__(self):
        return '<User {}_{}>'.format(self.user_name, self.id)

    def set_password(self, password, revoke_sessions=True):
        """Change the password, and by default stamp password_updated_at.

        authorise_api_user() refuses a bearer token issued before the stamp, and nothing else signs API clients out when
        a password changes. So revoke_sessions=False is only for check_password(), which re-saves the hash of a password
        the user has just proved they know.

        Edge whitespace is stripped here and in check_password, so a password means the same whichever form or API
        submits it."""
        self.password_hash = generate_password_hash(password.strip())
        if revoke_sessions:
            self.password_updated_at = utcnow()

    def check_password(self, password, refuse=False):
        """Whether `password` is this account's; a malformed stored hash is False, never an exception. A match against
        a legacy bcrypt hash re-saves it with the current method.

        `refuse`: verify all the same, then answer False and save nothing, for an onion login whose account is in
        hidden backoff (app.onion_guard.OnionLoginGate)."""
        matched, legacy = verify_password_hash(self.password_hash, password)
        if refuse:
            return False

        # the hash changes, not the password
        if matched and legacy:
            self.set_password(password, revoke_sessions=False)
            db.session.commit()

        return matched

    def get_id(self):
        if self.is_authenticated:
            return self.id
        else:
            return 0

    @classmethod
    def get_by_email(cls, email):
        return User.query.filter(User.email == email.strip()).first()

    def display_name(self):
        if self.deleted is False:
            if self.title:
                # Sanitize some special unicode formatting characters
                # ref: https://krvtz.net/posts/input-validation-of-free-form-unicode-text-in-python.html
                title = self.title.strip()
                clean_title = "".join(c for c in title if unicodedata.category(c) != "Cf")
                return clean_title
            else:
                return self.user_name.strip()
        else:
            return '[deleted]'

    def avatar_thumbnail(self) -> str:
        if self.avatar_id is not None:
            if self.avatar.thumbnail_path is not None:
                return served_path(self.avatar.thumbnail_path)
            else:
                return self.avatar_image()
        return ''

    def avatar_image(self) -> str:
        if self.avatar_id is not None:
            if self.avatar.file_path is not None:
                return served_path(self.avatar.file_path)
            if self.avatar.source_url is not None:
                return served_path(self.avatar.source_url)
        return ''

    @cache.memoize(timeout=500)
    def cover_image(self) -> str:
        if self.cover_id is not None:
            if self.cover.thumbnail_path is not None:
                return served_path(self.cover.thumbnail_path)
            if self.cover.source_url is not None:
                return served_path(self.cover.source_url)
        return ''

    def community_theme_allowed(self,community_id:int) ->bool:
        return get_community_theme_allowed(community_id,self.id)

    def filesize(self):
        size = 0
        if self.avatar_id:
            size += self.avatar.filesize()
        if self.cover_id:
            size += self.cover.filesize()
        return size

    def community_flair(self, community_id: int):
        user_flair = UserFlair.query.filter(UserFlair.community_id == community_id,
                                            UserFlair.user_id == self.id).first()
        return user_flair.flair.strip() if user_flair else ''

    def num_content(self):
        content = 0
        content += db.session.execute(text('SELECT COUNT(*) as c FROM "post" WHERE user_id = :user_id'),
                                      {'user_id': self.id}).scalar()
        content += db.session.execute(text('SELECT COUNT(*) as c FROM "post_reply" WHERE user_id = :user_id'),
                                      {'user_id': self.id}).scalar()
        return content

    def home_domain(self):
        """The hosted domain this user belongs to (the primary domain when it has none)."""
        return storefront.domain_by_id(self.site_domain_id)

    def is_donor(self) -> bool:
        """Whether the donor label shows on this account now."""
        return self.donor_until is not None and self.donor_until > utcnow()

    def is_local(self):
        return self.ap_id is None or is_local_url(self.ap_profile_id)

    @property
    def is_active(self):
        """flask_login refuses to log in an account that isn't: one that hasn't paid its first fee yet."""
        return self.registration_pending_since is None

    def access_has_lapsed(self) -> bool:
        """Whether this member of a paid domain is past their grace period, so may only renew or leave.

        Never an admin or anyone holding a role, who would lock themselves out of the pages that put it right, nor an
        account made before its domain began charging."""
        if self.access_lapsed_at is None:
            return False
        home = storefront.domain_by_id(self.site_domain_id)
        if not storefront.paid_registration(home) or utcnow() <= self.access_lapsed_at + timedelta(days=home.lapse_grace_days):
            return False
        if home.paid_since is not None and self.created is not None and self.created < home.paid_since:
            return False
        return not (self.is_admin() or holds_any_grant(self.id))

    def waiting_for_approval(self):
        application = UserRegistration.query.filter_by(user_id=self.id, status=0).first()
        return application is not None

    def is_admin(self):
        """User 1, or a holder of the built-in Admin role instance-wide."""
        if self.id == 1:
            return True
        return _holds_built_in_role(self.id, permission_version(self.id))

    def listed_role_names(self) -> list[str]:
        """The ordinary roles this user holds instance-wide that are listed publicly, by name: what their profile shows
        beside Admin."""
        return [role.name for role in self.roles.filter(Role.built_in.is_(False), Role.listed_publicly.is_(True))
                .order_by(Role.name)]

    def is_ban_exempt(self):
        """User 1 is the account that set the instance up. No ban (account, IP or cookie) stops it logging in, and
        nobody may ban it, so an instance can never lock out its founder. Every ban check asks this."""
        return self.id == 1

    def is_instance_admin(self):
        if self.instance_id:
            instance_role = InstanceRole.query.filter(InstanceRole.instance_id == self.instance_id,
                                                      InstanceRole.user_id == self.id,
                                                      InstanceRole.role == 'admin').first()
            return instance_role is not None
        else:
            return False

    def is_rss_bot(self):
        return self.bot and self.user_name == 'feed_bot'

    def trustworthy(self):
        if user_access('exempt from account limits', self.id):
            return True
        if self.created_recently() and self.reputation < 100:
            return False
        return True

    def link(self) -> str:
        if self.is_local():
            return storefront.path_name(self.user_name, self.site_domain_id)
        else:
            return self.ap_id

    def stored_link(self) -> str:
        """`link()` for stored data (a notification's or report's targets): the same on any storefront and outside
        a request, a local account's name bare on the primary domain and `name@domain` on another."""
        return storefront.stored_path_name(self.user_name, self.site_domain_id) if self.ap_id is None else self.ap_id

    def lemmy_link(self) -> str:
        if self.ap_id is None:
            return f"{self.user_name}@{storefront.link_host(self.home_domain())}"
        else:
            return self.ap_id.lower()

    def followers_url(self):
        if self.ap_followers_url:
            return self.ap_followers_url
        else:
            return self.public_url() + '/followers'

    def instance_domain(self):
        if self.ap_domain:
            return self.ap_domain
        if self.is_local():
            return storefront.domain_authority(self.home_domain())
        else:
            return self.instance.domain

    def email_domain(self):
        return (self.email or '').partition('@')[2]  # '' for an account without an address

    def reset_password_fingerprint(self):
        """A short digest of the password hash a reset token is issued against.

        It makes the stateless token single-use: the reset changes the hash, so the digest no longer matches. A digest,
        not the hash, because a JWT is signed but not encrypted."""
        return sha256((self.password_hash or '').encode()).hexdigest()[:16]

    def get_reset_password_token(self, expires_in=600):
        return jwt.encode(
            {'reset_password': self.id, 'pw': self.reset_password_fingerprint(),
             'exp': time() + expires_in},
            current_app.config['SECRET_KEY'],
            algorithm='HS256')

    def another_account_using_email(self, email):
        """Whether an account other than this one has `email`, in any case."""
        return self.other_holder_of(email) is not None

    def other_holder_of(self, email):
        """Another account with this address, in any case, or None; one that is not deleted comes first. Ask before
        giving this account the address."""
        return User.query.filter(func.lower(User.email) == func.lower(email.strip()), User.id != self.id)\
            .order_by(User.deleted, User.id).first()

    def get_change_email_token(self, address, expires_in=24 * 60 * 60):
        """For the link that gives this account `address`, sent to that address (app.auth.util.request_new_address).
        It is good for 24 hours, and spent once the account's address or password changes."""
        return jwt.encode({'change_email': self.id, 'to': address, 'from': self.email,
                           'pw': self.reset_password_fingerprint(), 'exp': time() + expires_in},
                          current_app.config['SECRET_KEY'], algorithm='HS256')

    def address_from_change_token(self, token):
        """The address a link of get_change_email_token gives this account, or None if it is not (or no longer) one."""
        try:
            payload = jwt.decode(token, current_app.config['SECRET_KEY'], algorithms=['HS256'])
        except jwt.InvalidTokenError:
            return None
        if payload.get('change_email') != self.id or payload.get('from') != self.email or \
                payload.get('pw') != self.reset_password_fingerprint():
            return None
        return payload['to']


    def recalculate_attitude(self):
        # Use direct SQL queries to avoid potential ORM-related deadlocks
        # Count post upvotes and downvotes
        post_votes_result = db.session.execute(text("""
            SELECT
                COUNT(CASE WHEN effect > 0 THEN 1 END) AS upvotes,
                COUNT(CASE WHEN effect < 0 THEN 1 END) AS downvotes
            FROM (
                SELECT effect
                FROM post_vote
                WHERE user_id = :user_id
                ORDER BY id DESC
                LIMIT 50
            ) AS recent_votes
        """), {"user_id": self.id}).fetchone()

        upvotes = post_votes_result[0] or 0
        downvotes = post_votes_result[1] or 0

        # Count comment upvotes and downvotes
        comment_votes_result = db.session.execute(text("""
            SELECT
                COUNT(CASE WHEN effect > 0 THEN 1 END) AS upvotes,
                COUNT(CASE WHEN effect < 0 THEN 1 END) AS downvotes
            FROM (
                SELECT effect
                FROM post_reply_vote
                WHERE user_id = :user_id
                ORDER BY id DESC
                LIMIT 50
            ) AS recent_votes
        """), {"user_id": self.id}).fetchone()

        comment_upvotes = comment_votes_result[0] or 0
        comment_downvotes = comment_votes_result[1] or 0

        total_upvotes = upvotes + comment_upvotes
        total_downvotes = downvotes + comment_downvotes

        # Calculate the new attitude value
        if total_upvotes + total_downvotes > 9:  # Only calculate attitude if they've done 10 or more votes
            new_attitude = (total_upvotes - total_downvotes) / (total_upvotes + total_downvotes)
        else:
            new_attitude = None

        # Update attitude
        db.session.execute(text("""
            UPDATE "user"
            SET attitude = :attitude
            WHERE id = :user_id
        """), {"attitude": new_attitude, "user_id": self.id})
        # Note: Caller is responsible for committing

    def get_num_upvotes(self):
        post_votes = db.session.execute(
            text('SELECT COUNT(*) FROM "post_vote" WHERE user_id = :user_id AND effect > 0'),
            {'user_id': self.id}).scalar()
        post_reply_votes = db.session.execute(
            text('SELECT COUNT(*) FROM "post_reply_vote" WHERE user_id = :user_id AND effect > 0'),
            {'user_id': self.id}).scalar()
        return post_votes + post_reply_votes

    def get_num_downvotes(self):
        post_votes = db.session.execute(
            text('SELECT COUNT(*) FROM "post_vote" WHERE user_id = :user_id AND effect < 0'),
            {'user_id': self.id}).scalar()
        post_reply_votes = db.session.execute(
            text('SELECT COUNT(*) FROM "post_reply_vote" WHERE user_id = :user_id AND effect < 0'),
            {'user_id': self.id}).scalar()
        return post_votes + post_reply_votes

    def recalculate_post_stats(self, posts=True, replies=True):
        if posts:
            self.post_count = db.session.execute(
                text('SELECT COUNT(*) as c FROM "post" WHERE user_id = :user_id AND deleted = false'),
                {'user_id': self.id}).scalar()
        if replies:
            self.post_reply_count = db.session.execute(
                text('SELECT COUNT(*) as c FROM "post_reply" WHERE user_id = :user_id AND deleted = false'),
                {'user_id': self.id}).scalar()

    def subscribed(self, community_id: int) -> int:
        if community_id is None:
            return False
        subscription: CommunityMember = CommunityMember.query.filter_by(user_id=self.id,
                                                                        community_id=community_id).first()
        if subscription:
            if subscription.is_banned:
                return SUBSCRIPTION_BANNED
            elif subscription.is_owner:
                return SUBSCRIPTION_OWNER
            elif subscription.is_moderator:
                return SUBSCRIPTION_MODERATOR
            else:
                return SUBSCRIPTION_MEMBER
        else:
            join_request = CommunityJoinRequest.query.filter_by(user_id=self.id, community_id=community_id).first()
            if join_request:
                return SUBSCRIPTION_PENDING
            else:
                return SUBSCRIPTION_NONMEMBER

    def communities(self) -> List[Community]:
        return Community.query.filter(Community.banned == False). \
            join(CommunityMember).filter(CommunityMember.is_banned == False, CommunityMember.user_id == self.id).all()

    # a local account with no stored URL is named on its home domain
    def profile_id(self):
        result = self.ap_profile_id if self.ap_profile_id else \
            f"{storefront.domain_base_url(self.home_domain())}/u/{self.user_name.lower()}"
        return result

    def public_url(self):
        return _linkable(self.ap_public_url, self.ap_id, 'u') or \
            f"{storefront.domain_base_url(self.home_domain())}/u/{self.user_name}"

    def follow_answer_inbox(self):
        """Where the Accept or Reject of this remote user's Follow goes: their own `inbox`, as PeerTube ignores one at
        its shared inbox. `ap_inbox_url` stands in until a refresh stores the own one."""
        return self.ap_own_inbox_url or self.ap_inbox_url

    def created_recently(self):
        return self.created and self.created > utcnow() - timedelta(days=7)

    def created_very_recently(self):
        return self.created and self.created > utcnow() - timedelta(days=1)

    def has_blocked_instance(self, instance_id: int):
        if instance_id is None:
            return False
        instance_block = db.session.query(InstanceBlock).filter_by(user_id=self.id, instance_id=instance_id).first()
        return instance_block is not None

    def has_blocked_user(self, user_id: int):
        existing_block = db.session.query(UserBlock).filter_by(blocker_id=self.id, blocked_id=user_id).first()
        return existing_block is not None

    @staticmethod
    def verify_reset_password_token(token):
        try:
            payload = jwt.decode(token, current_app.config['SECRET_KEY'],
                                 algorithms=['HS256'])
            id = payload['reset_password']
        except:
            return
        user = db.session.get(User, id)
        if user is None:
            return
        # a token is spent once the password it was issued against changes, by any route
        if payload.get('pw') != user.reset_password_fingerprint():
            return
        return user

    def delete_dependencies(self, purge_cdn=True, cache_urls=None):
        """Remove everything that belongs to this account. `purge_cdn` decides whether its files are purged from
        the CDN (D1348); `cache_urls` collects their URLs instead, as in `File.delete_from_disk`."""
        # their profile's and own token sets go with them (modern UI P5)
        db.session.query(TokenSet).filter(TokenSet.owner_kind.in_(('profile', 'user')),
                                          TokenSet.owner_id == self.id).delete(synchronize_session=False)
        for asset in db.session.query(TokenAsset).filter(TokenAsset.owner_kind.in_(('profile', 'user')),
                                                          TokenAsset.owner_id == self.id):
            db.session.delete(asset)   # its file goes once this commits (app.tokens.assets, a delete event)
        # Get cover and avatar file IDs before clearing references
        cover_file_id = self.cover_id
        avatar_file_id = self.avatar_id
        # Their files go from disk while this account still names them, which is what makes them ours to remove
        # (File._may_remove_written). The rows go below, once nothing else references them.
        doomed = []
        for file_id in (cover_file_id, avatar_file_id):
            file = db.session.get(File, file_id) if file_id is not None else None
            if file is not None and not db.session.query(User).filter(
                    User.id != self.id, or_(User.cover_id == file_id, User.avatar_id == file_id)).count() and \
                    not db.session.query(user_file).filter(user_file.c.file_id == file_id).count():
                file.delete_from_disk(purge_cdn=purge_cdn, cache_urls=cache_urls)
                doomed.append(file)

        # Clear references first
        self.cover_id = None
        self.avatar_id = None
        db.session.flush()
        
        if self.waiting_for_approval():
            db.session.query(UserRegistration).filter(UserRegistration.user_id == self.id).delete()

        # Its referral records are personal details, so they go although its row stays: who referred it, whom it
        # referred, and its own code.
        db.session.query(Referral).filter(Referral.referred_id == self.id).delete(synchronize_session=False)
        db.session.query(Referral).filter(Referral.referrer_id == self.id).update({Referral.referrer_id: None},
                                                                                  synchronize_session=False)
        self.referral_code = None

        # The images this user uploaded (`user_file`), files and rows. One that somebody else also uploaded loses this
        # user's association and nothing more (D1348).
        user_files = db.session.query(File).join(user_file).filter(user_file.c.user_id == self.id).all()
        for file in user_files:
            shared = db.session.query(user_file).filter(
                user_file.c.file_id == file.id, user_file.c.user_id != self.id).count()
            # before this account's link goes: the link is what makes the file ours to remove
            removable = not shared and not db.session.query(User).filter(
                or_(User.cover_id == file.id, User.avatar_id == file.id)).count()
            if removable:
                file.delete_from_disk(purge_cdn=purge_cdn, cache_urls=cache_urls)
            db.session.execute(
                text('DELETE FROM "user_file" WHERE file_id = :file_id AND user_id = :user_id'),
                {'file_id': file.id, 'user_id': self.id})
            # another account may reference the File as its avatar or cover, and deleting it would then violate a
            # foreign key (D1426)
            if removable:
                db.session.delete(file)
        
        # Now the cover and avatar rows, whose files went above: no account or media library references them
        for file in doomed:
            db.session.delete(file)
        db.session.execute(text('DELETE FROM "post_vote" WHERE user_id = :user_id'), {'user_id': self.id})
        db.session.execute(text('DELETE FROM "post_reply_vote" WHERE user_id = :user_id'), {'user_id': self.id})
        db.session.execute(text('DELETE FROM "role_grant" WHERE user_id = :user_id'), {'user_id': self.id})
        db.session.execute(text('DELETE FROM "hidden_posts" WHERE user_id = :user_id'), {'user_id': self.id})
        db.session.execute(text('DELETE FROM "read_posts" WHERE user_id = :user_id'), {'user_id': self.id})
        db.session.query(NotificationSubscription).filter(NotificationSubscription.user_id == self.id).delete()
        db.session.query(ArchivedPostReply).filter(ArchivedPostReply.user_id == self.id).delete()
        db.session.query(Filter).filter(Filter.user_id == self.id).delete()
        db.session.query(UserFlair).filter(UserFlair.user_id == self.id).delete()
        db.session.query(UserFollower).filter(or_(UserFollower.local_user_id == self.id, UserFollower.remote_user_id == self.id)).delete()
        db.session.query(UserFollowRequest).filter(UserFollowRequest.user_id == self.id).delete()
        db.session.query(UserFollowRequest).filter(UserFollowRequest.follow_id == self.id).delete()
        db.session.query(CommunityFavorite).filter(CommunityFavorite.user_id == self.id).delete()
        joined = db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id).filter(
            CommunityMember.user_id == self.id).order_by(Community.id).all()
        db.session.query(CommunityMember).filter(CommunityMember.user_id == self.id).delete()
        recount_subscribers(joined, db.session)
        db.session.query(CommunityBlock).filter(CommunityBlock.user_id == self.id).delete()
        db.session.query(CommunityFlairBlock).filter(CommunityFlairBlock.user_id == self.id).delete()
        db.session.query(CommunityBan).filter(CommunityBan.user_id == self.id).delete()
        # blocklists owned by this user - take away the blocks they gave subscribers, then delete them
        owned_blocklists = db.session.query(Blocklist).filter(Blocklist.user_id == self.id).all()
        if owned_blocklists:
            for owned_blocklist in owned_blocklists:
                remove_blocklist_locally(owned_blocklist)
        # this user being on, or subscribed to, other people's blocklists
        db.session.execute(text('UPDATE "blocklist" SET num_blocked = GREATEST(num_blocked - 1, 0) '
                                'WHERE id IN (SELECT blocklist_id FROM "blocklist_item" WHERE user_id = :user_id)'),
                           {'user_id': self.id})
        db.session.execute(text('UPDATE "blocklist" SET subscriptions_count = GREATEST(subscriptions_count - 1, 0) '
                                'WHERE id IN (SELECT blocklist_id FROM "blocklist_member" WHERE user_id = :user_id)'),
                           {'user_id': self.id})
        db.session.query(BlocklistJoinRequest).filter(BlocklistJoinRequest.user_id == self.id).delete()
        db.session.query(BlocklistMember).filter(BlocklistMember.user_id == self.id).delete()
        db.session.query(BlocklistItem).filter(BlocklistItem.user_id == self.id).delete()
        db.session.query(BotChallenge).filter(BotChallenge.user_id == self.id).delete()
        db.session.query(BotChallenge).filter(BotChallenge.sent_by == self.id).delete()
        db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.user_id == self.id).delete()
        db.session.query(ChatMessage).filter(or_(ChatMessage.sender_id == self.id, ChatMessage.recipient_id == self.id)).delete()
        db.session.query(UserBlock).filter(or_(UserBlock.blocker_id == self.id, UserBlock.blocked_id == self.id)).delete()
        db.session.query(Notification).filter(Notification.user_id == self.id).delete()
        db.session.query(PollChoiceVote).filter(PollChoiceVote.user_id == self.id).delete()
        db.session.query(PostBookmark).filter(PostBookmark.user_id == self.id).delete()
        db.session.query(PostReplyBookmark).filter(PostReplyBookmark.user_id == self.id).delete()
        db.session.query(Reminder).filter(Reminder.user_id == self.id).delete()
        db.session.query(CommunityWikiPageRevision).filter(CommunityWikiPageRevision.user_id == self.id).update({CommunityWikiPageRevision.user_id: None})
        db.session.query(UserNote).filter(or_(UserNote.user_id == self.id, UserNote.target_id == self.id)).delete()
        db.session.query(CommunityThemeAllowed).filter(CommunityThemeAllowed.user_id == self.id).delete()

    def purge_content(self, soft=True, flush=True):
        """Delete what this account posted, its files included. The CDN gets one purge for all of it, or none without
        `flush`; a failure part way still purges the files deleted so far."""
        cache_urls = []
        try:
            self._delete_content(soft, cache_urls)
        finally:
            if flush and cache_urls:
                flush_cdn_cache(list(dict.fromkeys(cache_urls)))

    def _delete_content(self, soft, cache_urls):
        """The deletions of `purge_content`, its only caller. Each post and reply commits on its own, so a failure keeps
        what went before it; the URLs to purge are added to `cache_urls` as the files go."""
        files = File.query.join(Post).filter(Post.user_id == self.id).all()
        for file in files:
            file.delete_from_disk(cache_urls=cache_urls)
        db.session.commit()
        self.delete_dependencies(cache_urls=cache_urls)
        db.session.commit()
        posts = Post.query.filter_by(user_id=self.id).all()
        for post in posts:
            post.delete_dependencies(cache_urls=cache_urls)
            if soft:
                post.deleted = True
            else:
                db.session.delete(post)
            db.session.commit()

        post_replies = PostReply.query.filter_by(user_id=self.id).all()
        for reply in post_replies:
            reply.delete_dependencies(cache_urls=cache_urls)
            if soft:
                reply.deleted = True
            else:
                db.session.delete(reply)
            db.session.commit()

        db.session.commit()

    def mention_tag(self):
        if self.ap_domain is None:
            return '@' + self.user_name + '@' + storefront.domain_authority(self.home_domain())
        else:
            return '@' + self.user_name + '@' + self.ap_domain

    # True if user_id wants to be notified about posts by self
    def notify_new_posts(self, user_id):
        existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == self.id,
                                                                      NotificationSubscription.user_id == user_id,
                                                                      NotificationSubscription.type == NOTIF_USER).first()
        return existing_notification is not None

    # ids of all the users who want to be notified when self makes a post
    def notification_subscribers(self):
        return list(db.session.execute(
            text('SELECT user_id FROM "notification_subscription" WHERE entity_id = :user_id AND type = :type '),
            {'user_id': self.id, 'type': NOTIF_USER}).scalars())

    def encode_jwt_token(self):
        if not current_app.config['SECRET_KEY']:
            raise Exception('SECRET_KEY environment variable is not set')
        expiry_seconds = current_app.config['JWT_EXPIRY_DAYS'] * 86400
        now = time()
        payload = {'sub': str(self.id),
                   'iss': current_app.config['SERVER_NAME'],
                   'iat': int(now),
                   # the issue time to the microsecond: a password change ends every token issued before it, the same
                   # second's too (authorise_api_user), which whole-second `iat` cannot tell apart
                   'iat_us': round(now * 1_000_000),
                   'exp': int(now) + expiry_seconds,
                   'jti': str(uuid.uuid4())  # Unique token ID, for revocation
                   }
        return jwt.encode(payload, current_app.config['SECRET_KEY'], algorithm='HS256')

    # mark a post as 'read' for this user
    def mark_post_as_read(self, post):
        # check if its already marked as read, if not, mark it as read
        if not self.has_read_post(post):
            self.read_post.append(post)

    # check if post has been read by this user
    # returns true if the post has been read, false if not
    def has_read_post(self, post):
        return self.read_post.filter(read_posts.c.read_post_id == post.id).count() > 0


    # mark a post as 'hidden' for this user
    def mark_post_as_hidden(self, post):
        # check if its already marked as hidden, if not, mark it as hidden
        if not self.has_hidden_post(post):
            self.hidden_post.append(post)

    # check if post has been hidden by this user
    # returns true if the post has been hidden, false if not
    def has_hidden_post(self, post):
        return self.hidden_post.filter(hidden_posts.c.hidden_post_id == post.id).count() > 0

    def get_note(self, by_user):
        user_note = self.user_notes.filter(UserNote.target_id == self.id, UserNote.user_id == by_user.id).first()
        if user_note:
            return user_note.body
        else:
            return ''

    def can_send_pm_to(self, recipient):
        if (
            self.created_very_recently()
            or self.reputation <= -10
            or self.banned
            or not self.verified
            or not self.can_send_pm
        ) and not (user_access('exempt from upload limits', self.id) or
                   user_access('exempt from upload limits', recipient.id)):
            return False

        return True

    # whether this user's 'Accept private messages from' setting allows PMs from the given sender.
    # Mirrors the incoming-PM checks in app/activitypub/routes.py
    def accepts_pm_from(self, sender):
        if self.accept_private_messages is None or self.accept_private_messages == 0:
            return False
        if self.accept_private_messages == 1:
            return sender.is_local()
        if self.accept_private_messages == 2:
            # an actor with no instance row is not trusted, as the inbox check treats it
            return sender.is_local() or (sender.instance is not None and sender.instance.trusted)
        return True

    def following_instances(self, include_dormant=False, software: List[str] | None = None) -> List[Instance]:
        instances = db.session.query(Instance).join(User, User.instance_id == Instance.id).\
            join(UserFollower, UserFollower.remote_user_id == User.id).filter(UserFollower.local_user_id == self.id,
                                                                              UserFollower.is_inward == True)
        if not include_dormant:
            instances = instances.filter(Instance.dormant == False)
        instances = instances.filter(Instance.id.not_in(storefront.hosted_instance_ids()), Instance.gone_forever == False)
        if software:
            if len(software) == 1:
                instances = instances.filter(Instance.software == software[0])
            else:
                instances = instances.filter(Instance.software.in_(software))
        return instances.distinct().all()

    def is_following(self, other_user) -> str:
        user_follow = db.session.query(UserFollower).filter(UserFollower.local_user_id == self.id,
                                                            UserFollower.remote_user_id == other_user.id,
                                                            UserFollower.is_inward == False).first()
        if user_follow:
            if user_follow.is_accepted is True:
                return 'following'
            elif user_follow.is_accepted is None:
                return 'pending'
            # a pending follow is stored as None, so False is the other side's refusal
            elif user_follow.is_accepted is False:
                return 'refused'
        return 'no'


class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    activity_type = db.Column(db.String(64))
    activity = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, index=True, default=utcnow)


# Called as hook(post, community, backfill) after new_post has stored a post. A module that imports this one (and so
# cannot be imported from here) registers itself by appending.
post_stored_hooks = []


def mark_audio_attachment(post, attachment):
    """An attachment whose mediaType is audio/* makes the post an audio post (a PieFed episode)."""
    if str(attachment.get('mediaType', '')).startswith('audio/'):
        post.extensions = {**(post.extensions or {}), 'media_type': 'audio'}


def vote_lock(voted_on):
    """The lock held while a user's vote on the Post or PostReply `voted_on` is read and changed: by its own vote(), and
    by an Undo taking the vote back, so a Like and its Undo handled at once cannot delete a row the other has read."""
    kind = 'post' if isinstance(voted_on, Post) else 'post_reply'
    return app_pkg.redis_client.lock(f"lock:{kind}:{voted_on.id}", timeout=10, blocking_timeout=6)


def author_blocks_voter(author, voter) -> bool:
    """Whether `author` has blocked `voter` or `voter`'s instance, which refuses the voter's downvotes on the
    author's posts and comments. A remote author's block counts too (InstanceBlock/UserBlock); it is read fresh, as
    a federated Block does not invalidate the memoized lists."""
    if author.is_local():
        return voter.id in blocked_users(author.id) or voter.instance_id in blocked_instances(author.id)
    return author.has_blocked_user(voter.id) or author.has_blocked_instance(voter.instance_id)


class Post(db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    image_id = db.Column(db.Integer, db.ForeignKey('file.id'), index=True)
    domain_id = db.Column(db.Integer, db.ForeignKey('domain.id'), index=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    licence_id = db.Column(db.Integer, db.ForeignKey('licence.id'), index=True)
    status = db.Column(db.Integer, index=True, default=1)  # see POST_STATUS_* in constants.py
    slug = db.Column(db.String(255))
    title = db.Column(db.String(255))
    url = db.Column(db.String(2048))
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    type = db.Column(db.Integer, default=constants.POST_TYPE_ARTICLE)
    microblog = db.Column(db.Boolean, default=False)
    comments_enabled = db.Column(db.Boolean, default=True)
    deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_by = db.Column(db.Integer, index=True)
    mea_culpa = db.Column(db.Boolean, default=False)
    has_embed = db.Column(db.Boolean, default=False)
    reply_count = db.Column(db.Integer, default=0, index=True)
    reply_count_cross_posted = db.Column(db.Integer, default=0)
    # The seven columns the API's post sorts page by are NOT NULL: sqlakeyset compares `(sort columns) < (the last row's
    # values)`, and a row with a NULL there would come back on no page of that sort.
    score = db.Column(db.Integer, default=0, server_default='0', index=True, nullable=False)  # used for 'top' ranking
    nsfw = db.Column(db.Boolean, default=False, index=True)
    nsfl = db.Column(db.Boolean, default=False, index=True)
    content_warning = db.Column(db.Text)  # a peer's `summary`, shown collapsed above the body
    # rows in post.gallery, so a listing need not count them
    gallery_count = db.Column(db.Integer, default=0, server_default='0', nullable=False)
    sticky = db.Column(db.Boolean, default=False, server_default='false', index=True, nullable=False)
    instance_sticky = db.Column(db.Boolean, default=False, server_default='false', index=True, nullable=False)
    ai_generated = db.Column(db.Boolean, default=False, index=True)
    notify_author = db.Column(db.Boolean, default=True)
    indexable = db.Column(db.Boolean, default=True, index=True)
    from_bot = db.Column(db.Boolean, default=False, index=True)
    from_reposter = db.Column(db.Boolean, default=False, index=True)
    # Upstream's, neither read nor written here, and kept so that upstream's migrations still apply: `visibility`
    # decides who may see it.
    private = db.Column(db.Boolean, default=False, index=True)
    relay_id = db.Column(db.Integer, db.ForeignKey('relay.id', ondelete='SET NULL', name='fk_post_relay_id'), nullable=True)
    visibility = db.Column(db.String(10), default='public', server_default='public', nullable=False, index=True)
    created_at = db.Column(db.DateTime, index=True, default=utcnow)  # this is when the content arrived here
    # this is when the original server created it
    posted_at = db.Column(db.DateTime, index=True, default=utcnow, server_default=db.func.now(), nullable=False)
    # a new post's last activity is its own arrival
    last_active = db.Column(db.DateTime, index=True, default=utcnow, server_default=db.func.now(), nullable=False)
    ip = db.Column(db.String(50))
    up_votes = db.Column(db.Integer, default=0)
    down_votes = db.Column(db.Integer, default=0)
    ranking = db.Column(db.Float, default=0.0, server_default='0', index=True, nullable=False)  # used for 'hot' ranking
    view_count = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    # used for 'scaled' ranking
    ranking_scaled = db.Column(db.Float, default=0.0, server_default='0', index=True, nullable=False)
    edited_at = db.Column(db.DateTime)
    reports = db.Column(db.Integer, default=0)  # how many times this post has been reported. Set to -1 to ignore reports
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'), index=True)
    cross_posts = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))
    scheduled_for = db.Column(db.DateTime, index=True)  # The first (or only) occurrence of this post
    repeat = db.Column(db.String(20), default='')  # 'daily', 'weekly', 'monthly'. Empty string = no repeat, just post once.
    stop_repeating = db.Column(db.DateTime, index=True)  # No more repeats after this datetime
    emoji_reactions = db.Column(db.JSON)            # a cache of the emoji reactions a post has received, to avoid joins
    post_boosts = db.Column(db.JSON)                # a cache of the boosts(retweets) a microblog post has received, to avoid joins
    extensions = db.Column(db.JSON)  # per-post data, e.g. {'podcast': {'credits': [...]}}
    tags = db.relationship('Tag', lazy='joined', secondary=post_tag, backref=db.backref('posts', lazy='dynamic'))
    timezone = db.Column(db.String(30))
    archived = db.Column(db.String(100))
    flair = db.relationship('CommunityFlair', lazy='joined', secondary=post_flair,
                            backref=db.backref('posts', lazy='dynamic'))

    ap_id = db.Column(db.String(255), index=True, unique=True)
    quote_ap_id = db.Column(db.String(255))  # the id this inbound object quotes (FEP-044f quote or a legacy key)
    language_variants = db.Column(JSONB)  # {code: {title, body_html, cw}} for each non-default language a peer sent
    ap_create_id = db.Column(db.String(255))
    ap_announce_id = db.Column(db.String(255))
    ap_updated = db.Column(db.DateTime)  # When the remote instance edited the Post. Useful when local instance has been offline and a flurry of potentially out of order updates are coming in.

    search_vector = db.Column(TSVectorType('title', 'body', weights={"title": "A", "body": "B"}, auto_index=False))

    image = db.relationship(File, lazy='joined', foreign_keys=[image_id], cascade='all, delete')
    domain = db.relationship('Domain', lazy='joined', foreign_keys=[domain_id])
    author = db.relationship('User', lazy='joined', overlaps='posts', foreign_keys=[user_id])
    community = db.relationship('Community', lazy='joined', overlaps='posts', foreign_keys=[community_id])
    replies = db.relationship('PostReply', lazy='dynamic', backref='post', cascade='all, delete-orphan')
    language = db.relationship('Language', foreign_keys=[language_id], lazy='joined')
    licence = db.relationship('Licence', foreign_keys=[licence_id])
    modlog = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.post_id", back_populates='post')
    event = db.relationship('Event', uselist=False, backref='post', lazy='select', cascade='all, delete-orphan')
    boosts = db.relationship('PostBoost', backref='post', lazy='dynamic', cascade='all, delete-orphan')
    gallery = db.relationship('File', secondary=post_file, lazy='dynamic', order_by=post_file.c.weight,
                              primaryjoin=lambda: Post.id == post_file.c.post_id,
                              secondaryjoin=lambda: and_(File.id == post_file.c.file_id, func.coalesce(post_file.c.weight, 0) >= 0))
    votes = db.relationship('PostVote', lazy='dynamic', backref='post', cascade='all, delete-orphan', passive_deletes=True)
    bookmarks = db.relationship('PostBookmark', backref='post', lazy='dynamic', cascade='all, delete-orphan')
    poll = db.relationship('Poll', uselist=False, backref='post', lazy='select', cascade='all, delete-orphan')

    # db relationship tracked by the "read_posts" table
    # this is the Post side, so its referencing the User side
    # read_post is the corresponding User object variable
    read_by = db.relationship('User', secondary=read_posts, back_populates='read_post', lazy='dynamic')
    hidden_by = db.relationship('User', secondary=hidden_posts, back_populates='hidden_post', lazy='dynamic')

    # not federated: stays on its own domain
    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # only signed-in readers see it (ATProto !no-unauthenticated)
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # hidden from every read without being deleted (PeerTube's video blacklist: app.shared.site_hidden)
    site_hidden_at = db.Column(db.DateTime)
    site_hidden_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL', name='fk_post_site_hidden_by'))
    site_hidden_reason = db.Column(db.Text)

    __table_args__ = (
        db.Index('ix_post_relay_id', 'relay_id', postgresql_where=db.text('relay_id IS NOT NULL')),
        db.Index('ix_post_site_hidden_at', 'site_hidden_at', postgresql_where=db.text('site_hidden_at IS NOT NULL')),
        db.Index(
            'ix_post_user_id_not_deleted',
            'user_id',
            postgresql_where=db.text('deleted = false')
        ),
        db.Index(
            'ix_post_community_id_not_deleted',
            'community_id',
            postgresql_where=db.text('deleted = false')
        ),
        db.Index(
            'idx_post_fts',
            'search_vector',
            postgresql_using='gin'
        ),
        db.Index(
            'ix_post_community_posted_bot',
            'community_id', 'posted_at',
            postgresql_where=db.text('from_bot = false')
        ),
        db.Index(
            'ix_post_community_created_bot',
            'community_id', 'created_at',
            postgresql_where=db.text('from_bot = false')
        ),
        db.Index(
            'idx_post_reports_gt_0',
            'id',
            postgresql_where=db.text('reports > 0')
        ),
        Index(
            'ix_post_feed_new',
            desc('instance_sticky'), desc('posted_at'),
            postgresql_where=db.text('deleted = false AND status > 0')
        ),
        Index(
            'ix_post_feed_hot',
            desc('instance_sticky'), desc('ranking'), desc('posted_at'),
            postgresql_where=db.text('deleted = false AND status > 0')
        ),
        Index(
            'ix_post_feed_scaled',
            desc('instance_sticky'), desc('ranking_scaled'), desc('ranking'), desc('posted_at'),
            postgresql_where=db.text('deleted = false AND status > 0')
        ),
        Index(
            'ix_post_feed_top',
            desc('posted_at'), desc('score'),
            postgresql_where=db.text('deleted = false AND status > 0')
        ),
        Index(
            'ix_post_feed_active',
            desc('last_active'),
            postgresql_where=db.text('deleted = false AND status > 0 AND last_active IS NOT NULL')
        ),
        Index(
            'ix_post_feed_community',
            'community_id', desc('sticky'), desc('posted_at'),
            postgresql_where=db.text('deleted = false AND status > 0')
        ),
        Index(  # the user outbox, newest first
            'ix_post_user_posted',
            'user_id', desc('posted_at').nulls_last(),
            postgresql_where=db.text('deleted = false')
        ),
    )

    def is_local(self):
        return self.ap_id is None or is_hosted_url(self.ap_id)  # its owner's domain may be a sister

    @classmethod
    def get_by_ap_id(cls, ap_id):
        return db.session.query(cls).filter_by(ap_id=ap_id).first()

    @classmethod
    def get_by_slug(cls, slug):
        return db.session.query(cls).filter_by(slug=slug).first()

    def calculate_cross_posts(self, delete_only=False, url_changed=False):
        if not self.url and not delete_only:
            return

        if self.cross_posts and (url_changed or delete_only):
            old_cross_posts = db.session.query(Post).filter(Post.id.in_(self.cross_posts),
                                                            Post.status == POST_STATUS_PUBLISHED).all()
            self.cross_posts.clear()
            for ocp in old_cross_posts:
                if ocp.cross_posts and self.id in ocp.cross_posts:
                    ocp.cross_posts.remove(self.id)

            db.session.commit()
        if delete_only:
            return

        # A followers-only post is never cross-referenced with another post, either way: the other post's page would
        # link to it. (app.visibility imports this module, so is_open is spelled out here.)
        open_visibilities = (VISIBILITY_PUBLIC, VISIBILITY_UNLISTED)
        if self.visibility not in open_visibilities:
            return

        if self.url.count('/') < 3 or (self.url.count('/') == 3 and self.url.endswith('/')):
            # reject if url is just a domain without a path
            return

        if self.community.ap_profile_id == 'https://lemmy.zip/c/dailygames':
            # daily posts to this community (e.g. to https://travle.earth/usa or https://www.nytimes.com/games/wordle/index.html) shouldn't be treated as cross-posts
            return

        limit = 9
        new_cross_posts = db.session.query(Post).filter(Post.id != self.id, Post.url == self.url, Post.deleted == False,
                                                        Post.status > POST_STATUS_REVIEWING,
                                                        Post.visibility.in_(open_visibilities)).order_by(desc(Post.id)).limit(limit).all()

        # grab these rows in id order first, otherwise the same url hitting a few communities at
        # once ends up with two of these running at the same time and deadlocking on each other
        if new_cross_posts:
            db.session.query(Post.id).filter(Post.id.in_([ncp.id for ncp in new_cross_posts])).order_by(Post.id).with_for_update().all()

        # other posts: update their cross_posts field with this post.id if they have less than the limit
        for ncp in new_cross_posts:
            if ncp.cross_posts is None:
                ncp.cross_posts = [self.id]
            elif len(ncp.cross_posts) < limit:
                ncp.cross_posts.append(self.id)

        # this post: set the cross_posts field to the limited list of ids from the most recent other posts
        if new_cross_posts:
            self.cross_posts = [ncp.id for ncp in new_cross_posts]
        db.session.commit()

    def delete_dependencies(self, cache_urls=None):
        # Handle non-cascading deletes and special cleanup
        # `cache_urls` collects the URLs to purge from the CDN, so a caller deleting many posts makes one request;
        # without it, this method flushes its own at the end.
        owns_cache_urls = cache_urls is None
        if owns_cache_urls:
            cache_urls = []

        # ModLog entries should be preserved with NULL post_id
        db.session.query(ModLog).filter(ModLog.post_id == self.id).update({ModLog.post_id: None})

        # Reports should be deleted
        db.session.query(Report).filter(Report.suspect_post_id == self.id).delete()

        # Reminders should be deleted
        db.session.query(Reminder).filter(Reminder.reminder_destination == self.id, Reminder.reminder_type == 1).delete()

        # Delete event_user entries (association table, no cascade relationship)
        db.session.execute(text('DELETE FROM "event_user" WHERE post_id = :post_id'), {'post_id': self.id})

        db.session.execute(text('DELETE FROM "hidden_posts" WHERE hidden_post_id = :post_id'), {'post_id': self.id})
        db.session.execute(text('DELETE FROM "read_posts" WHERE read_post_id = :post_id'), {'post_id': self.id})
        db.session.execute(text('UPDATE "rss_feed_item" SET post_id = null WHERE post_id = :post_id'), {'post_id': self.id})

        # Handle file deletions from disk before cascade deletes the File records
        # The gallery first: post_file has no cascade, and its File rows belong to this post alone. A picture may be a
        # copy naming the image's own files, which go only once no other record names them, so the copies are deleted
        # and flushed first.
        gallery_ids = [row.file_id for row in db.session.execute(
            post_file.select().where(post_file.c.post_id == self.id)).all()]
        if gallery_ids:
            db.session.execute(post_file.delete().where(post_file.c.post_id == self.id))
            for file in File.query.filter(File.id.in_(gallery_ids)).all():
                file.delete_from_disk(cache_urls=cache_urls)
                db.session.delete(file)
            db.session.flush()
        if self.image_id and self.image:
            self.image.delete_from_disk(cache_urls=cache_urls)
        # The post that owns the media record always takes its media with it. A post that only links to the URL is not a
        # reference: anyone, a remote peer included, can make one, and it must not stop a takedown.
        owns_media = media_of(self) is not None and self.is_local()
        local_media = media_local_path(self)  # only the strict stored name is ever unlinked
        if local_media:
            # An upload being processed is replaced under this lock (app.shared.tasks.media): it must not come back after
            db.session.execute(select(Post.id).where(Post.id == self.id).with_for_update())
            for path in [local_media] + [rendition_name(local_media, side) for side in RENDITION_SIDES] + \
                    hls_names(local_media):
                with suppress(FileNotFoundError):
                    os.unlink(path)
            with suppress(OSError):  # gone already, or holding something not ours, it stays
                os.rmdir(hls_directory(local_media))
        if (owns_media or self.type == POST_TYPE_VIDEO) and _store_files_in_s3() and self.url:
            # `url` is written by the peer and shared by cross-posts, so the object goes only when no other row names it
            s3_key = s3_key_from_url(self.url)
            if s3_key and (owns_media or not s3_object_is_referenced_elsewhere(self.url, post_id=self.id)):
                # an upload's renditions and HLS copies sit beside it in the bucket; a mirrored video has none of ours
                keys = [s3_key] + ([rendition_name(s3_key, side) for side in RENDITION_SIDES] + hls_names(s3_key)
                                   if owns_media else [])
                if current_app.debug:
                    s3_tasks.delete_from_s3(keys)
                else:
                    s3_tasks.delete_from_s3.delay(keys)

        for reply in self.replies:
            if reply.image_id and reply.image:
                reply.image.delete_from_disk(cache_urls=cache_urls)
            # Update ModLog entries to remove references to deleted replies
            db.session.query(ModLog).filter(ModLog.reply_id == reply.id).update({ModLog.reply_id: None})
            # Delete reports for this reply
            db.session.query(Report).filter(Report.suspect_post_reply_id == reply.id).delete()

        if self.archived:
            db.session.query(ArchivedPostReply).filter(ArchivedPostReply.post_id == self.id).delete()
            s3_key = s3_key_from_url(self.archived) if _store_files_in_s3() else None
            if s3_key:
                s3_files_to_delete = [s3_key]
                if current_app.debug:
                    s3_tasks.delete_from_s3(s3_files_to_delete)
                else:
                    s3_tasks.delete_from_s3.delay(s3_files_to_delete)
            elif os.path.isfile(self.archived):
                try:
                    os.unlink(self.archived)
                except FileNotFoundError:
                    ...

        if owns_cache_urls and cache_urls:
            flush_cdn_cache(cache_urls)

    def has_been_reported(self):
        return self.reports > 0 and current_user.is_authenticated and self.community.is_moderator()

    def video_poster(self) -> str:
        """The poster of the post's video, its picture when we hold a copy of it (File.poster_url), else ''."""
        return self.image.poster_url() if self.image_id else ''

    def youtube_can_embed(self) -> bool:
        if not self.url:
            return False
        if "youtube.com" not in self.url:
            return False

        try:
            parsed_url = urlparse(self.url)
        except ValueError:
            # the gate above is only a substring test: 'https://youtube.com[abc' passes it and makes urlparse raise
            return False
        query_params = parse_qs(parsed_url.query)

        # Only create embed for videos, playlists and shorts (not e.g. posts)
        return (
            'list' in query_params or
            'v' in query_params or
            "/shorts/" in parsed_url.path
        )

    def youtube_embed(self, rel=True) -> str:
        if self.url:
            try:
                parsed_url = urlparse(self.url)
            except ValueError:
                return ''
            query_params = parse_qs(parsed_url.query)

            # Handle playlists
            if 'list' in query_params:
                playlist_id = query_params['list'][0]
                return f'videoseries?list={playlist_id}'

            if 'v' in query_params:
                video_id = query_params.pop('v')[0]
                # the iframe player ignores `t` and honours `start`
                if 't' in query_params:
                    query_params['start'] = query_params.pop('t')[0]
                if rel:
                    query_params['rel'] = '0'
                new_query = urlencode(query_params, doseq=True)
                return f'{video_id}?{new_query}'

            if '/shorts/' in parsed_url.path:
                video_id = parsed_url.path.split('/shorts/')[1].split('/')[0]
                if 't' in query_params:
                    query_params['start'] = query_params.pop('t')[0]
                if rel:
                    query_params['rel'] = '0'
                new_query = urlencode(query_params, doseq=True)
                return f'{video_id}?{new_query}'

        return ''

    def youtube_video_id(self) -> str:
        if self.url:
            try:
                parsed_url = urlparse(self.url)
            except ValueError:
                return ''
            query_params = parse_qs(parsed_url.query)

            if 'v' in query_params:
                return query_params['v'][0]
            if '/shorts/' in parsed_url.path:
                video_id = parsed_url.path.split('/shorts/')[1].split('/')[0]
                return f'{video_id}'

        return ''

    def url_domain(self):
        return 'https://' + furl(self.url).host + '/'

    def generate_ap_id(self, community: Community):
        base = federation_base(self)  # the author's domain: SERVER_URL for the primary domain
        if not community.post_url_type or community.post_url_type == 'friendly':
            # Make the ActivityPub ID of a post in the format of instance.tld/c/community@instance/p/post_id/post-title-as-slug
            # Use this for posts this instance is creating only - remote posts will already have an AP ID.
            if self.ap_id is None or self.ap_id == '' or len(self.ap_id) == 10:
                slug = slugify(self.title, max_length=100 - len(urlparse(base).netloc))
                if slug:
                    self.ap_id = f'{base}/c/{community.name}@{community.ap_domain}/p/{self.id}/{slug}'
                    self.slug = f'/c/{community.name}@{community.ap_domain}/p/{self.id}/{slug}'
                else:
                    # Post title can't be slugified, fall back to old url structure
                    self.ap_id = f'{base}/post/{self.id}'
                    self.slug = f'/post/{self.id}'
        else:
            # Make the ActivityPub ID of a post in the format of instance.tld/post/post_id
            if self.ap_id is None or self.ap_id == '' or len(self.ap_id) == 10:
                self.ap_id = f'{base}/post/{self.id}'
                self.slug = f'/post/{self.id}'

    def generate_slug(self, community: Community):
        if not community.post_url_type or community.post_url_type == 'friendly':
            # Make the slug of a post in the format of /c/community@instance/p/post_id/post-title-as-slug
            # This should only be used for incoming remote posts. Locally-made posts will have a slug from generate_ap_id()
            if self.slug is None or self.slug == '':
                slug = slugify(self.title, max_length=100 - len(current_app.config["SERVER_NAME"]))
                if slug:
                    self.slug = f'/c/{community.link()}/p/{self.id}/{slug}'
                else:
                    self.slug = f'/post/{self.id}'
        else:
            # Make the slug use the old format of /post/post_id
            if self.slug is None or self.slug == '':
                self.slug = f'/post/{self.id}'

    def peertube_embed(self):
        if self.url:
            return self.url.replace('/videos/watch/', '/videos/embed/', 1)

    def is_microblog(self):
        return self.microblog and self.community.name == MICROBLOGS_COMMUNITY_NAME

    def is_event(self):
        return self.type == constants.POST_TYPE_EVENT

    def profile_id(self):
        if self.ap_id:
            return self.ap_id
        else:
            return f"{federation_base(self)}/post/{self.id}"

    def public_url(self):
        return self.profile_id()

    def blocked_by_content_filter(self, content_filters, user_id):
        if self.user_id == user_id:
            return False

        # A viewer may be shown a language variant, so its title is filtered too. Newline-joined, so a multi-word
        # keyword cannot match across the end of one title and the start of the next.
        texts = [self.title] + [v['title'] for v in (self.language_variants or {}).values() if v['title']]
        return matching_filter(content_filters, '\n'.join(texts))

    def blurred(self, user):
        if user is None:
            return self.nsfw or self.nsfl or self.spoiler_flair()
        else:
            return (user.hide_nsfw == 2 and self.nsfw) or \
                (user.hide_nsfl == 2 and self.nsfl) or \
                (user.ignore_bots == 2 and self.from_bot) or \
                self.spoiler_flair()

    def album_images(self) -> list:
        """The post's pictures in order, as it federates them: a gallery post's gallery by weight, any other post's own
        image, if it has one."""
        if self.type == constants.POST_TYPE_GALLERY:
            return self.gallery_pictures()
        if self.image is None:
            return []
        return [self.image]

    def gallery_pictures(self) -> list:
        """The post's gallery rows in order, without those that only remember a blocked image (a negative weight):
        a gallery post's pictures, or the images beside a link."""
        if not self.gallery_count:
            return []
        return db.session.query(File).join(post_file, post_file.c.file_id == File.id) \
            .filter(post_file.c.post_id == self.id, func.coalesce(post_file.c.weight, 0) >= 0) \
            .order_by(post_file.c.weight).all()

    def blur_images(self, user):
        """Whether the post page blurs this post's images for `user`.

        A feed teaser is blurred only for a viewer who chose 'Blur' (blurred()). A post opened by its link is
        blurred for everyone except a viewer who chose 'Show' for that kind of content; a spoiler flair blurs it
        for all.
        """
        return bool((self.nsfw and getattr(user, 'hide_nsfw', None) != 0) or
                    (self.nsfl and getattr(user, 'hide_nsfl', None) != 0) or
                    self.spoiler_flair())

    def posted_at_localized(self, sort, locale):
        # some locales do not have a definition for 'weeks' so are unable to display some dates in some languages. Fall back to english for those languages.
        try:
            return pendulum.instance(self.last_active if sort == 'active' and self.last_active else self.posted_at).diff_for_humans(locale=locale)
        except ValueError:
            return pendulum.instance(self.last_active if sort == 'active' and self.last_active else self.posted_at).diff_for_humans(locale='en')

    def posted_at_formatted(self, sort):
        return pendulum.instance(self.last_active if sort == 'active' and self.last_active else self.posted_at).format('YYYY-MM-DD HH:mm:ss ZZ')

    def thread_muted_by(self, user_id: int) -> bool:
        """Whether `user_id` muted this post's thread: the web's toggle beside the replies bell."""
        return ThreadMute.muted(user_id, self.id)

    def notify_new_replies(self, user_id: int) -> bool:
        existing_notification = db.session.query(NotificationSubscription).\
            filter(NotificationSubscription.entity_id == self.id,
                   NotificationSubscription.user_id == user_id,
                   NotificationSubscription.type == NOTIF_POST).first()
        return existing_notification is not None

    def language_code(self):
        if self.language_id:
            return self.language.code
        else:
            return 'en'

    def language_name(self):
        if self.language_id:
            return self.language.name
        else:
            return 'English'

    def tags_for_activitypub(self):
        return_value = []
        base = federation_base(self)
        for flair in self.flair:
            return_value.append({'type': 'lemmy:CommunityTag',
                                 'id': self.community.flair_tag_id(flair, base),
                                 'display_name': flair.flair,
                                 'text_color': flair.text_color,
                                 'background_color': flair.background_color,
                                 'blur_images': flair.blur_images})
        for tag in self.tags:
            return_value.append({'type': 'Hashtag',
                                 'href': f'{base}/tag/{tag.name}',
                                 'name': f'#{tag.name}'})

        # include emojis used in body text
        if self.body and ':' in self.body:
            EMOJI_RE = re.compile(r':([a-z0-9_+-]{1,48}):', re.IGNORECASE)
            tokens = {
                f':{m.group(1).lower()}:'
                for m in EMOJI_RE.finditer(self.body)
            }

            if tokens:
                # one per token (custom_emoji): ours first, matched in any case (a remote ':Blobhaj_Knife:')
                emojis = db.session.query(Emoji).filter(func.lower(Emoji.token).in_(tokens)).\
                    order_by(Emoji.instance_id, Emoji.id).all()
                sent = set()
                for emoji in emojis:
                    if emoji.token.lower() in sent:
                        continue
                    sent.add(emoji.token.lower())
                    return_value.append({
                        'type': 'Emoji',
                        'name': emoji.token,
                        'icon': {
                            'type': 'Image',
                            'mediaType': guess_mime_type(emoji.url),  # or store this in DB
                            'url': storefront.link_on(emoji.url, federation_base(self)),  # our files, on the author's domain
                        },
                    })

        return return_value

    def spoiler_flair(self):
        for flair in self.flair:
            if flair.blur_images:
                return True

        return False

    def post_reply_count_recalculate(self):
        """Recount this post's live replies into `reply_count`; the caller commits."""
        self.reply_count = db.session.execute(
            text('SELECT COUNT(*) as c FROM "post_reply" WHERE post_id = :post_id AND deleted is false'),
            {'post_id': self.id}).scalar()

    # All the following post/comment ranking math is explained at https://medium.com/hacking-and-gonzo/how-reddit-ranking-algorithms-work-ef111e33d0d9
    epoch = datetime(1970, 1, 1)

    def epoch_seconds(self, post_date):
        td = post_date - self.epoch
        return td.days * 86400 + td.seconds + (float(td.microseconds) / 1000000)

    # All the following post/comment ranking math is explained at https://medium.com/hacking-and-gonzo/how-reddit-ranking-algorithms-work-ef111e33d0d9
    def post_ranking(self, score, post_date: datetime):
        if post_date is None:
            post_date = utcnow()
        if score is None:
            score = 1
        order = math.log(max(abs(score), 1), 10)
        sign = 1 if score > 0 else -1 if score < 0 else 0
        seconds = self.epoch_seconds(post_date) - 1685766018
        return round(sign * order + seconds / 45000, 7)

    # Make 'hot' sort more spicy by amplifying the effect of early votes.
    def spicy_score(self) -> float:
        total_votes = self.up_votes + self.down_votes
        if total_votes == 0:
            return self.score
        config = current_app.config

        up_bands = [(10, config['SPICY_UNDER_10']), (30, config['SPICY_UNDER_30']), (60, config['SPICY_UNDER_60'])]
        down_bands = [(30, config['SPICY_UNDER_30']), (60, config['SPICY_UNDER_60'])]

        def extra_per_vote(bands):
            extra = 0.0
            band_start = 0
            for band_end, multiplier in bands:
                votes_in_band = max(0, min(total_votes, band_end + 1) - band_start)
                extra += votes_in_band * (multiplier - 1)
                band_start = band_end + 1
            return extra / total_votes

        return self.score + self.up_votes * extra_per_vote(up_bands) - self.down_votes * extra_per_vote(down_bands)

    def vote(self, user: User, vote_direction: str, emoji: str | None):
        if vote_direction == 'downvote':
            if author_blocks_voter(self.author, user):
                return None
        with vote_lock(self):
            existing_vote = PostVote.query.filter_by(user_id=user.id, post_id=self.id).first()
            had_emoji = existing_vote is not None and existing_vote.emoji is not None
            if vote_direction == 'reversal':
                if existing_vote:  # api receives '1' for upvote, '-1' for downvote, and '0' for reversal
                    if existing_vote.effect == 1:
                        vote_direction = 'upvote'
                    elif existing_vote.effect == -1:
                        vote_direction = 'downvote'
                    else:
                        return None  # no point reversing a vote with no effect. There shouldn't be any more of these anyway, now that the vote manipulation bot detection code is removed.
                else:
                    return None      # cannot reverse non-existent vote
            if vote_direction != 'upvote' and vote_direction != 'downvote':
                raise ValueError(f'unresolvable vote direction: {vote_direction!r}')
            undo = None
            if existing_vote:
                # If emoji is provided and vote direction matches existing vote, just update the emoji
                if emoji and ((existing_vote.effect > 0 and vote_direction == 'upvote') or
                             (existing_vote.effect < 0 and vote_direction == 'downvote')):
                    existing_vote.emoji = emoji
                    db.session.commit()
                    self.update_reaction_cache()
                    db.session.commit()
                    return None  # No undo, vote stays as-is with new emoji

                with app_pkg.redis_client.lock(f"lock:vote:{existing_vote.id}", timeout=10, blocking_timeout=6):
                    # the old vote's worth is taken back and the new one's added
                    same_direction = (existing_vote.effect > 0) == (vote_direction == 'upvote')
                    new_effect = 0.0 if same_direction else -existing_vote.effect
                    with app_pkg.redis_client.lock(f"lock:user:{self.user_id}", timeout=10, blocking_timeout=6):
                        db.session.execute(
                            text('UPDATE "user" SET reputation = reputation + :effect WHERE id = :user_id'),
                            {'effect': reputation_delta(existing_vote.effect, new_effect,
                                                        self.community.low_quality),
                             'user_id': self.user_id})
                        db.session.commit()
                    if existing_vote.effect > 0:  # previous vote was up
                        if vote_direction == 'upvote':  # new vote is also up, so remove it
                            db.session.delete(existing_vote)
                            db.session.commit()
                            self.up_votes -= 1
                            self.score -= existing_vote.effect  # score - (+1) = score-1
                            undo = 'Like'
                        else:  # new vote is down while previous vote was up, so reverse their previous vote
                            existing_vote.effect = -1
                            existing_vote.emoji = emoji
                            db.session.commit()
                            self.up_votes -= 1
                            self.down_votes += 1
                            self.score += existing_vote.effect * 2  # score + (-2) = score-2
                    else:  # previous vote was down
                        if vote_direction == 'downvote':  # new vote is also down, so remove it
                            db.session.delete(existing_vote)
                            db.session.commit()
                            self.down_votes -= 1
                            self.score -= existing_vote.effect  # score - (-1) = score+1
                            undo = 'Dislike'
                        else:  # new vote is up while previous vote was down, so reverse their previous vote
                            existing_vote.effect = 1
                            existing_vote.emoji = emoji
                            db.session.commit()
                            self.up_votes += 1
                            self.down_votes -= 1
                            self.score += existing_vote.effect * 2  # score + (+2) = score+2
                    db.session.commit()
            else:
                if vote_direction == 'upvote':
                    effect = 1.0
                    self.up_votes += 1
                    self.score += effect  # score + (+1) = score+1
                else:
                    effect = -1.0
                    self.down_votes += 1
                    self.score += effect  # score + (-1) = score-1
                vote = PostVote(user_id=user.id, post_id=self.id, author_id=self.author.id,
                                effect=effect, emoji=emoji)
                # upvotes do not increase reputation in low quality communities
                with app_pkg.redis_client.lock(f"lock:user:{self.user_id}", timeout=10, blocking_timeout=6):
                    db.session.execute(text('UPDATE "user" SET reputation = reputation + :effect WHERE id = :user_id'),
                                       {'effect': reputation_delta(0.0, effect,
                                                                   self.community.low_quality),
                                        'user_id': self.user_id})
                    db.session.commit()
                db.session.add(vote)

                count_vote_cast(user.id)   # keep track of how many votes this user has cast today

            if emoji or emoji == '-1' or had_emoji:
                db.session.commit()
                self.update_reaction_cache()

            # Calculate new ranking values
            # posted_at, not created_at: a backfilled post arrives long after it was published
            self.ranking = self.post_ranking(self.spicy_score() + self.reply_count, self.posted_at)
            self.ranking_scaled = self.ranking + self.community.scale_by()

            db.session.commit()

            if user.is_local():
                with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                    stamp_activity(user)
                    db.session.commit()
                cache.delete_memoized(recently_upvoted_posts, user.id)
                cache.delete_memoized(recently_downvoted_posts, user.id)
        return undo

    def move_to(self, community: Community):
        self.community_id = community.id
        self.instance_id = community.instance_id
        self.flair.clear()
        db.session.execute(text('UPDATE post_reply SET community_id = :community_id, instance_id = :instance_id WHERE post_id = :post_id'),
                           {'community_id': community.id, 'instance_id': community.instance_id, 'post_id': self.id})

    def update_reaction_cache(self):
        rows = reaction_rows(PostVote, PostVote.post_id == self.id)

        self.emoji_reactions = [
            {
                "url": url if url else '',  # None for unicode emoji, URL for custom emoji
                "token": emoji,  # The actual emoji value (unicode or :token:)
                "authors": authors,
                "count": count,
            }
            for emoji, url, count, authors in rows
        ]

    def update_boost_cache(self):
        """Rebuilds `post_boosts`, the boosters kept on the post so a listing need not query them; call it after a boost
        is added or taken back. The caller commits."""
        rows = db.session.query(PostBoost.user_id, User.ap_id, User.user_name, PostBoost.created_at). \
            join(User, User.id == PostBoost.user_id). \
            filter(PostBoost.post_id == self.id). \
            order_by(PostBoost.created_at.desc()).all()
        self.post_boosts = boost_cache_entries(rows)


class PostReply(db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    domain_id = db.Column(db.Integer, db.ForeignKey('domain.id'), index=True)
    image_id = db.Column(db.Integer, db.ForeignKey('file.id'), index=True)
    parent_id = db.Column(db.Integer, index=True)
    root_id = db.Column(db.Integer, index=True)
    depth = db.Column(db.Integer, default=0)
    path = db.Column(MutableList.as_mutable(ARRAY(db.Integer)), index=True)
    child_count = db.Column(db.Integer, default=0)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    body_html_safe = db.Column(db.Boolean, default=False)
    score = db.Column(db.Integer, default=0, index=True)  # used for 'top' sorting
    indexable = db.Column(db.Boolean, default=True, index=True)
    nsfw = db.Column(db.Boolean, default=False, index=True)
    content_warning = db.Column(db.Text)  # a peer's `summary`, shown collapsed above the body
    # Upstream's, neither read nor written here, and kept so that upstream's migrations still apply: `visibility`
    # decides who may see it.
    private = db.Column(db.Boolean, default=False, index=True)
    visibility = db.Column(db.String(10), default='public', server_default='public', nullable=False, index=True)
    distinguished = db.Column(db.Boolean, default=False)
    notify_author = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, index=True, default=utcnow) # this is when the post arrived here
    posted_at = db.Column(db.DateTime, index=True, default=utcnow)  # this is when the original server created it
    deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_by = db.Column(db.Integer, index=True)
    replies_enabled = db.Column(db.Boolean, default=True)
    sticky = db.Column(db.Boolean, default=False, index=True)
    ip = db.Column(db.String(50))
    from_bot = db.Column(db.Boolean, default=False, index=True)
    up_votes = db.Column(db.Integer, default=0)
    down_votes = db.Column(db.Integer, default=0)
    ranking = db.Column(db.Float, default=0.0, index=True)  # used for 'hot' sorting
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'), index=True)
    edited_at = db.Column(db.DateTime)
    reports = db.Column(db.Integer, default=0)  # how many times this post has been reported. Set to -1 to ignore reports
    answer = db.Column(db.Boolean, default=False)   # this comment was designated as the best answer to a question
    emoji_reactions = db.Column(db.JSON)            # a cache of the emoji reactions a post has received, to avoid joins
    collapsible = db.Column(db.Boolean, default=True)

    ap_id = db.Column(db.String(255), index=True, unique=True)
    quote_ap_id = db.Column(db.String(255))  # the id this inbound object quotes (FEP-044f quote or a legacy key)
    language_variants = db.Column(JSONB)  # {code: {title, body_html, cw}} for each non-default language a peer sent
    ap_create_id = db.Column(db.String(255))
    ap_announce_id = db.Column(db.String(255))
    ap_updated = db.Column(db.DateTime)  # When the remote instance edited the PostReply. Useful when local instance has been offline and a flurry of potentially out of order updates are coming in.

    search_vector = db.Column(TSVectorType('body', auto_index=False))

    author = db.relationship('User', lazy='joined', foreign_keys=[user_id], single_parent=True, overlaps="post_replies")
    community = db.relationship('Community', lazy='joined', overlaps='replies', foreign_keys=[community_id])
    language = db.relationship('Language', foreign_keys=[language_id], lazy='joined')
    image = db.relationship('File', foreign_keys=[image_id], cascade='all, delete')
    modlog = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.reply_id", back_populates='reply')
    votes = db.relationship('PostReplyVote', lazy='dynamic', backref='reply', cascade='all, delete-orphan', passive_deletes=True)
    bookmarks = db.relationship('PostReplyBookmark', backref='reply', cascade='all, delete-orphan')

    # not federated: stays on its own domain
    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # only signed-in readers see it (ATProto !no-unauthenticated)
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')

    __table_args__ = (
        db.Index(
            'ix_post_reply_community_id_not_deleted',
            'community_id',
            postgresql_where=db.text('deleted = false')
        ),
        db.Index(
            'idx_post_reply_fts',
            'search_vector',
            postgresql_using='gin'
        ),
        db.Index(
            'idx_post_reply_path',
            'path',
            postgresql_using='gin'
        ),
        db.Index(
            'ix_post_reply_community_posted_bot',
            'community_id', 'posted_at',
            postgresql_where=db.text('from_bot = false')
        ),
        db.Index(  # the user outbox, newest first
            'ix_post_reply_user_posted',
            'user_id', desc('posted_at').nulls_last(),
            postgresql_where=db.text('deleted = false')
        ),
    )

    def language_code(self):
        if self.language_id:
            return self.language.code
        else:
            return 'en'

    def language_name(self):
        if self.language_id:
            return self.language.name
        else:
            return 'English'

    def is_local(self):
        return self.ap_id is None or is_hosted_url(self.ap_id)  # its owner's domain may be a sister

    @classmethod
    def get_by_ap_id(cls, ap_id):
        return db.session.query(cls).filter_by(ap_id=ap_id).first()

    def profile_id(self):
        if self.ap_id:
            return self.ap_id
        else:
            return f"{federation_base(self)}/comment/{self.id}"

    def public_url(self):
        return self.profile_id()

    def posted_at_localized(self, locale):
        try:
            return pendulum.instance(self.posted_at).diff_for_humans(locale=locale)
        except ValueError:
            return pendulum.instance(self.posted_at).diff_for_humans(locale='en')

    # the ap_id of the parent object, whether it's another PostReply or a Post
    def in_reply_to(self):
        if self.parent_id is None:
            return self.post.ap_id
        else:
            parent = db.session.get(PostReply, self.parent_id)
            return parent.ap_id

    # the AP profile of the person who wrote the parent object, which could be another PostReply or a Post
    def to(self):
        if self.parent_id is None:
            return self.post.author.public_url()
        else:
            parent = db.session.get(PostReply, self.parent_id)
            return parent.author.public_url()

    def tags_for_activitypub(self):
        return_value = []
        # include emojis used in body text
        if self.body and ':' in self.body:
            EMOJI_RE = re.compile(r':([a-z0-9_+-]{1,48}):', re.IGNORECASE)
            tokens = {
                f':{m.group(1).lower()}:'
                for m in EMOJI_RE.finditer(self.body)
            }

            if tokens:
                # one per token (custom_emoji): ours first, matched in any case (a remote ':Blobhaj_Knife:')
                emojis = db.session.query(Emoji).filter(func.lower(Emoji.token).in_(tokens)).\
                    order_by(Emoji.instance_id, Emoji.id).all()
                sent = set()
                for emoji in emojis:
                    if emoji.token.lower() in sent:
                        continue
                    sent.add(emoji.token.lower())
                    return_value.append({
                        'type': 'Emoji',
                        'name': emoji.token,
                        'icon': {
                            'type': 'Image',
                            'mediaType': guess_mime_type(emoji.url),  # or store this in DB
                            'url': storefront.link_on(emoji.url, federation_base(self)),  # our files, on the author's domain
                        },
                    })

        return return_value

    def delete_dependencies(self, cache_urls=None):
        """
        Handle non-cascading deletes and special cleanup.
        Note: PostReplyBookmark and PostReplyVote are now handled by cascade='all, delete-orphan'

        `cache_urls` collects the URLs to purge, as in `Post.delete_dependencies`.
        """
        owns_cache_urls = cache_urls is None
        if owns_cache_urls:
            cache_urls = []

        # Reminders should be deleted (no relationship defined, small table)
        db.session.query(Reminder).filter(Reminder.reminder_destination == self.id, Reminder.reminder_type == 2).delete()

        # ModLog entries should be preserved with NULL reply_id
        db.session.query(ModLog).filter(ModLog.reply_id == self.id).update({ModLog.reply_id: None})

        # Reports should be deleted (small table, not worth adding cascade)
        db.session.query(Report).filter(Report.suspect_post_reply_id == self.id).delete()

        # Handle file deletion from disk before cascade deletes the File record
        if self.image_id and self.image:
            self.image.delete_from_disk(cache_urls=cache_urls)
        if owns_cache_urls and cache_urls:
            flush_cdn_cache(cache_urls)

    def child_replies(self):
        """The replies directly under this one, deleted ones included."""
        return db.session.query(PostReply).filter_by(parent_id=self.id).all()

    def has_replies(self, include_deleted=False):
        if include_deleted:
            reply = db.session.query(PostReply).filter_by(parent_id=self.id).first()
        else:
            reply = db.session.query(PostReply).filter_by(parent_id=self.id).filter(PostReply.deleted == False).first()
        return reply is not None

    def has_been_reported(self):
        return self.reports > 0 and current_user.is_authenticated and self.community.is_moderator()

    def blocked_by_content_filter(self, content_filters, user_id):
        """The title of the first of the user's keyword filters that the reply's text matches, else False. Your own
        reply is never filtered."""
        if self.user_id == user_id:
            return False

        # a viewer may be shown a language variant, so its text is filtered too
        texts = [self.body or ''] + [html_to_text(v['body_html']) for v in (self.language_variants or {}).values()]
        return matching_filter(content_filters, '\n'.join(texts))

    def notify_new_replies(self, user_id: int) -> bool:
        existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == self.id,
                                                                      NotificationSubscription.user_id == user_id,
                                                                      NotificationSubscription.type == NOTIF_REPLY).first()
        return existing_notification is not None

    def vote(self, user: User, vote_direction: str, emoji: str):
        if vote_direction == 'downvote':
            if author_blocks_voter(self.author, user):
                return None
        with vote_lock(self):
            existing_vote = db.session.query(PostReplyVote).filter_by(user_id=user.id, post_reply_id=self.id).first()
            had_emoji = existing_vote is not None and existing_vote.emoji is not None
            if vote_direction == 'reversal':  # api sends '1' for upvote, '-1' for downvote, and '0' for reversal
                if existing_vote:
                    if existing_vote.effect == 1:
                        vote_direction = 'upvote'
                    elif existing_vote.effect == -1:
                        vote_direction = 'downvote'
                    else:
                        return None  # no point reversing a vote with no effect
                else:
                    return None      # cannot reverse non-existent vote
            if vote_direction != 'upvote' and vote_direction != 'downvote':
                raise ValueError(f'unresolvable vote direction: {vote_direction!r}')
            undo = None
            if existing_vote:
                # If emoji is provided and vote direction matches existing vote, just update the emoji
                if emoji and ((existing_vote.effect > 0 and vote_direction == 'upvote') or
                             (existing_vote.effect < 0 and vote_direction == 'downvote')):
                    existing_vote.emoji = emoji
                    db.session.commit()
                    self.update_reaction_cache()
                    db.session.commit()
                    return None  # No undo, vote stays as-is with new emoji

                # the old vote's worth is taken back and the new one's added, as in `Post.vote`
                same_direction = (existing_vote.effect > 0) == (vote_direction == 'upvote')
                new_effect = 0.0 if same_direction else -existing_vote.effect
                with app_pkg.redis_client.lock(f"lock:user:{self.user_id}", timeout=10, blocking_timeout=6):
                    db.session.execute(text('UPDATE "user" SET reputation = reputation + :effect WHERE id = :user_id'),
                                       {'effect': reputation_delta(existing_vote.effect, new_effect,
                                                                   self.community.low_quality),
                                        'user_id': self.user_id})
                    db.session.commit()
                if existing_vote.effect > 0:  # previous vote was up
                    if vote_direction == 'upvote':  # new vote is also up, so remove it
                        db.session.delete(existing_vote)
                        db.session.commit()
                        self.up_votes -= 1
                        self.score -= 1
                        undo = 'Like'
                    else:  # new vote is down while previous vote was up, so reverse their previous vote
                        existing_vote.effect = -1
                        existing_vote.emoji = emoji
                        db.session.commit()
                        self.up_votes -= 1
                        self.down_votes += 1
                        self.score -= 2
                else:  # previous vote was down
                    if vote_direction == 'downvote':  # new vote is also down, so remove it
                        db.session.delete(existing_vote)
                        db.session.commit()
                        self.down_votes -= 1
                        self.score += 1
                        undo = 'Dislike'
                    else:  # new vote is up while previous vote was down, so reverse their previous vote
                        existing_vote.effect = 1
                        existing_vote.emoji = emoji
                        db.session.commit()
                        self.up_votes += 1
                        self.down_votes -= 1
                        self.score += 2
            else:
                effect = 1
                if vote_direction == 'upvote':
                    self.up_votes += 1
                else:
                    effect = effect * -1
                    self.down_votes += 1
                self.score += effect
                vote = PostReplyVote(user_id=user.id, post_reply_id=self.id, author_id=self.author.id,
                                     effect=effect, emoji=emoji)
                # upvotes do not increase reputation in low quality communities
                with app_pkg.redis_client.lock(f"lock:user:{self.user_id}", timeout=10, blocking_timeout=6):
                    db.session.execute(text('UPDATE "user" SET reputation = reputation + :effect WHERE id = :user_id'),
                                       {'effect': reputation_delta(0.0, effect,
                                                                   self.community.low_quality),
                                        'user_id': self.user_id})
                    db.session.commit()
                db.session.add(vote)

                count_vote_cast(user.id)   # keep track of how many votes this user has cast today

            if emoji or emoji == '-1' or had_emoji:
                db.session.commit()
                self.update_reaction_cache()

            # Calculate the new ranking value
            self.ranking = wilson_confidence_lower_bound(self.up_votes, self.down_votes)
            db.session.commit()
            if user.is_local():
                with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                    stamp_activity(user)
                    db.session.commit()
                cache.delete_memoized(recently_upvoted_post_replies, user.id)
                cache.delete_memoized(recently_downvoted_post_replies, user.id)
        return undo

    def update_reaction_cache(self):
        rows = reaction_rows(PostReplyVote, PostReplyVote.post_reply_id == self.id)

        self.emoji_reactions = [
            {
                "url": url if url else '',  # None for unicode emoji, URL for custom emoji
                "token": emoji,  # The actual emoji value (unicode or :token:)
                "authors": authors,
                "count": count,
            }
            for emoji, url, count, authors in rows
        ]


class ScheduledPost(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    image_id = db.Column(db.Integer, db.ForeignKey('file.id'), index=True)
    domain_id = db.Column(db.Integer, db.ForeignKey('domain.id'), index=True)
    licence_id = db.Column(db.Integer, db.ForeignKey('licence.id'), index=True)
    title = db.Column(db.String(255))
    url = db.Column(db.String(2048))
    body = db.Column(db.Text)
    microblog = db.Column(db.Boolean, default=False)
    nsfw = db.Column(db.Boolean, default=False, index=True)
    nsfl = db.Column(db.Boolean, default=False, index=True)
    sticky = db.Column(db.Boolean, default=False, index=True)
    indexable = db.Column(db.Boolean, default=True)
    from_bot = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, index=True, default=utcnow)
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'), index=True)
    scheduled_for = db.Column(db.DateTime, index=True)  # The first (or only) occurrence of this post
    repeat = db.Column(db.String(20), default='')  # 'daily', 'weekly', 'monthly'. Empty string = no repeat, just post once.

    @classmethod
    def new(cls, user, community: Community, request_json: dict):
        ...


class Domain(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), index=True)
    post_count = db.Column(db.Integer, default=0)
    banned = db.Column(db.Boolean, default=False, index=True)  # Domains can be banned site-wide (by admin) or DomainBlock'ed by users
    notify_mods = db.Column(db.Boolean, default=False, index=True)
    notify_admins = db.Column(db.Boolean, default=False, index=True)
    post_warning = db.Column(db.String(512))
    warning_type = db.Column(db.Integer, default=0)             # 0 = warning, 1 = helpful context, 2 = recommendation

    def blocked_by(self, user):
        block = DomainBlock.query.filter_by(domain_id=self.id, user_id=user.id).first()
        return block is not None

    def purge_content(self):
        cache_urls = []
        posts = Post.query.filter_by(domain_id=self.id).all()
        for post in posts:
            post.delete_dependencies(cache_urls=cache_urls)
            db.session.delete(post)
        db.session.commit()
        if cache_urls:
            flush_cdn_cache(cache_urls)

    def type_to_class(self):
        if self.warning_type is None or self.warning_type == 0:
            return 'fe-warning red'
        elif self.warning_type == 1:
            return 'fe-context green'
        elif self.warning_type == 2:
            return 'fe-recommended red'
        return ''


class DomainBlock(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    domain_id = db.Column(db.Integer, db.ForeignKey('domain.id'), primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class CommunityBlock(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class CommunityDeletion(db.Model):
    """An admin's deletion of a community, waiting out its grace period. The community is hidden
    (banned) until `due_at`, when the daily job deletes it for good; until then an admin may restore it, and
    `was_banned` is what `banned` goes back to."""
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'), primary_key=True)
    requested_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    reason = db.Column(db.Text, nullable=False, default='', server_default='')
    was_banned = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    due_at = db.Column(db.DateTime, nullable=False, index=True)

    community = db.relationship('Community', lazy='joined')


def recount_subscribers(communities: list[Community], session) -> None:
    """Count the communities' members afresh: subscriptions_count is those with an account here, and a local community's
    total_subscriptions_count is everyone; a remote one's total comes from its own server. Bots and banned people are
    left out. For the nightly count and for changes too large, or too uncertain, for Community.count_subscriber. Give
    several in id order, so two callers cannot deadlock. The caller commits."""
    if not communities:
        return
    session.flush()
    counts = {community_id: (total, local) for community_id, total, local in session.query(
        CommunityMember.community_id, func.count(), func.count().filter(User.ap_id.is_(None))).join(
        User, User.id == CommunityMember.user_id).filter(
        CommunityMember.community_id.in_([community.id for community in communities]), CommunityMember.is_banned == False, User.bot == False,
        User.banned == False).group_by(CommunityMember.community_id)}
    for community in communities:
        total, community.subscriptions_count = counts.get(community.id, (0, 0))
        if community.is_local():
            community.total_subscriptions_count = total


class CommunityMember(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), primary_key=True)
    is_moderator = db.Column(db.Boolean, default=False)
    is_owner = db.Column(db.Boolean, default=False)
    is_banned = db.Column(db.Boolean, default=False, index=True)
    notify_new_posts = db.Column(db.Boolean, default=False)
    joined_via_feed = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    # what the member's home feed draws from it: 0 the Joined feed, 1 the Quiet view, 2 neither
    feed_level = db.Column(db.SmallInteger, nullable=False, default=0, server_default='0')

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')

    __table_args__ = (
        db.Index('ix_community_member_community_banned', 'community_id', 'is_banned'),
    )


class ServerViewMember(db.Model):
    """A user who joined a server view (/c/microblogs@<host>): that server's public microblogs reach their Subscribed
    feed. Local only; nothing federates."""

    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id', ondelete='CASCADE'), primary_key=True,
                            index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class CommunityFavorite(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), primary_key=True)


class CommunityWikiPage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    slug = db.Column(db.String(100), index=True)
    title = db.Column(db.String(255))
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
    edited_at = db.Column(db.DateTime, default=utcnow)
    who_can_edit = db.Column(db.Integer, default=0)
    revisions = db.relationship('CommunityWikiPageRevision', backref=db.backref('page'), cascade='all,delete',
                                lazy='dynamic')

    def can_edit(self, user: User, community: Community):
        """Whether `user` may change, revert or delete this page of `community`, by its "Who can edit" setting. Nobody
        banned from the community may, whatever the setting, nor, in a private community, anyone but its members."""
        # Every caller takes the community from the URL and the page from an id, so check here that they belong
        # together, or a moderator of one community could edit another's wiki.
        if community is None or self.community_id != community.id:
            return False
        if user.is_anonymous:
            return False
        if db.session.query(CommunityBan).filter_by(user_id=user.id, community_id=community.id).first() is not None:
            return False
        if community.private and not community.is_member(user):
            return False
        # its own moderators', not an instance role's, Admin included
        moderates = community.is_moderator(user)
        if self.who_can_edit == 0:
            if moderates:
                return True
        elif self.who_can_edit == 1:
            if moderates or user.trustworthy():
                return True
        elif self.who_can_edit == 2:
            if moderates or user.trustworthy() or community.is_member(user):
                return True
        elif self.who_can_edit == 3:
            return True
        return False


class CommunityWikiPageRevision(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    wiki_page_id = db.Column(db.Integer, db.ForeignKey('community_wiki_page.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    title = db.Column(db.String(255))
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    edited_at = db.Column(db.DateTime, default=utcnow)

    author = db.relationship('User', lazy='joined', foreign_keys=[user_id])


class UserFollower(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    local_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    remote_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    is_accepted = db.Column(db.Boolean)              # None = request sent. True = accepted. False = Rejected
    is_inward = db.Column(db.Boolean, default=True, index=True)  # true = remote user is following a local one
    created_at = db.Column(db.DateTime, default=utcnow)


# people banned from communities
class CommunityBan(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)  # person who is banned, not the banner
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), primary_key=True)
    banned_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    reason = db.Column(db.String(256))
    created_at = db.Column(db.DateTime, default=utcnow)
    ban_until = db.Column(db.DateTime)


class UserNote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    target_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    body = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)


class UserExtraField(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    label = db.Column(db.String(1024))
    text = db.Column(db.String(1024))
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    verified_at = db.Column(db.DateTime)  # its link links back with rel="me", as this site last checked
    checked_at = db.Column(db.DateTime)


class ProfilePin(db.Model):
    """A post its author pinned to their profile, federated as the actor's `featured`."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'post_id', name='uq_profile_pin_user_post'),)


class ProfileFeature(db.Model):
    """An item of a person's featured section (local only): a heading, a post, a community, a feed or a
    link. `target_id` names the post, community or feed; a target since gone is left out when shown."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    kind = db.Column(db.String(12), nullable=False)
    target_id = db.Column(db.Integer)
    url = db.Column(db.String(1024))
    title = db.Column(db.String(255))


class UserBlock(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    blocked_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    blocked_via_blocklist = db.Column(db.Boolean, default=False)


class FollowedTag(db.Model):
    """`user_id` follows the hashtag `tag_id` (Mastodon's followed tags): its posts join their Mastodon home
    timeline."""
    __tablename__ = 'followed_tag'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    tag_id = db.Column(db.Integer, db.ForeignKey('tag.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class FeaturedTag(db.Model):
    """A hashtag `user_id` features on their profile (Mastodon's featured tags), kept on this server."""
    __tablename__ = 'featured_tag'
    __table_args__ = (db.UniqueConstraint('user_id', 'tag_id', name='uq_featured_tag_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    tag_id = db.Column(db.Integer, db.ForeignKey('tag.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class Endorsement(db.Model):
    """`user_id` features the account `target_id` on their profile (Mastodon's endorsements, its account
    pins), kept on this server. Shown only while they follow it, as Mastodon drops an endorsement with the follow."""
    __tablename__ = 'endorsement'
    __table_args__ = (db.UniqueConstraint('user_id', 'target_id', name='uq_endorsement_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    target_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class ThreadMute(db.Model):
    """`user_id` muted the thread of post `post_id` (Mastodon's conversation mute): no notification of a
    reply or mention anywhere in it reaches them. The thread stays in every listing."""
    __tablename__ = 'thread_mute'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @staticmethod
    def muted(user_id: int, post_id: int) -> bool:
        """Whether `user_id` muted the thread of `post_id`: asked by every notification of a reply in it."""
        return db.session.query(ThreadMute.user_id).filter_by(user_id=user_id, post_id=post_id).first() is not None


class AccountWarning(db.Model):
    """An admin's moderation action on `target_user_id` with their words (Mastodon's AccountWarning), shown to the
    account itself (app.shared.account_state). `action` is Mastodon's: none (a warning alone), disable, sensitive,
    silence, suspend."""
    __tablename__ = 'account_warning'
    id = db.Column(db.Integer, primary_key=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    action = db.Column(db.String(16), nullable=False)
    text = db.Column(db.Text, nullable=False, default='', server_default='')
    report_id = db.Column(db.Integer, db.ForeignKey('report.id', ondelete='SET NULL'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class UserMute(db.Model):
    """`muter_id` muted `muted_id` until `expires_at` (None: until unmuted): their posts and comments leave the muter's
    timelines, and with `notifications` their notifications too. Unlike a block, the muted can still see, reply to and
    follow the muter."""
    __tablename__ = 'user_mute'
    __table_args__ = (db.UniqueConstraint('muter_id', 'muted_id', name='uq_user_mute_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    muter_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    muted_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    notifications = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class Settings(db.Model):
    name = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(1024))


class Interest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50))
    communities = db.Column(db.Text)


class CommunityJoinRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(UUID(as_uuid=True), index=True, default=uuid.uuid4)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    joined_via_feed = db.Column(db.Boolean, default=False)


class UserFollowRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(UUID(as_uuid=True), index=True, default=uuid.uuid4)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    follow_id = db.Column(db.Integer, db.ForeignKey('user.id'))


class UserRegistration(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    answer = db.Column(db.String(512))
    status = db.Column(db.Integer, default=0, index=True)  # 0 = unapproved, 1 = approved
    created_at = db.Column(db.DateTime, default=utcnow)
    approved_at = db.Column(db.DateTime)
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    warning = db.Column(db.String(100))
    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')

    def search_similar_names(self):
        similar = User.query.filter(or_(func.lower(User.user_name) == self.user.user_name.lower(),
                                        User.title == self.user.title), User.id != self.user.id)
        similar = local_only.without_local_only_actors(similar, User)
        return similar.order_by(desc(User.banned)).order_by(User.reputation).limit(15)


class PostVote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True)
    effect = db.Column(db.Float, index=True)
    emoji = db.Column(db.String(50))
    # True while peers hold a Like for this vote; False after a Dislike or Undo; NULL = never federated
    federated_like = db.Column(db.Boolean, nullable=True)
    # a public upvote a Bluesky identity may like; a private vote never is
    atproto_like = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    created_at = db.Column(db.DateTime, default=utcnow)

    __table_args__ = (
        Index('ix_post_vote_user_id_id_desc', 'user_id', desc('id')),
        db.Index(
            'ix_post_vote_post_created',
            'post_id', 'created_at'
        ),
        db.Index('ix_post_vote_created', 'created_at'),
        db.Index('ix_post_vote_post_id_user_id', 'post_id', 'user_id'),  # for finding an existing vote in Post.vote()
    )


class PostReplyVote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)  # who voted
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)  # the author of the reply voted on - who's reputation is affected
    post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id', ondelete='CASCADE'), index=True)
    effect = db.Column(db.Float)
    emoji = db.Column(db.String(50))
    # True while peers hold a Like for this vote; False after a Dislike or Undo; NULL = never federated
    federated_like = db.Column(db.Boolean, nullable=True)
    # a public upvote a Bluesky identity may like; a private vote never is
    atproto_like = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    created_at = db.Column(db.DateTime, default=utcnow)

    __table_args__ = (
        Index('ix_post_reply_vote_user_id_id_desc', 'user_id', desc('id')),
        db.Index(
            'ix_post_reply_vote_reply_created',
            'post_reply_id', 'created_at'
        ),
        db.Index('ix_post_reply_vote_created', 'created_at'),
        db.Index('ix_post_reply_vote_post_reply_id_user_id', 'post_reply_id', 'user_id'),  # for finding an existing vote in PostReply.vote()
    )


# save every activity to a log, to aid debugging
class ActivityPubLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    direction = db.Column(db.String(3))  # 'in' or 'out'
    activity_id = db.Column(db.String(256), index=True)
    activity_type = db.Column(db.String(50))  # e.g. 'Follow', 'Accept', 'Like', etc
    activity_json = db.Column(db.Text)  # the full json of the activity
    result = db.Column(db.String(10))  # 'success' or 'failure'
    exception_message = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)


class Filter(db.Model):
    """A person's keyword filter: its keywords, one to a line, the places it applies and whether it hides what it catches
    or puts a warning over it. `anywhere_keywords` holds, in lower case, those of the keywords that match inside a longer
    word; only a Mastodon app sets it. Read the keywords with keyword_list, which carries that with each."""
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(50))
    filter_home = db.Column(db.Boolean, default=True)
    filter_posts = db.Column(db.Boolean, default=True)
    filter_replies = db.Column(db.Boolean, default=False)
    hide_type = db.Column(db.Integer, default=0)  # 0 = hide with warning, 1 = hide completely
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    expire_after = db.Column(db.Date)
    keywords = db.Column(db.String(500))
    anywhere_keywords = db.Column(ARRAY(db.String), nullable=False, default=list, server_default='{}')

    @staticmethod
    def _lines(keywords: str | None) -> list[str]:
        """The keywords in a filter's text: its lines without the blank ones, which would match nearly any text."""
        return [line.strip() for line in (keywords or '').splitlines() if line.strip()]

    @validates('keywords')
    def _forget_removed_keywords(self, _key, keywords):
        """Whenever the text changes, wherever that is done, a keyword no longer in it stops being marked as matching
        anywhere, so writing it again later starts from whole words."""
        kept = {line.lower() for line in self._lines(keywords)}
        self.anywhere_keywords = [keyword for keyword in self.anywhere_keywords or [] if keyword in kept]
        return keywords

    def keyword_list(self) -> list[str]:
        """The keywords in order, as written; an AnywhereKeyword for each that matches inside words."""
        anywhere = set(self.anywhere_keywords or [])
        return [AnywhereKeyword(line) if line.lower() in anywhere else line for line in self._lines(self.keywords)]

    def set_keywords(self, keywords: list[str]) -> None:
        """Keep these keywords, in this order, each matching as its type says. For callers that hold them as
        keyword_list gives them; one that has only text assigns `keywords`."""
        self.keywords = '\n'.join(keywords)
        self.anywhere_keywords = sorted({str(keyword.lower()) for keyword in keywords
                                         if isinstance(keyword, AnywhereKeyword)})

    def keywords_string(self):
        if self.keywords is None or self.keywords == '':
            return ''
        split_keywords = [kw.strip() for kw in self.keywords.split('\n')]
        return ', '.join(split_keywords)


class Role(db.Model):
    """A named bundle of permissions. Exactly one role is `built_in`: Admin, which implicitly holds every permission and
    is found by that flag, never by its name or id. Every other role is an admin's to edit."""
    __table_args__ = (
        Index('uq_role_name_lower', func.lower(text('name')), unique=True),
        Index('uq_role_one_built_in', 'built_in', unique=True, postgresql_where=text('built_in')),
    )
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50))
    built_in = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    listed_publicly = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # on profiles
    # Its holders are named as the site's moderators: on /about and beside the admins in the API's site document.
    listed_on_about = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    description = db.Column(db.String(512))
    created_at = db.Column(db.DateTime, default=utcnow, server_default=text("timezone('utc', now())"))
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, server_default=text("timezone('utc', now())"))
    permissions = db.relationship('RolePermission', cascade='all, delete-orphan')

    @staticmethod
    def admin() -> 'Role | None':
        """The built-in Admin role."""
        return Role.query.filter(Role.built_in.is_(True)).first()


class RolePermission(db.Model):
    """A permission a role holds, on every domain or on those `domains` lists. Limited with none listed reaches nowhere,
    so removing a domain can never widen a role."""
    role_id = db.Column(db.Integer, db.ForeignKey('role.id'), primary_key=True)
    permission = db.Column(db.String, primary_key=True, index=True)
    all_domains = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    domains = db.relationship('RolePermissionDomain', cascade='all, delete-orphan', passive_deletes=True)


class RolePermissionDomain(db.Model):
    """One hosted domain that a role's permission is limited to."""

    __tablename__ = 'role_permission_domain'
    __table_args__ = (db.ForeignKeyConstraint(['role_id', 'permission'],
                                              ['role_permission.role_id', 'role_permission.permission'],
                                              name='fk_role_permission_domain_permission', ondelete='CASCADE'),)
    role_id = db.Column(db.Integer, primary_key=True)
    permission = db.Column(db.String, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_role_permission_domain_site_domain_id',
                                                         ondelete='CASCADE'), primary_key=True)


class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(150))
    url = db.Column(db.String(512))
    read = db.Column(db.Boolean, default=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)  # who the notification should go to
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'))  # the person who caused the notification to happen
    created_at = db.Column(db.DateTime, default=utcnow)
    notif_type = db.Column(db.Integer, default=NOTIF_DEFAULT, index=True)  # see constants.py for possible values: NOTIF_*
    subtype = db.Column(db.String(50), index=True)
    targets = db.Column(db.JSON)
    # Whether it may name a local-only domain's row (app.local_only.notification_stamps, stamped as it is flushed): one
    # that does not is hidden on no storefront, so a count reads only the stamped ones.
    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')

    # for the counts (app.hidden_routes._hidden_counts); declared here so a database built by create_all has it too
    __table_args__ = (Index('ix_notification_user_local_only', 'user_id', postgresql_where=local_only),)


@event.listens_for(Session, 'after_flush')
def stamp_new_notifications(session, flush_context):
    """Stamp `local_only` on each notification this flush inserted, or whose link, targets or author it changed, by
    `app.local_only.notification_stamps`, in one UPDATE of the stamps that changed."""
    new = [row for row in session.new if isinstance(row, Notification)]
    new += [row for row in session.dirty if isinstance(row, Notification) and any(  # one whose link changed too
        inspect(row).attrs[name].history.has_changes() for name in ('url', 'targets', 'author_id'))]
    if not new:
        return
    stamps = local_only.notification_stamps(new, session)
    changed = [(row, stamp) for row, stamp in zip(new, stamps) if row.local_only is not stamp]
    if changed:
        session.execute(text('UPDATE notification SET local_only = (id = ANY(:stamped)) WHERE id = ANY(:ids)'),
                        {'stamped': [row.id for row, stamp in changed if stamp], 'ids': [row.id for row, _ in changed]})
    for row, stamp in changed:
        set_committed_value(row, 'local_only', stamp)


class Report(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    reasons = db.Column(db.String(256))
    description = db.Column(db.String(256))
    status = db.Column(db.Integer, default=0)  # 0 = new, 1 = escalated to admin, 2 = being appealed, 3 = resolved, 4 = discarded
    type = db.Column(db.Integer, default=0)  # 0 = user, 1 = post, 2 = reply, 3 = community, 4 = conversation
    reporter_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    suspect_community_id = db.Column(db.Integer, db.ForeignKey('community.id'))
    suspect_user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    suspect_post_id = db.Column(db.Integer, db.ForeignKey('post.id'))
    suspect_post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id'))
    suspect_conversation_id = db.Column(db.Integer, db.ForeignKey('conversation.id'))
    in_community_id = db.Column(db.Integer, db.ForeignKey('community.id'))
    # the reporter's: mostly tells local (a hosted instance) from remote reports
    source_instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'))
    created_at = db.Column(db.DateTime, default=utcnow)
    updated = db.Column(db.DateTime, default=utcnow)
    targets = db.Column(db.JSON)
    ap_id = db.Column(db.String(255), index=True)  # the inbound Flag's id, so its Undo can find this report
    # deleted from the queue (app.shared.report.delete_report): kept as evidence, left out of every read but one that
    # asks for it (`include_deleted_reports`, the queue's Deleted filter for an instance-wide admin)
    deleted_at = db.Column(db.DateTime, index=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL', name='fk_report_deleted_by'))
    # the admin who took it on (app.shared.report.assign_report)
    assigned_account_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL', name='fk_report_assigned_account'),
                                    index=True)

    # textual representation of self.type
    def type_text(self):
        types = ('User', 'Post', 'Comment', 'Community', 'Conversation')
        if self.type is None:
            return ''
        else:
            return types[self.type]

    def is_local(self, hosted: frozenset[int] | None = None):
        """Whether one of our users made the report. A page listing many reports passes `hosted_instance_ids()`
        read once."""
        return self.source_instance_id in (storefront.hosted_instance_ids() if hosted is None else hosted)


@event.listens_for(Session, 'do_orm_execute')
def _without_deleted_reports(execute_state):
    """Leave deleted reports (app.shared.report.delete_report) out of every ORM read, except one made with the
    execution option `include_deleted_reports`.

    Not propagated to loaders: the hook runs on every load anyway, and a propagated option stays in each loaded
    object's state, which then cannot be pickled for the cache."""
    if execute_state.is_select and not execute_state.is_column_load \
            and not execute_state.execution_options.get('include_deleted_reports', False):
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(Report, Report.deleted_at.is_(None), include_aliases=True,
                                 propagate_to_loaders=False))


class NotificationSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(256))  # to avoid needing to look up the thing subscribed to via entity_id
    type = db.Column(db.Integer, default=0, index=True)  # see constants.py for possible values: NOTIF_*
    entity_id = db.Column(db.Integer, index=True)  # ID of the user, post, community, etc being subscribed to
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)  # To whom this subscription belongs
    created_at = db.Column(db.DateTime, default=utcnow)  # Perhaps very old subscriptions can be automatically deleted


class Poll(db.Model):
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), primary_key=True)
    end_poll = db.Column(db.DateTime)
    mode = db.Column(db.String(10))  # 'single' or 'multiple' determines whether people can vote for one or multiple options
    local_only = db.Column(db.Boolean)
    latest_vote = db.Column(db.DateTime)

    choices = db.relationship('PollChoice', backref='poll', cascade='all, delete-orphan', foreign_keys='PollChoice.post_id', primaryjoin='Poll.post_id==PollChoice.post_id')

    def has_voted(self, user_id):
        existing_vote = PollChoiceVote.query.filter(PollChoiceVote.user_id == user_id,
                                                    PollChoiceVote.post_id == self.post_id).first()
        return existing_vote is not None

    def vote_for_choice(self, choice_id, user_id):
        existing_vote = PollChoiceVote.query.filter(PollChoiceVote.user_id == user_id,
                                                    PollChoiceVote.choice_id == choice_id).first()
        if not existing_vote:
            if self.mode == 'single':  # a new vote replaces this user's earlier one
                for old_vote in self.user_votes(user_id):
                    db.session.get(PollChoice, old_vote.choice_id).num_votes -= 1
                    db.session.delete(old_vote)
            new_vote = PollChoiceVote(choice_id=choice_id, user_id=user_id, post_id=self.post_id)
            db.session.add(new_vote)
            choice = db.session.get(PollChoice, choice_id)
            choice.num_votes += 1
            self.latest_vote = utcnow()
            db.session.commit()

    def user_votes(self, user_id):
        existing_votes = PollChoiceVote.query.filter(PollChoiceVote.user_id == user_id,
                                                     PollChoiceVote.post_id == self.post_id).all()

        if not existing_votes:
            existing_votes = []

        return existing_votes

    def total_votes(self):
        return db.session.execute(text('SELECT SUM(num_votes) as s FROM "poll_choice" WHERE post_id = :post_id'),
                                  {'post_id': self.post_id}).scalar() or 0


class PollChoice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), index=True)
    choice_text = db.Column(db.String(200))
    sort_order = db.Column(db.Integer)
    num_votes = db.Column(db.Integer, default=0)

    votes = db.relationship('PollChoiceVote', backref='choice', cascade='all, delete-orphan')

    def percentage(self, poll_total_votes):
        return math.floor(self.num_votes / poll_total_votes * 100)


class PollChoiceVote(db.Model):
    choice_id = db.Column(db.Integer, db.ForeignKey('poll_choice.id'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class Event(db.Model):
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), primary_key=True)
    start = db.Column(db.DateTime, index=True)
    end = db.Column(db.DateTime)
    timezone = db.Column(db.String(30))
    max_attendees = db.Column(db.Integer, default=0)
    participant_count = db.Column(db.Integer, default=0)
    full = db.Column(db.Boolean, default=False)
    online_link = db.Column(db.String(1024))
    more_info_url = db.Column(db.String(1024))
    join_mode = db.Column(db.String(10), default='free')            # free, restricted, external, invite
    external_participation_url = db.Column(db.String(1024))         # join_made = external: the link to the place to RSVP, e.g. meetup.com
    anonymous_participation = db.Column(db.Boolean, default=False)
    online = db.Column(db.Boolean, default=False)
    buy_tickets_link = db.Column(db.String(1024))
    event_fee_currency = db.Column(db.String(4))
    event_fee_amount = db.Column(db.Float, default=0)
    location = db.Column(db.JSON)


event_user = db.Table('event_user', db.Column('post_id', db.Integer, db.ForeignKey('post.id')),
                      db.Column('user_id', db.Integer, db.ForeignKey('user.id')),
                      db.Column('status', db.Integer),
                      db.Column('participation_message', db.String(200)),
                      db.PrimaryKeyConstraint('post_id', 'user_id'))


class QuoteAuthorization(db.Model):
    """A FEP-044f QuoteRequest this instance Accepted. /quote_boost_auth vouches for these and nothing else."""

    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True)  # the quoted post,
    post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id', ondelete='CASCADE'), index=True)  # or reply
    quoting_uri = db.Column(db.String(1024), index=True)  # the peer's object that quotes it
    approved_at = db.Column(db.DateTime, default=utcnow)


class PostBookmark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class PostReplyBookmark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class ModLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), nullable=True, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), nullable=True, index=True)
    reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id'), nullable=True, index=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    # the domain a scoped grant acted under, or a grant's own domain; NULL for instance-wide
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_mod_log_site_domain_id',
                                                         ondelete='SET NULL'))
    type = db.Column(db.String(10))  # 'mod' or 'admin'
    action = db.Column(db.String(30))  # 'removing post', 'banning from community', etc
    reason = db.Column(db.String(512))
    link = db.Column(db.String(512))
    link_text = db.Column(db.String(512))
    public = db.Column(db.Boolean, default=False)
    remove_data = db.Column(db.Boolean, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    author = db.relationship('User', lazy='joined', foreign_keys=[user_id], back_populates='modlog_actor')
    community = db.relationship('Community', lazy='joined', foreign_keys=[community_id], back_populates='modlog')
    target_user = db.relationship('User', lazy='joined', foreign_keys=[target_user_id], back_populates='modlog_target')
    post = db.relationship('Post', lazy='joined', foreign_keys=[post_id], back_populates='modlog')
    reply = db.relationship('PostReply', lazy='joined', foreign_keys=[reply_id], back_populates='modlog')

    action_map = {
        'add_mod': _l('Added moderator'),
        'remove_mod': _l('Removed moderator'),
        'featured_post': _l('Featured post'),
        'unfeatured_post': _l('Unfeatured post'),
        'delete_post': _l('Deleted post'),
        'restore_post': _l('Un-deleted post'),
        'delete_post_reply': _l('Deleted comment'),
        'restore_post_reply': _l('Un-deleted comment'),
        'delete_community': _l('Deleted community'),
        'restore_community': _l('Restored community'),
        'delete_user': _l('Deleted account'),
        'undelete_user': _l('Restored account'),
        'ban_user': _l('Banned account'),
        'unban_user': _l('Un-banned account'),
        'lock_post': _l('Lock post'),
        'unlock_post': _l('Un-lock post'),
        'lock_post_reply': _l('Lock comment'),
        'unlock_post_reply': _l('Un-lock comment'),
        'move_post': _l('Move post'),
        'edit_post_labels': _l('Changed post labels'),
        'masquerade': _l('Masqueraded as account'),
        'create_role': _l('Created role'),
        'edit_role': _l('Edited role'),
        'delete_role': _l('Deleted role'),
        'grant_role': _l('Granted role'),
        'change_grant_expiry': _l('Changed role expiry'),
        'revoke_role': _l('Revoked role'),
        'grant_expired': _l('Role expired'),
        'edit_offer_roles': _l("Changed a subscription's roles"),
        'link_site': _l('Gave a member a site to run'),
        'unlink_site': _l('Took a site from its member'),
        'freeze_site': _l("Froze a member's site"),
        'restore_site': _l('Gave a frozen site back to its member'),
        'keep_site': _l('Kept a site its member stopped paying for'),
        'correct_site_reason': _l("Corrected why a member's site is frozen"),
        'publish_community_look': _l('Published community theme'),
        'rollback_community_look': _l('Restored an earlier community theme'),
        'remove_community_look': _l('Removed community theme'),
        'create_theme': _l('Created theme'),
        'publish_theme_look': _l("Published a theme's modern look"),
        'rollback_theme_look': _l("Restored an earlier modern look of a theme"),
        'remove_theme_look': _l("Removed a theme's modern look"),
        'rename_theme': _l('Renamed theme'),
        'edit_theme': _l('Edited theme'),
        'retire_theme': _l('Retired theme'),
        'unretire_theme': _l('Un-retired theme'),
        'delete_theme': _l('Deleted theme'),
        'add_theme_file': _l('Added theme file'),
        'remove_theme_file': _l('Removed theme file'),
        'import_theme': _l('Imported theme'),
        'edit_theme_template': _l('Edited theme template'),
        'remove_theme_template': _l('Removed theme template'),
        'edit_theme_script': _l('Edited theme script'),
        'remove_theme_script': _l('Removed theme script'),
        'resolve_report': _l('Resolved report'),
        'ignore_report': _l('Ignored report'),
        'edit_settings': _l('Changed settings'),
        'defederate': _l('Defederated from'),
        'undo_defederate': _l('Stopped defederating from'),
        'edit_defederation': _l('Changed the reason for defederating from'),
        'allow_instance': _l('Allowed federation with'),
        'disallow_instance': _l('Removed from the allowlist'),
        'edit_instance': _l('Edited instance'),
        'approve_registration': _l('Approved registration'),
        'deny_registration': _l('Denied registration'),
        'add_cms_page': _l('Added page'),
        'edit_cms_page': _l('Edited page'),
        'delete_cms_page': _l('Deleted page'),
        'disable_user': _l('Disabled login'),
        'enable_user': _l('Enabled login'),
        'silence_user': _l('Limited account'),
        'unsilence_user': _l('Lifted limit on account'),
        'sensitize_user': _l('Marked media sensitive'),
        'unsensitize_user': _l('Stopped marking media sensitive'),
        'warn_user': _l('Warned account'),
        'reopen_report': _l('Reopened report'),
        'assign_report': _l('Took on report'),
        'unassign_report': _l('Gave up report'),
        'delete_report': _l('Deleted report'),
        'add_ip_block': _l('Blocked IP address'),
        'remove_ip_block': _l('Unblocked IP address'),
        'add_email_domain_block': _l('Blocked e-mail domain'),
        'remove_email_domain_block': _l('Unblocked e-mail domain'),
        'add_email_block': _l('Blocked e-mail address'),
        'remove_email_block': _l('Unblocked e-mail address'),
        'site_hide_post': _l('Hid post from the site'),
        'site_show_post': _l('Showed hidden post again'),
    }

    # Recorded for admins only, whatever the public_modlog setting. Role changes are among them: a grant of a role that
    # is not listed publicly is not public either.
    admin_only_actions = {'masquerade', 'create_role', 'edit_role', 'delete_role', 'grant_role', 'change_grant_expiry',
                          'revoke_role', 'grant_expired', 'edit_offer_roles', 'link_site', 'unlink_site', 'freeze_site',
                          'restore_site', 'keep_site', 'correct_site_reason', 'create_theme', 'rename_theme',
                          'edit_theme', 'retire_theme', 'unretire_theme', 'delete_theme', 'add_theme_file',
                          'remove_theme_file', 'import_theme', 'edit_theme_template', 'remove_theme_template',
                          'edit_theme_script', 'remove_theme_script', 'publish_theme_look', 'rollback_theme_look',
                          'remove_theme_look',
                          # that something was reported is not public, even where the modlog is
                          'resolve_report', 'ignore_report',
                          'edit_settings', 'defederate', 'undo_defederate', 'edit_defederation', 'allow_instance',
                          'disallow_instance', 'edit_instance', 'approve_registration', 'deny_registration',
                          'add_cms_page', 'edit_cms_page', 'delete_cms_page',
                          'disable_user', 'enable_user', 'silence_user', 'unsilence_user', 'sensitize_user',
                          'unsensitize_user', 'warn_user', 'reopen_report', 'assign_report', 'unassign_report', 'delete_report',
                          # the public modlog would name what it hides
                          'site_hide_post', 'site_show_post',
                          'add_ip_block', 'remove_ip_block', 'add_email_domain_block', 'remove_email_domain_block',
                          'add_email_block', 'remove_email_block'}

    def action_to_str(self):
        if self.action in self.action_map:
            return self.action_map[self.action]
        else:
            return self.action

    def get_correct_link(self):
        user_action_list = ["add_mod", "remove_mod", "delete_user", "undelete_user", "ban_user", "unban_user",
                            "masquerade", "grant_role", "change_grant_expiry", "revoke_role", "grant_expired"]

        if self.action in user_action_list and not self.link.startswith("u/"):
            return "u/" + self.link
        else:
            return self.link

IP_BAN_FROM_BAN = 'ban'  # a user ban, or a banned account's new address: the ban's to lift
IP_BAN_FROM_SIGN_UP_BLOCK = 'sign_up_block'  # the sign-up blocks page or Mastodon's ip_blocks: the blocklists'


class IpBan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ip_address = db.Column(db.String(50), index=True)
    notes = db.Column(db.String(150))
    created_at = db.Column(db.DateTime, default=utcnow)
    # who made it, and so who may lift it (app.shared.sign_up_blocks.remove_ip_block)
    source = db.Column(db.String(16), nullable=False, default=IP_BAN_FROM_BAN, server_default=IP_BAN_FROM_BAN)
    ip = db.Column(db.String(50), index=True)  # `ip_address` in the one normal form, kept by `_ip_normal_form`


@event.listens_for(User.email, 'set')
def _email_normal_forms(target, value, oldvalue, initiator):
    """Keeps the columns that address blocks are checked against in step with `User.email`, whoever sets it."""
    target.email_normal_domain = email_address.stored_domain(value)
    target.email_canonical_hash = email_address.canonical_hash(value)


@event.listens_for(IpBan.ip_address, 'set')
def _ip_normal_form(target, value, oldvalue, initiator):
    """Keeps `IpBan.ip` in step with `ip_address`, whoever sets it; an address that cannot be read is kept as written.
    """
    target.ip = email_address.normalised_ip(value) or value


class WatchedWordList(db.Model):
    """A list of the server's watched words, whose name is the automatic tag of content that uses one of them
    (PeerTube's watched words: app.shared.watched_words). Words kept in their one normal form."""
    __tablename__ = 'watched_word_list'
    id = db.Column(db.Integer, primary_key=True)
    list_name = db.Column(db.String(100), nullable=False)
    words = db.Column(ARRAY(db.String(100)), nullable=False, default=list, server_default='{}')
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL',
                                                     name='fk_watched_word_list_created_by'))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, default=utcnow, nullable=False, server_default=db.func.now())

    __table_args__ = (db.Index('ix_watched_word_list_list_name', 'list_name', unique=True),)


class Site(db.Model):
    """The server: what is one thing for every domain it answers on. What each domain configures for itself is its
    `DomainConfig`; reading or writing one of those names here means the default domain's (`SITE_TENANT_COLUMNS`)."""
    id = db.Column(db.Integer, primary_key=True)
    icon_id = db.Column(db.Integer, db.ForeignKey('file.id'))
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    remote_image_cache_days = db.Column(db.Integer, default=30)
    allow_or_block_list = db.Column(db.Integer, default=2)  # 1 = allow list, 2 = block list
    allowlist = db.Column(db.Text, default='')
    blocklist = db.Column(db.Text, default='')
    blocked_phrases = db.Column(db.Text, default='')  # discard incoming content with these phrases
    created_at = db.Column(db.DateTime, default=utcnow)
    updated = db.Column(db.DateTime, default=utcnow)
    last_active = db.Column(db.DateTime, default=utcnow)
    log_activitypub_json = db.Column(db.Boolean, default=False)
    honeypot = db.Column(db.Boolean, default=True)
    allowlist_mode = db.Column(db.Integer, default=0)   # 0 = weak, 1 = strong, 2 = intense
    # secure mode: refuse unsigned AP GETs
    require_signed_fetch = db.Column(db.Boolean, default=False, server_default='false', nullable=False)
    # The default domain, whose configuration every other domain inherits: NULL is the primary domain. Changed only by
    # app.domain_config.make_default, which moves the rows with it.
    default_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_site_default_domain_id'))

    @staticmethod
    def admins() -> List[User]:
        if hasattr(g, 'admin_ids'):
            return db.session.query(User).filter(User.id.in_(tuple(g.admin_ids))).all()
        else:
            # an EXISTS, not a join, so user 1 needs no grant to be listed
            return db.session.query(User).filter_by(deleted=False, banned=False).filter(
                                          or_(User.roles.any(Role.built_in.is_(True)), User.id == 1)).order_by(User.id).all()

    @staticmethod
    def listed_role_holders() -> List[User]:
        """Who /about names as the site's moderators and the API's site document lists beside the admins: each
        instance-wide holder of an ordinary role marked `listed_on_about`. Not `listed_publicly`, which only puts a
        role's name on profiles, as a subscription's badge."""
        return db.session.query(User).filter_by(deleted=False, banned=False).filter(
            User.roles.any(and_(Role.built_in.is_(False), Role.listed_on_about.is_(True)))).order_by(User.id).all()

    def active_now(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= :since AND ap_id is null AND verified is true AND banned is false AND deleted is false"),
            {'since': utcnow() - timedelta(minutes=5)}).scalar()

    def active_daily(self):
        return local_only.active_day(instance_id=storefront.current_instance_id())  # this domain's accounts

    def active_weekly(self):
        return local_only.active_week(instance_id=storefront.current_instance_id())

    def active_monthly(self):
        return local_only.active_month(instance_id=storefront.current_instance_id())

    def active_6monthly(self):
        return local_only.active_half_year(instance_id=storefront.current_instance_id())

    def all_active_6monthly(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= CURRENT_DATE - INTERVAL '6 months' AND banned is false AND deleted is false")).scalar()

    def all_active_monthly(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= CURRENT_DATE - INTERVAL '1 month' AND banned is false AND deleted is false")).scalar()

    def all_active_weekly(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= CURRENT_DATE - INTERVAL '1 week' AND banned is false AND deleted is false")).scalar()

    def all_active_daily(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= CURRENT_DATE - INTERVAL '1 day' AND banned is false AND deleted is false")).scalar()


# class IngressQueue(db.Model):
#    id = db.Column(db.Integer, primary_key=True)
#    waiting_for = db.Column(db.String(255), index=True)         # The AP ID of the object we're waiting to be created before this Activity can be ingested
#    activity_pub_log_id = db.Column(db.Integer, db.ForeignKey('activity_pub_log.id')) # The original Activity that failed because some target object does not exist
#    ap_date_published = db.Column(db.DateTime, default=utcnow)  # The value of the datePublished field on the Activity
#    created_at = db.Column(db.DateTime, default=utcnow)
#    expires = db.Column(db.DateTime, default=utcnow)            # When to give up waiting and delete this row
#
#
@login.user_loader
def load_user(id):
    user = db.session.get(User, int(id))
    # A disabled login (app.shared.account_state) or a blocked address (app.shared.sign_up_blocks) ends every web
    # session it has, however it was signed in.
    return None if user is not None and (user.login_disabled or user_email_refused(user)) else user


class SiteDomain(db.Model):
    """One row per domain the site answers on (a storefront). Exactly one row is the default."""
    __tablename__ = 'site_domain'
    __table_args__ = (
        Index('ix_site_domain_one_primary', 'is_primary', unique=True, postgresql_where=text('is_primary')),
        db.UniqueConstraint('instance_id', name='uq_site_domain_instance_id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(255), unique=True, nullable=False)  # lower-case host name, no scheme or port
    scheme = db.Column(db.String(5), nullable=False, default='https')
    federates = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    is_primary = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    is_onion = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # Its own instance row: row 1 for the default. Set on insert, below.
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id', name='fk_site_domain_instance_id'), nullable=False)
    # Its instance actor's key pair: set on insert for every other domain, below. NULL for the default, whose instance
    # actor signs with Site row 1's. Read on demand by app.federation_urls, never cached.
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    # its own row, unless it is the default domain, whose is the row with no domain
    own_config = db.relationship('DomainConfig', uselist=False, cascade='all, delete-orphan', passive_deletes=True)

    def __init__(self, **kwargs):
        """Also takes the names of DomainConfig's columns, which are written to the domain's configuration row."""
        # Whether it is the primary decides whether it is the default, which decides which configuration row the other
        # arguments write: set it first.
        if 'is_primary' in kwargs:
            self.is_primary = kwargs.pop('is_primary')
        if not self.is_default and 'private_instance' not in kwargs and default_config().private_instance is not False:
            # A new domain is readable without login until it says otherwise, whatever the default domain's private
            # instance says. Where the default domain's is off, it inherits that.
            kwargs['private_instance'] = False
        super().__init__(**kwargs)

    def set_paid_membership(self, paid: bool) -> None:
        """Set whether this domain's members pay. Turning it on dates it: accounts made before then stay free for good.
        Turning it off forgets the date."""
        if paid and not self.paid_membership:
            self.paid_since = utcnow()
        elif not paid:
            self.paid_since = None
        self.paid_membership = paid

    @property
    def is_default(self) -> bool:
        """Whether this is the default domain: the one Site names, else the primary."""
        chosen = chosen_default_id()
        return self.id is not None and self.id == chosen if chosen is not None else bool(self.is_primary)

    def config(self) -> 'DomainConfig':
        """The row this domain's configuration is in, made empty (inheriting everything) the first time it is needed."""
        if self.is_default:
            return default_config()
        if self.own_config is None:
            self.own_config = DomainConfig()
        return self.own_config

    @validates('domain')
    def _set_is_onion(self, key, domain):
        """Keeps `is_onion` in step with the host name."""
        self.is_onion = domain.endswith('.onion')
        return domain

    @validates('federates')
    def _lock_federates(self, key, federates):
        """Refuses a change of `federates` once the domain owns accounts or communities, because local-only content must
        never have federated and federated content must stay so. Free on a new row (no id) or while loading."""
        if self.id is not None and self.federates is not None and federates != self.federates \
                and local_only.domain_has_owners(self.id):
            raise ValueError('A domain with accounts or communities cannot change whether it federates.')
        if federates and self.id is not None and self.is_onion and not self.is_primary:
            raise ValueError(ONION_NEVER_FEDERATES)  # a new row is checked on insert, once every column is set
        return federates


ONION_NEVER_FEDERATES = 'An onion domain never federates: its host is never published to another server.'


def refuse_a_federating_onion(target) -> None:
    """A sister domain on an onion host never federates (an onion's signatures are refused by `federates`); one
    added with no choice made is local-only. A site whose own primary domain is an onion is not a sister."""
    if (target.domain or '').endswith('.onion') and not target.is_primary:
        if target.federates is None:
            target.federates = False
        elif target.federates:
            raise ValueError(ONION_NEVER_FEDERATES)


class DomainConfig(db.Model):
    """One domain's configuration. Read through `app.domain_config`.

    The one row with no `site_domain_id` is the default domain's: the domain Site names, else the primary. In every
    other row a NULL (or '' in a text column) means the default domain's value, except in `OWN_COLUMNS`, which each
    domain holds for itself."""
    __tablename__ = 'domain_config'
    __table_args__ = (
        # one row with no domain: the default domain's
        Index('ix_domain_config_default', text('(site_domain_id IS NULL)'), unique=True,
              postgresql_where=text('site_domain_id IS NULL')),
    )
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_domain_config_site_domain_id',
                                                         ondelete='CASCADE'), unique=True)
    name = db.Column(db.String(256))
    description = db.Column(db.String(256))
    taglines = db.Column(db.Text)  # the modern header's, one a line: each page shows one at random
    sidebar = db.Column(db.Text)
    sidebar_html = db.Column(db.Text)
    about = db.Column(db.Text)
    about_html = db.Column(db.Text)
    legal_information = db.Column(db.Text)
    legal_information_html = db.Column(db.Text)
    tos_url = db.Column(db.String(256))
    source_url = db.Column(db.String(256))  # where this server's source is (AGPL §13; app/project_links.py)
    bug_report_url = db.Column(db.String(256))  # '' for upstream PieFed's
    get_involved_url = db.Column(db.String(256))  # '' for upstream PieFed's
    join_url = db.Column(db.String(256))  # '' for PieFed's sign-up
    contact_email = db.Column(db.String(255))
    logo = db.Column(db.String(40))
    logo_180 = db.Column(db.String(40))
    logo_152 = db.Column(db.String(40))
    logo_32 = db.Column(db.String(40))
    logo_16 = db.Column(db.String(40))
    logo_192 = db.Column(db.String(40))  # the PWA manifest's icons
    logo_512 = db.Column(db.String(40))
    logo_dark = db.Column(db.String(40))  # '' for logo itself
    logo_dark_152 = db.Column(db.String(40))  # '' for logo_152 itself
    default_theme = db.Column(db.String(20))
    default_filter = db.Column(db.String(20))
    default_ui = db.Column(db.String(10))  # 'classic' or 'modern': what visitors and undecided members get
    offer_modern_ui = db.Column(db.Boolean)  # members may choose the modern UI
    show_scores = db.Column(db.String(12))  # 'always' or 'after_vote'
    # whether this domain's "this server" feeds (Local) list every hosted domain's content, not its own alone
    # (app.storefront.local_feed_domains)
    local_feed_all_domains = db.Column(db.Boolean)
    additional_css = db.Column(db.Text)
    additional_js = db.Column(db.Text)
    home_sidebar = db.Column(db.Text)  # box names in order (app/sidebar.py)
    community_sidebar = db.Column(db.Text)
    language_id = db.Column(db.Integer)
    show_inoculation_block = db.Column(db.Boolean)
    registration_mode = db.Column(db.String(20))  # Open, RequireApplication, Closed, ReferralCode
    application_question = db.Column(db.Text)
    auto_decline_referrers = db.Column(db.Text)
    private_instance = db.Column(db.Boolean)
    enable_downvotes = db.Column(db.Boolean)
    enable_gif_reply_rep_decrease = db.Column(db.Boolean)
    enable_chan_image_filter = db.Column(db.Boolean)
    enable_this_comment_filter = db.Column(db.Boolean)
    allow_local_image_posts = db.Column(db.Boolean)
    enable_nsfw = db.Column(db.Boolean)
    enable_nsfl = db.Column(db.Boolean)
    community_creation_admin_only = db.Column(db.Boolean)
    reports_email_admins = db.Column(db.Boolean)
    # Each domain's own, never inherited (OWN_COLUMNS): whether and how its members pay. Who may register is
    # `registration_mode` and who may read `private_instance`, which a sister inherits.
    paid_membership = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # paid: what the first fee is for
    registration_offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', name='fk_domain_config_registration_offer'))
    # whether a valid referral code opens signup here when it is not open to the public
    referral_codes = db.Column(db.Boolean)
    lapse_grace_days = db.Column(db.Integer)  # paid: how long access outlasts a member's subscription
    paid_since = db.Column(db.DateTime)  # when it began charging: accounts made before it are grandfathered
    announcement = db.Column(db.Text)
    announcement_html = db.Column(db.Text)
    registration_approved_email = db.Column(db.Text)
    email_verification = db.Column(db.Boolean)
    captcha_enabled = db.Column(db.Boolean)
    captcha_kind = db.Column(db.String(20))  # 'image' or 'proof'
    choose_topics = db.Column(db.Boolean)
    filter_selection = db.Column(db.Boolean)
    auto_decline_countries = db.Column(db.Text)
    nsfw_country_restriction = db.Column(db.Text)
    referral_generators = db.Column(db.String(20))
    referral_max_per_code = db.Column(db.Integer)
    referral_max_per_user = db.Column(db.Integer)
    meme_comms_low_quality = db.Column(db.Boolean)
    public_modlog = db.Column(db.Boolean)
    enable_report_em_dash_replies = db.Column(db.Boolean)
    limit_one_em_report_per_user = db.Column(db.Boolean)
    ban_posts = db.Column(db.Boolean)
    allow_default_user_add_remote_community = db.Column(db.Boolean)
    allow_video_file_uploads = db.Column(db.String(20))
    allow_audio_file_uploads = db.Column(db.String(20))
    max_video_upload_bytes = db.Column(db.BigInteger)
    max_audio_upload_bytes = db.Column(db.BigInteger)
    max_album_images = db.Column(db.Integer)
    redirect_policy = db.Column(db.String(20))
    enable_instance_chooser = db.Column(db.Boolean)
    elevator_pitch = db.Column(db.Text)
    number_of_admins = db.Column(db.Integer)
    financial_stability = db.Column(db.Boolean)
    daily_backups = db.Column(db.Boolean)


# What each domain holds for itself: never the default domain's. NULL is the default here.
OWN_COLUMNS = {'paid_membership': False, 'registration_offer_id': None, 'referral_codes': True, 'lapse_grace_days': 7,
               'paid_since': None}

# What the default domain starts with. A sister domain's row starts empty, inheriting all.
DEFAULT_DOMAIN_VALUES = {
    'name': None, 'description': None, 'taglines': '', 'sidebar': '', 'sidebar_html': '', 'about': '', 'about_html': '',
    'legal_information': '', 'legal_information_html': '', 'tos_url': None, 'source_url': '', 'bug_report_url': '',
    'get_involved_url': '', 'join_url': '', 'contact_email': '', 'logo': '', 'logo_180': '', 'logo_152': '', 'logo_32': '',
    'logo_16': '', 'logo_192': None, 'logo_512': None, 'logo_dark': '', 'logo_dark_152': '', 'default_theme': '',
    'default_filter': '', 'default_ui': 'classic', 'offer_modern_ui': False, 'show_scores': 'always',
    'local_feed_all_domains': False, 'additional_css': None, 'additional_js': None, 'home_sidebar': '', 'community_sidebar': '',
    'language_id': None, 'show_inoculation_block': True, 'registration_mode': 'Closed', 'application_question': '',
    'auto_decline_referrers': 'rdrama.net\nahrefs.com\nkiwifarms.net\nkiwifarms.st', 'private_instance': True,
    'enable_downvotes': True, 'enable_gif_reply_rep_decrease': False, 'enable_chan_image_filter': False,
    'enable_this_comment_filter': False, 'allow_local_image_posts': True, 'enable_nsfw': False, 'enable_nsfl': False,
    'community_creation_admin_only': False, 'reports_email_admins': True, **OWN_COLUMNS,
}

# Read and written through get_setting and set_setting; a NULL is the caller's default. logo_192 and logo_512 are the
# PWA icons.
SETTING_COLUMNS = (
    'logo_192', 'logo_512', 'announcement', 'announcement_html', 'registration_approved_email', 'email_verification',
    'captcha_enabled', 'captcha_kind', 'choose_topics', 'filter_selection', 'auto_decline_countries',
    'nsfw_country_restriction',
    'referral_generators', 'referral_max_per_code', 'referral_max_per_user', 'meme_comms_low_quality',
    'public_modlog', 'enable_report_em_dash_replies', 'limit_one_em_report_per_user', 'ban_posts',
    'allow_default_user_add_remote_community', 'allow_video_file_uploads', 'allow_audio_file_uploads',
    'max_video_upload_bytes', 'max_audio_upload_bytes', 'max_album_images', 'redirect_policy',
    'enable_instance_chooser', 'elevator_pitch', 'number_of_admins', 'financial_stability', 'daily_backups')
# The default domain's value until an admin sets one. Its row holds a value for each, so no reader's own default is ever
# the one that decides.
SETTING_DEFAULTS = {
    'logo_192': '', 'logo_512': '', 'announcement': '', 'announcement_html': '', 'registration_approved_email': '',
    'email_verification': True, 'captcha_enabled': True, 'captcha_kind': 'image', 'choose_topics': True, 'filter_selection': True,
    'auto_decline_countries': '', 'nsfw_country_restriction': '', 'referral_generators': 'admins',
    'referral_max_per_code': 0, 'referral_max_per_user': 0, 'meme_comms_low_quality': False, 'public_modlog': False,
    'enable_report_em_dash_replies': True, 'limit_one_em_report_per_user': False, 'ban_posts': False,
    'allow_default_user_add_remote_community': True, 'allow_video_file_uploads': 'no', 'allow_audio_file_uploads': 'no',
    'max_video_upload_bytes': 524288000, 'max_audio_upload_bytes': 209715200, 'max_album_images': 4,
    'redirect_policy': 'same_origin', 'enable_instance_chooser': False, 'elevator_pitch': '', 'number_of_admins': 0,
    'financial_stability': False, 'daily_backups': False}
assert set(SETTING_DEFAULTS) == set(SETTING_COLUMNS)
DEFAULT_DOMAIN_VALUES.update(SETTING_DEFAULTS)

TENANT_COLUMNS = tuple(name for name in DEFAULT_DOMAIN_VALUES if name not in OWN_COLUMNS)
# The ones Site's instances still read and write as the default domain's.
SITE_TENANT_COLUMNS = tuple(name for name in TENANT_COLUMNS if name not in SETTING_COLUMNS)

_DEFAULT_CONFIG = 'default_domain_config'


def chosen_default_id() -> int | None:
    """The site_domain row the admin made the default domain (Site row 1's `default_domain_id`), or None: the primary
    domain is the default. Read from the database, not memoised (app.storefront's DomainInfo carries it for requests)."""
    with db.session.no_autoflush:
        return db.session.scalar(select(Site.default_domain_id).where(Site.id == 1))


def default_config() -> DomainConfig:
    """The default domain's configuration row, made with DEFAULT_DOMAIN_VALUES the first time it is needed.

    The session keeps it: the row itself while it is unflushed, so two writes land on the same row, and because the
    identity map holds its objects weakly. A stored one is looked up by id, so a deleted row is never returned."""
    session = db.session()
    kept = session.info.get(_DEFAULT_CONFIG)
    with session.no_autoflush:
        if isinstance(kept, DomainConfig):
            if kept in session and inspect(kept).pending:
                return kept
            kept = inspect(kept).identity[0] if inspect(kept).identity else None
        row = session.get(DomainConfig, kept) if kept is not None else None
        if row is None or row.site_domain_id is not None:
            row = session.query(DomainConfig).filter(DomainConfig.site_domain_id.is_(None)).first()
    if row is None:
        row = DomainConfig(**DEFAULT_DOMAIN_VALUES)
        session.add(row)
    session.info[_DEFAULT_CONFIG] = row
    return row


def _forward(name: str, config):
    """A property for column `name` of the DomainConfig `config(self)` returns."""
    def read(self):
        return getattr(config(self), name)

    def write(self, value):
        setattr(config(self), name, value)
    return property(read, write, doc=f'DomainConfig.{name}')


for _name in SITE_TENANT_COLUMNS:
    setattr(Site, _name, _forward(_name, lambda site: default_config()))


def _own_value(name: str):
    """A property for SiteDomain's own column `name`: its configuration row's value, or the default when unset."""
    def read(self):
        row = default_config() if self.is_default else self.own_config
        value = getattr(row, name) if row is not None else None
        return OWN_COLUMNS[name] if value is None else value

    def write(self, value):
        setattr(self.config(), name, value)
    return property(read, write, doc=f'DomainConfig.{name}')


for _name in OWN_COLUMNS:
    setattr(SiteDomain, _name, _own_value(_name))
# A sister's own value (None: the default domain's), the default domain's the default row's.
for _name in ('registration_mode', 'private_instance'):
    setattr(SiteDomain, _name, _forward(_name, SiteDomain.config))


class InstanceInUse(ValueError):
    """A new domain would take over an instance row that is not ours to take."""


def _instance_has_content(connection, instance_id: int) -> bool:
    """Whether any user, community, post or reply is stored on this instance row."""
    return any(connection.execute(text(f'SELECT 1 FROM "{table}" WHERE instance_id = :id LIMIT 1'),
                                  {'id': instance_id}).first() is not None
               for table in ('user', 'community', 'post', 'post_reply'))


def instance_row_referenced(connection, instance_id: int) -> bool:
    """Whether any row but a domain's own refers to this instance row: content (`_instance_has_content`), or a row of
    any table with a foreign key to it (a block, a ban, a role, a report's source, an outbound batch...)."""
    if _instance_has_content(connection, instance_id):
        return True
    instances = Instance.__table__
    for table in db.metadata.sorted_tables:
        if table is SiteDomain.__table__:
            continue
        for column in table.columns:
            if any(key.column is instances.c.id for key in column.foreign_keys) and connection.execute(
                    select(column).where(column == instance_id).limit(1)).first() is not None:
                return True
    return False


def instance_row_to_take(connection, domain: str) -> int | None:
    """The instance row a new non-default `domain` takes over, or None when no row is named for it. Any case
    matches, the exact spelling first, as find_instance_id looks a host up. InstanceInUse for row 1 (the primary
    domain's) or a server whose users, communities or content are stored here."""
    instances = Instance.__table__
    found = connection.execute(select(instances.c.id).where(func.lower(instances.c.domain) == domain.lower())
                               .order_by((instances.c.domain == domain).desc(), instances.c.id).limit(1)).scalar()
    if found is not None and (found == storefront.PRIMARY_INSTANCE_ID or _instance_has_content(connection, found)):
        raise InstanceInUse(f'{domain} is already a server this site federates with')
    return found


@event.listens_for(SiteDomain, 'before_insert')
def _give_the_domain_its_instance(mapper, connection, target):
    """Give a new domain row its instance row in the same transaction, and, unless it is primary or has one, its
    instance actor's key pair.

    The primary domain keeps row 1. Another takes the sparse row already named for it (`instance_row_to_take`
    refuses one with content), else a new one. Either way it has no inbox, as nothing is delivered to a domain of
    our own."""
    refuse_a_federating_onion(target)
    if not target.is_primary and target.private_key is None:
        target.private_key, target.public_key = RsaKeys.generate_keypair()
    if target.instance_id is not None:
        return
    instances = Instance.__table__
    if target.is_primary and connection.execute(
            select(instances.c.id).where(instances.c.id == storefront.PRIMARY_INSTANCE_ID)).first() is not None:
        target.instance_id = storefront.PRIMARY_INSTANCE_ID
        return
    found = instance_row_to_take(connection, target.domain)
    if found is None:
        found = connection.execute(instances.insert().values(domain=target.domain, software='PieFed')
                                   .returning(instances.c.id)).scalar_one()
    else:
        connection.execute(instances.update().where(instances.c.id == found)
                           .values(software='PieFed', inbox=None, shared_inbox=None))
    target.instance_id = found


# --- Blocklist Models ---
class BlocklistItem(db.Model):      # people who are blocked by the blocklist
    id = db.Column(db.Integer, primary_key=True)
    blocklist_id = db.Column(db.Integer, db.ForeignKey('blocklist.id'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)


class BlocklistMember(db.Model):    # subscribers to the blocklist
    id = db.Column(db.Integer, primary_key=True)
    blocklist_id = db.Column(db.Integer, db.ForeignKey('blocklist.id'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    is_owner = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)


def blocklist_base() -> str:
    """The origin every local blocklist is named on: the primary domain's (SERVER_URL itself), whoever owns it. A
    blocklist's ActivityPub documents are served there alone (app/activitypub/routes.py, `_blocklists_federate_here`)."""
    return storefront.domain_base_url(storefront.primary_domain())


class Blocklist(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)   # owner
    title = db.Column(db.String(256))  # Human name
    machine_name = db.Column(db.String(50), index=True)  # url
    description = db.Column(db.Text)  # markdown
    description_html = db.Column(db.Text)  # html equivalent of above markdown
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    subscriptions_count = db.Column(db.Integer, default=0)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    instance = db.relationship('Instance', lazy='joined', foreign_keys=[instance_id])

    num_blocked = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=utcnow)
    last_edit = db.Column(db.DateTime, default=utcnow)

    ap_id = db.Column(db.String(255), index=True)
    ap_profile_id = db.Column(db.String(255), index=True, unique=True)
    ap_public_url = db.Column(db.String(255))
    ap_followers_url = db.Column(db.String(255))
    ap_following_url = db.Column(db.String(255))
    ap_domain = db.Column(db.String(255))
    ap_preferred_username = db.Column(db.String(255))
    ap_fetched_at = db.Column(db.DateTime)
    ap_deleted_at = db.Column(db.DateTime)
    ap_inbox_url = db.Column(db.String(255))
    ap_outbox_url = db.Column(db.String(255))
    ap_moderators_url = db.Column(db.String(255))

    items = db.relationship('BlocklistItem', lazy='dynamic', cascade="all, delete-orphan")

    def __repr__(self):
        return '<Blocklist {}_{}>'.format(self.machine_name, self.id)

    def display_name(self) -> str:
        if self.ap_id is None:
            return self.title
        else:
            return f"{self.title}@{self.ap_domain}"

    def link(self) -> str:
        if self.ap_id is None:
            return self.machine_name
        else:
            return self.ap_id.lower()

    def lemmy_link(self) -> str:
        if self.ap_id is None:
            return f"%{self.machine_name}@{storefront.link_host(storefront.primary_domain())}"
        else:
            return f"%{self.ap_id.lower()}"

    def creator(self):
        owner = db.session.get(User, self.user_id)
        return owner.link()  # a sister domain's account is `name@domain`, as everywhere else

    def subscribed(self, user_id: int) -> int:
        if user_id is None:
            return SUBSCRIPTION_NONMEMBER
        subscription = db.session.query(BlocklistMember).filter_by(user_id=user_id, blocklist_id=self.id).first()
        if subscription:
            if subscription.is_owner:
                return SUBSCRIPTION_OWNER
            return SUBSCRIPTION_MEMBER
        else:
            join_request = db.session.query(BlocklistJoinRequest).filter_by(user_id=user_id, blocklist_id=self.id).first()
            if join_request:
                return SUBSCRIPTION_PENDING
            else:
                return SUBSCRIPTION_NONMEMBER

    def profile_id(self):
        retval = self.ap_profile_id if self.ap_profile_id else f"{blocklist_base()}/b/{self.machine_name}"
        return retval.lower()

    def public_url(self):
        return _linkable(self.ap_public_url, self.ap_id, 'b') or f"{blocklist_base()}/b/{self.machine_name}"

    def is_local(self):
        # blocklists are named on the primary domain; a bare prefix test would take a lookalike host for it
        return self.ap_id is None or is_local_url(self.profile_id())

    def local_url(self):
        if self.is_local():
            return self.ap_profile_id
        else:
            return f"{current_app.config['SERVER_URL']}/b/{self.ap_id}"

    def following_instances(self, include_dormant=False) -> List[Instance]:
        instances = db.session.query(Instance).join(User, User.instance_id == Instance.id).\
            join(BlocklistMember, BlocklistMember.user_id == User.id)
        instances = instances.filter(BlocklistMember.blocklist_id == self.id)
        if not include_dormant:
            instances = instances.filter(Instance.dormant == False)
        instances = instances.filter(Instance.id.not_in(storefront.hosted_instance_ids()), Instance.gone_forever == False)
        return instances.distinct().all()


class BlocklistJoinRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(UUID(as_uuid=True), index=True, default=uuid.uuid4)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    blocklist_id = db.Column(db.Integer, db.ForeignKey('blocklist.id'), index=True)


# --- Feeds Models ---
class FeedItem(db.Model):
    """A community listed in a feed, at most once. Made by Feed.list_community, which keeps the feed's count right."""
    __table_args__ = (db.UniqueConstraint('feed_id', 'community_id', name='uq_feed_item_feed_community'),)

    id = db.Column(db.Integer, primary_key=True)
    feed_id = db.Column(db.Integer, db.ForeignKey('feed.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)


class FeedMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    feed_id = db.Column(db.Integer, db.ForeignKey('feed.id'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    is_owner = db.Column(db.Boolean, default=False)
    is_banned = db.Column(db.Boolean, default=False, index=True)
    notify_new_communities = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)


class Feed(db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    title = db.Column(db.String(256))  # Human name
    name = db.Column(db.String(256), index=True)  # unique per hosted domain (ix_feed_domain_lower_name)
    machine_name = db.Column(db.String(50), index=True)  # url also?!
    description = db.Column(db.Text)  # markdown
    description_html = db.Column(db.Text)  # html equivalent of above markdown
    nsfw = db.Column(db.Boolean, default=False)
    nsfl = db.Column(db.Boolean, default=False)
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    subscriptions_count = db.Column(db.Integer, default=0)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    instance = db.relationship('Instance', lazy='joined', foreign_keys=[instance_id])
    # NULL for remote rows
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_feed_site_domain_id'))

    icon_id = db.Column(db.Integer, db.ForeignKey('file.id'))
    image_id = db.Column(db.Integer, db.ForeignKey('file.id'))

    num_communities = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=utcnow)
    public = db.Column(db.Boolean, default=False, index=True)
    last_edit = db.Column(db.DateTime, default=utcnow)
    parent_feed_id = db.Column(db.Integer, db.ForeignKey('feed.id'), index=True)
    is_instance_feed = db.Column(db.Boolean, default=False, index=True)

    ap_id = db.Column(db.String(255), index=True)
    ap_profile_id = db.Column(db.String(255), index=True, unique=True)
    ap_public_url = db.Column(db.String(255))
    ap_followers_url = db.Column(db.String(255))
    ap_following_url = db.Column(db.String(255))
    ap_domain = db.Column(db.String(255))
    ap_preferred_username = db.Column(db.String(255))
    ap_discoverable = db.Column(db.Boolean, default=False)
    ap_fetched_at = db.Column(db.DateTime)
    ap_deleted_at = db.Column(db.DateTime)
    ap_inbox_url = db.Column(db.String(255))
    ap_outbox_url = db.Column(db.String(255))
    ap_moderators_url = db.Column(db.String(255))

    banned = db.Column(db.Boolean, default=False)
    searchable = db.Column(db.Boolean, default=True)

    show_posts_in_children = db.Column(db.Boolean, default=False)
    member_communities = db.relationship('FeedItem', lazy='dynamic', cascade="all, delete-orphan")

    search_vector = db.Column(TSVectorType('name', 'description', auto_index=False))

    icon = db.relationship('File', lazy='joined', foreign_keys=[icon_id], single_parent=True, backref='feed', cascade="all, delete-orphan")
    image = db.relationship('File', lazy='joined', foreign_keys=[image_id], single_parent=True, cascade="all, delete-orphan")
    parent = db.relationship('Feed', remote_side=[id], backref=db.backref('children', lazy='dynamic'))

    __table_args__ = (
        # a local feed name is unique per hosted domain, ignoring case; remote rows are not held to it
        db.Index(
            'ix_feed_domain_lower_name',
            'site_domain_id',
            db.text('lower(name)'),
            unique=True,
            postgresql_where=db.text('ap_id IS NULL')
        ),
    )

    def list_community(self, community_id: int, session=None) -> bool:
        """List a community in this feed and count it. False, with nothing changed, when it is already listed, also by
        another process at this moment. The feed must be flushed; the caller commits."""
        session = session or db.session
        added = session.execute(postgresql_insert(FeedItem).values(feed_id=self.id, community_id=community_id)
                                .on_conflict_do_nothing(constraint='uq_feed_item_feed_community')
                                .returning(FeedItem.id)).scalar() is not None
        if added:
            self.num_communities = (self.num_communities or 0) + 1
        return added

    def home_domain(self):
        """The hosted domain this feed belongs to (the primary domain when it has none)."""
        return storefront.domain_by_id(self.site_domain_id)

    def __repr__(self):
        return '<Feed {}_{}>'.format(self.name, self.id)

    @cache.memoize(timeout=500)
    def icon_image(self, size='default') -> str:
        if self.icon_id is not None:
            if size == 'default':
                if self.icon.file_path is not None:
                    return served_path(self.icon.file_path)
                if self.icon.source_url is not None:
                    return served_path(self.icon.source_url)
            elif size == 'tiny':
                if self.icon.thumbnail_path is not None:
                    return served_path(self.icon.thumbnail_path)
                if self.icon.source_url is not None:
                    return served_path(self.icon.source_url)
        return '/static/images/1px.gif'

    @cache.memoize(timeout=500)
    def header_image(self) -> str:
        if self.image_id is not None:
            if self.image.file_path is not None:
                return served_path(self.image.file_path)
            if self.image.source_url is not None:
                return served_path(self.image.source_url)
        return ''

    def display_name(self) -> str:
        if self.ap_id is None:
            return self.title
        else:
            return f"{self.title}@{self.ap_domain}"

    def link(self) -> str:
        return storefront.path_name(self.name, self.site_domain_id) if self.ap_id is None else self.ap_id.lower()

    def stored_link(self) -> str:
        """`link()` for stored data: the same on any storefront and outside a request, a local feed's name bare on the
        primary domain and `name@domain` on another."""
        return storefront.stored_path_name(self.name, self.site_domain_id) if self.ap_id is None else self.ap_id.lower()

    def lemmy_link(self) -> str:
        if self.ap_id is None:
            return f"~{self.name}@{storefront.link_host(self.home_domain())}"
        else:
            return f"~{self.ap_id.lower()}"

    def path(self):
        """The feed's path: its parents' machine names, then its own, written for the current storefront
        (`name@domain` when it belongs to another hosted domain). A remote feed's own segment is its handle, so a
        path never names a local namesake."""
        return_value = [storefront.path_name(self.machine_name, self.site_domain_id) if self.ap_id is None
                        else self.ap_id.lower()]
        return_value.extend(parent_feed.machine_name for parent_feed in self.ancestors())
        return '/'.join(reversed(return_value))

    def ancestors(self) -> list['Feed']:
        """The feeds above this one, nearest first. Ends at a feed already met: nothing in the database stops two feeds
        from being each other's parent."""
        found = []
        seen = {self.id}
        parent_id = self.parent_feed_id
        while parent_id is not None and parent_id not in seen:
            seen.add(parent_id)
            parent_feed = db.session.get(Feed, parent_id)
            found.append(parent_feed)  # never None: parent_feed_id is a foreign key
            parent_id = parent_feed.parent_feed_id
        return found

    def creator(self):
        owner = db.session.get(User, self.user_id)
        return owner.link()

    def parent_feed_name(self):
        # SQLAlchemy warns when asked to load a NULL primary key
        parent_feed = db.session.get(Feed, self.parent_feed_id) if self.parent_feed_id \
            else None
        return parent_feed.title if parent_feed else ""

    def subscribed(self, user_id: int) -> int:
        if user_id is None:
            return False
        subscription: FeedMember = FeedMember.query.filter_by(user_id=user_id, feed_id=self.id).first()
        if subscription:
            if subscription.is_owner:
                return SUBSCRIPTION_OWNER
            elif subscription.is_banned:
                return SUBSCRIPTION_BANNED
            return SUBSCRIPTION_MEMBER
        else:
            join_request = FeedJoinRequest.query.filter_by(user_id=user_id, feed_id=self.id).first()
            if join_request:
                return SUBSCRIPTION_PENDING
            else:
                return SUBSCRIPTION_NONMEMBER

    # A local feed with no stored URL is named on its home domain. home_domain, not owner_base: is_local reads
    # profile_id, so asking whether the feed is local here would never return.
    def profile_id(self):
        retval = self.ap_profile_id if self.ap_profile_id else \
            f"{storefront.domain_base_url(self.home_domain())}/f/{self.name}"
        return retval.lower()

    def public_url(self):
        return _linkable(self.ap_public_url, self.ap_id, 'f') or \
            f"{storefront.domain_base_url(self.home_domain())}/f/{self.name}"

    def is_local(self):
        return self.ap_id is None or is_local_url(self.profile_id())

    def local_url(self):
        if self.is_local():
            return self.ap_profile_id or f"{storefront.domain_base_url(self.home_domain())}/f/{self.name}"
        else:
            return f"{current_app.config['SERVER_URL']}/f/{self.ap_id}"

    def notify_new_posts(self, user_id: int) -> bool:
        existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == self.id,
                                                                      NotificationSubscription.user_id == user_id,
                                                                      NotificationSubscription.type == NOTIF_FEED).first()
        return existing_notification is not None

    # ids of all the users who want to be notified when there is an edit in this feed's communities
    def notification_subscribers(self):
        return list(db.session.execute(
            text('SELECT user_id FROM "notification_subscription" WHERE entity_id = :feed_id AND type = :type '),
            {'feed_id': self.id, 'type': NOTIF_FEED}).scalars())

    def following_instances(self, include_dormant=False) -> List[Instance]:
        instances = Instance.query.join(User, User.instance_id == Instance.id).join(FeedMember,
                                                                                    FeedMember.user_id == User.id)
        instances = instances.filter(FeedMember.feed_id == self.id, FeedMember.is_banned == False)
        if not include_dormant:
            instances = instances.filter(Instance.dormant == False)
        instances = instances.filter(Instance.id.not_in(storefront.hosted_instance_ids()), Instance.gone_forever == False)
        return instances.all()

    def has_followers_from_domain(self, domain: str) -> bool:
        instances = Instance.query.join(User, User.instance_id == Instance.id).join(FeedMember, FeedMember.user_id == User.id)
        instances = instances.filter(FeedMember.feed_id == self.id, FeedMember.is_banned == False)
        for instance in instances:
            if instance.domain == domain:
                return True
        return False


class FeedJoinRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(UUID(as_uuid=True), index=True, default=uuid.uuid4)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    feed_id = db.Column(db.Integer, db.ForeignKey('feed.id'), index=True)


class CommunityFlair(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    flair = db.Column(db.String(50), index=True)
    text_color = db.Column(db.String(50))
    background_color = db.Column(db.String(50))
    blur_images = db.Column(db.Boolean, default=False)
    ap_id = db.Column(db.String(255), index=True, unique=True)
    default_hashtag = db.Column(db.String(75), default='')

    def get_ap_id(self):
        if self.ap_id:
            return self.ap_id

        community = db.session.get(Community, self.community_id) if self.community_id else None
        if community is None:  # no community to build the id from
            return None

        self.ap_id = community.local_url() + f"/tag/{self.id}"
        db.session.commit()
        return self.ap_id


class CommunityFlairBlock(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    community_flair_id = db.Column(db.Integer, db.ForeignKey('community_flair.id'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)


class UserFlair(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    flair = db.Column(db.String(50), index=True)


class SendQueue(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    destination_domain = db.Column(db.String(255), index=True)
    destination = db.Column(db.String(1024))
    actor = db.Column(db.String(255), index=True)
    private_key = db.Column(db.String(2000))
    payload = db.Column(db.Text)
    retries = db.Column(db.Integer, default=0)
    max_retries = db.Column(db.Integer, default=40)
    retry_reason = db.Column(db.String(255))
    created = db.Column(db.DateTime, default=utcnow)
    send_after = db.Column(db.DateTime, default=utcnow, index=True)


class ActivityBatch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)    # where the activity will be sent to
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)  # which community the activity came from
    source_type = db.Column(db.Integer, index=True)       # the type of vote that caused this. PostVote, PostReplyVote
    source_id = db.Column(db.Integer, index=True)         # the ID of the vote that caused this. When undo-ing a vote, look it up by source_id and delete it from this table (before the batch is sent). If not found, federate the undo.
    payload = db.Column(db.JSON)
    created = db.Column(db.DateTime, default=utcnow)


class BlockedImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    file_name = db.Column(db.String(255), index=True)
    note = db.Column(db.String(255))
    hash = db.Column(BIT(256), index=True)


class CmsPage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    url = db.Column(db.String(100), index=True)
    title = db.Column(db.String(255))
    body = db.Column(db.Text)
    body_html = db.Column(db.Text)
    last_edited_by = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=utcnow)
    edited_at = db.Column(db.DateTime, default=utcnow)
    in_header = db.Column(db.Boolean, default=False, nullable=False, server_default=db.false())
    in_footer = db.Column(db.Boolean, default=False, nullable=False, server_default=db.false())
    show_sidebar = db.Column(db.Boolean, default=False, nullable=False, server_default=db.false())
    members_only = db.Column(db.Boolean, default=False, nullable=False, server_default=db.false())  # anonymous: log in
    open_to_all = db.Column(db.Boolean, default=False, nullable=False, server_default=db.false())  # no bot check


class InstanceChooser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(100), index=True)
    language_id = db.Column(db.Integer, index=True)
    nsfw = db.Column(db.Boolean, default=False, index=True)
    newbie_friendly = db.Column(db.Boolean, default=True, index=True)
    hide = db.Column(db.Boolean, index=True, default=False)
    data = db.Column(db.JSON)


class Reminder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    remind_at = db.Column(db.DateTime)
    reminder_type = db.Column(db.Integer)
    reminder_destination = db.Column(db.Integer)


def emoji_filter_patterns(value) -> list[str]:
    """The admin's emoji filter, stored as text: one URL fragment (SQL LIKE syntax) a line, blank lines ignored."""
    if not isinstance(value, str):  # a stored value of another JSON type filters nothing, rather than raising
        return []
    return [pattern.strip() for pattern in value.split('\n') if pattern.strip()]


def _stored_emoji_filter() -> list[str]:
    """The emoji filter read here, where app.utils' get_setting cannot be imported (it imports this module)."""
    value = db.session.query(Settings.value).filter_by(name='emoji_filter').scalar()
    try:
        return emoji_filter_patterns(json.loads(value) if value else '')
    except ValueError:
        return []


def reaction_rows(vote_model, of_target) -> list:
    """(emoji, url, count, authors) of the reactions in `vote_model` matching `of_target`, most first. A Unicode emoji
    has no url.

    A custom emoji's image is the reactor's instance's, else ours, else, for a member of a hosted domain only, any
    instance's the admin's emoji filter allows. Scalar subqueries, so a token several instances share never multiplies
    the votes."""
    def image_of(instance_id):  # None: any instance's, the lowest id, unfiltered only
        query = select(Emoji.url).where(Emoji.token == vote_model.emoji, Emoji.url.isnot(None))
        if instance_id is not None:
            query = query.where(Emoji.instance_id == instance_id)
        else:
            query = query.where(*[~Emoji.url.like(f'%{pattern}%') for pattern in _stored_emoji_filter()])
        return query.order_by(Emoji.instance_id, Emoji.id).limit(1).scalar_subquery()
    local_pick = case((User.instance_id.in_(storefront.hosted_instance_ids()), image_of(None)), else_=None)
    votes = db.session.query(vote_model.id.label('id'), vote_model.emoji.label('emoji'),
                             func.coalesce(image_of(User.instance_id), image_of(storefront.PRIMARY_INSTANCE_ID),
                                           local_pick).label('url'),
                             User.user_name.label('author')).\
        join(User, User.id == vote_model.user_id).\
        filter(of_target, vote_model.emoji.isnot(None)).subquery()
    count = func.count(votes.c.id).label('count')
    return db.session.query(votes.c.emoji, votes.c.url, count, func.array_agg(votes.c.author).label('authors')).\
        group_by(votes.c.emoji, votes.c.url).order_by(count.desc()).all()


class Emoji(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    url = db.Column(db.String(1024))
    token = db.Column(db.String(50), index=True)
    category = db.Column(db.String(20))
    aliases = db.Column(db.String(100), index=True)
    instance_id = db.Column(db.Integer, index=True)


class UserFavouriteEmoji(db.Model):
    """One of a member's favourite custom emoji, shown first in their reaction picker, in `position` order. At most
    app.emoji_favourites.FAVOURITE_EMOJI_MAX a member."""
    __tablename__ = 'user_favourite_emoji'
    __table_args__ = (db.UniqueConstraint('user_id', 'emoji_id', name='uq_user_favourite_emoji'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    emoji_id = db.Column(db.Integer, db.ForeignKey('emoji.id', ondelete='CASCADE'), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False)


class ArchivedPostReply(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, index=True)
    post_reply_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime)


class CronJobLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), unique=True)
    last_run = db.Column(db.DateTime, default=utcnow)
    frequency = db.Column(db.Interval, nullable=True)

    def get_frequency(self):
        if self.frequency is not None:
            return self.frequency
        if self.name == 'send_missed_notifs':
            return timedelta(hours=7)
        elif self.name == 'process_email_bounces':
            return timedelta(hours=7)
        elif self.name == 'clean_up_old_activities':
            return timedelta(hours=7)
        elif self.name == 'remove_orphan_files':
            return timedelta(days=8)
        elif self.name == 'daily_maintenance_celery':
            return timedelta(hours=25)
        elif self.name == 'daily_maintenance':
            return timedelta(hours=25)
        elif self.name == 'send_queue':
            return timedelta(minutes=5)
        elif self.name == 'evict_onion_media':
            return timedelta(hours=1)  # runs every 15 minutes
        elif self.name == 'expire_old_media':
            return timedelta(hours=2)  # runs hourly
        elif self.name == 'prune_error_counts':
            return timedelta(hours=25)  # runs daily
        elif self.name == 'evict_video_copies':
            return timedelta(hours=25)  # runs daily (scripts/daily.sh)
        elif self.name == 'check_deliveries':
            return timedelta(hours=1)  # runs every 15 minutes
        elif self.name == 'fix_btc_price':
            return timedelta(hours=2)  # runs hourly
        # A task nobody declared a schedule for is still watched. `tests/test_admin_cron_overdue.py` checks that every
        # name passed to `log_cron_task_to_db` is listed above.
        return timedelta(days=1)


class RevokedToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    jti = db.Column(db.String(36), unique=True, index=True)  # JWT ID
    revoked_at = db.Column(db.DateTime, default=utcnow)


# A domain's PeerTube local client (app.peertube.auth): the only app that may use the password grant.
PEERTUBE_LOCAL_CLIENT_PREFIX = 'peertube-local-'


class OAuthApp(db.Model):
    """A client app registered with POST /api/v1/apps, a domain's PeerTube local client, or one named
    by a Client ID Metadata Document (app.oauth_server.cimd), whose client_id is that document's https URL and
    which has no secret. A secret is shown once and kept as a SHA-256 digest; redirect URIs are matched exactly."""
    __tablename__ = 'oauth_app'
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.String(2000), unique=True, nullable=False)
    client_secret_hash = db.Column(db.String(64), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    website = db.Column(db.String(1024))
    redirect_uris = db.Column(db.Text, nullable=False)  # one per line
    scope = db.Column(db.String(1024), nullable=False, default='read')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    metadata_until = db.Column(db.DateTime)  # a metadata-document client's: when its document is fetched again

    @property
    def from_metadata_document(self) -> bool:
        """Named by a Client ID Metadata Document: a registered client_id never contains '://'."""
        return self.client_id.startswith('https://')

    def redirect_uri_list(self) -> list[str]:
        """The registered redirect URIs; `redirect_uris` keeps them one per line."""
        return [uri for uri in self.redirect_uris.split('\n') if uri]

    def check_client_secret(self, client_secret: str) -> bool:
        """Whether `client_secret` is this app's, compared in constant time against its digest. Part of Authlib's
        ClientMixin."""
        if not client_secret:
            return False
        return secrets.compare_digest(sha256(client_secret.encode()).hexdigest(), self.client_secret_hash)

    def get_client_id(self) -> str:
        """Asked by Authlib's authorization server, as are the methods below (authlib.oauth2.rfc6749.ClientMixin)."""
        return self.client_id

    def get_default_redirect_uri(self) -> str | None:
        """The URI for a request that names none: only an app with exactly one has a default."""
        uris = self.redirect_uri_list()
        return uris[0] if len(uris) == 1 else None

    def get_allowed_scope(self, scope: str | None) -> str | None:
        """The scopes asked for (`read` when none are), or None when this app did not register one of them."""
        names = (scope or '').split() or ['read']
        return ' '.join(names) if all(covers(self.scope, name) for name in names) else None

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        """Whether `redirect_uri` is one the app registered; compared whole, never by prefix."""
        return redirect_uri in self.redirect_uri_list()

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        """How the app may authenticate at the token endpoint."""
        if self.from_metadata_document:  # no secret to send: one that sends one is refused (CIMD draft §5)
            return method == 'none'
        return method in ('client_secret_basic', 'client_secret_post', 'none')

    def check_response_type(self, response_type: str) -> bool:
        """Only the authorization code flow is offered."""
        return response_type == 'code'

    def check_grant_type(self, grant_type: str) -> bool:
        """The grants this app may use at the token endpoint."""
        if grant_type == 'password':  # the password grant also checks it is this domain's (app.oauth_server.server)
            return self.client_id.startswith(PEERTUBE_LOCAL_CLIENT_PREFIX)
        if self.from_metadata_document:  # a public client's one grant here
            return grant_type == 'authorization_code'
        return grant_type in ('authorization_code', 'refresh_token', 'client_credentials')


class PushSubscription(db.Model):
    """An app's Web Push subscription (app.mastodon.push), one per token and gone with it: the push service's
    `endpoint`, the keys to encrypt for, which notifications it wants (`alerts`, Mastodon's names) and from whom
    (`policy`: all, followed, follower or none). Clearnet only: none is made on an onion."""
    __tablename__ = 'push_subscription'
    id = db.Column(db.Integer, primary_key=True)
    token_id = db.Column(db.Integer, db.ForeignKey('oauth_token.id', ondelete='CASCADE'), nullable=False, unique=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    endpoint = db.Column(db.String(2048), nullable=False)
    p256dh = db.Column(db.String(128), nullable=False)
    auth = db.Column(db.String(64), nullable=False)
    alerts = db.Column(db.JSON, nullable=False, default=dict)
    policy = db.Column(db.String(10), nullable=False, default='all', server_default='all')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class MediaCaption(db.Model):
    """A caption track of a video or an episode (app/media_captions.py): cleaned WebVTT, never the upload as it came.
    `source` is 'uploaded'; machine-made captions would be 'generated'."""
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True, nullable=False)
    language = db.Column(db.String(16), nullable=False)
    label = db.Column(db.String(64), nullable=False)
    source = db.Column(db.String(16), nullable=False, default='uploaded', server_default='uploaded')
    vtt = db.Column(db.Text, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class VideoUpload(db.Model):
    """A video uploaded in parts through PeerTube's resumable upload. `path` holds the bytes received so far, in a file
    named by 160 random bits, never shown. The post is made once its details are known, so its visibility is right from
    the start. An unfinished one is kept 24 hours past its last part."""
    __tablename__ = 'video_upload'
    id = db.Column(db.Integer, primary_key=True)
    upload_id = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'), nullable=False)
    filename = db.Column(db.String(256), nullable=False)
    name = db.Column(db.String(256), nullable=False)
    content_type = db.Column(db.String(128), nullable=False)
    size = db.Column(db.BigInteger, nullable=False)
    received = db.Column(db.BigInteger, nullable=False, default=0, server_default='0')
    path = db.Column(db.String(512), nullable=False)
    details = db.Column(db.JSON)  # what the start carried beyond the file, to make the post with at its last byte
    finished_at = db.Column(db.DateTime)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='SET NULL'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    user = db.relationship('User', foreign_keys=[user_id])
    community = db.relationship('Community', foreign_keys=[community_id])


class OAuthCode(db.Model):
    """An authorization code, single use and short lived; kept as a SHA-256 digest."""
    __tablename__ = 'oauth_code'
    id = db.Column(db.Integer, primary_key=True)
    code_hash = db.Column(db.String(64), unique=True, nullable=False)
    app_id = db.Column(db.Integer, db.ForeignKey('oauth_app.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    redirect_uri = db.Column(db.Text, nullable=False)
    scope = db.Column(db.String(1024), nullable=False)
    code_challenge = db.Column(db.String(128))
    code_challenge_method = db.Column(db.String(10))
    domain = db.Column(db.String(255), nullable=False)  # the storefront it was given on: exchanged only there
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def get_redirect_uri(self) -> str:
        """Asked by Authlib, which refuses an exchange naming another URI."""
        return self.redirect_uri

    def get_scope(self) -> str:
        """Asked by Authlib: the scope the token will carry."""
        return self.scope


class OAuthToken(db.Model):
    """An access token, with its refresh token when it has one, kept as SHA-256 digests. It ends only when revoked, and
    works only on the domain it was issued on. An app's own token (client credentials) has no user."""
    __tablename__ = 'oauth_token'
    id = db.Column(db.Integer, primary_key=True)
    app_id = db.Column(db.Integer, db.ForeignKey('oauth_app.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), index=True)
    access_token_hash = db.Column(db.String(64), unique=True, nullable=False)
    refresh_token_hash = db.Column(db.String(64), unique=True)
    scope = db.Column(db.String(1024), nullable=False)
    domain = db.Column(db.String(255), nullable=False)  # the storefront it was issued on
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime)
    revoked_at = db.Column(db.DateTime)

    app = db.relationship('OAuthApp', lazy='joined')

    def check_client(self, client) -> bool:
        """Whether `client` is the app the token was issued to. Asked by Authlib, as are the methods below
        (authlib.oauth2.rfc6749.TokenMixin)."""
        return client is not None and client.id == self.app_id

    def get_scope(self) -> str:
        """The scopes granted, as OAuth's space-separated string."""
        return self.scope

    def get_expires_in(self) -> int:
        """0, as a token never expires."""
        return 0  # never expires

    def is_expired(self) -> bool:
        """Never: a token ends only when it is revoked."""
        return False

    def is_revoked(self) -> bool:
        """Whether the token has been ended; a revoked row stays."""
        return self.revoked_at is not None

    def get_user(self):
        """The account the token acts for, or None for an app's own token."""
        return db.session.get(User, self.user_id) if self.user_id else None

    def get_client(self):
        """The app the token was issued to."""
        return self.app


class BotChallenge(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(db.String(50), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    sent_at = db.Column(db.DateTime, default=utcnow)
    sent_by = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    is_a_bot = db.Column(db.Boolean)        # null means waiting for response


class PostBoost(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)


class RssFeed(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), index=True)
    title = db.Column(db.String(512))
    url = db.Column(db.String(1024))
    check_frequency = db.Column(db.Integer)   # How often to check, in minutes
    flair_id = db.Column(db.Integer, db.ForeignKey('community_flair.id'), nullable=True)
    next_check = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    etag = db.Column(db.String(512), nullable=True)
    last_modified = db.Column(db.String(128), nullable=True)
    last_error = db.Column(db.DateTime, nullable=True)
    error_count = db.Column(db.Integer, nullable=False, default=0)

    items = db.relationship('RssFeedItem', backref=db.backref('feed'), cascade='all,delete', lazy='dynamic')
    flair = db.relationship('CommunityFlair')

    def delete_dependencies(self):
        # delete all feed items and their posts
        for item in self.items:
            item.delete_dependencies()


class RssFeedItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    feed_id = db.Column(db.Integer, db.ForeignKey('rss_feed.id'), nullable=False, index=True)
    guid = db.Column(db.String(2048), nullable=False)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def delete_dependencies(self):
        # the RSS importer records an item it made no post for with `post_id=None`, and SQLAlchemy warns when asked to
        # load a NULL primary key
        post = db.session.get(Post, self.post_id) if self.post_id else None
        if post:
            try:
                with app_pkg.redis_client.lock(f"lock:post:{post.id}", timeout=30, blocking_timeout=30):
                    post.delete_dependencies()
                    db.session.delete(post)
                    db.session.commit()
            except LockNotOwnedError:
                pass

    __table_args__ = (
        db.UniqueConstraint('feed_id', 'guid'),
    )


class Relay(db.Model):
    """An ActivityPub relay the instance actor subscribes to."""
    __tablename__ = 'relay'
    id = db.Column(db.Integer, primary_key=True)
    url = db.Column(db.String(2048), nullable=False, unique=True)
    style = db.Column(db.String(16), nullable=False)
    inbox_url = db.Column(db.String(2048), nullable=False)
    actor_id = db.Column(db.String(2048), nullable=True, index=True)
    public_key = db.Column(db.Text, nullable=True)
    follow_activity_id = db.Column(db.String(2048), nullable=False)
    state = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    answered_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(1024), nullable=True)


def _totp_fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(current_app.config['SECRET_KEY'].encode()).digest())
    return Fernet(key)


class UserTotpSecret(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    totp_secret = db.Column(db.String(165))  # Fernet-encrypted, never plaintext
    created_at = db.Column(db.DateTime, default=utcnow)
    last_used_at = db.Column(db.DateTime)

    def set_secret(self, plaintext: str):
        self.totp_secret = _totp_fernet().encrypt(plaintext.encode()).decode()

    def get_secret(self) -> str:
        return _totp_fernet().decrypt(self.totp_secret.encode()).decode()


class UserTrustedDevice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    token = db.Column(db.String(150))
    created_at = db.Column(db.DateTime, default=utcnow)
    last_used_at = db.Column(db.DateTime)
    expires_at = db.Column(db.DateTime)
    user_agent = db.Column(db.String(150))

    def device_type(self):
        ua = (self.user_agent or '').lower()
        if "mobile" in ua or "iphone" in ua:
            return "phone"
        if "ipad" in ua or "tablet" in ua:
            return "tablet"
        return "desktop"


@cache.memoize(timeout=60)
def _community_following_instance_ids(community_id: int, mods_only: bool) -> List[int]:
    # ids of remote instances that have non-banned users who are members of the community (no hosted domain's row)
    query = db.session.query(User.instance_id).join(CommunityMember, CommunityMember.user_id == User.id). \
        filter(CommunityMember.community_id == community_id, CommunityMember.is_banned == False,
               User.instance_id.not_in(storefront.hosted_instance_ids()), User.instance_id != None)
    if mods_only:
        query = query.filter(CommunityMember.is_moderator == True)
    return [row[0] for row in query.distinct()]


def _large_community_subscribers() -> float:
    # average number of subscribers in the top 15% communities

    result = cache.get('large_community_subscribers')
    if result is None:
        sql = '''   SELECT AVG(subscriptions_count) AS avg_top_25
                    FROM (
                        SELECT subscriptions_count,
                               PERCENT_RANK() OVER (ORDER BY subscriptions_count DESC) AS percentile
                        FROM "community"
                        WHERE banned IS false and subscriptions_count > 0
                    ) AS ranked
                    WHERE percentile <= 0.15;'''
        result = db.session.execute(text(sql)).scalar()
        cache.set('large_community_subscribers', result, timeout=3600)
    return result


def _store_files_in_s3():
    return current_app.config['S3_ACCESS_KEY'] != '' and current_app.config['S3_ACCESS_SECRET'] != '' and \
        current_app.config['S3_ENDPOINT'] != ''


def ap_parse_datetime(dt_str: str) -> datetime:
    """
    Parse a datetime string in any of these formats:
    - 2026-10-07T20:40:31.642079Z       # Lemmy
    - 2026-10-01T22:23:03.219228+00:00  # PieFed
    - 2026-07-24T00:59:13+00:00         # Mbin

    Returns a native Python datetime.
    """
    dt = pendulum.parse(dt_str, strict=False)
    return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.microsecond)



@cache.memoize(timeout=86400)
def blocked_instances(user_id) -> List[int]:
    """The instances `user_id` blocks; none for 0, a logged-out reader. Cached for a day, so whatever changes a block
    must delete the memo. Here, not in app.utils, which imports this module."""
    if user_id == 0:
        return []
    blocks = db.session.query(InstanceBlock).filter_by(user_id=user_id)
    return [block.instance_id for block in blocks]


@cache.memoize(timeout=86400)
def blocked_users(user_id) -> List[int]:
    """The accounts `user_id` blocks, sorted so that in_sorted_list can be used; none for 0, a logged-out reader. Cached
    for a day, so whatever changes a block must delete the memo."""
    if user_id == 0:
        return []
    blocks = db.session.query(UserBlock).filter_by(blocker_id=user_id)
    return sorted([block.blocked_id for block in blocks])  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=10)
def blocklist_membership(user: User, blocklist: Blocklist) -> int:
    """`user`'s SUBSCRIPTION_* state in `blocklist`, cached for a few seconds."""
    if blocklist is None:
        return False
    return blocklist.subscribed(user.id)


def rss_token_user():
    """The local account whose RSS token this request's `?token=` carries, or None; a banned or deleted account's token
    does not work.

    It is how a member's reader, which has no session, gets in on a private instance."""
    rss_token = request.args.get('token')
    if not rss_token:
        return None
    # Asked several times per RSS request, so kept on g; for this request object only, as g can outlive a request.
    request_now = request._get_current_object()
    kept = g.get('_rss_token_user')
    if kept is None or kept[0] is not request_now:
        kept = g._rss_token_user = (request_now, User.query.filter(
            User.rss_token == rss_token.strip(),
            User.ap_id == None,  # noqa: E711 -- a local account
            User.banned == False,  # noqa: E712
            User.deleted == False).first())  # noqa: E712
    return None if kept[1] is not None and kept[1].access_has_lapsed() else kept[1]


@cache.memoize(timeout=86400)
def get_community_theme_allowed(community_id: int, user_id: int) ->bool:
    """Whether `user_id` lets this community's own theme show; they do until they say otherwise."""
    community_theme_allowed = CommunityThemeAllowed.query.filter_by(community_id=community_id,user_id=user_id).first()
    if community_theme_allowed is None:
        return True
    return community_theme_allowed.allowed


def unapply_blocklist_from_user(blocklist_id: int, user_id: int):
    """Remove the blocks that a local user got from this blocklist, unless another blocklist they are subscribed to
    also blocks the same account. Blocks made by hand are left alone."""
    db.session.execute(text('''
        DELETE FROM "user_block" ub
        WHERE ub.blocker_id = :user_id AND ub.blocked_via_blocklist = true
          AND ub.blocked_id IN (SELECT user_id FROM "blocklist_item" WHERE blocklist_id = :blocklist_id)
          AND NOT EXISTS (SELECT 1 FROM "blocklist_item" bi
                          JOIN "blocklist_member" bm ON bm.blocklist_id = bi.blocklist_id
                          WHERE bm.user_id = :user_id AND bi.blocklist_id != :blocklist_id AND bi.user_id = ub.blocked_id)
    '''), {'blocklist_id': blocklist_id, 'user_id': user_id})
    db.session.commit()
    cache.delete_memoized(blocked_users, user_id)


def _local_subscriber_ids(blocklist_id: int) -> List[int]:
    """The local accounts subscribed to a blocklist."""
    return list(db.session.execute(text('''
        SELECT bm.user_id FROM "blocklist_member" bm JOIN "user" u ON u.id = bm.user_id
        WHERE bm.blocklist_id = :blocklist_id AND u.ap_id is null
    '''), {'blocklist_id': blocklist_id}).scalars())


def remove_blocklist_locally(blocklist: Blocklist):
    """Delete a blocklist from the db, after taking away the blocks it gave to local subscribers.
    Used when a local user deletes their blocklist, or a remote instance tells us one of its blocklists was deleted."""
    for subscriber_id in _local_subscriber_ids(blocklist.id):
        unapply_blocklist_from_user(blocklist.id, subscriber_id)
        cache.delete_memoized(blocklist_membership, db.session.get(User, subscriber_id), blocklist)
    db.session.query(BlocklistMember).filter(BlocklistMember.blocklist_id == blocklist.id).delete()
    db.session.query(BlocklistJoinRequest).filter(BlocklistJoinRequest.blocklist_id == blocklist.id).delete()
    db.session.query(BlocklistItem).filter(BlocklistItem.blocklist_id == blocklist.id).delete()
    db.session.delete(blocklist)
    db.session.commit()
