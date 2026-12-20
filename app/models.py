from __future__ import annotations

import base64
import hashlib
import html
import math
import os
import uuid
import re
import secrets
import unicodedata
from contextlib import suppress
from functools import cache as cache_function
from datetime import datetime, timedelta, date, timezone
from hashlib import sha256
from time import time
from typing import List, Union
from urllib.parse import urlparse, urlsplit, parse_qs, urlencode, unquote
from zoneinfo import ZoneInfo

import pendulum
import jwt
from flask import current_app, g, has_request_context, json
from flask_babel import _, lazy_gettext as _l
from flask_babel import force_locale, gettext
from flask_login import UserMixin, current_user
from flask_sqlalchemy.query import Query
from furl import furl
from redis.exceptions import LockNotOwnedError
from slugify import slugify
from sqlalchemy import or_, text, desc, Index, func, and_, event, inspect, select, case
from sqlalchemy.orm import Session, validates, with_loader_criteria
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.dialects.postgresql import BIT
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy_searchable import search as fulltext_search
from sqlalchemy_utils.types import \
    TSVectorType  # https://sqlalchemy-searchable.readthedocs.io/en/latest/installation.html
from cryptography.fernet import Fernet
from werkzeug.security import generate_password_hash, check_password_hash

from app import db, login, cache, celery, httpx_client, constants, app_bcrypt, shaped_memo_name
from app.permission_cache import permission_version
from app.permissions import holds_any_grant, recipient_ids, user_access
from app.oauth_scopes import covers
from app.constants import MICROBLOGS_COMMUNITY_NAME, AUTOMATED_REPORTER, SUBSCRIPTION_NONMEMBER, SUBSCRIPTION_MEMBER, SUBSCRIPTION_MODERATOR, SUBSCRIPTION_OWNER, \
    SUBSCRIPTION_BANNED, SUBSCRIPTION_PENDING, NOTIF_USER, NOTIF_COMMUNITY, NOTIF_TOPIC, NOTIF_POST, NOTIF_REPLY, \
    NOTIF_FEED, NOTIF_DEFAULT, NOTIF_REPORT, NOTIF_MENTION, POST_STATUS_REVIEWING, \
    POST_STATUS_PUBLISHED, POST_TYPE_VIDEO, INVITE_MEMBERS_ONLY, INVITE_MODS_ONLY, INVITE_OWNER_ONLY, POST_TYPE_GALLERY, \
    POST_TYPE_IMAGE, VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC, VISIBILITY_UNLISTED
import app as app_pkg
# The module, not the name: app.storefront reads SiteDomain from this module (import cycle: storefront)
import app.storefront as storefront
import app.local_only as local_only
import app.email_address as email_address
from app.clock import utcnow  # noqa: F401  (re-exported: callers import it from here)
from app.onion import is_onion_request, stamp_activity
from app.onion_store import onion_store_needed, onion_store_optional, read_other_store, request_redis
from app.relays import current_relay_id
from app.rsa_keys import RsaKeys


def is_local_url(url) -> bool:
    """True when `url` is on the primary domain: SERVER_URL itself or SERVER_URL then '/'. A bare prefix test took a
    lookalike host (https://piefed.example.evil.com for https://piefed.example) for this one.

    The primary domain only, on purpose (plan C3): it backs User/Community/Feed.is_local, where a row of any hosted
    domain is local by its NULL ap_id and only a legacy default-domain row is told by its URL, and feeds are the
    default's. `is_hosted_url` is the test for any hosted domain's URL, `storefront.is_federating_url` the inbound
    "is it ours" test of federation (federating domains only, never the onion)."""
    base = current_app.config['SERVER_URL']
    return isinstance(url, str) and (url == base or url.startswith(base + '/'))


def _hosted_bases() -> tuple[str, ...]:
    """Every hosted domain's base URL, read once per request (a page tests many rows): a worker reads them each time,
    as it keeps one app context for life and a request-less g would never see a new domain."""
    if has_request_context() and '_hosted_bases' in g:
        return g._hosted_bases
    bases = tuple(storefront.domain_base_url(row) for row in storefront.domain_rows())
    if has_request_context():
        g._hosted_bases = bases
    return bases


def is_hosted_url(url) -> bool:
    """`is_local_url` for any hosted domain: a post, comment or private message is named on its owner's domain
    (plan C3), so a sister domain's is ours too. SERVER_URL is tested first, so the primary domain's reads no rows."""
    return is_local_url(url) or (isinstance(url, str) and
                                 any(url == base or url.startswith(base + '/') for base in _hosted_bases()))


def federation_base(obj) -> str:
    """The origin a post's or comment's URLs are named on: the author's domain when the author is ours, else the
    domain of the local community it is in, else the primary domain's (SERVER_URL); a local-only domain's
    (`storefront.federating_base`) is the primary's too. `federation_urls.object_base`
    returns this for a post or comment (that module imports this one, so this one cannot import it). Never the
    storefront a request came in on: a Celery task has none."""
    for actor in (obj.author, obj.community):
        if actor is not None and actor.is_local():
            return storefront.federating_base(actor.home_domain())   # a local-only domain's: the primary's
    return storefront.domain_base_url(storefront.primary_domain())


def votes_cast_key(user_id: int) -> str:
    return f'votes_cast_{date.today()}_{user_id}'


def votes_cast_today(user_id: int, needed: bool = True) -> int:
    """Votes `user_id` cast today: the clearnet ones, counted in the main Redis, plus the onion ones, counted in the
    RAM-only onion store (app/onion_store.py), so neither path gets a quota of its own. A vote's quota check is
    `needed`, so an onion request finding its store down is answered 503; a page that only shows the count
    (needed=False) reads 0 instead."""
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
    """Add `detection` (scored by `now`) to the user's AI-detection results of the last 24 hours, and return them all,
    from both paths: it is written to this request's own store (app/onion_store.py), and the other store's last 24
    hours are read with it, so a streak split across clearnet and the onion is still one streak. An onion request
    that finds its store down records nothing and gets nothing back: the tally is a heuristic, and the post or reply
    still goes in."""
    redis_key = f'ai_detection:user:{user_id}'
    detections = []
    with onion_store_optional():
        redis = request_redis()
        redis.zadd(redis_key, {json.dumps(detection): now})
        redis.zremrangebyscore(redis_key, 0, now - 86400)   # entries older than 24h
        if is_onion_request():
            # the onion store's tally is gone after a day, not only when the user posts again
            redis.expire(redis_key, 86400)
        detections = redis.zrange(redis_key, 0, -1) + read_other_store(
            lambda other: other.zrangebyscore(redis_key, now - 86400, '+inf'), [])   # not pruned there: read-only
    return detections


def ai_verdict(response):
    """The AI-detection endpoint's answer as `(detection_result, confidence)`.

    None when the endpoint did not answer usably. D1331: `Post.new` and
    `PostReply.new` both read `is_ai.json()['confidence']` and
    `['detection_result']` outright, so an endpoint answering a 200 with an error
    body, a different version of its API, or a proxy's own HTML page raised a
    KeyError (or a JSON decode error before that) and lost the post or the
    comment. Neither one is worth a post.

    `bool` is excluded explicitly because `True` is an `int` in Python and
    `True > 0.8`, so a `confidence: true` would otherwise count as certainty.
    """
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


def image_url_from(value, prefer_last: bool = False):
    """The url out of an actor's or object's `icon`/`image`, whatever shape a peer
    sent.

    D1325 gave the three profile-refresh tasks and `actor_json_to_model` one
    reading of these two keys. D1341 is the copy this file kept: `Post.new`'s Video
    branch read `request_json['object']['icon'][-1]['url']` behind an
    `isinstance(..., list)` test that says nothing about the list being non-empty
    or its entries being objects, so a peer's Video with `icon: []` was an
    IndexError and `icon: [5]` a TypeError -- and the post was lost either way.

    Round 143's property test looked for the shape in `app/activitypub/util.py`
    only, which is why this one survived it (fact 687, one file over). It now scans
    every file under app/.

    Which end of a list is used is kept as it was: the LAST entry for an icon, where
    the largest is conventionally offered, and the FIRST for an image. An entry that
    is unusable gives None rather than a look at the other end.

    D1405. Every shape is read through `_as_url`, so the scheme is checked here and
    nowhere else. What this function returns becomes `File.source_url`, and
    `File.view_url()`, `User.avatar_image()`, `User.cover_image()` and the Community
    and Feed equivalents all return that string unchanged when there is no local copy
    (`served_path` rewrites only our own `app/` paths). Twelve templates put
    `view_url()` in a bare `href` and eight put `avatar_image()`/`cover_image()` there,
    including `user/show_profile.html:40` -- so an actor with
    `icon: {"url": "javascript:alert(document.domain)"}` was a clickable javascript:
    link on its own profile page for every visitor. Measured:

        PROBE actor icon      source_url='javascript:alert(document.domain)'
              avatar_image()  'javascript:alert(document.domain)'
              cover_image()   'javascript:alert(2)'

    An ALLOWLIST of http(s) rather than the href blocklist `Post.url` gets
    (`url_is_storable`), and the reason is what the value is FOR: this instance fetches
    it, with `httpx`, in `make_image_sizes`. A scheme httpx cannot fetch is not a
    picture this instance could ever display, so there is no legitimate `magnet:` or
    `matrix:` image to protect and nothing to audit -- the argument recorded at
    UNSAFE_URL_SCHEMES for keeping link schemes open does not apply to an image.

    1024 is `File.source_url`'s own width, so a peer cannot make a DataError at commit
    out of a very long url either.
    """
    if isinstance(value, str):
        return _as_url(value, 1024)
    if isinstance(value, dict):
        return _as_url(value.get('url'), 1024)
    if isinstance(value, list) and value:
        entry = value[-1] if prefer_last else value[0]
        if isinstance(entry, dict):
            return _as_url(entry.get('url'), 1024)
        if isinstance(entry, str):
            return _as_url(entry, 1024)
    return None


def video_preview(obj: dict):
    """The thumbnail a video Note names in `preview`, as (url, alt text, width, height), or None (I1, I2).

    Loops sends `{type: Image, name, width, height, url: {href, mediaType}}`; `url` may also be a string or a list
    of such links, and `preview` a list of objects. A link whose mediaType is not an image is passed over: that
    would be the video file itself, which is never fetched on the inbox path (C4 ruling R2)."""
    preview = obj.get('preview')
    if isinstance(preview, list):
        preview = next((p for p in preview if isinstance(p, dict) and p.get('type') == 'Image'), None)
    if not isinstance(preview, dict) or preview.get('type') != 'Image':
        return None
    link = preview.get('url')
    if isinstance(link, list):
        link = link[0] if link else None
    if isinstance(link, dict):
        if not str(link.get('mediaType') or 'image/').startswith('image/'):
            return None
        link = link.get('href')
    url = _as_url(link, 1024)
    if url is None:
        return None
    return url, _as_text(preview.get('name')), _as_int(preview.get('width'), None), _as_int(preview.get('height'), None)


def _as_int(value, default):
    """An integer out of a peer's document, or `default`.

    D1339's companions. These columns are Integer, Float and String, so a peer
    sending a list where a number belongs is a DataError at commit -- which
    poisons the transaction and loses the post, not just the field.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            (isinstance(value, float) and not math.isfinite(value)):
        return default   # json reads NaN and Infinity, and int() of either raises
    return int(value)


def _as_float(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return float(value)
    except OverflowError:   # a JSON integer past about 1e308
        return default


def _as_text(value, limit=None):
    """A string out of a peer's document, or None, trimmed to what fits.

    `limit` is the column's own width. A peer choosing a 200-character timezone
    for a `String(30)` is a DataError at commit, which loses the post and not just
    the field -- the same arithmetic as every other value here.
    """
    if not isinstance(value, str) or not value:
        return None
    return value[:limit] if limit else value


def _as_url(value, limit=None):
    """An http(s) URL out of a peer's document, or None.

    D1403. Three of an Event's fields are URLs a peer supplies, and all three were read
    with `_as_text` -- which checks that the value is a string and trims it to the
    column's width, and says nothing about its scheme. `post/_post_full.html:219`
    renders one of them as a link:

        <a href="{{ event.online_link }}" target="_blank" rel="nofollow ugc">

    so a peer sending `onlineLink: "javascript:alert(document.domain)"` got a clickable
    `javascript:` href on the post page. Measured, straight out of `Post.new`:

        stored online_link:                'javascript:alert(document.domain)'
        stored external_participation_url: 'javascript:alert(2)'
        stored buy_tickets_link:           'javascript:alert(3)'

    `rel="nofollow ugc"` does not stop a scheme from executing, and the other two are
    stored unrendered today -- a template linking them later would inherit the hole.

    `http://` and `https://` are exactly what the local form requires of the same
    fields (`CreateEventForm.online_link`, `Regexp(r'^https?://')`), so the two
    producers of an Event now agree on what a link is. A value that is not one is
    dropped rather than refused: the rest of the event is still worth ingesting, and
    None is what these columns hold for an event that named no link at all.
    """
    text = _as_text(value, limit)
    if text is None:
        return None
    return text if text.lower().startswith(('http://', 'https://')) else None


def _as_dict(value):
    """A mapping out of a peer's document, or an empty one.

    D1397. `'type' in x and x['type'] == 'Mention'` is how this codebase reads an
    element of a peer's array, and over a STRING element `in` is a substring test
    while the subscript is `TypeError: string indices must be integers`. Every
    actor URL that happens to contain the key reaches it -- `prototype`,
    `typewriter`, `stereotype`, `.../type/1` -- and the exception leaves the inbox
    request through the handler, so one crafted `tag` entry stops the activity
    being processed at all. The arrays themselves are `isinstance(..., list)`
    checked at every site; their ELEMENTS were not.

    An empty dict rather than None, so the reads that follow need no second guard:
    `'type' in {}` is False and `{}.get('type')` is None, which is what a peer
    sending something that is not an object should amount to.

    Where a bare string IS meaningful -- an `attributedTo` entry naming an actor by
    url -- the caller keeps its own `isinstance(..., str)` arm, as
    app/activitypub/util.py:4472 and :4556 already do. This helper is for the
    elements that only ever make sense as objects.
    """
    return value if isinstance(value, dict) else {}


# R223: an event's 'More info' link federates as an extra Link attachment carrying this name, which is how
# ingest tells it apart from a Link holding the post's own url
MORE_INFO_LINK_NAME = 'More info'


def more_info_link(url: str) -> dict:
    return {'type': 'Link', 'href': url, 'name': MORE_INFO_LINK_NAME}


def is_more_info_link(attachment) -> bool:
    attachment = _as_dict(attachment)
    return attachment.get('type') == 'Link' and attachment.get('name') == MORE_INFO_LINK_NAME


def more_info_url_from(attachments):
    """The 'More info' link among a peer's attachments, scheme-checked as an Event's other links are, or None."""
    for attachment in attachments if isinstance(attachments, list) else []:
        if is_more_info_link(attachment):
            return _as_url(_as_dict(attachment).get('href'), 1024)
    return None


def actor_name_from_ap(activity_json, key='preferredUsername', limit=255):
    """The name a peer publishes for an actor under `key`, or None if it published
    nothing a name column can hold.

    D1372. Four places read `preferredUsername` by hand as
    `activity_json['preferredUsername'].strip()`, and one untrusted value failed
    three different ways: the key absent was `KeyError`, a number or a list was
    `AttributeError: 'int' object has no attribute 'strip'`, and a value wider than
    the column was a `DataError` at commit. In `refresh_user_profile_task` any of
    those aborts the task, so an actor whose document carries
    `preferredUsername: null` can never be refreshed again -- and the guard that
    was there, `except KeyError`, catches exactly one of the three.

    Stripped before the width test, because the width that matters is the width of
    what is stored. The mapping test is `public_key_pem`'s: what reaches these
    readers is whatever a peer's `.json()` returned, which may be a list or a bare
    string.
    """
    if not isinstance(activity_json, dict):
        return None
    value = _as_text(activity_json.get(key))
    if value is None:
        return None
    value = value.strip()
    return value[:limit] if value else None


def parse_ap_timestamp(value):
    """A timestamp out of a peer's document, or None if it does not read as one.

    Named for polls when it was written (`parse_poll_end_time`) and renamed when
    the Event branches turned out to need exactly the same thing: a string from a
    peer going into a `db.DateTime` column.

    D1330. `Post.new` assigned `request_json['object']['endTime']` straight into
    `Poll.end_poll`, a DateTime column, so a peer sending `endTime: "not a
    date"` was

        DataError: (psycopg2.errors.InvalidDatetimeFormat) invalid input syntax
        for type timestamp: "not a date"

    -- which also poisons the transaction, so the post is lost as well as the
    poll. The UPDATE path in `app/activitypub/util.py` already refused a missing
    endTime and assigned the string the same way; both go through this now.

    `parse_ban_expiry` beside it is the same two-step parse and is NOT reused: it
    answers None for a date in the past, which is right for a ban and wrong for a
    poll, since a poll that has already closed still has an end time.

    An offset is converted to UTC and dropped, because `Poll.end_poll` is
    `timestamp without time zone` and everything else in this file stores naive
    UTC (`utcnow`). Storing an AWARE datetime there would leave the conversion to
    the database session's own TimeZone, so the same document would mean different
    instants on differently configured servers. What the peer's string used to do
    was worse still: assigned as a string, PostgreSQL discarded the offset
    entirely, so `12:00+05:00` stored as 12:00 rather than 07:00 and the poll
    closed five hours late (recorded by round 129's
    `test_the_end_time_string_is_cast_by_postgres_to_a_naive_datetime`, which now
    asserts the conversion instead).
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):   # OverflowError: a UTC instant before year 1 or after year 9999
        return None
    return parsed


def parse_ap_published(value):
    """A peer's `published`, as `parse_ap_timestamp` reads it, but never later than now. `posted_at` feeds the hot
    sort's `ranking`, so an unclamped far-future date would pin a post to the top of every feed. End times and
    expiries may legitimately be in the future and keep `parse_ap_timestamp`."""
    parsed = parse_ap_timestamp(value)
    if parsed is None:
        return None
    return min(parsed, utcnow())


def property_value_fields(attachment, limit=1024):
    """The (label, text) pairs out of an actor's `attachment`, ready to store.

    D1354. Two copies of this loop read `field_data['type']`, `['value']` and
    `['name']` outright and then called `.strip()` on both, so every one of these
    raised out of `refresh_user_profile_task` -- and a task that raises leaves the
    actor UNREFRESHABLE, which is the consequence D1325 was about. Measured, each
    as the only entry of `attachment`:

        {'type': 'PropertyValue'}                    KeyError: 'value'
        {'type': 'PropertyValue', 'value': 'x'}      KeyError: 'name'
        {'type': 'PropertyValue', 'name': 'n'}       KeyError: 'value'
        {'type': ..., 'name': 'n', 'value': 5}       TypeError: argument of type
                                                     'int' is not iterable
        {'type': ..., 'name': 5, 'value': 'x'}       AttributeError: 'int' object
                                                     has no attribute 'strip'
        {'type': ..., 'name': 'n', 'value': None}    TypeError: argument of type
                                                     'NoneType' is not iterable
        {'value': 'x', 'name': 'n'}                  KeyError: 'type'
        'a string'                                   TypeError: string indices
                                                     must be integers
        5                                            TypeError: 'int' object is
                                                     not subscriptable
        None                                         TypeError: 'NoneType' object
                                                     is not subscriptable
        name and value of 3000 characters            DataError: value too long
                                                     for type character varying

    An entry this instance cannot read is SKIPPED rather than losing the refresh:
    the rest of the profile is still worth applying. `limit` is
    `UserExtraField.label`/`text`'s own String(1024), because a column width is not
    a validation rule the peer knows about.

    The Mastodon anchor conversion stays here so both callers share it -- the
    substring test `'<a ' in value` is only safe once `value` is known to be a str.
    """
    if not isinstance(attachment, list):
        return []

    fields = []
    for entry in attachment:
        if not isinstance(entry, dict) or entry.get('type') != 'PropertyValue':
            continue
        label, text = entry.get('name'), entry.get('value')
        if not isinstance(label, str) or not isinstance(text, str):
            continue
        if '<a ' in text:
            text = app_pkg.utils.mastodon_extra_field_link(text)
        fields.append((label.strip()[:limit], text.strip()[:limit]))
    return fields


def public_key_pem(document):
    """The PEM a peer's actor document offers, or None.

    D1354. `activity_json['publicKey']['publicKeyPem']` in
    `refresh_user_profile_task` was a KeyError for a document with no `publicKey`,
    a TypeError for one where it is a string or a number, and -- worse than either
    -- `{'publicKeyPem': None}` stored the STRING 'None' as the key, which no
    signature can ever verify against.
    """
    if not isinstance(document, dict):
        return None
    key = document.get('publicKey')
    if not isinstance(key, dict):
        return None
    pem = key.get('publicKeyPem')
    return pem if isinstance(pem, str) and pem else None


def language_from_ap(value):
    """The (code, name) of a Language out of a peer's `language` entry, or None.

    D1355. Seven sites read `['identifier']` and `['name']` off whatever the peer
    sent. Measured through `refresh_community_profile_task`, each as the only entry
    of a community's `language` list:

        'en'                                 TypeError: string indices must be
                                             integers -- and a list of plain
                                             language codes is a shape peers send
        {'identifier': 'en'}                 KeyError: 'name'
        {'name': 'English'}                  KeyError: 'identifier'
        {'identifier': 5, 'name': '...'}     ProgrammingError: operator does not
                                             exist: character varying = integer
        None / 5                             TypeError: not subscriptable
        a 50-character identifier            DataError: value too long for type
                                             character varying

    `Language.code` is String(5) and `Language.name` is String(50), so both are
    capped: a column width is not a validation rule the peer knows about. A missing
    name falls back to the code, because a language this instance can identify is
    worth keeping even unnamed -- but without an identifier there is nothing to
    key on, so that gives None and the caller skips the entry.
    """
    if not isinstance(value, dict):
        return None
    code = _as_text(value.get('identifier'), 5)
    if not code:
        return None
    return code, _as_text(value.get('name'), 50) or code


def adjust_domain_post_count(post, delta):
    """Move `Domain.post_count` by `delta` for the domain this post's url belongs to.

    D1362. `Domain.post_count` was incremented when a post was created and
    decremented in exactly one place -- an EDIT that moved a post from one domain to
    another. Deleting a post left it alone, and unlike `Community.post_count` and
    `Tag.post_count` there is no nightly recount for domains
    (`update_community_stats` and `update_hashtag_counts` cover those two), so the
    number only ever grew.

    Two things read it, and both are wrong once it has drifted:

      * `app/domain/routes.py` offers the domain's RSS feed only `if
        domain.post_count > 0`, so a domain whose only post was deleted keeps
        advertising a feed with nothing in it;
      * that feed's ETag is `f"{domain.id}_{hash(domain.post_count)}"`, and a
        conditional request matching it gets a 304 -- so a reader holding the ETag
        KEEPS THE DELETED POST until some other post arrives on the same domain.

    A post with no url has no domain and is nothing to do with this. The floor at 0
    is here because rows written before this existed are already too high, and a
    later delete must not push them negative.
    """
    # `db.session.get(Domain, None)` would answer None and the next guard would
    # catch it, so this early return is unobservable -- it is here to keep a SELECT
    # out of every delete of a post that has no url, which is most of them.
    if not post.domain_id:
        return
    domain = db.session.get(Domain, post.domain_id)
    if domain is None:
        return
    domain.post_count = max((domain.post_count or 0) + delta, 0)


def served_path(value):
    """The path `value` is served at, or `value` unchanged when it is not ours.

    D1363. Two spellings of one normalisation lived in this file. `File.view_url`,
    `medium_url` and `thumbnail_url` anchor it, taking `value[4:]` when the string
    starts with the media root; seventeen places in the icon, header, avatar and
    cover methods instead rewrote every occurrence of that prefix anywhere in the
    string. Both are reached with `source_url`, which is a peer's string, so one
    File could render two different URLs depending on which method a template
    called.

    Our own generated paths cannot contain a second copy of the prefix -- the shards
    are two characters each and the filename is last -- so this is about what a peer
    can put in `source_url`, and about there being one answer rather than two.

    The seventeen sites were each an `if startswith(...) / else` pair returning the
    rewritten value or the value itself, which is exactly this function; collapsing
    them removed thirty-four lines that no test could reach separately.
    """
    if not isinstance(value, str):
        return value
    return f'/{value[4:]}' if value.startswith('app/') else value


MEDIA_ROOT = 'app/static/media'   # every file of ours a URL names is under it: uploads, icons, avatars, thumbnails
JPEG_RENDITION_ROOT = MEDIA_ROOT + '/jpeg'   # the JPEGs app/jpeg converts our WebP, AVIF and HEIC uploads to on request


def jpeg_rendition_path(file_id: int) -> str:
    """Where the JPEG of File `file_id`'s upload is cached (app/jpeg). Only that converter writes it, for that row only,
    so the row's delete removes it without asking who else names it."""
    return f'{JPEG_RENDITION_ROOT}/{file_id % 100:02d}/{file_id}.jpg'
MEDIA_DIRECTORY = 'app/static/media/posts'
# The only names store_uploaded_media writes: two shard directories that are the name's first four characters
_STORED_NAME = re.compile(r'([A-Za-z0-9]{2})/([A-Za-z0-9]{2})/([A-Za-z0-9]{15})\.(?:mp4|mov|webm|mp3|m4a|ogg)')


def media_of(post) -> dict | None:
    extensions = post.extensions if isinstance(post.extensions, dict) else {}
    media = extensions.get('media')
    return media if isinstance(media, dict) else None


# W2.1b (V3): the smaller copies of a video upload, by their short side, largest first
RENDITION_SIDES = (480, 360)

# What a file's name ends in when it is a video, lower case
VIDEO_FILE_EXTENSIONS = ('.mp4', '.webm', '.mov', '.m4v')


def rendition_name(source: str, side: int) -> str:
    """The rendition at `side` of the upload at `source` (a path, a URL or an S3 key): beside it, `<name>_<side>p.mp4`.
    Derived, never stored, so a removal never trusts a name from the record."""
    return f'{os.path.splitext(source)[0]}_{side}p.mp4'


# Owner ruling H4: an upload's HLS copies, when the admin offers HLS (app.shared.tasks.media's make_hls), in
# `<name>_hls/` beside it: a master playlist, and for each variant (the upload itself when it is H.264, then each
# rendition) a playlist and the one fragmented MP4 it plays by byte range. The names are derived, never stored, so a
# removal never trusts a name from the record.
HLS_VARIANTS = ('source',) + tuple(f'{side}p' for side in RENDITION_SIDES)
HLS_SETTING = 'video_hls'


def hls_directory(source: str) -> str:
    """The HLS copies' directory (or key prefix) of the upload at `source`: a path, a URL or an S3 key."""
    return f'{os.path.splitext(source)[0]}_hls'


def hls_master(source: str) -> str:
    return f'{hls_directory(source)}/master.m3u8'


def hls_names(source: str) -> list[str]:
    """Every file the HLS copies of the upload at `source` can be: what a removal takes away."""
    directory = hls_directory(source)
    return [hls_master(source)] + [f'{directory}/{variant}.{extension}' for variant in HLS_VARIANTS
                                   for extension in ('m3u8', 'mp4')]


def hls_of(post) -> list[dict]:
    """The HLS variants recorded for `post`'s upload, in HLS_VARIANTS' order: only well-formed entries, one per name."""
    found = (media_of(post) or {}).get('hls')
    entries = [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []
    by_name = {}
    for entry in entries:
        name = entry.get('name')
        if name in HLS_VARIANTS and all(type(entry.get(key)) is int and entry[key] > 0
                                        for key in ('width', 'height', 'bandwidth', 'bytes')):
            by_name[name] = {key: entry[key] for key in ('name', 'width', 'height', 'bandwidth', 'bytes')}
    return [by_name[name] for name in HLS_VARIANTS if name in by_name]


def renditions_of(post) -> list[dict]:
    """The renditions recorded for `post`'s upload, largest first: only well-formed entries, at most one per side."""
    found = (media_of(post) or {}).get('renditions')
    entries = [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []
    by_side = {}
    for entry in entries:
        side = entry.get('side')
        if side in RENDITION_SIDES and type(side) is int and all(
                type(entry.get(key)) is int and entry[key] > 0 for key in ('width', 'height', 'bytes')):
            by_side[side] = {'side': side, 'width': entry['width'], 'height': entry['height'], 'bytes': entry['bytes']}
    return [by_side[side] for side in RENDITION_SIDES if side in by_side]


def media_local_path(post) -> str | None:
    """The local file behind `post.url`, when it is media this server stored for this post, else None.

    `post.url` is not trusted: a link post can name any URL, including another post's media or a traversal. A path
    is returned only for a local post with a media record (which only store_uploaded_media writes) whose URL is
    exactly a name store_uploaded_media would write, resolving inside the media tree. It lives here, not in
    app.shared.media, so that Post.delete_dependencies can use the same rule."""
    if media_of(post) is None or not post.is_local() or not isinstance(post.url, str):
        return None
    name = ''
    # the post's domain names a new upload (plan C3); one stored before that is on SERVER_URL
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


def markdown_source(document, require_media_type=True):
    """The markdown a peer offered in an object's `source`, or None if it offered
    none usable.

    D1346. Eleven sites read this by hand, in three spellings, and every one of
    them subscripted `content` outright:

        if 'source' in x and x['source'].get('mediaType') == 'text/markdown':
            body = x['source']['content']

    `source` is optional in ActivityPub and its shape is entirely the peer's
    choice, so each of those reads is a way to lose the whole object. Measured
    against `Post.new`, with `content` present on the object as normal:

        source={}                                       KeyError: 'mediaType'
        source={'content': 'x'}                         KeyError: 'mediaType'
        source={'mediaType': 'text/markdown'}           KeyError: 'content'
        source={'mediaType': 'text/markdown',
                'content': 5}                           TypeError: expected
                                                        string or bytes-like
                                                        object, got 'int'

    -- the last from `markdown_to_html`, which hands the value to a regex. A
    `source` that is a string rather than an object was `AttributeError: 'str'
    object has no attribute 'get'` at the six sites spelled with `.get`.

    Returning None means "the peer offered no markdown", which every caller
    already has an arm for: they fall back to the HTML in `content`, which is
    what an object without `source` has always done. An empty string is markdown
    the peer really sent, so it is returned rather than treated as absent.

    `require_media_type=False` for the one caller that has no HTML to fall back
    to -- `Feed(description=...)`, whose html comes from `summary` instead, and
    which accepted a `source` with no `mediaType` at all before this helper
    existed. Everywhere else a missing `mediaType` means the HTML in `content` is
    used, which is the older and safer reading of an ambiguous document.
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


def s3_key_from_url(url):
    """The object key this URL names in OUR bucket, or None if it names none.

    D1343, and the S3 half of D1324. Six places turned a URL into a key by
    `url.replace(f'https://{S3_PUBLIC_URL}/', '')` behind
    `url.startswith(f'https://{S3_PUBLIC_URL}')`, and both halves are wrong for a
    value that ARRIVES FROM A PEER. `File.source_url` does arrive from a peer --
    it is set from `request_json['object']['image']['url']` and
    `['icon'][-1]['url']`, which is what D1324 repaired for the on-disk branch of
    the same method while leaving this one alone. Measured, with
    `S3_PUBLIC_URL = cdn.example.com`:

        source_url                                     key sent to delete_objects
        https://cdn.example.com/users/victim/avatar.webp  users/victim/avatar.webp
        https://cdn.example.com.evil.test/x/y.png         the whole URL
        https://cdn.example.com/../../secret.png          ../../secret.png
        https://cdn.example.com/%2e%2e/secret.png         %2e%2e/secret.png
        https://cdn.example.com/                          '' (the empty key)

    The first line is a remote instance deleting any object in this instance's
    bucket -- another user's avatar, another community's icon -- by naming it as
    its post's image and waiting for the post to be deleted. The second is the
    prefix test having no boundary, so a host that merely STARTS with ours passed
    it.

    So: the host must EQUAL the host of `S3_PUBLIC_URL`, any path prefix in
    `S3_PUBLIC_URL` must be matched as a whole segment, the path is unquoted
    before it is read (`%2e%2e` is `..`), and a key with an empty, `.` or `..`
    segment is refused. Refusing is safe: nothing this instance wrote has such a
    key, so no legitimate delete is lost.

    Naming an object is not the same as owning it, which no URL can settle;
    `s3_object_is_referenced_elsewhere` is what answers that.
    """
    if not isinstance(url, str) or not url:
        return None
    public = current_app.config.get('S3_PUBLIC_URL') or ''
    if not public:
        return None
    base = urlparse(f'https://{public}')
    parsed = urlparse(url)
    # Hosts are case-insensitive, so a peer echoing the same object back in a
    # different case names the same object. Keys are NOT, so the path is left
    # exactly as it reads.
    if parsed.scheme not in ('http', 'https') or \
            parsed.netloc.lower() != base.netloc.lower():
        return None
    key = unquote(parsed.path).lstrip('/')
    prefix = unquote(base.path).strip('/')
    if prefix:
        if not key.startswith(prefix + '/'):
            return None
        key = key[len(prefix) + 1:]
    # An empty key needs no test of its own: `''.split('/')` is `['']`, and an
    # empty SEGMENT is already refused below. A separate `if not key` was here
    # and no mutant could kill it (fact 708).
    if any(segment in ('', '.', '..') for segment in key.split('/')):
        return None
    return key


def s3_object_is_referenced_elsewhere(url, file_id=None, post_id=None):
    """Whether any row other than this one still names the bucket object `url` names.

    D1343. Two separate reasons the caller needs this, both measured:

    * a peer can put this instance's own S3 URL in a post's image, so the row
      being deleted may never have owned the object it names; and
    * `Post.url` is shared BY DESIGN. Cross-posts are found by url equality
      (`Post.cross_posts`), so a federated video mirrored into the bucket is
      named by up to ten Post rows, and deleting one of them must not take the
      file the other nine still play.

    Matched by the key each row's value resolves to (`s3_key_from_url`: `%61` is
    `a`, a query string is no part of a key), not by the stored spelling: a peer
    spelling a victim's URL another way named another "object" to an exact match,
    and had the victim's deleted (final re-review N-I1). Candidates are narrowed by
    the key's last segment, which our own rows store as written.
    """
    key = s3_key_from_url(url)
    if key is None:
        return False
    written, by_url, authors, unsure = _records_naming(key, file_id, any_author=True, in_s3=True, post_id=post_id)
    return bool(unsure or written or by_url or authors)


def _locally_owned_files(file_ids):
    """Of the File ids given, those a local record owns: one our upload code made (`file_name`), one in a local
    account's media library (`user_file`), a local account's avatar or cover, a local community's or feed's icon or
    banner, or the image of a local author's post or comment. A peer's File is none of these."""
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
    """The local accounts that own each of the File ids given: the uploader of a media-library row (`user_file`), the
    account whose avatar or cover it is, the owner of the local community or feed whose icon or banner it is, and the
    local author of the post (its image or album) or comment whose image it is. A peer's File has none."""
    hosted = storefront.hosted_instance_ids()
    local_users = select(User.id).where(User.instance_id.in_(hosted))
    pairs = [select(user_file.c.file_id, user_file.c.user_id).where(user_file.c.file_id.in_(file_ids),
                                                                    user_file.c.user_id.in_(local_users)),
             select(User.avatar_id, User.id).where(User.avatar_id.in_(file_ids), User.instance_id.in_(hosted)),
             select(User.cover_id, User.id).where(User.cover_id.in_(file_ids), User.instance_id.in_(hosted)),
             select(Post.image_id, Post.user_id).where(Post.image_id.in_(file_ids), Post.user_id.in_(local_users)),
             select(post_file.c.file_id, Post.user_id).join(Post, Post.id == post_file.c.post_id).where(
                 post_file.c.file_id.in_(file_ids), Post.user_id.in_(local_users)),   # a local post's album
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


# The retention lookup's bounds (security review, DoS). A name is looked up only when its stem has at least
# NAME_STEM_MIN characters: ours have 15 (gibberish), and a peer naming `.../a` would otherwise LIKE '%a%' across
# file and post. Each candidate select reads at most RETENTION_CANDIDATES rows; one that reaches it is unsure, which
# keeps the file (fail closed).
NAME_STEM_MIN = 12
RETENTION_CANDIDATES = 200


def _too_vague(path: str) -> bool:
    """Whether `path`'s name is too short to be ours or to be looked up (`NAME_STEM_MIN`): its file is never removed."""
    return len(os.path.splitext(os.path.basename(path))[0]) < NAME_STEM_MIN


def _records_naming(path: str, file_id: int | None, any_author: bool = False, in_s3: bool = False,
                    post_id: int | None = None) -> tuple[list[int], list[int], set[int], bool]:
    """The records other than File `file_id` that name the local media file at `path` (a resolved path in the media
    folders), or with `in_s3` the bucket object `path` is the key of: the Files naming it by a path only we write
    (`file_path`, `thumbnail_path`), the Files naming it by URL, and the local authors (with `any_author`, all
    authors) of posts linking it (other than the post whose own image this File is, and post `post_id`). Compared by
    the path or key each candidate's value resolves to, never by its spelling: the candidates are only narrowed by
    the file's name (a `LIKE '%<name>%'` on file's three columns and post's url and archived). The last value is
    `unsure`: the name is too vague to look up (`_too_vague`, nothing is queried) or a select reached its bound
    (`RETENTION_CANDIDATES`); a caller then keeps the file."""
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
    """Whether a record other than File `file_id`, our upload of the local media file at `path`, keeps that file
    (`_records_naming`): a File naming it by a path only we write, or a record of the upload's own uploader (its
    `_local_owners`): their media-library row, avatar, cover, community's or feed's icon or banner, or their post or
    comment image or link post. Another account's reference never keeps it: deleting your upload removes it. An
    upload no account owns (made before its record was linked to one) is kept by any locally owned record
    (`_locally_owned_files`, a local author's post). A peer's row never keeps a file. With `in_s3`, `path` is the
    bucket key of our upload, and the same rule holds for the bucket."""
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
    """Whether any record other than File `file_id` names the local media file at `path` (with `in_s3`, the bucket
    object of that key) (`_records_naming`): a File of any owner, a peer's or none included, or a post by any author.
    A match blocks (fail closed)."""
    written, by_url, authors, unsure = _records_naming(path, file_id, any_author=True, in_s3=in_s3)
    return bool(unsure or written or by_url or authors)


def reputation_delta(old_effect: float, new_effect: float, low_quality: bool) -> float:
    """What a change of vote does to the author's reputation.

    The policy, which the community flag states in its own label ("Low quality /
    toxic - upvotes in here don't add to reputation"): an upvote in a low-quality
    community earns nothing, a downvote always costs, and no vote is worth
    nothing. The delta is the difference between the two votes, so withdrawing a
    vote gives back exactly what it gave, and reversing one applies the new vote
    as well as removing the old.

    `old_effect` and `new_effect` are 0 for 'no vote', +1 for an upvote and -1
    for a downvote.
    """

    def earned(effect: float) -> float:
        return 0.0 if low_quality and effect > 0 else float(effect)

    return earned(new_effect) - earned(old_effect)


class PostReplyValidationError(Exception):
    """Custom exception for PostReply validation errors"""
    pass


class FullTextSearchQuery(Query):
    """A legacy Query with `.search()`. SQLAlchemy-Searchable 3 removed SearchQueryMixin; its
    module-level search() still accepts a legacy Query (it uses only column_descriptions,
    filter, order_by and params)."""

    def search(self, search_query, vector=None, regconfig=None, sort=False):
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
    signature_format = db.Column(db.String(16), nullable=False, server_default='cavage')  # S5: 'cavage' or 'rfc9421', learned by double-knocking
    # The server's own actor (Lemmy's site actor, Mastodon's /actor) and its key, learned when it signed a fetch under
    # secure mode (spec 2026-12-10-secure-mode-instance-signers-design.md). Never a User: it stands for the server.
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
        if self.failures > 7 and self.dormant == True:
            self.gone_forever = True
        elif self.failures > 2 and self.dormant == False:
            self.dormant = True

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
                               # each member's own (spec 2026-11-10-pixelfed-app-design §6): 'active', or 'request'
                               # until a recipient who does not follow the sender accepts or answers; hidden (filed
                               # away by the person, back with the next message); muted (its messages notify nobody
                               # who muted it)
                               db.Column('state', db.String(10), nullable=False, default='active',
                                         server_default='active'),
                               db.Column('hidden', db.Boolean, nullable=False, default=False, server_default='false'),
                               db.Column('muted', db.Boolean, nullable=False, default=False, server_default='false'),
                               db.PrimaryKeyConstraint('user_id', 'conversation_id')
                               )


# a message's pictures, in order (W1.4b2, spec 2026-11-10-pixelfed-app-design §6): uploaded first, or a peer's
# attachment; deleted with the message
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
# A post_file row of this weight is not part of the album: it remembers a gallery image an Update brought
# that matched a blocked image, so an unchanged album is recognised and not rebuilt (and rehashed) every time
GALLERY_BLOCKED_WEIGHT = -1  # any other weight (even none) is an album image


user_file = db.Table('user_file',
                     db.Column('user_id', db.Integer, db.ForeignKey('user.id')),
                     db.Column('file_id', db.Integer, db.ForeignKey('file.id')),
                     db.Column('size', db.Integer),
                     db.PrimaryKeyConstraint('user_id', 'file_id')
                     )


ALT_TEXT_MAX = 1500  # the width of File.alt_text


def storable_alt_text(value) -> str | None:
    """A peer's alt text as File.alt_text can hold it: a non-empty string, cut to the column, else None.
    A longer one was a StringDataRightTruncation at the next flush, and a dict one could not be adapted at all."""
    return value[:ALT_TEXT_MAX] if isinstance(value, str) and value else None


class File(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    file_path = db.Column(db.String(255))
    # True when OUR server wrote the file at file_path (the 512px copy of a peer's thumbnail, a resized image, an
    # upload), set with the path by the code that writes the file and by nothing a peer, an API caller or a form
    # supplies; the same rule as thumbnail_written_by_us (follow-up F3). False for every row from before the column.
    file_written_by_us = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    file_name = db.Column(db.String(255))
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    alt_text = db.Column(db.String(ALT_TEXT_MAX))
    source_url = db.Column(db.String(1024))
    thumbnail_path = db.Column(db.String(255))
    # True when OUR thumbnailer wrote the file at thumbnail_path, set in the same transaction as the path by the code
    # that writes the file and by nothing a peer, an API caller or a form supplies (follow-up F3). Rows from before
    # the column are False: a path shaped like our thumbnailer's is no proof that we wrote it.
    thumbnail_written_by_us = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    thumbnail_width = db.Column(db.Integer)
    thumbnail_height = db.Column(db.Integer)
    hash = db.Column(BIT(256), index=True)
    # True once our resizer tried a peer's image and could not make a copy of it (too many pixels, an unreachable or
    # non-image address). Feeds then show no preview rather than load the peer's original, which may be many
    # megabytes (usability L1). Pages that show the one image, the post page, still load it.
    local_copy_failed = db.Column(db.Boolean, nullable=False, default=False, server_default='false')

    user = db.relationship('User', lazy='dynamic', secondary=user_file)

    @staticmethod
    def _origin(canonical: bool, base: str | None = None) -> str:
        """Where a local file is served from: `base` when given (the domain federating it, plan C3), else the
        visitor's storefront, or with `canonical` the federation origin, for what a peer receives (spec §3.4)."""
        if base is not None:
            return base
        return storefront.canonical_url() if canonical else storefront.storefront_url()

    def stored_here(self) -> bool:
        """Whether the picture is ours, kept on disk or in our media storage at a hosted domain's address (an upload
        through the APIs keeps only that), rather than a peer's we name by its address. Only the media path, with no
        query or fragment: a page shows ours as an <img>, whose request carries the reader's cookies."""
        if self.file_path:
            return True
        if not is_hosted_url(self.source_url):
            return False
        parts = urlsplit(self.source_url)
        return parts.path.startswith('/static/media/') and '..' not in parts.path and not parts.query and \
            not parts.fragment

    def poster_url(self, canonical=False, base=None) -> str:
        """The picture a <video> shows before it plays, and a search engine's thumbnail of it: our own copy only, else
        ''. A peer's address is left out: a crawler that cannot reach the peer, or is told to fetch less from it,
        reports the video as unindexable, and a reader's browser would ask the peer for it. A picture that is itself a
        video file (a Loops post) is no picture."""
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
        # image paths must include fqdn (not just starting with /) because apps need
        # to make a request from outside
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
        # D1409, as `is_image_url` (app/utils.py) one round earlier: the value read here is
        # `thumbnail_url()`, which falls back to `source_url` -- a string a peer or an API
        # client supplied -- and an extension sniffed off `urlparse(url).path` is the
        # sender's to choose, because for a `javascript:` url the whole string after the
        # colon IS the path. `admin/media.html:34` gates a link on this method.
        common_image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.webp', '.avif', '.svg+xml',
                                   '.svg+xml; charset=utf-8']
        url = self.thumbnail_url()
        if app_pkg.utils.has_unsafe_url_scheme(url):
            return False
        parsed_url = urlparse(url)
        path = parsed_url.path.lower()
        return any(path.endswith(extension) for extension in common_image_extensions)

    @staticmethod
    def local_path_for_url(url: str):
        """The file this URL names on THIS server's disk, or None if it names none.

        D1324. `delete_from_disk` used to turn `source_url` into a path by string
        replacement -- `url.replace(f"{SERVER_URL}/", 'app/')` -- behind the test
        `url.startswith('http') and SERVER_NAME in url`. Both halves are wrong for
        a value that ARRIVES FROM A PEER, and `source_url` does: it is set from
        `request_json['object']['image']['url']` and `['icon'][-1]['url']` when a
        Create is processed (:2186, :2204, :2350) and from a remote actor's icon
        and image in `app/activitypub/util.py` (:741, :750).

        `SERVER_NAME in url` is a substring test, so any URL mentioning this
        instance anywhere passed it; and `replace` does not anchor, so a path
        could climb out of `app/`. Measured: a File whose source_url was
        `https://<this host>/../../tmp/probe_delete_target` deleted
        `/tmp/probe_delete_target` -- a remote instance could delete any file the
        application user can, by naming it in a post's image url and waiting for
        the post to be deleted.

        So: the host must EQUAL this server's (SERVER_NAME's, or the origin of a
        hosted domain, `is_hosted_url`), the path is unquoted before it is
        resolved (`%2e%2e` is `..`), and the resolved path must be inside the
        media folders (`app/static/media`), where every file of ours a URL names
        is stored. Inside `app/` was not enough: a peer naming a post image
        `https://<our host>/models.py` had the application's own code unlinked
        when the File was deleted.
        """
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

    def wrote_its_source(self) -> bool:
        """Whether our upload code wrote the local file this record's `source_url` names: only our upload sites give a
        record the file's name. A peer's record has none, whatever URL it holds, and neither has a media-library URL
        row: its `user_file` link records a URL someone typed, not a file we wrote."""
        return bool(self.file_name)

    @staticmethod
    def _in_the_media_folders(value) -> str | None:
        """The resolved path of `value`, a local path, when it is inside the media folders (`MEDIA_ROOT`, as
        `local_path_for_url` confines a URL), else None: nothing else is ever unlinked."""
        if not value or value.startswith('http'):
            return None
        resolved = os.path.realpath(value)
        return resolved if resolved.startswith(os.path.realpath(MEDIA_ROOT) + os.sep) else None

    def _may_remove_written(self, path: str, in_s3: bool = False, written_by_us: bool = False) -> bool:
        """Whether this record may unlink `path` (resolved, in the media folders), its `file_path` or
        `thumbnail_path`. Our upload's record may (`file_name`). A path our server marked as written by it
        (`written_by_us`: `file_written_by_us` or `thumbnail_written_by_us`) may when no other record names it. Any other only when a local account,
        community or feed owns it (`_local_owners`) and no other record of any kind names the path
        (`named_by_any_other_record`, fail closed). A peer post's File never does: until 397a91156 a peer's
        attachment could set `file_path`, and a path on our disk, even one shaped like our thumbnailer's, is no
        proof that we wrote it; only the mark is."""
        if _too_vague(path):
            return False
        if self.file_name:
            return True
        if written_by_us:
            return self.id is not None and not named_by_any_other_record(path, self.id, in_s3=in_s3)
        return self.id is not None and bool(_local_owners([self.id])) and \
            not named_by_any_other_record(path, self.id, in_s3=in_s3)

    def _left_on_disk(self, path: str) -> None:
        """A delete failed closed on a local file: say which, as the caller may blank the record (a moderation purge
        does), so an admin can still find an abusive original and remove it by hand (final re-review N-M3)."""
        current_app.logger.info(f'delete_from_disk: File {self.id} left {path} on disk: its record cannot prove the '
                                f'file is ours to remove')

    def delete_from_disk(self, purge_cdn=True, cache_urls=None, purge=False):
        """`cache_urls`, when given, receives the URLs this delete invalidates
        instead of them being flushed here.

        A local file named by `source_url` is unlinked by an ordinary delete only
        when our upload code wrote it (`wrote_its_source`) and no other record
        that keeps it still names it (`local_file_is_referenced_elsewhere`); a
        moderation or admin purge (`purge`) removes it whatever names it. A record
        that cannot prove we wrote the file (a peer's, a typed URL's, one made
        before upload names were kept) never removes it, purge or not: fail
        closed. The copies the server wrote for a record (`file_path`,
        `thumbnail_path`) go with it, a record made before upload names were
        kept keeping any copy another record names (`_may_remove_written`). The
        CDN copy of a local file is purged whenever its record goes.

        D1350. Deleting a post's image with `purge_cdn=False` was how every caller
        avoided one Cloudflare request per file, and the cost was that no post
        image was ever purged at all. A list lets the caller deleting a hundred
        posts flush once for all of them, so there is no reason left to turn the
        purge off.
        """
        purge_from_cache = []
        s3_files_to_delete = []
        if self.file_path:
            s3_key = s3_key_from_url(self.file_path) if _store_files_in_s3() else None
            if s3_key:   # the bucket follows the disk's rule: only a record that is ours removes it (N-I1)
                if self._may_remove_written(s3_key, in_s3=True, written_by_us=self.file_written_by_us):
                    s3_files_to_delete.append(s3_key)
                purge_from_cache.append(self.file_path)
            else:
                # D1349. The purge used to live inside `if os.path.isfile(...)`, so
                # a file already gone from disk was never purged from the CDN --
                # and the CDN is what the public reads. Measured: deleting a user
                # whose files had already been removed by any other means purged
                # nothing at all. Whether the local copy is still there says
                # nothing about whether an edge still holds it.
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
                if written and os.path.isfile(written):  # D1349, as above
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
            # `source_url` is the one of these three that a PEER writes, so naming
            # an object in this instance's bucket is not enough to have it deleted:
            # something else still pointing at it means this row did not own it
            # (D1343). The on-disk branch below is D1324's repair of the same
            # field.
            s3_key = s3_key_from_url(self.source_url) if _store_files_in_s3() else None
            if s3_key:   # as on disk (N-I1): only our upload's record, and only while nothing keeps the object
                if self.wrote_its_source() and not _too_vague(s3_key) and \
                        (purge or not local_file_is_referenced_elsewhere(s3_key, self.id, in_s3=True)):
                    s3_files_to_delete.append(s3_key)
                purge_from_cache.append(self.source_url)
            elif self.source_url.startswith('http'):
                # `local_path_for_url` answers None for anything that is not a
                # file of ours (D1324), and only a record our upload code made may
                # remove the file: a peer can name someone else's.
                local_path = self.local_path_for_url(self.source_url)
                if local_path:
                    purge_from_cache.append(self.source_url)   # whoever wrote it, as at BASE: the edge refetches
                    # A record that cannot prove we wrote the file (no `file_name`) never removes it, purge or
                    # not: a URL someone typed can name anyone's file (fail closed)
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
            except FileNotFoundError:   # another worker removed it first (D1349's race)
                ...

        if len(s3_files_to_delete) > 0:
            from app.shared.tasks.maintenance import delete_from_s3  # cycle: app.shared.tasks.maintenance imports from this module
            if current_app.debug:
                delete_from_s3(s3_files_to_delete)
            else:
                delete_from_s3.delay(s3_files_to_delete)

        if not purge_cdn:
            return
        if cache_urls is not None:
            cache_urls.extend(purge_from_cache)
        elif purge_from_cache:
            flush_cdn_cache(purge_from_cache)

    def evict_local_copies(self, cache_urls: list) -> None:
        """Drop our copies of a peer's image, so pages load it from `source_url` (`app/media_cap.py`). A value that is
        not a path inside `media/posts` is left as it is: a peer could set `file_path` until 397a91156, so the column
        can name anyone's file. This record stops naming the file either way, and the file itself goes once no other
        record names it (`named_by_any_other_record`, fail closed): the last record out removes it."""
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
                # D1351. Cloudflare's purge_cache endpoint takes at most 30 files
                # per request and answers 400 for a longer list. This sent whatever
                # it was given in one request and never read the response, so a
                # purge of 31 files failed silently -- and the callers that batch
                # (a community, a domain, a user's whole history) are exactly the
                # ones that exceed it.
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
        # D1308. The walk ended at a topic with no parent, and a cycle has none:
        # two topics each naming the other went round for ever, with the request
        # that asked for the path never answered. `topics_for_form` no longer
        # offers a topic its own descendant (D1307), so no new cycle can be
        # written here -- but a database that already holds one is a hung worker
        # per request, and this ends the walk instead.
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
    kind = db.Column(db.String(20), nullable=False, server_default='discussion')   # COMMUNITY_KIND_*
    podcast_category = db.Column(db.String(64))   # APPLE_PODCAST_CATEGORIES; read by a podcast's feed (§4.5)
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
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id'))  # the hosted domain it belongs to; NULL for remote rows
    low_quality = db.Column(db.Boolean, default=False)  # upvotes earned in low quality communities don't improve reputation
    created_at = db.Column(db.DateTime, default=utcnow)
    last_active = db.Column(db.DateTime, default=utcnow)
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    content_retention = db.Column(db.Integer, default=-1)
    topic_id = db.Column(db.Integer, db.ForeignKey('topic.id'), index=True)
    default_layout = db.Column(db.String(15))
    default_sort = db.Column(db.String(25))   # the modern page's sort when the URL names none (modern UI P5)
    default_mode = db.Column(db.String(12))   # community, microblog or tube: how its page lists posts (P5)
    appearance = db.Column(JSONB)   # header style, banner alt and focal point, sidebar order (app/community_look.py)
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
        if has_request_context() and g.get('_plain_hide_domains'):   # app.plain_names.HIDE_DOMAINS_FLAG: a web page
            return self.title                                         # for a reader without instance details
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

    @cache.memoize(timeout=300, make_name=shaped_memo_name)   # CommunityMember rows, each with its User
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

    # A local community with no stored URL is named on its home domain (plan C3). home_domain, not owner_base:
    # is_local reads profile_id, so asking whether the community is local here would never return.
    def profile_id(self):
        retval = self.ap_profile_id if self.ap_profile_id else \
            f"{storefront.domain_base_url(self.home_domain())}/c/{self.name}"
        return retval.lower()

    def public_url(self):
        result = self.ap_public_url if self.ap_public_url else \
            f"{storefront.domain_base_url(self.home_domain())}/c/{self.name}"
        return result

    def is_local(self):
        return self.ap_id is None or is_local_url(self.profile_id())

    def is_gone(self) -> bool:
        """Interop C1 item 10: a remote Group whose home server deleted it, verified there (delete_remote_group).
        Read-only from then on: its posts and comments stay readable and searchable, but nothing new is posted,
        replied, voted or joined there, and nothing is delivered to it. There is no undelete."""
        return self.ap_deleted_at is not None

    def local_url(self):
        if self.is_local():
            return self.ap_profile_id
        else:
            return f"{current_app.config['SERVER_URL']}/c/{self.ap_id}"

    def humanize_subscribers(self, total=True, **kwargs):
        """Return an abbreviated, human readable number of followers (e.g. 1.2k instead of 1215)"""

        if "value" in kwargs:
            subscribers = kwargs.get("value")
        else:
            if total:
                subscribers = self.total_subscriptions_count if self.total_subscriptions_count else self.subscriptions_count
            else:
                subscribers = self.subscriptions_count

        return app_pkg.utils.humanize_number(subscribers)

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


    # instances that have users which are members of this community. (excluding every hosted instance)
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
        """The boost this community's posts get in `ranking_scaled`: bigger for a
        smaller community, so a large one does not drown the feed.

        D1378. The fast path returned 3 where the computation below returns 4 for
        the same community. The two agreed by construction until 0aa6993d7
        ("smarter large community calculation #495") added the `influence < 0.05`
        band returning 4 -- before it, the top band and this guard were both 3 --
        and left this line at the old maximum. Measured, with the top-15% average
        at 100 subscribers:

            subscribers  1 -> 3     2 -> 4     5 -> 3

        so a brand-new community, which has exactly one subscriber because its
        creator joined it, got LESS of the small-community boost than one with two.
        The guard is a fast path around a cached query, not a policy: it returns
        what the computation would, which is the largest boost.

        Invisible on a small instance -- at a top-15% average of 20 or below,
        `1/largest` is not under 0.05 and the old value was right by coincidence.
        """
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
        ours (plan C3), else on `base_if_remote`, the domain of whoever names our copy of it."""
        if self.is_local():
            return f'{storefront.domain_base_url(self.home_domain())}/c/{self.name}/tag/{flair.id}'
        return f'{base_if_remote}/c/{self.link()}/tag/{flair.id}'

    def flair_for_ap(self, version=1):
        result = []

        if version == 1:
            default_base = storefront.domain_base_url(storefront.primary_domain())   # a remote community's: as before C3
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
        # One flush for every post in the community rather than one per file, which
        # is what `purge_cdn=False` was standing in for (D1350).
        # its token set and history go with it (modern UI P5; the owner columns name no foreign key), and its
        # uploads, files and all (P8)
        db.session.query(TokenSet).filter_by(owner_kind='community', owner_id=self.id).delete()
        for asset in db.session.query(TokenAsset).filter_by(owner_kind='community', owner_id=self.id):
            db.session.delete(asset)   # its file goes once this commits (app.tokens.assets, a delete event)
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
        db.session.query(FeedItem).filter(FeedItem.community_id == self.id).delete()
        db.session.query(CommunityBan).filter(CommunityBan.community_id == self.id).delete()
        db.session.query(CommunityBlock).filter(CommunityBlock.community_id == self.id).delete()
        db.session.query(CommunityFlairBlock).filter(CommunityFlairBlock.community_id == self.id).delete()
        db.session.query(CommunityJoinRequest).filter(CommunityJoinRequest.community_id == self.id).delete()
        db.session.query(CommunityMember).filter(CommunityMember.community_id == self.id).delete()
        db.session.query(CommunityFavorite).filter(CommunityFavorite.community_id == self.id).delete()
        db.session.query(Report).filter(Report.suspect_community_id == self.id).delete()
        db.session.query(UserFlair).filter(UserFlair.community_id == self.id).delete()
        db.session.query(ModLog).filter(ModLog.community_id == self.id).update({ModLog.community_id: None})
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
    """A user holds a role, until `expires_at` if it is set (RB11). Which domains that reaches is the role's own
    permissions' to say (RolePermission). Only Admin makes or revokes grants (RB5)."""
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
    # Held through a subscription tier (plan 2026-11-16-tier-roles D2): app.tier_roles grants it and ends it, never an admin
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
    """A story (a microblog post with a picture, of the last day) its viewer has seen, written only by Pixelfed's
    app's stories `seen` (W1.4c; spec 2026-11-10-pixelfed-app-design §7, ruling S1). It greys the story out for that
    viewer; nobody else is shown it. Rows older than two days are pruned as new ones are written."""
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class GpodderDevice(db.Model):
    """A device of a person's in gpodder sync (plan W4b; spec 2026-11-12-gpodder-sync-design §4): named by the app,
    made by its first call. A person's subscriptions are theirs, not a device's (GpodderSubscription)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    device_id = db.Column(db.String(64), nullable=False)
    caption = db.Column(db.String(100), nullable=False, default='')
    type = db.Column(db.String(16), nullable=False, default='other')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'device_id', name='uq_gpodder_device_user_device'),)


class GpodderSubscription(db.Model):
    """A feed URL in a person's gpodder subscriptions (ruling G2): kept, with subscribed false, once removed, so that a
    device asking what changed since is told of the removal."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    url = db.Column(db.String(2000), nullable=False)
    subscribed = db.Column(db.Boolean, nullable=False, default=True)
    changed_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'url', name='uq_gpodder_subscription_user_url'),
                      db.Index('ix_gpodder_subscription_user_changed', 'user_id', 'changed_at'))


class GpodderEpisodeAction(db.Model):
    """The newest of an action (download, delete, play, new) a person's podcast app took on an episode, for gpodder
    sync (plan W4c; spec 2026-11-12-gpodder-sync-design §5, ruling G3). One row per person, episode and action, so the
    table stays bounded; the episode's URL is matched by its digest, as a URL is too long to index whole."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    podcast = db.Column(db.String(2000), nullable=False)
    episode = db.Column(db.String(2000), nullable=False)
    episode_digest = db.Column(db.String(64), nullable=False)
    guid = db.Column(db.String(2000))
    action = db.Column(db.String(8), nullable=False)
    device = db.Column(db.String(64))
    timestamp = db.Column(db.DateTime, nullable=False)   # when the app says it was taken
    started = db.Column(db.Integer)
    position = db.Column(db.Integer)
    total = db.Column(db.Integer)
    received_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'episode_digest', 'action', name='uq_gpodder_episode_action'),
                      db.Index('ix_gpodder_episode_action_user_received', 'user_id', 'received_at'))


class StoryExpiry(db.Model):
    """A story its author expired early (ruling S2): no longer in any carousel, still a post. Pruned as StoryView."""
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
    """What a login for an account that does not exist (or has no password) is checked against, so it costs what a
    wrong password costs and its time does not tell which names have accounts: werkzeug's default method and cost, as
    set_password uses, over a random password nobody knows. Made on first use and kept, not at import."""
    return generate_password_hash(secrets.token_urlsafe(32))


def verify_password_hash(password_hash, password) -> tuple[bool, bool]:
    """Whether `password` matches `password_hash`, and whether the match was against a legacy bcrypt hash: the
    verification half of User.check_password, with no side effects. Also run, result ignored, for an onion login
    refused in hidden backoff (User.check_password(refuse=True)), which is why the two share it: that refusal must
    cost exactly what a wrong password costs.

    Total: any stored hash, however malformed, yields a non-match. The bcrypt fallback deliberately runs OUTSIDE the
    first try, not inside its `except ValueError:` block. Handlers on the same `try` guard the try body, not one
    another, so a fallback that raised from inside the ValueError handler escaped check_password entirely -- past
    the sibling `except Exception: return False` that was written to make it total -- and turned a login against a
    malformed password_hash into a 500 rather than a failed login. Every hash shape that makes werkzeug raise
    ValueError can also make bcrypt raise: a truncated column, a partial migration from another system, a
    hand-edited row.
    """
    if not password_hash:
        # An account with no password (OAuth or LDAP only) matches nothing, after a wrong password's hash work, or the
        # time taken tells which names are such accounts
        verify_password_hash(dummy_password_hash(), password)
        return False, False
    if isinstance(password, str):
        password = password.strip()  # D862, as set_password stores it
    try:
        return check_password_hash(password_hash, password), False
    except ValueError:
        # Caused when invalid hash method used, check bcrypt as a fallback
        # (below, so that its own failures are caught too).
        pass
    except Exception:
        return False, False

    try:
        return bool(app_bcrypt.check_password_hash(password_hash, password)), True
    except Exception:
        # The hash is not usable by werkzeug OR by bcrypt: nothing can
        # authenticate against it, which is a failed login, not an error.
        return False, False


class User(UserMixin, db.Model):
    query_class = FullTextSearchQuery
    id = db.Column(db.Integer, primary_key=True)
    user_name = db.Column(db.String(255), index=True)
    alt_user_name = db.Column(db.String(255), index=True)
    title = db.Column(db.String(256))
    email = db.Column(db.String(255), index=True)
    password_hash = db.Column(db.String(165))
    verified = db.Column(db.Boolean, default=False, server_default='false', nullable=False)  # NOT NULL: guards read `not user.verified` (D645)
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
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id'))  # the hosted domain it belongs to; NULL for remote rows
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # an ATProto account that asks to be shown to signed-in readers only (!no-unauthenticated)
    stripe_customer_id = db.Column(db.String(50))
    stripe_subscription_id = db.Column(db.String(50))
    donor_until = db.Column(db.DateTime)   # app/payments/core.py keeps this; DONOR_WHILE_SUBSCRIBED while subscribed
    registration_pending_since = db.Column(db.DateTime)   # a paid domain's signup that hasn't paid: can't log in (M10)
    access_lapsed_at = db.Column(db.DateTime)   # when what paid for a paid domain ran out; grace counts from here (M12)
    searchable = db.Column(db.Boolean, default=True)        # whether their profile is visible in profile list
    indexable = db.Column(db.Boolean, default=True)         # whether posts appear in search results
    profile_in_search = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # robots.txt allows search engines this profile (app/profile_search.py)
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
    unread_notifications = db.Column(db.Integer, default=0, server_default='0', nullable=False)  # NOT NULL: read as `+= 1` everywhere (D274)
    ip_address = db.Column(db.String(50))
    ip_address_country = db.Column(db.String(50))
    ip_address_at = db.Column(db.DateTime)   # when ip_address was recorded; cleared a year on (privacy policy, 2026-11-16)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), index=True)
    reports = db.Column(db.Integer, default=0)  # how many times this user has been reported.
    default_sort = db.Column(db.String(25), default='hot')
    default_comment_sort = db.Column(db.String(10), default='hot')
    default_filter = db.Column(db.String(25), default='subscribed')
    theme = db.Column(db.String(20), default='')
    font = db.Column(db.String(25), default='')
    ui = db.Column(db.String(10), nullable=False, default='', server_default='')   # '' = the domain's default UI
    allow_community_themes = db.Column(db.Boolean, default=True, server_default="1")
    # Single-key shortcuts (j, k, a, z, x, l, Enter, ?) can be turned off: WCAG 2.1.4, speech input types letters
    keyboard_shortcuts = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    timeline_seen_at = db.Column(db.DateTime)   # the top of the Following timeline, last seen (modern UI P2)
    home_seen_at = db.Column(db.DateTime)   # the top of the Community home's New list, last seen (calm reading §3)
    # 'standard' or 'calm': no Live, and the home page's side cards start closed (calm reading §8)
    reading_style = db.Column(db.String(10), nullable=False, default='standard', server_default='standard')
    # modern UI P4: layout, avatar shape, focal points, banner alt text (app/profile_style.py reads it defensively)
    profile_style = db.Column(JSONB)
    profiles_layout = db.Column(db.String(12), nullable=False, default='', server_default='')   # '' = each owner's
    # Plain community names (spec 2026-11-19): off hides instance details from the web view
    show_instance_details = db.Column(db.Boolean, default=False, server_default="0")
    # What Mastodon and other microblog software see of this user (app.microblog_feed, spec 2026-11-21)
    microblog_feed = db.Column(db.String(16), nullable=False, default='microblog', server_default='microblog')
    # A new microblog post is private (local_only: not federated) unless the author says otherwise (spec 2026-11-22)
    microblogs_private = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # What other people see on this user's profile (app.profile_privacy, spec 2026-11-26): microblog posts always,
    # community posts and comments only when opted in, and their followers as a list, a count or not at all
    profile_community_posts = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    profile_comments = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    profile_followers = db.Column(db.String(8), nullable=False, default='list', server_default='list')
    # The sidebars' boxes as this user arranged them, NULL for the domain's order (app/sidebar.py)
    home_sidebar = db.Column(db.Text)
    community_sidebar = db.Column(db.Text)
    # What the sidebar's live feed box shows: 'all' posts, or 'subscribed' (followed people and communities)
    sidebar_live_feed = db.Column(db.String(16), nullable=False, default='all', server_default='all')
    community_keyword_filter = db.Column(db.String(150))
    referrer = db.Column(db.String(256))
    # Referral codes (spec 2026-10-31): NULL until the user generates one; regenerating replaces both (app/referral.py)
    referral_nonce = db.Column(db.String(64))
    referral_code = db.Column(db.String(36), unique=True, index=True)
    # The tier a pending account chose at /register, which logging in again goes back to paying for (plan M3)
    pending_offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL', name='fk_user_pending_offer'))
    # A discount code typed at /register, which its checkout applies (plan phase 3 D1)
    # use_alter: promo_code.owner_id names user, so the two tables' keys form a cycle SQLAlchemy can't sort otherwise
    pending_promo_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='SET NULL', name='fk_user_pending_promo_code',
                                                                use_alter=True))
    markdown_editor = db.Column(db.Boolean, default=True)
    interface_language = db.Column(db.String(10))  # a locale that the translation system understands e.g. 'en' or 'en-us'. If empty, use browser default
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'))  # the default choice in the language dropdown when composing posts & comments. NOT UI language
    read_language_ids = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))
    # Account migration: the actor URLs of this account's other accounts (ActivityPub `alsoKnownAs`). A local user
    # lists an old account here before moving from it, as Mastodon requires of a Move's target
    also_known_as = db.Column(MutableList.as_mutable(ARRAY(db.String(512))))
    reply_collapse_threshold = db.Column(db.Integer, default=-10)
    reply_hide_threshold = db.Column(db.Integer, default=-20)
    feed_auto_follow = db.Column(db.Boolean, default=True)  # does the user want to auto-follow feed communities
    feed_auto_leave = db.Column(db.Boolean, default=False)  # does the user want to auto-leave feed communities (D663: off, as the form says)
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
    # while `login_disabled`, and every post they make or send marked sensitive while `sensitized`
    login_disabled = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    sensitized = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # `email` in the one normal form (app.email_address), kept by `_email_normal_forms` on every change (column `email_domain`), which every
    # check of an address against a block reads (app.models.user_email_refused, app.shared.sign_up_blocks)
    email_normal_domain = db.Column('email_domain', db.String(255), index=True)   # (email_domain() is the raw one)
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
    ap_inbox_url = db.Column(db.String(255))                 # where activities are delivered: the shared inbox if any
    ap_own_inbox_url = db.Column(db.String(255))             # the actor's own `inbox`, where a Follow is answered
    ap_domain = db.Column(db.String(255))

    search_vector = db.Column(TSVectorType('user_name', 'about', 'keywords', auto_index=False))
    activity = db.relationship('ActivityLog', backref='account', lazy='dynamic', cascade="all, delete-orphan")
    posts = db.relationship('Post', lazy='dynamic', cascade="all, delete-orphan", foreign_keys='Post.user_id')
    post_replies = db.relationship('PostReply', lazy='dynamic', cascade="all, delete-orphan")
    extra_fields = db.relationship('UserExtraField', lazy='dynamic', cascade="all, delete-orphan",
                                   order_by='(UserExtraField.position, UserExtraField.id)')
    # The roles held instance-wide and not expired. A domain-scoped grant is not here: it is checked against the
    # object acted on (spec 2026-11-03-rbac-design.md, Check API). Appending adds an instance-wide grant.
    roles = db.relationship('Role', secondary=role_grant, lazy='dynamic',
                            primaryjoin=lambda: and_(User.id == role_grant.c.user_id, unexpired_grant()),
                            secondaryjoin=lambda: Role.id == role_grant.c.role_id)
    passkeys = db.relationship('Passkey', lazy='dynamic', cascade="all, delete-orphan")
    totp_secrets = db.relationship('UserTotpSecret', lazy='dynamic', cascade="all, delete-orphan")
    trusted_devices = db.relationship('UserTrustedDevice', lazy='dynamic', cascade="all, delete-orphan")
    modlog_target = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.target_user_id", back_populates='target_user', cascade="all, delete-orphan")
    modlog_actor = db.relationship('ModLog', lazy='dynamic', foreign_keys="ModLog.user_id", back_populates='author', cascade="all, delete-orphan")

    hide_read_posts = db.Column(db.Boolean, default=False)
    home_followed_tags = db.Column(db.Boolean, default=False, server_default=db.text('false'), nullable=False)   # R7: followed hashtags in the web home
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

        `password_updated_at` is what authorise_api_user() compares a bearer
        token's `iat` against: a token issued before the stamp is refused. That
        is the ONLY mechanism by which changing a password invalidates existing
        API sessions, so the stamp belongs here rather than at each call site --
        it used to be written only by the settings form, which left the
        forgot-password reset (the path a compromised user actually takes), the
        admin reset and the CLI resets unable to sign an attacker out.

        revoke_sessions=False is for one caller only: check_password()'s
        legacy-bcrypt fallback just below, which re-saves the hash of a password
        the user has *just proved they know*. Nothing about the password changed
        there, only its encoding, so it is not a reason to sign that user's API
        clients out. Any genuine password change must leave the default alone.

        D862: edge whitespace is stripped here and in check_password, so a
        password means the same thing whichever form or API set or submits it.
        """
        self.password_hash = generate_password_hash(password.strip())
        if revoke_sessions:
            self.password_updated_at = utcnow()

    def check_password(self, password, refuse=False):
        """Total: any stored hash, however malformed, yields True or False (`verify_password_hash`). A match against
        a legacy bcrypt hash re-saves it with the current method.

        `refuse`: verify all the same, then answer False and save nothing. For an onion login whose account is in
        hidden backoff (app.onion_guard.OnionLoginGate), which must cost and answer what a wrong password does."""
        matched, legacy = verify_password_hash(self.password_hash, password)
        if refuse:
            return False

        # If pw validates, resave the hash using a more secure hashing algorithm.
        # revoke_sessions=False: this is a hash migration on a successful
        # login, not a password change -- see set_password's docstring.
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
        from app.community.util import get_community_theme_allowed  # cycle: app.community.util imports from this module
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
        return self.donor_until is not None and self.donor_until > utcnow()

    def is_local(self):
        return self.ap_id is None or is_local_url(self.ap_profile_id)

    @property
    def is_active(self):
        """flask_login refuses to log in an account that isn't: one that hasn't paid its first fee yet (M10)."""
        return self.registration_pending_since is None

    def access_has_lapsed(self) -> bool:
        """Whether this member of a paid domain is past their grace period, so may only renew or leave (M12). Admins and
        anyone holding a role never are: they'd lock themselves out of the pages that put it right (PM5). Nor is an account
        made before its domain began charging, which is grandfathered for good (PM5, plan M2)."""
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
        """User 1, or a holder of the built-in Admin role instance-wide (RB2, RB16)."""
        if self.id == 1:
            return True
        return _holds_built_in_role(self.id, permission_version(self.id))

    def listed_role_names(self) -> list[str]:
        """The ordinary roles this user holds instance-wide that are listed publicly, by name: what their profile shows
        beside Admin (spec 2026-11-03-rbac-design.md, Public display of roles)."""
        return [role.name for role in self.roles.filter(Role.built_in.is_(False), Role.listed_publicly.is_(True))
                .order_by(Role.name)]

    def is_ban_exempt(self):
        # D583: user 1 is the account that set the instance up. No ban -- account, IP or cookie -- stops it logging
        # in, and nobody may ban it, so an instance can never lock out its founder. Every ban check asks this.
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
        email_parts = self.email.split('@')
        return email_parts[1]

    def reset_password_fingerprint(self):
        """A short digest of the credential a reset token is issued against.

        D1130. The token is a JWT and therefore stateless, so nothing about
        using one changed anything: the same link reset the password again,
        and again, until it expired. Measured: `PROBE ar3 first reset worked:
        True | same token reused: True`. Anyone who came by the link
        afterwards -- browser history, a forwarded message, a shared device --
        could take the account from the person who had just secured it.

        Carrying a digest of the current `password_hash` makes the token
        single-use without any storage: the reset changes the hash, so the
        digest in an already-used token no longer matches. A digest rather
        than the hash itself, because a JWT is signed and NOT encrypted --
        whoever holds the token can read its payload.
        """
        return sha256((self.password_hash or '').encode()).hexdigest()[:16]

    def get_reset_password_token(self, expires_in=600):
        return jwt.encode(
            {'reset_password': self.id, 'pw': self.reset_password_fingerprint(),
             'exp': time() + expires_in},
            current_app.config['SECRET_KEY'],
            algorithm='HS256')

    def another_account_using_email(self, email):
        another_account = User.query.filter(User.email == email, User.id != self.id).first()
        return another_account is not None

    # D1365. `expires_soon`, `is_expired` and `expired_ages_ago` were here, each
    # reading `self.expires`. `User` has no such column -- the only `expires` in this
    # file is in the commented-out `IngressQueue` model -- so all three raised
    # `AttributeError` on any call, and all three date from the initial commit.
    # Nothing called them, so there was no behaviour to keep and nothing to point
    # them at: three methods that could not be called, referencing a column that does
    # not exist.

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

    # A local account with no stored URL is named on its home domain (plan C3)
    def profile_id(self):
        result = self.ap_profile_id if self.ap_profile_id else \
            f"{storefront.domain_base_url(self.home_domain())}/u/{self.user_name.lower()}"
        return result

    def public_url(self):
        return self.ap_public_url if self.ap_public_url else \
            f"{storefront.domain_base_url(self.home_domain())}/u/{self.user_name}"

    def follow_answer_inbox(self):
        """Where the Accept or Reject of this remote user's Follow goes: their own `inbox` (spec 2026-10-14 §10 A12).
        PeerTube ignores one at its shared inbox. An actor stored before the own inbox was is answered at
        `ap_inbox_url` until its next refresh stores it."""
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
        # D1130. A token issued against one password is spent once that
        # password changes -- by this reset or by any other route to it.
        # Tokens minted before this field existed carry no 'pw' and are
        # refused rather than honoured, which costs their holders one more
        # click on "forgot password" and closes the window for everyone else.
        if payload.get('pw') != user.reset_password_fingerprint():
            return
        return user

    def delete_dependencies(self, purge_cdn=True):
        """`purge_cdn` reaches the `user_file` uploads, which is what D1348 was
        about: `purge_content(flush=...)` could not control them, because by the
        time it ran they were already gone."""
        # their profile's and own token sets go with them (modern UI P5)
        db.session.query(TokenSet).filter(TokenSet.owner_kind.in_(('profile', 'user')),
                                          TokenSet.owner_id == self.id).delete(synchronize_session=False)
        for asset in db.session.query(TokenAsset).filter(TokenAsset.owner_kind.in_(('profile', 'user')),
                                                          TokenAsset.owner_id == self.id):
            db.session.delete(asset)   # its file goes once this commits (app.tokens.assets, a delete event)
        # Get cover and avatar file IDs before clearing references
        cover_file_id = self.cover_id
        avatar_file_id = self.avatar_id
        # Their files go from disk while this account still names them: that is what makes them ours to remove
        # (File._may_remove_written). The rows go below, once nothing else references them
        doomed = []
        for file_id in (cover_file_id, avatar_file_id):
            file = db.session.get(File, file_id) if file_id is not None else None
            if file is not None and not db.session.query(User).filter(
                    User.id != self.id, or_(User.cover_id == file_id, User.avatar_id == file_id)).count() and \
                    not db.session.query(user_file).filter(user_file.c.file_id == file_id).count():
                file.delete_from_disk()
                doomed.append(file)

        # Clear references first
        self.cover_id = None
        self.avatar_id = None
        db.session.flush()
        
        if self.waiting_for_approval():
            db.session.query(UserRegistration).filter(UserRegistration.user_id == self.id).delete()

        # Its referral records are personal details, deleted with the account although its row stays: the record that
        # it joined with a code goes (its referrer's lifetime count falls by one), it is no longer named as the referrer
        # of anyone, and its own code goes.
        db.session.query(Referral).filter(Referral.referred_id == self.id).delete(synchronize_session=False)
        db.session.query(Referral).filter(Referral.referrer_id == self.id).update({Referral.referrer_id: None},
                                                                                  synchronize_session=False)
        self.referral_code = None

        # Handle user_file associations -- the images this user uploaded.
        #
        # D1348. These were deleted with `purge_cdn=False` and their File rows
        # left behind, and `purge_content`'s own `user_file` block -- the one that
        # would have purged them with `purge_cdn=flush` and deleted the rows --
        # could never run, because this method had already removed every
        # association it looked for. So a banned user's uploads went from disk but
        # stayed in the CDN, which is what the public reads.
        #
        # The other-user check is the same policy as round 152's S3 delete:
        # `DELETE FROM user_file WHERE file_id = :file_id` removes EVERY user's
        # association with that file, not only this user's, so a file somebody
        # else also uploaded must lose this association and nothing more.
        user_files = db.session.query(File).join(user_file).filter(user_file.c.user_id == self.id).all()
        for file in user_files:
            shared = db.session.query(user_file).filter(
                user_file.c.file_id == file.id, user_file.c.user_id != self.id).count()
            # before this account's link goes: the link is what makes the file ours to remove
            removable = not shared and not db.session.query(User).filter(
                or_(User.cover_id == file.id, User.avatar_id == file.id)).count()
            if removable:
                file.delete_from_disk(purge_cdn=purge_cdn)
            db.session.execute(
                text('DELETE FROM "user_file" WHERE file_id = :file_id AND user_id = :user_id'),
                {'file_id': file.id, 'user_id': self.id})
            # D1426. The cover/avatar loop below checks `User.cover_id` / `User.avatar_id`
            # before deleting a File; this loop checked only OTHER USERS' `user_file`
            # associations. So a file this account uploaded that another account references as
            # its avatar or cover was deleted here, and the DELETE hit
            # `user_avatar_id_fkey` -- a ForeignKeyViolation that aborts the whole
            # `delete_dependencies` call, leaving the account half-deleted. Same check, same
            # policy as the loop below (`removable`).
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
        db.session.query(CommunityMember).filter(CommunityMember.user_id == self.id).delete()
        db.session.query(CommunityBlock).filter(CommunityBlock.user_id == self.id).delete()
        db.session.query(CommunityFlairBlock).filter(CommunityFlairBlock.user_id == self.id).delete()
        db.session.query(CommunityBan).filter(CommunityBan.user_id == self.id).delete()
        # blocklists owned by this user - take away the blocks they gave subscribers, then delete them
        owned_blocklists = db.session.query(Blocklist).filter(Blocklist.user_id == self.id).all()
        if owned_blocklists:
            from app.shared.blocklist import remove_blocklist_locally  # cycle: app.shared.blocklist imports its models from this module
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
        files = File.query.join(Post).filter(Post.user_id == self.id).all()
        for file in files:
            file.delete_from_disk(purge_cdn=flush)
        db.session.commit()
        self.delete_dependencies(purge_cdn=flush)
        db.session.commit()
        cache_urls = [] if flush else None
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

        # The `user_file` block that used to be here is gone: `delete_dependencies`
        # above has already removed every association this query looked for, so it
        # could never run. Its intent -- purge the CDN and delete the row -- moved
        # into that method instead, where it does happen (D1348).
        db.session.commit()
        if cache_urls:
            flush_cdn_cache(cache_urls)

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

    # instances that have users which follow this user. (excluding every hosted instance). Optionally limit to instances of the specificed software type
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
            # D1431. An `else: return 'no'` stood below the next arm and was
            # unreachable: `is_accepted` is a nullable Boolean, so True, None and
            # False exhaust its values and the arms here cover all three. The
            # value it would have returned is the one the fall-through already
            # gives.
            elif user_follow.is_accepted is None:
                return 'pending'
            # R265: a pending follow is stored as None, so False is the other side's refusal
            elif user_follow.is_accepted is False:
                return 'refused'
        return 'no'


class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    activity_type = db.Column(db.String(64))
    activity = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, index=True, default=utcnow)


# Called as hook(post, community, backfill) after Post.new has stored a post. A module that
# imports this one (and so cannot be imported from here) registers itself by appending.
post_stored_hooks = []


def mark_audio_attachment(post, attachment):
    """A17.3: an attachment whose mediaType is audio/* makes the post an audio post (a PieFed episode)."""
    if str(attachment.get('mediaType', '')).startswith('audio/'):
        post.extensions = {**(post.extensions or {}), 'media_type': 'audio'}


def vote_lock(voted_on):
    """The lock held while a user's vote on the Post or PostReply `voted_on` is read and changed: by its own vote(), and
    by an Undo taking the vote back, so a Like and its Undo handled at once cannot delete a row the other has read."""
    kind = 'post' if isinstance(voted_on, Post) else 'post_reply'
    return app_pkg.redis_client.lock(f"lock:{kind}:{voted_on.id}", timeout=10, blocking_timeout=6)


def author_blocks_voter(author, voter) -> bool:
    """Whether `author` has blocked `voter` or `voter`'s instance, which refuses the voter's downvotes on the
    author's posts and comments. Any author's block counts, not only a local author's as upstream has it: a remote
    author's block of a local voter is recorded too (InstanceBlock/UserBlock). A local author's blocks are read
    through the memoized lists that blocking and unblocking invalidate; a remote author's are read fresh, since a
    federated Block does not invalidate those lists."""
    if author.is_local():
        return voter.id in app_pkg.utils.blocked_users(author.id) or voter.instance_id in app_pkg.utils.blocked_instances(author.id)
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
    # The seven columns the API's post sorts page by are NOT NULL, and that is
    # load-bearing rather than tidiness: sqlakeyset pages with
    # `WHERE (sort columns) < (the last row's values)`, and a NULL anywhere in
    # that comparison makes the predicate NULL instead of true, so the row comes
    # back on NO page of that sort while still being counted in the total. It
    # warns about exactly this, and migration c4f1a9d7e2b8 backfilled the rows
    # written before these defaults existed.
    score = db.Column(db.Integer, default=0, server_default='0', index=True, nullable=False)  # used for 'top' ranking
    nsfw = db.Column(db.Boolean, default=False, index=True)
    nsfl = db.Column(db.Boolean, default=False, index=True)
    content_warning = db.Column(db.Text)  # a peer's `summary`, shown collapsed above the body
    gallery_count = db.Column(db.Integer, default=0, server_default='0', nullable=False)  # rows in post.gallery, so a listing need not count them
    sticky = db.Column(db.Boolean, default=False, server_default='false', index=True, nullable=False)
    instance_sticky = db.Column(db.Boolean, default=False, server_default='false', index=True, nullable=False)
    ai_generated = db.Column(db.Boolean, default=False, index=True)
    notify_author = db.Column(db.Boolean, default=True)
    indexable = db.Column(db.Boolean, default=True, index=True)
    from_bot = db.Column(db.Boolean, default=False, index=True)
    from_reposter = db.Column(db.Boolean, default=False, index=True)
    private = db.Column(db.Boolean, default=False, index=True)
    relay_id = db.Column(db.Integer, db.ForeignKey('relay.id', ondelete='SET NULL', name='fk_post_relay_id'), nullable=True)
    visibility = db.Column(db.String(10), default='public', server_default='public', nullable=False, index=True)
    created_at = db.Column(db.DateTime, index=True, default=utcnow)  # this is when the content arrived here
    posted_at = db.Column(db.DateTime, index=True, default=utcnow, server_default=db.func.now(), nullable=False)  # this is when the original server created it
    # `default=utcnow` is new with the NOT NULL: this column had no default of
    # any kind, so a post whose last_active was never written was omitted from
    # every page of the Active sort. A new post's last activity is its own
    # arrival, which is what Community.last_active and Feed.last_active use.
    last_active = db.Column(db.DateTime, index=True, default=utcnow, server_default=db.func.now(), nullable=False)
    ip = db.Column(db.String(50))
    up_votes = db.Column(db.Integer, default=0)
    down_votes = db.Column(db.Integer, default=0)
    ranking = db.Column(db.Float, default=0.0, server_default='0', index=True, nullable=False)  # used for 'hot' ranking
    view_count = db.Column(db.Integer, nullable=False, default=0, server_default='0')   # app.shared.views
    ranking_scaled = db.Column(db.Float, default=0.0, server_default='0', index=True, nullable=False)  # used for 'scaled' ranking
    edited_at = db.Column(db.DateTime)
    reports = db.Column(db.Integer, default=0)  # how many times this post has been reported. Set to -1 to ignore reports
    language_id = db.Column(db.Integer, db.ForeignKey('language.id'), index=True)
    cross_posts = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))
    scheduled_for = db.Column(db.DateTime, index=True)  # The first (or only) occurrence of this post
    repeat = db.Column(db.String(20), default='')  # 'daily', 'weekly', 'monthly'. Empty string = no repeat, just post once.
    stop_repeating = db.Column(db.DateTime, index=True)  # No more repeats after this datetime
    emoji_reactions = db.Column(db.JSON)            # a cache of the emoji reactions a post has received, to avoid joins
    post_boosts = db.Column(db.JSON)                # a cache of the boosts(retweets) a microblog post has received, to avoid joins
    extensions = db.Column(db.JSON)                 # fork per-post data (D8/D24), e.g. {'podcast': {'credits': [...]}}
    tags = db.relationship('Tag', lazy='joined', secondary=post_tag, backref=db.backref('posts', lazy='dynamic'))
    timezone = db.Column(db.String(30))
    archived = db.Column(db.String(100))
    flair = db.relationship('CommunityFlair', lazy='joined', secondary=post_flair,
                            backref=db.backref('posts', lazy='dynamic'))

    ap_id = db.Column(db.String(255), index=True, unique=True)
    quote_ap_id = db.Column(db.String(255))  # C2: the id this inbound object quotes (FEP-044f quote or a legacy key)
    language_variants = db.Column(JSONB)  # C3: {code: {title, body_html, cw}} for each non-default language a peer sent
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

    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # not federated: stays on its own domain
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # its author asks that only signed-in readers see it (ATProto !no-unauthenticated)
    # hidden from every read without being deleted (PeerTube's video blacklist: app.shared.site_hidden), by whom, and why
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
        Index(   # interop C1 item 7: the user outbox, newest first
            'ix_post_user_posted',
            'user_id', desc('posted_at').nulls_last(),
            postgresql_where=db.text('deleted = false')
        ),
    )

    def is_local(self):
        return self.ap_id is None or is_hosted_url(self.ap_id)   # its owner's domain may be a sister (plan C3)

    @classmethod
    def get_by_ap_id(cls, ap_id):
        return db.session.query(cls).filter_by(ap_id=ap_id).first()

    @classmethod
    def get_by_slug(cls, slug):
        return db.session.query(cls).filter_by(slug=slug).first()

    @classmethod
    def new(cls, user: User, community: Community, request_json: dict, announce_id=None, backfill=False):
        # cycle: app.activitypub.util imports from this module
        from app.activitypub.util import remote_emoji, find_hashtag_or_create, \
            find_licence_or_create, make_image_sizes, notify_about_post, find_flair_or_create, host_of, \
            activitypub_visibility, set_post_gallery, content_warning_from, gallery_attachments, \
            gallery_image_is_blocked, castopod_episode_url, fetch_castopod_episode_audio, can_view, \
            podcast_episode_title, quote_id_from, language_variants_from, object_language, \
            MEDIA_URL_KIND, MEDIA_OBJECT_TYPES, media_url_from
        # cycle: app.utils imports from this module
        from app.utils import allowlist_html, markdown_to_html, html_to_text, microblog_content_to_title, \
            microblog_content_to_link, tagged_hrefs, strip_quote_fallback, blocked_phrases, get_setting, \
            is_image_url, is_video_url, domain_from_url, opengraph_parse, shorten_string, fixup_url, \
            is_video_hosting_site, communities_banned_from, recently_upvoted_posts, blocked_users, \
            url_is_storable, blocked_or_banned_instances, domain_refused

        object_type = request_json['object'].get('type')
        microblog = False
        private = False
        name = request_json['object'].get('name')
        # Microblog posts; a null name is no name (D258), and a blank one is none on a media object (C4)
        if name is None or (object_type in MEDIA_URL_KIND and isinstance(name, str) and not name.strip()):
            private = True
            if 'content' in request_json['object'] and request_json['object']['content'] is not None:
                title = ""
                microblog = True
            elif object_type in MEDIA_URL_KIND:  # C4: a bare media object is titled by its type
                title = object_type
            else:
                return None
            if 'to' in request_json and len(request_json['to']) >= 1:
                if 'https://www.w3.org/ns/activitystreams#Public' in request_json['to']:
                    private = False
            if 'cc' in request_json and len(request_json['cc']) >= 1:
                if 'https://www.w3.org/ns/activitystreams#Public' in request_json['cc']:
                    private = False
        else:
            title = request_json['object']['name'].strip()
            if object_type in MEDIA_OBJECT_TYPES:  # C4: Post.title holds 255 characters
                title = shorten_string(title, 255)
        visibility = activitypub_visibility(request_json['object'])
        nsfl_in_title = '[NSFL]' in title.upper() or '(NSFL)' in title.upper() or '[COMBAT]' in title.upper()
        post = Post(user_id=user.id, community_id=community.id,
                    title=html.unescape(title),
                    comments_enabled=request_json['object']['commentsEnabled'] if 'commentsEnabled' in request_json['object'] else True,
                    sticky=request_json['object']['stickied'] if 'stickied' in request_json['object'] else False,
                    nsfw=request_json['object']['sensitive'] if 'sensitive' in request_json['object'] else False,
                    nsfl=request_json['object']['nsfl'] if 'nsfl' in request_json['object'] else nsfl_in_title,
                    content_warning=content_warning_from(request_json['object']),
                    ai_generated=request_json['object']['genAI'] if 'genAI' in request_json['object'] else False,
                    private=private,
                    visibility=visibility,
                    ap_id=request_json['object']['id'],
                    quote_ap_id=quote_id_from(request_json['object']),
                    ap_create_id=request_json['id'],
                    ap_announce_id=announce_id,
                    up_votes=1,
                    from_bot=user.bot or user.bot_override,
                    from_reposter=user.reposter or user.reposter_override,
                    relay_id=current_relay_id.get(),
                    score=1.0,
                    instance_id=user.instance_id,
                    indexable=user.indexable,
                    microblog=microblog,
                    local_only=local_only.content_local_only(user, community),
                    posted_at=parse_ap_published(request_json['object'].get('published')) or utcnow()   # unreadable or future: now
                    )
        if 'type' in request_json and request_json['type'] == 'Update':
            post.edited_at = utcnow()
        if community.nsfw or user.sensitized:   # an admin marks all the account sends sensitive (account_state)
            post.nsfw = True  # old Lemmy instances ( < 0.19.8 ) allow nsfw content in nsfw communities to be flagged as sfw which makes no sense
        if community.nsfl:
            post.nsfl = True
        if community.ai_generated:
            post.ai_generated = True
        if community.private:
            post.indexable = False
        if 'content' in request_json['object'] and request_json['object']['content'] is not None:
            emoji = remote_emoji(request_json['object'], user.instance_id)   # spec 2026-12-10-mastodon-custom-emoji
            # prefer Markdown in 'source' if provided (D1346)
            source_markdown = markdown_source(request_json['object'])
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
                # A local, not request_json['object']['content']: that dict is the caller's (D139), and the
                # language reader below compares contentMap values with the original content
                content = request_json['object']['content']
                if not (content.startswith('<p>') or content.startswith('<blockquote>')):
                    content = '<p>' + content + '</p>'
                post.body_html = strip_quote_fallback(allowlist_html(content, emoji=emoji), post.quote_ap_id)
                post.body = html_to_text(post.body_html)
            if microblog:
                autogenerated_title, link = microblog_content_to_title(post.body_html)
                # D24: a podcast's own episode is titled with its episode link's text, not the text up to a period
                title = podcast_episode_title(request_json['object'], user, community) or autogenerated_title.strip()
                if '[NSFL]' in title.upper() or '(NSFL)' in title.upper() or '[COMBAT]' in title.upper():
                    post.nsfl = True
                if '[NSFW]' in title.upper() or '(NSFW)' in title.upper():
                    post.nsfw = True
                post.title = shorten_string(post.content_warning, 255) if post.content_warning else title  # a warning hides the body, so the body must not become the title
                if object_type in MEDIA_URL_KIND and post.title in ('', '(content in post body)'):  # the microblog rule's empty and placeholder titles
                    post.title = object_type  # C4: a media object whose body gives no title
                if link != '' and link != post.quote_ap_id:  # C2: the quoted post is shown as a card, not as the url
                    post.url = link
                else:
                    if link_from_body := microblog_content_to_link(post.body_html, exclude=furl(request_json['object']['id']).host,
                                                                   skip=post.quote_ap_id,
                                                                   tagged=tagged_hrefs(request_json['object'])):
                        post.url = link_from_body
        # Discard post if it contains certain phrases. Good for stopping spam floods.
        blocked_phrases_list = blocked_phrases()
        for blocked_phrase in blocked_phrases_list:
            if blocked_phrase in post.title:
                return None
        if post.body:
            for blocked_phrase in blocked_phrases_list:
                if blocked_phrase in post.body:
                    return None
        # S1: a phrase placed only in a language variant is rendered to viewers of that language
        for variant in (language_variants_from(request_json['object'], post.quote_ap_id)[1] or {}).values():
            variant_text = ' '.join(t for t in (variant['title'], html_to_text(variant['body_html'])) if t)
            if any(blocked_phrase in variant_text for blocked_phrase in blocked_phrases_list):
                return None

        alt_text = None
        gallery_images = None  # set when the album is hashed below
        # D1397 on the last operand. The loop below already refuses an element
        # that is not a dict; this pre-check, which decides whether the loop runs
        # at all, was a membership test over whatever element 0 happens to be --
        # `TypeError: argument of type 'int' is not iterable` for a number, and
        # true for any string containing 'type'. It now scans every element, so a
        # junk first entry cannot hide the attachments behind it (R202).
        if ('attachment' in request_json['object'] and
                isinstance(request_json['object']['attachment'], list) and
                len(request_json['object']['attachment']) > 0 and
                any('type' in _as_dict(attachment) for attachment in request_json['object']['attachment'])):
            for attachment in request_json['object']['attachment']:
                alt_text = None
                # Every entry is read here, whatever its shape, so one that is not
                # a typed object is skipped -- it was a KeyError, and the post
                # never arrived.
                if not isinstance(attachment, dict) or 'type' not in attachment:
                    continue
                if is_more_info_link(attachment):  # R223: an event's 'More info' link is not the post's url
                    continue
                if attachment['type'] == 'Link':
                    if 'href' in attachment:
                        post.url = attachment['href']  # Lemmy < 0.19.4
                    elif 'url' in attachment:
                        post.url = attachment['url']  # NodeBB
                    if post.url:
                        break
                elif attachment['type'] == 'Document':
                    if 'url' not in attachment:     # as the Link branch above
                        continue                    # already tests for
                    post.url = attachment['url']  # Mastodon
                    mark_audio_attachment(post, attachment)
                    if 'name' in attachment:
                        alt_text = attachment['name']
                    if post.url:
                        break
                elif attachment['type'] == 'Audio':  # WordPress podcast
                    if 'url' not in attachment:
                        continue
                    post.url = attachment['url']
                    mark_audio_attachment(post, attachment)
                    if 'name' in attachment:
                        post.title = attachment['name']
                    if post.url:
                        break
            # Lastly, check for image posts. Mbin sends link posts with both image and link and we want to ignore the image in that case.
            if not post.url:
                for attachment in request_json['object']['attachment']:
                    if not isinstance(attachment, dict) or 'type' not in attachment:
                        continue
                    if attachment['type'] == 'Image' and 'url' in attachment:
                        post.url = attachment['url']  # PixelFed, PieFed, Lemmy >= 0.19.4
                        alt_text = attachment.get("name")
                        # never its `file_path`: a peer naming a path on our disk had it unlinked with the File
                        break  # the first image is the post's own; set_post_gallery keeps the rest in order
            # An album -- several Image or Document attachments -- is a gallery post (spec 2026-11-01 G-1):
            # the first picture is its url and stays its image, the thumbnail, and set_post_gallery makes every
            # picture its gallery, in order (Pixelfed interop R5). One picture is an image post.

        if 'attachment' in request_json['object'] and isinstance(request_json['object']['attachment'], dict):  # a.gup.pe (Mastodon)
            alt_text = None
            if 'url' in request_json['object']['attachment']:
                post.url = request_json['object']['attachment']['url']

        # Every write above this line takes a url straight from a REMOTE peer.
        # One site for all of them, the Create twin of the guard in
        # update_post_from_activity (app/activitypub/util.py): refuse to store a
        # url urlparse cannot read OR one naming a scheme an href may not carry
        # (D1404 -- six attachment shapes all stored javascript:), rather than
        # rejecting the peer's whole post,
        # which would hand peers a way to make us drop content. None, not '',
        # because None is what Post.url holds for every post with no url and
        # what post_to_page tests for before federating an attachment out again.
        if object_type in MEDIA_URL_KIND:  # C4: an Image/Audio/Document object carries its media in `url`
            media_url = media_url_from(request_json['object'], MEDIA_URL_KIND[object_type])
            if media_url is None:
                return None
            post.url = media_url  # wins over a link the microblog branch took from the content
            if object_type == 'Image' and isinstance(request_json['object'].get('name'), str):
                alt_text = request_json['object']['name']
            if object_type == 'Audio':
                post.extensions = {**(post.extensions or {}), 'media_type': 'audio'}

        if post.url and not url_is_storable(post.url):
            post.url = None

        if post.url:
            thumbnail_url, embed_url = fixup_url(post.url)
            post.url = embed_url
            # C4: the object type decides a media object; is_image_url would HEAD an extensionless media URL
            if object_type == 'Image' or (object_type not in ('Audio', 'Document') and is_image_url(post.url)):
                post.type = constants.POST_TYPE_IMAGE

                # PDQ hash of image
                image_hash = None
                if current_app.config['IMAGE_HASHING_ENDPOINT']:
                    from app.utils import retrieve_image_hash, hash_matches_blocked_image  # cycle: app.utils imports from this module
                    image_hash = retrieve_image_hash(post.url)
                    if image_hash and hash_matches_blocked_image(image_hash):
                        return None
                    # The album's other images are held to the same rule as its first
                    gallery_images = gallery_attachments(request_json, [post.url])
                    if any(gallery_image_is_blocked(extra) for extra in gallery_images):
                        return None

                image = File(source_url=post.url, hash=image_hash)
                image.alt_text = storable_alt_text(alt_text)
                db.session.add(image)
                post.image = image
            elif object_type in ('Audio', 'Document'):
                post.type = constants.POST_TYPE_LINK  # C4: a media file is a link post, whatever its URL looks like
            elif is_video_url(post.url) or is_video_hosting_site(post.url):
                post.type = constants.POST_TYPE_VIDEO
            elif host_of(post.url) in {'pixelfed.social', 'pixelfed.uno'}:  # as edit_post's two (D478)
                post.type = constants.POST_TYPE_IMAGE
                opengraph = opengraph_parse(thumbnail_url)
                if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                    # D1405. `og:image` is a string from a page this instance
                    # fetched, and it becomes `File.source_url`, which twelve
                    # templates render as a bare `href` through `view_url()`. The
                    # old guard, `not filename.startswith('/')`, skipped a relative
                    # path and admitted every scheme; `_as_url` covers the relative
                    # path too, since it has no http scheme, and applies the
                    # column's 1024 width.
                    filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                    if filename:
                        file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                        post.image = file
                        db.session.add(file)
            elif post.url.startswith('https://loops.video'):
                post.type = constants.POST_TYPE_VIDEO
                opengraph = opengraph_parse(thumbnail_url)
                if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                    # D1405. `og:image` is a string from a page this instance
                    # fetched, and it becomes `File.source_url`, which twelve
                    # templates render as a bare `href` through `view_url()`. The
                    # old guard, `not filename.startswith('/')`, skipped a relative
                    # path and admitted every scheme; `_as_url` covers the relative
                    # path too, since it has no http scheme, and applies the
                    # column's 1024 width.
                    filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                    if filename:
                        filename = filename.replace('.jpg', '.720p.mp4')
                        file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                        post.image = file
                        db.session.add(file)
            else:
                post.type = constants.POST_TYPE_LINK
                # remove unnecessary "cross-posted from..." message that Lemmy inserts (only on link posts where we have a UI showing cross-posts)
                if post.body and ('cross-posted from: https://' in post.body or 'cross-posted from:  https://' in post.body):
                    lines = []
                    for line in post.body.split('\n'):
                        if not 'cross-posted from:  https://' in line.strip() and not 'cross-posted from: https://' in line.strip():
                            lines.append(line)
                    post.body = '\n'.join(lines)
                    post.body_html = markdown_to_html(post.body)
            domain = domain_from_url(post.url)
            # `if domain:` because domain_from_url returns None for a url whose host
            # it cannot determine -- unparseable, or parseable but hostless
            # ('https:///x' parses, .hostname is None). post.url is peer-supplied, so
            # without this the first dereference below is AttributeError: 'NoneType'
            # object has no attribute 'notify_mods', and create_post's
            # `except Exception` silently drops the peer's whole post. Same shape the
            # three sites in app/shared/post.py (:192, :443, :566) already use.
            if domain:
                # notify about links to banned websites.
                already_notified = set()  # often admins and mods are the same people - avoid notifying them twice
                # D1391. Three things this dict has to get right, because
                # app/templates/user/notifs/20.html's
                # `post_from_suspicious_domain` block reads `orig_post_title`
                # (:92), `orig_post_body` (:106) and `suspect_user_user_name`
                # (:110), and a key no producer writes renders as empty rather
                # than raising.
                #
                # `domain.name`, not `post.domain`: `post.domain` is assigned
                # BELOW (:2737), so it was None here for every new post -- and in
                # `update_post_from_activity`, which builds the same dict, it is
                # the OLD Domain object, which a db.JSON column cannot take.
                # Measured there: `StatementError (builtins.TypeError) Object of
                # type Domain is not JSON serializable`.
                #
                # `suspect_user_user_name` was written by none of the three
                # producers, so the Author line rendered `/u/` with no text on
                # every path. The name is the one the report templates use.
                targets_data = {'gen': '0',
                                'post_id': post.id,
                                'orig_post_title': post.title,
                                'orig_post_body': post.body,
                                'orig_post_domain': domain.name,
                                'suspect_user_id': user.id,
                                'suspect_user_user_name': user.stored_link(),
                                }
                if domain.notify_mods:
                    # D1423. `post.community`, not `community`. The Post is built a few
                    # lines above and has not been added to the session yet, so the
                    # RELATIONSHIP is None however good `community_id` is -- and
                    # `None.moderators()` is an AttributeError that `create_post` catches,
                    # logs as a failure and turns into a dropped post. So flagging a domain
                    # `notify_mods` did not notify the moderators of anything: it silently
                    # discarded every incoming post linking to that domain. The community
                    # is already an argument to this function; it is the same object.
                    for community_member in community.moderators():
                        # local moderators only, as edit_post and update_post_from_activity do (D288)
                        if community_member.user.is_local():
                            notify = Notification(title='Suspicious content', url=post.ap_id,
                                                  user_id=community_member.user_id,
                                                  author_id=user.id, notif_type=NOTIF_REPORT,
                                                  subtype='post_from_suspicious_domain',
                                                  targets=targets_data)
                            db.session.add(notify)
                            already_notified.add(community_member.user_id)
                if domain.notify_admins:
                    # D1391. This reassigned `targets_data` to two keys, so an
                    # admin's notification lost the title, the body and the
                    # author that a moderator's for the SAME post carried -- and
                    # this is the federated path, where the post came from a peer
                    # and the context matters most. The other two producers
                    # (app/shared/post.py, app/activitypub/util.py) both give
                    # admins the same dict as moderators.
                    told = recipient_ids('moderate all communities', on=post)   # admins, and holders on its domain
                    for admin in User.query.filter(User.id.in_(told)).order_by(User.id):
                        if admin.id not in already_notified:
                            notify = Notification(title='Suspicious content',
                                                  url=post.ap_id, user_id=admin.id,
                                                  author_id=user.id, notif_type=NOTIF_REPORT,
                                                  subtype='post_from_suspicious_domain',
                                                  targets=targets_data)
                            db.session.add(notify)
                if domain_refused(domain):
                    raise Exception(domain.name + ' is blocked by admin')
                else:
                    domain.post_count += 1
                    post.domain = domain

            # D1352. `request_json['object']['image']['url']` with no guard at all.
            # A bare-string `image` -- valid ActivityPub, and the commonest
            # spelling outside Lemmy -- was `TypeError: string indices must be
            # integers`, `image: {}` was a KeyError, and a list or a number was a
            # TypeError apiece. `create_post`'s `except Exception` then dropped the
            # peer's whole post. `image_url_from` is the one reading of this key.
            image_url = image_url_from(request_json['object'].get('image'))
            if image_url and post.image is None:
                image = File(source_url=image_url)
                db.session.add(image)
                post.image = image
            elif post.image is None and post.type == constants.POST_TYPE_VIDEO and \
                    (preview := video_preview(request_json['object'])):
                # Loops' thumbnail, with the alt text of the video attachment (I1, I2)
                preview_url, preview_name, width, height = preview
                image = File(source_url=preview_url, alt_text=storable_alt_text(alt_text or preview_name),
                             width=width, height=height)
                db.session.add(image)
                post.image = image
            if post.image is None and object_type not in ('Audio', 'Document'):  # This is a link post but the source instance has not provided a thumbnail image (C4 ruling R2: never fetch a media file on the inbox path)
                # Let's see if we can do better than the source instance did!
                opengraph = opengraph_parse(thumbnail_url)
                if opengraph and (opengraph.get('og:image', '') != '' or opengraph.get('og:image:url', '') != ''):
                    # D1405. `og:image` is a string from a page this instance
                    # fetched, and it becomes `File.source_url`, which twelve
                    # templates render as a bare `href` through `view_url()`. The
                    # old guard, `not filename.startswith('/')`, skipped a relative
                    # path and admitted every scheme; `_as_url` covers the relative
                    # path too, since it has no http scheme, and applies the
                    # column's 1024 width.
                    filename = _as_url(opengraph.get('og:image') or opengraph.get('og:image:url'), 1024)
                    if filename:
                        file = File(source_url=filename, alt_text=shorten_string(opengraph.get('og:title'), 295))
                        post.image = file
                        db.session.add(file)

        if post is not None:
            if request_json['object']['type'] == 'Video':
                post.type = constants.POST_TYPE_VIDEO
                post.url = request_json['object']['id']
                # D1341. `['icon'][-1]['url']` behind a bare `isinstance(...,
                # list)`: `icon: []` was an IndexError and `icon: [5]` a TypeError,
                # and a peer's Video post was lost to either.
                icon_url = image_url_from(request_json['object'].get('icon'),
                                          prefer_last=True)
                if icon_url:
                    icon = File(source_url=icon_url)
                    db.session.add(icon)
                    post.image = icon

            # Language. Lemmy uses 'language' while Mastodon has 'contentMap'
            # D1355. The membership tests below were right about the keys and said
            # nothing about their TYPES: `identifier: 5` reached a String(5) column
            # as `ProgrammingError: operator does not exist: character varying =
            # integer`, and a 50-character one was a DataError.
            map_code, post.language_variants = language_variants_from(request_json['object'], post.quote_ap_id)  # C3
            language = object_language(request_json['object'], map_code)
            if language is not None:
                post.language = language
            elif map_code is None:
                from app.utils import site_language_id  # cycle: app.utils imports from this module
                post.language_id = site_language_id()
            if 'licence' in request_json['object'] and isinstance(request_json['object']['licence'], dict) \
                    and 'name' in request_json['object']['licence']:
                licence = find_licence_or_create(request_json['object']['licence']['name'])
                post.licence = licence
            if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
                # A Celery task's session autoflushes (app.utils.get_task_session), and `post` is not in the session
                # until it is added below: each tag lookup flushed an existing Tag whose `posts` backref already held
                # the unsaved post (SAWarning "not in session, add operation along 'Tag.posts'").
                # Without a flush, a lookup cannot see a Tag an earlier one just made, so a second spelling of a new
                # tag (`#Sport`, `#sport`) is skipped by name here rather than made a second time.
                tag_names = set()
                with db.session.no_autoflush:
                    for json_tag in request_json['object']['tag']:
                        # A tag that is not an object was `TypeError: string
                        # indices must be integers`, and one with no `type` a
                        # KeyError -- either killed the whole post.
                        if not isinstance(json_tag, dict) or 'type' not in json_tag:
                            continue
                        if json_tag['type'] == 'Hashtag' and 'name' in json_tag:
                            if json_tag['name'][1:].lower() != community.name.lower():  # Lemmy adds the community slug as a hashtag on every post in the community, which we want to ignore
                                tag_name = json_tag['name'].strip().removeprefix('#').lower()
                                if tag_name in tag_names:
                                    continue
                                tag_names.add(tag_name)
                                hashtag = find_hashtag_or_create(json_tag['name'])
                                if hashtag:
                                    post.tags.append(hashtag)
                        if json_tag['type'] == 'lemmy:CommunityTag':
                            flair = find_flair_or_create(json_tag, post.community_id)
                            if flair:
                                post.flair.append(flair)
            if 'searchableBy' in request_json['object'] and request_json['object']['searchableBy'] != 'https://www.w3.org/ns/activitystreams#Public':
                post.indexable = False

            db.session.add(post)
            post.ranking = post.post_ranking(post.score, post.posted_at)
            post.ranking_scaled = int(post.ranking + community.scale_by())
            community.post_count += 1
            community.last_active = utcnow()
            db.session.execute(text('UPDATE "user" SET post_count = post_count + 1, '
                                    'last_seen = CASE WHEN :stamp THEN now() ELSE last_seen END WHERE id = :user_id'),
                               {'user_id': user.id, 'stamp': not is_onion_request()})
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                return Post.query.filter_by(ap_id=request_json['object']['id']).one()
            app_pkg.utils.mark_site_active()

            # Mentions also need a post_id
            if 'tag' in request_json['object'] and isinstance(request_json['object']['tag'], list):
                for json_tag in request_json['object']['tag']:
                    # D1397. A string element makes `'type' in json_tag` a
                    # substring test and `json_tag['type']` a TypeError, and this
                    # one runs while the Post is already in the session.
                    json_tag = _as_dict(json_tag)
                    if 'type' in json_tag and json_tag['type'] == 'Mention':
                        profile_id = json_tag['href'] if 'href' in json_tag else None
                        # an account of any federating domain of ours (plan C3)
                        if storefront.is_federating_url(profile_id):
                            profile_id = profile_id.lower()
                            recipient = User.query.filter_by(ap_profile_id=profile_id, ap_id=None).first()
                            # A mention must not hand a followers-only body to a recipient who may not view it
                            if recipient and can_view(post, recipient.id):
                                blocked_senders = blocked_users(recipient.id)
                                if post.user_id not in blocked_senders and \
                                        post.instance_id not in blocked_or_banned_instances(recipient.id):
                                    # D1329. `db.session.get` answers a model
                                    # or None and has no `.first()`, so this was
                                    # `AttributeError: 'User' object has no
                                    # attribute 'first'` for EVERY federated post
                                    # that mentions a local user who has not
                                    # blocked the sender -- the ordinary case.
                                    author = db.session.get(User, post.user_id)
                                    if author is None:
                                        continue

                                    targets_data = {'gen': '0',
                                                    'post_id': post.id,
                                                    'post_body': post.body,
                                                    'post_title': post.title,
                                                    'author_id': author.id,
                                                    'author_user_name': author.stored_link(),
                                                    }
                                    # import here to avoid circular import errors
                                    from app.utils import get_recipient_language  # cycle: app.utils imports from this module
                                    with force_locale(get_recipient_language(recipient.id)):
                                        notification = Notification(user_id=recipient.id, title=gettext(f"You have been mentioned in post {post.id}"),
                                                                    url=f"{current_app.config['SERVER_URL']}/post/{post.id}",
                                                                    author_id=post.user_id, notif_type=NOTIF_MENTION,
                                                                    subtype='post_mention',
                                                                    targets=targets_data)
                                        recipient.unread_notifications += 1
                                        db.session.add(notification)
                                        db.session.commit()

            # Polls need to be processed quite late because they need a post_id to refer to
            if request_json['object']['type'] == 'Question':
                # D1330. Four reads out of the peer's document, none of them
                # asked first: `endTime` was a KeyError when absent and a
                # DataError when not a date, `oneOf` a KeyError for a Question
                # carrying neither collection, and `choice_ap['name']` a KeyError
                # for a choice without one and a TypeError for a choice that is a
                # string. Any of them lost the whole post, not just the poll.
                #
                # A poll is built only when the peer gave both an end time and at
                # least one usable choice; otherwise the post stays an ordinary
                # post rather than becoming a poll with nothing in it. An end time
                # is required because `ap_datetime(poll.end_poll)` serialises this
                # poll back out again and a None there would break that.
                mode = 'multiple' if 'anyOf' in request_json['object'] else 'single'
                choices = request_json['object'].get('anyOf' if mode == 'multiple' else 'oneOf')
                end_poll = parse_ap_timestamp(request_json['object'].get('endTime'))
                names = []
                if end_poll and isinstance(choices, list):
                    for choice_ap in choices:
                        if isinstance(choice_ap, dict):
                            name = choice_ap.get('name')
                        else:
                            name = choice_ap if isinstance(choice_ap, str) else None
                        if isinstance(name, str) and name.strip():
                            names.append(name)
                if names:
                    post.type = constants.POST_TYPE_POLL
                    db.session.add(Poll(post_id=post.id, end_poll=end_poll, mode=mode,
                                        local_only=False))
                    for sort_order, name in enumerate(names, start=1):
                        db.session.add(PollChoice(post_id=post.id, choice_text=name,
                                                  sort_order=sort_order))
                    db.session.commit()

            if request_json['object']['type'] == 'Event':
                # D1339. Fourteen keys read out of the peer's document with `[...]`,
                # so an Event missing ANY of them was a KeyError that lost the whole
                # post -- and `maximumAttendeeCapacity`, `onlineLink`, `joinMode`,
                # `externalParticipationUrl`, `anonymousParticipation`,
                # `buyTicketsLink`, `feeCurrency`, `feeAmount` and `location` are
                # all optional in the vocabulary, so this was not an edge case: it
                # was most federated events.
                #
                # Only `startTime` is required to call it an event at all; without
                # one the post stays an ordinary post, exactly as a Question with
                # no usable choices does (D1330). The two timestamps go through
                # `parse_ap_timestamp` because a string straight into a DateTime
                # column is a DataError for anything that is not a date, which
                # poisons the transaction and takes the post with it.
                event_json = request_json['object']
                start = parse_ap_timestamp(event_json.get('startTime'))
                if start is not None:
                    post.type = constants.POST_TYPE_EVENT
                    event = Event(post_id=post.id,
                                  start=start,
                                  end=parse_ap_timestamp(event_json.get('endTime')),
                                  timezone=_as_text(event_json.get('timezone'), 30),
                                  max_attendees=_as_int(event_json.get('maximumAttendeeCapacity'), 0),
                                  participant_count=_as_int(event_json.get('participantCount'), 0),
                                  online_link=_as_url(event_json.get('onlineLink'), 1024),
                                  join_mode=_as_text(event_json.get('joinMode'), 10) or 'free',
                                  external_participation_url=_as_url(event_json.get('externalParticipationUrl'), 1024),
                                  anonymous_participation=bool(event_json.get('anonymousParticipation')),
                                  online=bool(event_json.get('isOnline')),
                                  buy_tickets_link=_as_url(event_json.get('buyTicketsLink'), 1024),
                                  event_fee_currency=_as_text(event_json.get('feeCurrency'), 4),
                                  event_fee_amount=_as_float(event_json.get('feeAmount'), 0),
                                  location=event_json.get('location') if isinstance(
                                      event_json.get('location'), (dict, list)) else None,
                                  more_info_url=more_info_url_from(event_json.get('attachment')))
                    db.session.add(event)
                # Mobilizon puts the AP ID in request_json['object']['url'] and any attached website links in a request_json['object']['attachment'] list.
                # None, not '': Post.url is nullable with no default, so None is
                # what the column holds for a post that has no url, and it is
                # what app/shared/post.py:613 already stores for a locally
                # created event with a banner image. It matters beyond tidiness
                # because post_to_page (app/activitypub/util.py:170) gates the
                # outbound attachment on `post.url is not None` -- with '' every
                # ingested Mobilizon event federated `{"href": ""}` to its
                # peers, an attachment claiming a link that is not there.
                # Rows written before this change still hold '';
                # update_post_from_activity's Links section compares an event's
                # url with itself rather than with a literal, so it tolerates
                # both and no migration is needed.
                post.url = None
                if ('attachment' in request_json['object'] and
                        isinstance(request_json['object']['attachment'], list) and
                        len(request_json['object']['attachment']) > 0):
                    for attachment_item in request_json['object']['attachment']:
                        # D1397. `attachment_item['type']` with no membership test
                        # at all: a dict without `type` was a KeyError and a string
                        # element a TypeError. `.get` answers None for both, which
                        # is not 'Link'.
                        attachment_item = _as_dict(attachment_item)
                        if attachment_item.get('type') == 'Link' and not is_more_info_link(attachment_item):
                            if 'href' in attachment_item:
                                post.url = attachment_item['href']
                                break
                # This write is BELOW the domain block above, so nothing there
                # saw it: a Mobilizon event's link had no ban check and no parse
                # check at all. None is this branch's own "no url" value, set a
                # few lines up, and the two must not diverge. Same predicate as
                # the Page path above, so an Event's link cannot carry a scheme
                # a Page's link may not (D1404).
                if post.url and not url_is_storable(post.url):
                    post.url = None
                image_url = image_url_from(request_json['object'].get('image'))  # D1352
                if image_url and post.image is None:
                    image = File(source_url=image_url)
                    db.session.add(image)
                    post.image = image

                db.session.commit()

            if post.image_id and not post.type == constants.POST_TYPE_VIDEO and get_setting('cache_remote_images_locally', True):
                if post.type == constants.POST_TYPE_IMAGE:
                    make_image_sizes(post.image_id, 512, 1200, 'posts',
                                     community.low_quality)  # the 512 sized image is for masonry view
                else:
                    make_image_sizes(post.image_id, 170, 512, 'posts',
                                     community.low_quality)  # the 512 sized image is for masonry view and API responses

            # The rest of an album: Pixelfed and Mastodon send one attachment per image, Friendica beside a link
            if post.type in (constants.POST_TYPE_IMAGE, constants.POST_TYPE_LINK):
                set_post_gallery(post, request_json, community.low_quality, gallery_images)

            # C1. A Castopod episode announcement is a bare Note; its audio is on the episode object it links to
            if request_json.get('type') != 'Update' and not user.is_local() and \
                    (episode_url := castopod_episode_url(request_json['object'], user.ap_profile_id)):
                fetch_castopod_episode_audio(post, episode_url, background=backfill)

            # Update list of cross posts
            if post.url:
                post.calculate_cross_posts()

            # A backfilled post is old: nobody is told about it as new (D24 proactive sync)
            if not backfill and post.community_id not in communities_banned_from(user.id) and \
                    post.status == POST_STATUS_PUBLISHED:
                notify_about_post(post)

            # attach initial upvote to author
            vote = PostVote(user_id=user.id, post_id=post.id, author_id=user.id, effect=1)
            db.session.add(vote)
            if user.is_local():
                cache.delete_memoized(recently_upvoted_posts, user.id)

            post.generate_slug(community)
            db.session.commit()

            # check new accounts to see if their comments are AI generated
            # D1332. `len(post.body)` was `TypeError: object of type 'NoneType'
            # has no len()` for a post with no body at all -- a link post, an
            # image post with no text -- so on an instance with AI detection
            # configured, a new account's first link post was lost. Only such an
            # instance reaches this line, which is why it survived.
            if current_app.config['DETECT_AI_ENDPOINT'] and user.created_very_recently() \
                    and len(post.body or '') > 250:
                from app.utils import get_request, notify_admin  # cycle: app.utils imports from this module
                try:
                    is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={post.ap_id}")
                except Exception:
                    is_ai = None
                # D1331. Both keys were read outright, here and in
                # `PostReply.new`; `ai_verdict` answers None for anything the
                # endpoint says that cannot be read, and neither is worth a post.
                verdict = ai_verdict(is_ai) if is_ai and is_ai.status_code == 200 else None
                if verdict:
                    detection_result, confidence = verdict
                    if confidence > 0.8:
                        if detection_result == 'ai':
                            post.ai_generated = True
                            db.session.commit()
                        # use redis to keep track of the posts this person has done in the last day and whether each is AI-generated

                        now = time()

                        # Store each detection as a JSON entry with timestamp
                        detection_data = {
                            'detection': detection_result,
                            'confidence': confidence,
                            'timestamp': utcnow().isoformat()
                        }

                        detections = recent_ai_detections(user.id, detection_data, now)
                        if len(detections) >= 3:
                            ai_count = sum(1 for d in detections if json.loads(d)['detection'] != 'human')
                            ai_percentage = ai_count / len(detections)

                            # if there are 3 or more posts and > 66% of them are ai generated
                            if ai_percentage > 0.66:
                                user.banned = True  # ban
                                db.session.commit()

                                # notify admin
                                targets_data = {'gen': '0',
                                                'suspect_user_id': user.id,
                                                'suspect_user_user_name': user.stored_link(),
                                                'source_instance_id': 1,
                                                'source_instance_domain': '',
                                                'reporter_id': 1,
                                                'reporter_user_name': AUTOMATED_REPORTER
                                                }
                                notify_admin('User auto-banned for AI-generated content', f'/user/{user.id}', 1,
                                             NOTIF_REPORT, 'user_reported', targets_data)

            # Last, so the post is final (AI verdict and any ban applied) before anything is told of it.
            for hook in post_stored_hooks:      # e.g. the Live view wake-up, app/community/live.py
                try:
                    hook(post, community, backfill)
                except Exception:               # the post is stored: a hook must not fail the ingest
                    current_app.logger.exception(f'post-stored hook {getattr(hook, "__name__", hook)} failed')

        return post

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

        # Amendment B (S7.4): a followers-only post is never cross-referenced with another post, either way -- the
        # other post's page would link to it. (app.visibility imports this module, so is_open is spelled out here.)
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
        #
        # D1350. The two image deletes below passed `purge_cdn=False`, so a post
        # deleted by a moderator kept its image at the edge -- the CDN is what the
        # public reads. `cache_urls` collects instead, so a caller deleting many
        # posts still makes one request; when nobody passes one, this method flushes
        # its own at the end.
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
        # The gallery first: post_file has no cascade, and its File rows belong to this post alone. A gallery
        # picture may be a copy naming the image's own files (migration c3e9a7d1f5b2), which the image may remove
        # only once no other record names them -- so the copies go, and are flushed, before the image is asked.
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
        # A13.8: the post that owns the media record always takes its media with it. A post that only links to the
        # URL is not a reference: anyone, a remote peer included, can make one, and it must not stop a takedown
        owns_media = media_of(self) is not None and self.is_local()
        local_media = media_local_path(self)   # only the strict stored name is ever unlinked
        if local_media:
            for path in [local_media] + [rendition_name(local_media, side) for side in RENDITION_SIDES] + \
                    hls_names(local_media):
                with suppress(FileNotFoundError):
                    os.unlink(path)
            with suppress(OSError):   # emptied above; gone already, or holding something not ours, it stays
                os.rmdir(hls_directory(local_media))
        if (owns_media or self.type == POST_TYPE_VIDEO) and _store_files_in_s3() and self.url:
            # D1343. This passed `self.url` -- the whole `https://...` -- as an S3
            # KEY, so `delete_objects` was asked for an object that cannot exist
            # and every mirrored video stayed in the bucket for good. The key it
            # meant is what the sibling branches strip out.
            #
            # And `url` is both peer-written AND shared: cross-posts are found by
            # url equality, so up to ten Post rows name one video and deleting one
            # of them must not take the file the others play.
            s3_key = s3_key_from_url(self.url)
            if s3_key and (owns_media or not s3_object_is_referenced_elsewhere(self.url, post_id=self.id)):
                from app.shared.tasks.maintenance import delete_from_s3  # cycle: app.shared.tasks.maintenance imports from this module
                # an upload's renditions and HLS copies sit beside it in the bucket (W2.1b, H4); a mirrored video
                # has none of ours
                keys = [s3_key] + ([rendition_name(s3_key, side) for side in RENDITION_SIDES] + hls_names(s3_key)
                                   if owns_media else [])
                if current_app.debug:
                    delete_from_s3(keys)
                else:
                    delete_from_s3.delay(keys)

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
                from app.shared.tasks.maintenance import delete_from_s3  # cycle: app.shared.tasks.maintenance imports from this module
                s3_files_to_delete = [s3_key]
                if current_app.debug:
                    delete_from_s3(s3_files_to_delete)
                else:
                    delete_from_s3.delay(s3_files_to_delete)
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
            # `"youtube.com" not in None` is TypeError, and this method was the
            # only one of the three youtube_* siblings without the `if
            # self.url:` its neighbours already carry -- youtube_embed and
            # youtube_video_id both have one.
            #
            # NOT a live crash today, and that is worth stating rather than
            # implying: all four call sites are inside a template block that
            # already tested post.url --
            # app/templates/post/post_teaser/_macros.html:397 under `{% if
            # post.url -%}` at :367, app/templates/themes/dillo/post/
            # post_teaser/_macros.html:369 under the same at :339, and
            # app/templates/post/_post_full.html:142 and :190 under
            # `{% elif post.type == POST_TYPE_LINK and post.url ... %}` at :109
            # and its VIDEO twin at :150. So this is defence in depth for a
            # public method whose safe value the templates already agree on:
            # every call site is `{% if post.youtube_can_embed() %}`, and False
            # means "render no embed".
            return False
        if "youtube.com" not in self.url:
            return False

        try:
            parsed_url = urlparse(self.url)
        except ValueError:
            # The gate above is a substring test over the whole url, so it says
            # nothing about the authority: 'https://youtube.com[abc' passes it
            # and then makes urlparse raise. Reachable from a stored post.url,
            # and this method is called from four templates -- including the
            # post-teaser macro every listing renders -- so an unguarded raise
            # here 500s every listing page containing that post, for every
            # reader, not just the post's own page.
            #
            # False is the correct degradation: all four call sites are
            # `{% if post.youtube_can_embed() %}`, and False means "render no
            # embed".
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
                # '' is this method's own existing fallback for a url it cannot
                # build an embed from (the bare `return ''` below). Every
                # template interpolates the result straight into a url
                # attribute, so a str is required. Unreachable in practice --
                # all four call sites sit inside
                # `{% if post.youtube_can_embed() %}`, which now returns False
                # first -- but guarded because this is a public method and the
                # two gates are independent.
                return ''
            query_params = parse_qs(parsed_url.query)

            # Handle playlists
            if 'list' in query_params:
                playlist_id = query_params['list'][0]
                return f'videoseries?list={playlist_id}'

            if 'v' in query_params:
                video_id = query_params.pop('v')[0]
                # D1424. The `/shorts/` branch below renamed `t` to `start` and this one did
                # not, so an ordinary `watch?v=...&t=90` link embedded from the beginning: the
                # iframe player ignores `t` and honours `start`. Same rename, same two lines.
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
                # Same as youtube_embed above: '' is this method's own existing
                # fallback, and the templates interpolate it into an
                # img.youtube.com thumbnail url.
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
        base = federation_base(self)   # the author's domain (plan C3): SERVER_URL for the primary domain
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

        # S2: a viewer may be shown a language variant, so its title is filtered too. Newline-joined, so a
        # multi-word keyword cannot match across the end of one title and the start of the next
        texts = [self.title] + [v['title'] for v in (self.language_variants or {}).values() if v['title']]
        title_lower = '\n'.join(texts).lower()

        # a keyword matches a whole word, or a whole phrase of them (upstream's multi-word keywords), never part of a
        # word: "class" does not hide a title about a classic
        for name, keywords in (content_filters or {}).items():
            for keyword in keywords:
                if re.search(rf'(?<!\w){re.escape(keyword.lower())}(?!\w)', title_lower):
                    return name
        return False

    def blurred(self, user):
        if user is None:
            return self.nsfw or self.nsfl or self.spoiler_flair()
        else:
            return (user.hide_nsfw == 2 and self.nsfw) or \
                (user.hide_nsfl == 2 and self.nsfl) or \
                (user.ignore_bots == 2 and self.from_bot) or \
                self.spoiler_flair()

    def album_images(self) -> list:
        """The post's pictures in order: a gallery post's gallery by weight (spec 2026-11-01 G-2), an image post's
        image, leaving out the rows that only remember a blocked image (GALLERY_BLOCKED_WEIGHT). What the post
        federates (Pixelfed interop R5); the same rows the API's galleries_for_posts reads."""
        if self.type == constants.POST_TYPE_GALLERY:
            return self.gallery_pictures()
        if self.image is None:
            return []
        return [self.image]

    def gallery_pictures(self) -> list:
        """The post's gallery rows in order, without the ones that only remember a blocked image: a gallery post's
        pictures, or the images beside a link. None are looked up when gallery_count says there are none."""
        if not self.gallery_count:
            return []
        return db.session.query(File).join(post_file, post_file.c.file_id == File.id) \
            .filter(post_file.c.post_id == self.id, func.coalesce(post_file.c.weight, 0) >= 0) \
            .order_by(post_file.c.weight).all()

    def blur_images(self, user):
        """Whether the post page blurs this post's images for `user`.

        Unlike blurred(), which says what a feed teaser does for a viewer who
        has chosen 'Blur' (a viewer on 'Hide' never sees the teaser), a post
        opened by its link is blurred for everyone except a viewer who chose
        'Show' for that kind of content. A spoiler flair blurs for everyone, as
        it does in teasers.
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
        """Whether `user_id` muted this post's thread (R4): the web's toggle beside the replies bell."""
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
            from app.utils import guess_mime_type  # cycle: app.utils imports from this module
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
                            'url': storefront.link_on(emoji.url, federation_base(self)),   # our files: plan C3
                        },
                    })

        return return_value

    def spoiler_flair(self):
        for flair in self.flair:
            if flair.blur_images:
                return True

        return False

    def post_reply_count_recalculate(self):
        """Recount this post's live replies.

        D1365. This assigned to `self.post_reply_count`, which is a column on
        Community and on User and NOT on Post -- Post's is `reply_count`. Assigning
        an attribute a model does not have raises nothing: it set a stray Python
        attribute and the recount went nowhere, which is worse than the
        AttributeErrors found beside it because a caller would have seen a plausible
        number on the object and no change in the database.
        """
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
                # Was an assert, and asserts vanish under `python -O`. Here every
                # 'reversal' has already returned above, so this catches a direction
                # that is none of the three -- but it is still a real check rather
                # than one the interpreter can delete.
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
                    # D1302. This subtracted the old vote's effect and stopped there,
                    # so a reversal moved the score by 2 and the reputation by 1: an
                    # author's reputation depended on the order a voter clicked in
                    # rather than on the votes standing against them. And the whole
                    # update was skipped in a low-quality community, where only
                    # UPVOTES are meant to be worth nothing, so a downvote taken back
                    # there kept costing the author forever (D1303).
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

            if emoji or emoji == '-1':
                db.session.commit()
                self.update_reaction_cache()

            # Calculate new ranking values
            # posted_at, not created_at: a backfilled post arrives long after it was published, and the hot sort
            # would move it back to the top (posted_at is clamped to now where a peer supplies it)
            self.ranking = self.post_ranking(self.spicy_score() + self.reply_count, self.posted_at)
            self.ranking_scaled = self.ranking + self.community.scale_by()

            db.session.commit()

            if user.is_local():
                with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                    stamp_activity(user)
                    db.session.commit()
                from app.utils import recently_upvoted_posts, recently_downvoted_posts  # cycle: app.utils imports from this module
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
        from app.utils import boost_cache_entries  # cycle: app.utils imports from this module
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
    quote_ap_id = db.Column(db.String(255))  # C2: the id this inbound object quotes (FEP-044f quote or a legacy key)
    language_variants = db.Column(JSONB)  # C3: {code: {title, body_html, cw}} for each non-default language a peer sent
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

    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # not federated: stays on its own domain
    requires_login = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # an ATProto reply that asks to be shown to signed-in readers only (!no-unauthenticated)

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
        db.Index(   # interop C1 item 7: the user outbox, newest first
            'ix_post_reply_user_posted',
            'user_id', desc('posted_at').nulls_last(),
            postgresql_where=db.text('deleted = false')
        ),
    )

    @classmethod
    def new(cls, user: User, post: Post, in_reply_to, body, body_html, notify_author, language_id, distinguished, answer,
            request_json: dict = None, announce_id=None, session=None):
        # cycle: app.utils imports from this module
        from app.utils import shorten_string, blocked_phrases, recently_upvoted_post_replies, reply_already_exists, \
            reply_is_just_link_to_gif_reaction, reply_is_low_effort, wilson_confidence_lower_bound, get_setting, html_to_text
        # cycle: app.activitypub.util imports from this module
        from app.activitypub.util import notify_about_post_reply, activitypub_visibility, content_warning_from, \
            quote_id_from, language_variants_from

        if session is None:
            session = db.session

        if not post.comments_enabled:
            raise PostReplyValidationError(_('Comments are disabled on this post'))

        if user.ban_comments:
            raise PostReplyValidationError(_('Banned from commenting'))

        if in_reply_to is not None:
            parent_id = in_reply_to.id
            depth = in_reply_to.depth + 1
        else:
            parent_id = None
            depth = 0

        if request_json and isinstance(request_json.get('object'), dict):
            visibility = activitypub_visibility(request_json['object'])
        elif (in_reply_to is not None and in_reply_to.visibility == VISIBILITY_FOLLOWERS) or \
                post.visibility == VISIBILITY_FOLLOWERS:
            visibility = VISIBILITY_FOLLOWERS   # Amendment B (S7.3): a reply under a followers-only parent inherits it
        else:
            visibility = VISIBILITY_PUBLIC

        reply = PostReply(user_id=user.id, post_id=post.id, parent_id=parent_id,
                          depth=depth,
                          community_id=post.community.id, body=body,
                          body_html=body_html, body_html_safe=True,
                          from_bot=user.bot or user.bot_override, nsfw=post.nsfw,
                          notify_author=notify_author, instance_id=user.instance_id,
                          language_id=language_id, collapsible=user.id != post.user_id,
                          distinguished=distinguished, answer=answer, visibility=visibility,
                          indexable=user.indexable,
                          content_warning=content_warning_from(request_json['object']) if request_json else None,
                          ap_id=request_json['object']['id'] if request_json else None,
                          quote_ap_id=quote_id_from(request_json['object']) if request_json else None,
                          language_variants=language_variants_from(request_json['object'],
                                                                   quote_id_from(request_json['object']),
                                                                   titles=False)[1]
                          if request_json else None,
                          ap_create_id=request_json['id'] if request_json else None,
                          ap_announce_id=announce_id,
                          posted_at=(parse_ap_published(request_json['object'].get('published')) if request_json else None) or utcnow(),
                          local_only=local_only.content_local_only(user, post.community, in_reply_to, post))
        # 'type' in request_json, not just request_json -- Post.new's equivalent
        # read one class up has always been guarded this way, and this one was
        # not. The resolvers in app/activitypub/util.py synthesise their
        # activity as {'id': ..., 'object': post_data} with no 'type' key, so
        # this raised KeyError('type') for every remote reply; create_post_reply
        # swallowed it in its `except Exception` and the caller saw None. Three
        # call paths silently created no reply at all: an Announce naming a
        # reply URI, the microblog boost path, and the alpha API's resolve.
        # Registered as D35.
        if request_json and 'type' in request_json and request_json['type'] == 'Update':
            reply.edited_at = utcnow()
        reply_texts = [reply.body] if reply.body else []
        reply_texts += [html_to_text(v['body_html']) for v in (reply.language_variants or {}).values()]  # S1
        for blocked_phrase in blocked_phrases():
            if any(blocked_phrase in text for text in reply_texts):
                raise PostReplyValidationError(_('Blocked phrase in comment'))
        if request_json and 'searchableBy' in request_json['object'] and request_json['object']['searchableBy'] != 'https://www.w3.org/ns/activitystreams#Public':
            reply.indexable = False
        if post.community.private:
            reply.indexable = False
        if in_reply_to is None or in_reply_to.parent_id is None:
            notification_target = post
        else:
            notification_target = db.session.get(PostReply, in_reply_to.parent_id)

        if notification_target.author.has_blocked_user(reply.user_id):
            raise PostReplyValidationError(_('Replier blocked'))

        if reply_already_exists(user_id=user.id, post_id=post.id, parent_id=reply.parent_id, body=reply.body):
            raise PostReplyValidationError(_('Duplicate reply'))

        # A local reply is held to the filters of the domain it is written on; an incoming one is dropped only when
        # every domain drops it (spec 2026-11-20-multitenant-domain-config, the storage rule)
        import app.domain_config as domain_config   # cycle: it imports this module
        filtered = domain_config.here if request_json is None else domain_config.every_domain

        if reply_is_just_link_to_gif_reaction(reply.body) and filtered('enable_gif_reply_rep_decrease'):
            raise PostReplyValidationError(_('Gif comment ignored'))

        if reply_is_low_effort(reply.body) and filtered('enable_this_comment_filter'):
            raise PostReplyValidationError(_('Low quality reply'))

        try:
            session.add(reply)
            session.commit()
        except IntegrityError:
            session.rollback()
            return PostReply.query.filter_by(ap_id=request_json['object']['id']).one()

        if in_reply_to and in_reply_to.path:
            reply.path = in_reply_to.path[:]
            reply.path.append(reply.id)
            session.execute(text('update post_reply set child_count = child_count + 1 where id in :parents'),
                               {'parents': tuple(in_reply_to.path)})
        else:
            reply.path = [0, reply.id]
        reply.root_id = reply.path[1]

        # Notify subscribers
        notify_about_post_reply(in_reply_to, reply)

        # Subscribe to own comment
        if notify_author:
            new_notification = NotificationSubscription(name=shorten_string(_('Replies to my comment on %(post_title)s',
                                                                              post_title=post.title), 50),
                                                        user_id=user.id, entity_id=reply.id,
                                                        type=NOTIF_REPLY)
            session.add(new_notification)

        # upvote own reply
        reply.score = 1
        reply.up_votes = 1
        reply.ranking = wilson_confidence_lower_bound(1, 0)
        vote = PostReplyVote(user_id=user.id, post_reply_id=reply.id, author_id=user.id, effect=1)
        session.add(vote)
        if user.is_local():
            cache.delete_memoized(recently_upvoted_post_replies, user.id)

        reply.ap_id = reply.profile_id()

        with app_pkg.redis_client.lock(f"lock:post:{post.id}", timeout=10, blocking_timeout=6):
            if not user.bot:
                post.reply_count += 1
                post.community.post_reply_count += 1
                post.community.last_active = post.last_active = utcnow()
            session.execute(text('UPDATE "user" SET post_reply_count = post_reply_count + 1, '
                                    'last_seen = CASE WHEN :stamp THEN now() ELSE last_seen END WHERE id = :user_id'),
                               {'user_id': user.id, 'stamp': not is_onion_request()})
            session.commit()
            app_pkg.utils.mark_site_active()

            # update reply_count_cross_posted
            if post.cross_posts and len(post.cross_posts) > 0:
                ids = [post.id, *post.cross_posts]

                total = (session.query(db.func.sum(Post.reply_count)).filter(Post.id.in_(ids)).scalar()) or 0
                session.query(Post).filter(Post.id.in_(ids)).update({"reply_count_cross_posted": total}, synchronize_session=False)

                session.commit()
            else:
                post.reply_count_cross_posted = post.reply_count
                session.commit()

        # LLM Detection
        if reply.body and '—' in reply.body and user.created_very_recently() and get_setting('enable_report_em_dash_replies', True):
            # Check if this user has already been reported
            if get_setting('limit_one_em_report_per_user', False):
                cache_report = True
                previous_report = cache.get(f'em-dash_used_by_{repr(reply.author)}')
            else:
                cache_report = False
                previous_report = None

            if not previous_report:
                # usage of em-dash is highly suspect.
                from app.utils import notify_admin  # cycle: app.utils imports from this module
                # notify admin
                targets_data = {'gen': '0',
                                'suspect_user_id': user.id,
                                'suspect_user_user_name': user.stored_link(),
                                'source_instance_id': 1,
                                'source_instance_domain': '',
                                'reporter_id': 1,
                                'reporter_user_name': AUTOMATED_REPORTER
                                }
                notify_admin('Used em-dash in comment - likely AI', f'/user/{user.id}', 1,
                            NOTIF_REPORT, 'user_reported', targets_data)

                # Store this in redis for a day so that duplicate reports aren't created if that setting is enabled
                if cache_report:
                    cache.set(f'em-dash_used_by_{repr(reply.author)}', True, timeout=86400)
        elif current_app.config['DETECT_AI_ENDPOINT'] and user.created_very_recently() \
                and len(reply.body or '') >= 250:
            # Use API to check new accounts to see if their comments are AI generated
            from app.utils import get_request, notify_admin  # cycle: app.utils imports from this module
            try:
                is_ai = get_request(f"{current_app.config['DETECT_AI_ENDPOINT']}?url={reply.ap_id}")
            except Exception:
                is_ai = None
            # D1331's other half, which had no guard of any kind.
            verdict = ai_verdict(is_ai) if is_ai and is_ai.status_code == 200 else None
            if verdict:
                detection_result, confidence = verdict
                if confidence > 0.8:
                    # use redis to keep track of the posts this person has done in the last day and whether each is AI-generated

                    now = time()

                    # Store each detection as a JSON entry with timestamp
                    detection_data = {
                        'reply_id': reply.id,
                        'detection': detection_result,
                        'confidence': confidence,
                        'timestamp': utcnow().isoformat()
                    }

                    detections = recent_ai_detections(user.id, detection_data, now)
                    if len(detections) >= 3:
                        ai_count = sum(1 for d in detections if json.loads(d)['detection'] != 'human')
                        ai_percentage = ai_count / len(detections)

                        # if there are 3 or more posts and > 66% of them are ai generated
                        if ai_percentage > 0.66:
                            user.banned = True  # ban
                            session.commit()

                            # notify admin
                            targets_data = {'gen': '0',
                                            'suspect_user_id': user.id,
                                            'suspect_user_user_name': user.stored_link(),
                                            'source_instance_id': 1,
                                            'source_instance_domain': '',
                                            'reporter_id': 1,
                                            'reporter_user_name': AUTOMATED_REPORTER
                                            }
                            notify_admin('User auto-banned for AI-generated content', f'/user/{user.id}', 1,
                                         NOTIF_REPORT, 'user_reported', targets_data)

        return reply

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
        return self.ap_id is None or is_hosted_url(self.ap_id)   # its owner's domain may be a sister (plan C3)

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
            from app.utils import guess_mime_type  # cycle: app.utils imports from this module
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
                            'url': storefront.link_on(emoji.url, federation_base(self)),   # our files: plan C3
                        },
                    })

        return return_value

    def delete_dependencies(self, cache_urls=None):
        """
        Handle non-cascading deletes and special cleanup.
        Note: PostReplyBookmark and PostReplyVote are now handled by cascade='all, delete-orphan'

        `cache_urls` as in `Post.delete_dependencies`: collect the URLs this
        invalidates rather than flushing them here, so a caller deleting many
        replies makes one request (D1350).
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
            self.image.delete_from_disk(cache_urls=cache_urls)  # D1350
        if owns_cache_urls and cache_urls:
            flush_cdn_cache(cache_urls)

    def child_replies(self):
        """The replies directly under this one.

        D1365. This read `db.session(PostReply)` -- calling the scoped session
        rather than `db.session.query(...)`, which is what `has_replies` two lines
        below does with the same filter. Nothing called it, so the TypeError had
        never been seen; the next caller would have been the first.
        """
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
        r"""The reply half of the user's keyword filters, matching `Post`'s exactly.

        D1364. This had NO CALLERS -- `Post.blocked_by_content_filter` is the one the
        API and the three post-teaser templates use -- and it disagreed with that one
        four ways. Measured, with the filter `{'spoilers': ['ass']}`:

            'a classic passage'   post: False      reply: 'spoilers'
                                  Post tokenizes on `\w+` and matches whole words;
                                  this matched any substring, so one filter hid
                                  every reply containing "class" or "passage".
            keyword 'Ass'         post: 'spoilers' reply: False
                                  Post lowercases each keyword; this did not, so a
                                  filter typed with a capital silently did nothing.
            viewer is the author  post: False      reply: n/a
                                  Post exempts your own content; this took no
                                  user_id at all, so your own reply could be hidden
                                  from you.
            body is NULL          -- reply: AttributeError: 'NoneType' object has no
                                  attribute 'lower'. `PostReply.body` is nullable and
                                  a peer's `source.content` of null lands there
                                  (D1333), so wiring this up would have crashed the
                                  page for every filtering user who met one.

        Because nothing calls it, aligning it with `Post`'s had no user-visible
        consequence -- which is the only reason the substring-versus-word difference
        could be settled here rather than left as a product question. If reply
        filtering is ever wired up, a filter now means the same thing in both places.
        """
        if self.user_id == user_id:
            return False

        # a whole word or phrase of the body, as Post matches its title
        # S2: a viewer may be shown a language variant, so its text is filtered too. Newline-joined, as Post's titles
        # app.utils imports this module, so it is reached through the package, not imported
        texts = [self.body or ''] + [app_pkg.utils.html_to_text(v['body_html']) for v in (self.language_variants or {}).values()]
        body_lower = '\n'.join(texts).lower()

        for name, keywords in (content_filters or {}).items():
            for keyword in keywords:
                if re.search(rf'(?<!\w){re.escape(keyword.lower())}(?!\w)', body_lower):
                    return name
        return False

    def notify_new_replies(self, user_id: int) -> bool:
        existing_notification = NotificationSubscription.query.filter(NotificationSubscription.entity_id == self.id,
                                                                      NotificationSubscription.user_id == user_id,
                                                                      NotificationSubscription.type == NOTIF_REPLY).first()
        return existing_notification is not None

    def vote(self, user: User, vote_direction: str, emoji: str):
        from app.utils import wilson_confidence_lower_bound  # cycle: app.utils imports from this module
        # D1304. `Post.vote` has had this refusal all along and this method had
        # none, so blocking someone stopped them downvoting your POSTS and left
        # them free to downvote every COMMENT you wrote -- which is where a
        # follow-around does its work.
        if vote_direction == 'downvote':
            if author_blocks_voter(self.author, user):
                return None
        with vote_lock(self):
            existing_vote = db.session.query(PostReplyVote).filter_by(user_id=user.id, post_reply_id=self.id).first()
            # D1196. This used to read `if existing_vote and vote_direction ==
            # 'reversal':`, so a reversal with NOTHING TO REVERSE fell through
            # to the ValueError below -- while `Post.vote` answers None for
            # exactly the same request. The API sends '0' for a reversal, so
            # the same call was a 500 for a comment and a no-op for a post:
            #
            #     PROBE bn1 comment: ValueError: unresolvable vote direction: 'reversal'
            #     PROBE bn2 post: accepted
            #
            # The early return is what `Post.vote` has, and it keeps the
            # ValueError below load-bearing for a direction that is none of
            # the three -- which is what :3357's comment is about.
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
                # Was an assert, and asserts vanish under `python -O`. This one is
                # load-bearing: unlike Post.vote above, `:3321` remaps 'reversal' only
                # when an existing vote is found, so a reversal with no existing vote
                # arrives here still spelled 'reversal'. Under -O the assert vanished,
                # it fell through to the else-branch below, and `effect` became -1 --
                # a NEW downvote cast past the caller's permission gates.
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

                # D1302, the comment half: the same half-applied reversal as
                # `Post.vote` had, on a method that never exempted a low-quality
                # community from earning reputation on an upvote at all (D1305).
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

            if emoji or emoji == '-1':
                db.session.commit()
                self.update_reaction_cache()

            # Calculate the new ranking value
            self.ranking = wilson_confidence_lower_bound(self.up_votes, self.down_votes)
            db.session.commit()
            if user.is_local():
                with app_pkg.redis_client.lock(f"lock:user:{user.id}", timeout=10, blocking_timeout=6):
                    stamp_activity(user)
                    db.session.commit()
                from app.utils import recently_upvoted_post_replies, recently_downvoted_post_replies  # cycle: app.utils imports from this module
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
        # use Post.new() for inspiration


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
        # D1350. Banning a domain removed its posts' images from disk and left the
        # CDN serving them, because both deletes passed `purge_cdn=False`. One
        # flush for the whole domain now.
        #
        # The `File.query.join(Post).filter(Post.domain_id == self.id)` loop that
        # used to run first is gone: that join is on `post.image_id == file.id`, so
        # it selected exactly the images `post.delete_dependencies` deletes a few
        # lines below, and deleting each of them twice was the only thing it added.
        # No mutant of it could die, which is what said it was redundant rather
        # than untested (fact 708).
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
    """An admin's deletion of a community, waiting out its grace period (usability D8): the community is hidden
    (banned) meanwhile, and an admin may restore it until `due_at`, when the daily job deletes it for good.
    `was_banned` is what `banned` was before, so a restore puts it back as it was."""
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'), primary_key=True)
    requested_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    reason = db.Column(db.Text, nullable=False, default='', server_default='')
    was_banned = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    due_at = db.Column(db.DateTime, nullable=False, index=True)

    community = db.relationship('Community', lazy='joined')


class CommunityMember(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id'), primary_key=True)
    is_moderator = db.Column(db.Boolean, default=False)
    is_owner = db.Column(db.Boolean, default=False)
    is_banned = db.Column(db.Boolean, default=False, index=True)
    notify_new_posts = db.Column(db.Boolean, default=False)
    joined_via_feed = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    # What the member's home feed draws from it: 0 the Joined feed, 1 the Quiet view, 2 neither (calm reading §4)
    feed_level = db.Column(db.SmallInteger, nullable=False, default=0, server_default='0')

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')

    __table_args__ = (
        db.Index('ix_community_member_community_banned', 'community_id', 'is_banned'),
    )


# A user who joined a server view (/c/microblogs@<host>): that server's public microblogs reach their
# Subscribed feed. Local only; nothing federates (spec 2026-10-13-server-view-join-design.md).
class ServerViewMember(db.Model):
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
    who_can_edit = db.Column(db.Integer, default=0)  # 0 = mods, 1 = trusted, 2 = community members, 3 = anyone
    revisions = db.relationship('CommunityWikiPageRevision', backref=db.backref('page'), cascade='all,delete',
                                lazy='dynamic')

    def can_edit(self, user: User, community: Community):
        # The page's OWN community, first. `community` is an argument and
        # self.community_id used to be ignored entirely, so this answered "may
        # this user edit some page of that community" -- and every caller takes
        # the community from the URL and the page from an id. A moderator of
        # any community could therefore rewrite any other community's wiki
        # pages by passing their page_id. Measured: a moderator of 'mine'
        # POSTed to /community/mine/wiki/<page in 'theirs'>/edit and the body
        # became HIJACKED.
        #
        # Fixed here rather than in the four routes, because the routes are not
        # the only callers -- three templates ask the same question to decide
        # whether to show an edit link.
        if community is None or self.community_id != community.id:
            return False
        if user.is_anonymous:
            return False
        # Its own moderators', not an instance role's, Admin included (spec 2026-11-03-rbac-design.md, follow-up 2)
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
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')   # modern UI P4: the owner's order
    verified_at = db.Column(db.DateTime)   # its link links back with rel="me", as this site last checked (P4)
    checked_at = db.Column(db.DateTime)    # when this site last looked


class ProfilePin(db.Model):
    """A post its author pinned to their profile (modern UI P4; federated as the actor's `featured`, MU19)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('user_id', 'post_id', name='uq_profile_pin_user_post'),)


class ProfileFeature(db.Model):
    """An item of a person's featured section (modern UI P4, local only): a heading, a post, a community, a feed or a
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
    """`user_id` follows the hashtag `tag_id` (ruling R7, Mastodon's followed tags): its posts join their Mastodon home
    timeline."""
    __tablename__ = 'followed_tag'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    tag_id = db.Column(db.Integer, db.ForeignKey('tag.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class FeaturedTag(db.Model):
    """A hashtag `user_id` features on their profile (ruling R7, Mastodon's featured tags), kept on this server."""
    __tablename__ = 'featured_tag'
    __table_args__ = (db.UniqueConstraint('user_id', 'tag_id', name='uq_featured_tag_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    tag_id = db.Column(db.Integer, db.ForeignKey('tag.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class Endorsement(db.Model):
    """`user_id` features the account `target_id` on their profile (ruling R7, Mastodon's endorsements, its account
    pins), kept on this server. Shown only while they follow it, as Mastodon drops an endorsement with the follow."""
    __tablename__ = 'endorsement'
    __table_args__ = (db.UniqueConstraint('user_id', 'target_id', name='uq_endorsement_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    target_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class ThreadMute(db.Model):
    """`user_id` muted the thread of post `post_id` (ruling R4, Mastodon's conversation mute): no notification of a reply
    anywhere in it, nor of a mention in one, reaches them, whichever subscription or mention would have sent it, until
    they unmute it. Nothing else changes: the thread stays in every listing."""
    __tablename__ = 'thread_mute'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), primary_key=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @staticmethod
    def muted(user_id: int, post_id: int) -> bool:
        """Whether `user_id` muted the thread of `post_id`: asked by every notification of a reply in it."""
        return db.session.query(ThreadMute.user_id).filter_by(user_id=user_id, post_id=post_id).first() is not None


class AccountWarning(db.Model):
    """An admin's moderation action on `target_user_id`, with the words they gave (Mastodon's AccountWarning, a
    "strike"): kept for the account's admins and shown to the account itself (app.shared.account_state). `action` is
    Mastodon's: none (a warning alone), disable, sensitive, silence, suspend."""
    __tablename__ = 'account_warning'
    id = db.Column(db.Integer, primary_key=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    action = db.Column(db.String(16), nullable=False)
    text = db.Column(db.Text, nullable=False, default='', server_default='')
    report_id = db.Column(db.Integer, db.ForeignKey('report.id', ondelete='SET NULL'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class UserMute(db.Model):
    """`muter_id` muted `muted_id` (owner ruling 2026-11-08: build mutes): their posts and comments leave the muter's
    timelines, and with `notifications` their notifications too, until `expires_at` (None: until unmuted). Unlike a
    block, nothing else changes: the muted can still see, reply to and follow the muter."""
    __tablename__ = 'user_mute'
    __table_args__ = (db.UniqueConstraint('muter_id', 'muted_id', name='uq_user_mute_pair'),)
    id = db.Column(db.Integer, primary_key=True)
    muter_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    muted_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    notifications = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class TokenSet(db.Model):
    """A design token set of the modern UI (modern UI spec §5.4, plan P0 task 6): a domain's (owner_id its instance
    row), a local community's, a profile's or a user's own. `published` is the set as validated JSON (None while only a
    draft exists); `version` rises with every change and names the stylesheet's URL, so browsers cache it for good.
    `draft` is a set being edited, checked for types and bounds but not yet contrast (P5); the last published
    versions are kept in TokenSetVersion for rollback."""
    __tablename__ = 'token_set'
    __table_args__ = (db.UniqueConstraint('owner_kind', 'owner_id', name='uq_token_set_owner'),)
    id = db.Column(db.Integer, primary_key=True)
    owner_kind = db.Column(db.String(10), nullable=False)   # domain, community, profile, user (app.tokens.KINDS)
    owner_id = db.Column(db.Integer, nullable=False)
    published = db.Column(JSONB)
    version = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    draft = db.Column(JSONB)
    draft_updated_at = db.Column(db.DateTime)
    published_by_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))


class TokenAsset(db.Model):
    """A font or image a token set's owner uploaded (modern UI spec §5.1, §5.2, §5.4; plan P8): checked and re-encoded
    on upload (app.tokens.assets), stored under a random name, served only at /tokens/assets/<id> with its type and
    the owner's visibility. It belongs to the owner and is removed with it."""
    __tablename__ = 'token_asset'
    __table_args__ = (db.Index('ix_token_asset_owner', 'owner_kind', 'owner_id'),)
    id = db.Column(db.Integer, primary_key=True)
    owner_kind = db.Column(db.String(10), nullable=False)
    owner_id = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String(8), nullable=False)   # font, image
    name = db.Column(db.String(100), nullable=False)
    path = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(40), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    digest = db.Column(db.String(64), nullable=False)
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class MergedViewTheme(db.Model):
    """Which theme a merged community page shows (modern UI spec §7.1, plan P7): per domain (its instance row) and
    name (`plain_names.name_key`), a member community's, or none. No row: the representative's."""
    __tablename__ = 'merged_view_theme'
    __table_args__ = (db.UniqueConstraint('instance_id', 'name_key', name='uq_merged_view_theme'),)
    id = db.Column(db.Integer, primary_key=True)
    instance_id = db.Column(db.Integer, nullable=False)
    name_key = db.Column(db.String(255), nullable=False)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'))
    shows_none = db.Column(db.Boolean, nullable=False, default=False, server_default='false')


class TokenSetVersion(db.Model):
    """A published version of a token set, kept for rollback (modern UI spec §5.4; the last HISTORY_KEPT)."""
    __tablename__ = 'token_set_version'
    __table_args__ = (db.UniqueConstraint('token_set_id', 'version', name='uq_token_set_version'),)
    id = db.Column(db.Integer, primary_key=True)
    token_set_id = db.Column(db.Integer, db.ForeignKey('token_set.id', ondelete='CASCADE'), nullable=False)
    version = db.Column(db.Integer, nullable=False)
    data = db.Column(JSONB, nullable=False)
    published_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    published_by_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    published_by = db.relationship('User', foreign_keys=[published_by_id])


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


class Referral(db.Model):
    """Who referred whom (spec 2026-10-31 referral codes): one row per account created with a referral code."""
    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    referred_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True, nullable=False)
    code = db.Column(db.String(36), nullable=False, index=True)   # the code used, so a regenerated code's uses are told apart
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    referrer = db.relationship('User', foreign_keys=[referrer_id])
    referred = db.relationship('User', foreign_keys=[referred_id])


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
        similar = local_only.without_local_only_actors(similar, User)   # none hidden here (follow-up F6)
        return similar.order_by(desc(User.banned)).order_by(User.reputation).limit(15)


class PostVote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True)
    effect = db.Column(db.Float, index=True)
    emoji = db.Column(db.String(50))
    federated_like = db.Column(db.Boolean, nullable=True)  # True once send_vote sent a Like for this vote (peers hold it); False after a Dislike or Undo; NULL = never federated
    atproto_like = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # a public upvote a Bluesky identity may like (ATProto spec §6); a private vote never is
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
    federated_like = db.Column(db.Boolean, nullable=True)  # True once send_vote sent a Like for this vote (peers hold it); False after a Dislike or Undo; NULL = never federated
    atproto_like = db.Column(db.Boolean, nullable=False, default=False, server_default='false')  # a public upvote a Bluesky identity may like (ATProto spec §6); a private vote never is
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
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(50))
    filter_home = db.Column(db.Boolean, default=True)
    filter_posts = db.Column(db.Boolean, default=True)
    filter_replies = db.Column(db.Boolean, default=False)
    hide_type = db.Column(db.Integer, default=0)  # 0 = hide with warning, 1 = hide completely
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    expire_after = db.Column(db.Date)
    keywords = db.Column(db.String(500))

    def keywords_string(self):
        if self.keywords is None or self.keywords == '':
            return ''
        split_keywords = [kw.strip() for kw in self.keywords.split('\n')]
        return ', '.join(split_keywords)


class Role(db.Model):
    """A named bundle of permissions. Exactly one role is `built_in`: Admin, which implicitly holds every permission
    and is found by that flag, never by its name or id (RB2, RB16). Every other role is an admin's to edit."""
    __table_args__ = (
        Index('uq_role_name_lower', func.lower(text('name')), unique=True),
        Index('uq_role_one_built_in', 'built_in', unique=True, postgresql_where=text('built_in')),
    )
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50))
    built_in = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    listed_publicly = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # on profiles
    # Its holders are named as the site's moderators: on /about and beside the admins in the API's site document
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
    # that does not is hidden on no storefront, so a count reads only the stamped ones (follow-up F6, round 5)
    local_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')

    # The counts' index (app.hidden_routes._hidden_counts): declared here so a database built by create_all has it too
    __table_args__ = (Index('ix_notification_user_local_only', 'user_id', postgresql_where=local_only),)


@event.listens_for(Session, 'after_flush')
def stamp_new_notifications(session, flush_context):
    """Stamp each notification this flush inserted, or whose link, targets or author it changed, by
    `app.local_only.notification_stamps`: one query for the rows they name and one UPDATE of the stamps that changed,
    and none on a site where every domain federates (follow-up F6). No database function is involved, so nothing
    depends on the notification table (re-review 4, I-A)."""
    new = [row for row in session.new if isinstance(row, Notification)]
    new += [row for row in session.dirty if isinstance(row, Notification) and any(   # one whose link changed too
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
    source_instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'))  # the instance of the reporter. mostly used to distinguish between local (a hosted instance) and remote reports
    created_at = db.Column(db.DateTime, default=utcnow)
    updated = db.Column(db.DateTime, default=utcnow)
    targets = db.Column(db.JSON)
    ap_id = db.Column(db.String(255), index=True)   # the inbound Flag's id, so its Undo can find this report
    # deleted from the queue (app.shared.report.delete_report): kept as evidence, left out of every read but one that
    # asks for it (`include_deleted_reports`, the queue's Deleted filter for an instance-wide admin)
    deleted_at = db.Column(db.DateTime, index=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL', name='fk_report_deleted_by'))
    # the admin who took it on (app.shared.report.assign_report); None while nobody has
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
    """A deleted report (app.shared.report.delete_report) is in no list or count: every ORM read of reports leaves it
    out, but one made with the execution option `include_deleted_reports`.

    Not propagated to loaders: this hook adds it to every ORM execution, lazy and relationship loads included, so it
    needn't ride along. Propagated, it was kept in every loaded object's state, holding the Report mapper, and no
    loaded object could be pickled: every cache.memoize returning model objects missed and logged a traceback."""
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
    more_info_url = db.Column(db.String(1024))                      # R223: the event's 'More info' link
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
    # R205: a FEP-044f QuoteRequest this instance Accepted. /quote_boost_auth vouches for these and nothing else.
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
    # the domain a scoped grant acted under, or a grant's own domain (RB9); NULL for instance-wide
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
        # a community's design token set (modern UI P5, spec §5.4): public, as its other settings' changes are
        'publish_community_look': _l('Published community theme'),
        'rollback_community_look': _l('Restored an earlier community theme'),
        'remove_community_look': _l('Removed community theme'),
        'create_theme': _l('Created theme'),
        # a custom theme's modern UI counterpart (custom theme tokens spec §3.1)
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

    # Actions recorded for admins only, whatever the public_modlog setting (D942). Role changes are among them: a
    # grant of a role that is not listed publicly is not public either.
    admin_only_actions = {'masquerade', 'create_role', 'edit_role', 'delete_role', 'grant_role', 'change_grant_expiry',
                          'revoke_role', 'grant_expired', 'edit_offer_roles', 'create_theme', 'rename_theme',
                          'edit_theme', 'retire_theme', 'unretire_theme', 'delete_theme', 'add_theme_file',
                          'remove_theme_file', 'import_theme', 'edit_theme_template', 'remove_theme_template',
                          'edit_theme_script', 'remove_theme_script', 'publish_theme_look', 'rollback_theme_look',
                          'remove_theme_look',
                          # that something was reported is not public, even where the modlog is
                          'resolve_report', 'ignore_report',
                          # the audit of admin settings and federation lists (app.admin.audit, D7 and D12)
                          'edit_settings', 'defederate', 'undo_defederate', 'edit_defederation', 'allow_instance',
                          'disallow_instance', 'edit_instance', 'approve_registration', 'deny_registration',
                          'add_cms_page', 'edit_cms_page', 'delete_cms_page',
                          # an admin's states short of a ban, and their warnings (app.shared.account_state)
                          'disable_user', 'enable_user', 'silence_user', 'unsilence_user', 'sensitize_user',
                          'unsensitize_user', 'warn_user', 'reopen_report', 'assign_report', 'unassign_report', 'delete_report',
                          # a post hidden from the whole site: the public modlog would name what it hides
                          'site_hide_post', 'site_show_post',
                          # the sign-up blocks page (app.shared.sign_up_blocks)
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

IP_BAN_FROM_BAN = 'ban'                      # a user ban, or a banned account's new address: the ban's to lift
IP_BAN_FROM_SIGN_UP_BLOCK = 'sign_up_block'  # the sign-up blocks page or Mastodon's ip_blocks: the blocklists'


class IpBan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ip_address = db.Column(db.String(50), index=True)
    notes = db.Column(db.String(150))
    created_at = db.Column(db.DateTime, default=utcnow)
    # who made it, and so who may lift it (app.shared.sign_up_blocks.remove_ip_block)
    source = db.Column(db.String(16), nullable=False, default=IP_BAN_FROM_BAN, server_default=IP_BAN_FROM_BAN)
    ip = db.Column(db.String(50), index=True)   # `ip_address` in the one normal form, kept by `_ip_normal_form`


@event.listens_for(User.email, 'set')
def _email_normal_forms(target, value, oldvalue, initiator):
    target.email_normal_domain = email_address.stored_domain(value)
    target.email_canonical_hash = email_address.canonical_hash(value)


@event.listens_for(IpBan.ip_address, 'set')
def _ip_normal_form(target, value, oldvalue, initiator):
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


class EmailDomainBlock(db.Model):
    """An e-mail domain an admin refuses, and every domain under it (app.shared.sign_up_blocks)."""
    __tablename__ = 'email_domain_block'
    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(255), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class CanonicalEmailBlock(db.Model):
    """An e-mail address an admin refuses in every spelling, kept only as the SHA-256 digest of its canonical form
    (app.shared.sign_up_blocks.canonical_email)."""
    __tablename__ = 'canonical_email_block'
    id = db.Column(db.Integer, primary_key=True)
    canonical_email_hash = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


@cache.memoize(timeout=30)
def any_email_blocks() -> bool:
    """Whether an admin blocks any e-mail domain or address: a site with none asks nothing more of a sign-in."""
    return db.session.query(EmailDomainBlock.id).first() is not None or \
        db.session.query(CanonicalEmailBlock.id).first() is not None


def _blocked(domain: str | None, digest: str | None) -> bool:
    if domain is None or not any_email_blocks():
        return False
    domains = email_address.domain_and_parents(domain)
    if db.session.query(EmailDomainBlock.id).filter(EmailDomainBlock.domain.in_(domains)).first() is not None:
        return True
    return digest is not None and \
        db.session.query(CanonicalEmailBlock.id).filter_by(canonical_email_hash=digest).first() is not None


def email_refused(address) -> bool:
    """Whether `address` may not be taken at sign-up or as a new address: one that does not parse or reads differently
    under IDNA2003 (app.email_address.sign_up_domain), or one an admin blocks by its domain, a domain above it, or the
    address itself. None or '' is no address, which the forms refuse on their own."""
    if not isinstance(address, str) or not address.strip():
        return False
    domain = email_address.sign_up_domain(address)
    return domain is None or _blocked(domain, email_address.canonical_hash(address))


def user_email_refused(user) -> bool:
    """Whether `user` (local) may not sign in, or act through a session or a token, because an admin blocks their
    address, read from its stored normal form (an address that does not parse leniently, never let through); never the
    first account, as no ban stops it."""
    if user.id == 1 or user.ap_id is not None or not user.email:
        return False
    domain = user.email_normal_domain or email_address.stored_domain(user.email)
    return _blocked(domain, user.email_canonical_hash or email_address.canonical_hash(user.email))


class Site(db.Model):
    """The server: what is one thing for every domain it answers on (spec 2026-11-20-multitenant-domain-config-design.md).
    What each domain configures for itself is its `DomainConfig`; the default domain's is the row with no domain, and the
    names it had here still read and write it (`TENANT_COLUMNS`, below), so `site.enable_nsfw` is the default domain's."""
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
    require_signed_fetch = db.Column(db.Boolean, default=False, server_default='false', nullable=False)  # S6 secure mode: refuse unsigned AP GETs
    # The default domain, whose configuration every other domain inherits (spec 2026-12-05-default-domain-design.md,
    # DD2): NULL is the primary domain. Changed only by app.domain_config.make_default, which moves the rows with it.
    default_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_site_default_domain_id'))

    @staticmethod
    def admins() -> List[User]:
        if hasattr(g, 'admin_ids'):
            return db.session.query(User).filter(User.id.in_(tuple(g.admin_ids))).all()
        else:
            # D442: an EXISTS, not a join, so user 1 needs no grant to be listed. By the built-in role, as is_admin().
            return db.session.query(User).filter_by(deleted=False, banned=False).filter(
                                          or_(User.roles.any(Role.built_in.is_(True)), User.id == 1)).order_by(User.id).all()

    @staticmethod
    def listed_role_holders() -> List[User]:
        """Who /about names as the site's moderators and the API's site document lists beside the admins: each
        holder, instance-wide, of an ordinary role marked `listed_on_about` (spec 2026-11-03-rbac-design.md, Public
        display of roles). Not `listed_publicly`, which only puts a role's name on profiles: a badge a subscription
        tier carries would make every subscriber a moderator. The seeded Staff role is marked."""
        return db.session.query(User).filter_by(deleted=False, banned=False).filter(
            User.roles.any(and_(Role.built_in.is_(False), Role.listed_on_about.is_(True)))).order_by(User.id).all()

    def active_now(self):
        return db.session.execute(text(
            "SELECT COUNT(*) as c FROM \"user\" WHERE last_seen >= :since AND ap_id is null AND verified is true AND banned is false AND deleted is false"),
            {'since': utcnow() - timedelta(minutes=5)}).scalar()

    def active_daily(self):
        from app.activitypub.util import active_day  # cycle: app.activitypub.util imports from this module
        return active_day(instance_id=storefront.current_instance_id())   # this domain's accounts

    def active_weekly(self):
        from app.activitypub.util import active_week  # cycle: app.activitypub.util imports from this module
        return active_week(instance_id=storefront.current_instance_id())   # this domain's accounts

    def active_monthly(self):
        from app.activitypub.util import active_month  # cycle: app.activitypub.util imports from this module
        return active_month(instance_id=storefront.current_instance_id())   # this domain's accounts

    def active_6monthly(self):
        from app.activitypub.util import active_half_year  # cycle: app.activitypub.util imports from this module
        return active_half_year(instance_id=storefront.current_instance_id())   # this domain's accounts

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
    # session it has, however it was signed in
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
    scheme = db.Column(db.String(5), nullable=False, default='https')  # https or http
    federates = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    is_primary = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    is_onion = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    # Its own instance row (spec 2026-10-19 §3.1): row 1 for the default. Set on insert, below.
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id', name='fk_site_domain_instance_id'), nullable=False)
    # Its instance actor's key pair (plan C3): set on insert for every other domain, below. NULL for the default,
    # whose instance actor signs with Site row 1's. Read on demand by app.federation_urls, never cached.
    public_key = db.Column(db.Text)
    private_key = db.Column(db.Text)
    # Its configuration (DomainConfig): its own row, unless it is the default domain, whose is the row with no domain
    own_config = db.relationship('DomainConfig', uselist=False, cascade='all, delete-orphan', passive_deletes=True)

    def __init__(self, **kwargs):
        # Whether it is the primary decides whether it is the default, which decides which configuration row the other
        # arguments write: set it first
        if 'is_primary' in kwargs:
            self.is_primary = kwargs.pop('is_primary')
        if not self.is_default and 'private_instance' not in kwargs and default_config().private_instance is not False:
            # A new domain is readable without login until it says otherwise, whatever the default domain's private
            # instance says (MT7), as a new domain always was. Where the default domain's is off, it inherits that.
            kwargs['private_instance'] = False
        super().__init__(**kwargs)

    def set_paid_membership(self, paid: bool) -> None:
        """Whether this domain's members pay. Turning it on dates it, once: an account made before then stays free for
        good (PM5, plan M2). Turning it off forgets the date, so turning it on again grandfathers everyone who joined in
        between."""
        if paid and not self.paid_membership:
            self.paid_since = utcnow()
        elif not paid:
            self.paid_since = None
        self.paid_membership = paid

    @property
    def is_default(self) -> bool:
        """Whether this is the default domain, whose configuration is the row with no domain and every other domain's
        blank setting (spec 2026-12-05-default-domain-design.md, DD2): the one Site names, else the primary."""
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
        self.is_onion = domain.endswith('.onion')
        return domain

    @validates('federates')
    def _lock_federates(self, key, federates):
        # Set on a new row (no id) or while loading: free. Once the domain owns accounts or communities the
        # setting is fixed, because local-only content must never have federated and federated content must stay so.
        if self.id is not None and self.federates is not None and federates != self.federates \
                and local_only.domain_has_owners(self.id):
            raise ValueError('A domain with accounts or communities cannot change whether it federates.')
        if federates and self.id is not None and self.is_onion and not self.is_primary:
            raise ValueError(ONION_NEVER_FEDERATES)   # a new row is checked on insert, once every column is set
        return federates


ONION_NEVER_FEDERATES = 'An onion domain never federates: its host is never published to another server.'


def refuse_a_federating_onion(target) -> None:
    """A sister domain on an onion host never federates (Task 5 refuses an onion's signatures by `federates`); one
    added with no choice made is local-only. A site whose own primary domain is an onion is not a sister."""
    if (target.domain or '').endswith('.onion') and not target.is_primary:
        if target.federates is None:
            target.federates = False
        elif target.federates:
            raise ValueError(ONION_NEVER_FEDERATES)


class DomainConfig(db.Model):
    """One domain's configuration: the site is multitenant, each domain a tenant (spec 2026-11-20-multitenant-domain-
    config-design.md, MT1). The one row with no `site_domain_id` is the default domain's: the domain Site names (spec
    2026-12-05-default-domain-design.md, DD2), else the primary domain, whether or not a `site_domain` row names it, as
    local rows with no domain are the primary domain's. Every other row is a sister
    domain's: a NULL (or, in a text column, '') there is the default domain's value (MT3), except in `OWN_COLUMNS`, which
    each domain holds for itself. Read through `app.domain_config`."""
    __tablename__ = 'domain_config'
    __table_args__ = (
        # One row with no domain: the default domain's
        Index('ix_domain_config_default', text('(site_domain_id IS NULL)'), unique=True,
              postgresql_where=text('site_domain_id IS NULL')),
    )
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_domain_config_site_domain_id',
                                                         ondelete='CASCADE'), unique=True)
    # Profile
    name = db.Column(db.String(256))
    description = db.Column(db.String(256))
    taglines = db.Column(db.Text)   # the modern header's taglines, one a line: each page shows one at random
    sidebar = db.Column(db.Text)
    sidebar_html = db.Column(db.Text)
    about = db.Column(db.Text)
    about_html = db.Column(db.Text)
    legal_information = db.Column(db.Text)
    legal_information_html = db.Column(db.Text)
    tos_url = db.Column(db.String(256))
    source_url = db.Column(db.String(256))         # where this server's source is (AGPL §13; app/project_links.py)
    bug_report_url = db.Column(db.String(256))     # where bugs are reported: '' for upstream PieFed's
    get_involved_url = db.Column(db.String(256))   # how to get involved: '' for upstream PieFed's
    join_url = db.Column(db.String(256))           # where the modern interface's Join goes: '' for PieFed's sign-up
    contact_email = db.Column(db.String(255))
    logo = db.Column(db.String(40))
    logo_180 = db.Column(db.String(40))
    logo_152 = db.Column(db.String(40))
    logo_32 = db.Column(db.String(40))
    logo_16 = db.Column(db.String(40))
    logo_192 = db.Column(db.String(40))   # the PWA manifest's icons
    logo_512 = db.Column(db.String(40))
    logo_dark = db.Column(db.String(40))       # what dark mode shows instead of logo, '' for logo itself
    logo_dark_152 = db.Column(db.String(40))   # and instead of logo_152
    # Look
    default_theme = db.Column(db.String(20))
    default_filter = db.Column(db.String(20))
    default_ui = db.Column(db.String(10))      # 'classic' or 'modern': what visitors and undecided members get
    offer_modern_ui = db.Column(db.Boolean)    # members may choose the modern UI (modern UI spec §11)
    show_scores = db.Column(db.String(12))     # 'always' or 'after_vote': scores on modern pages (MU23)
    # whether this domain's "this server" feeds (Local) list every hosted domain's content, not its own alone
    # (app.storefront.local_feed_domains)
    local_feed_all_domains = db.Column(db.Boolean)
    additional_css = db.Column(db.Text)
    additional_js = db.Column(db.Text)
    home_sidebar = db.Column(db.Text)        # the home page sidebar's boxes in order (app/sidebar.py)
    community_sidebar = db.Column(db.Text)   # and the community pages'
    language_id = db.Column(db.Integer)
    show_inoculation_block = db.Column(db.Boolean)
    # Joining
    registration_mode = db.Column(db.String(20))   # Open, RequireApplication, Closed, ReferralCode
    application_question = db.Column(db.Text)
    auto_decline_referrers = db.Column(db.Text)   # decline registration requests from these referrers
    private_instance = db.Column(db.Boolean)
    # Content
    enable_downvotes = db.Column(db.Boolean)
    enable_gif_reply_rep_decrease = db.Column(db.Boolean)
    enable_chan_image_filter = db.Column(db.Boolean)
    enable_this_comment_filter = db.Column(db.Boolean)
    allow_local_image_posts = db.Column(db.Boolean)
    enable_nsfw = db.Column(db.Boolean)
    enable_nsfl = db.Column(db.Boolean)
    community_creation_admin_only = db.Column(db.Boolean)
    reports_email_admins = db.Column(db.Boolean)
    # Each domain's own, never inherited (OWN_COLUMNS): whether and how its members pay (plan S4, S24; MT6). Who may
    # register is `registration_mode` and who may read `private_instance`, which a sister inherits.
    paid_membership = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # members pay
    registration_offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', name='fk_domain_config_registration_offer'))   # paid: what the first fee is for
    # Whether a valid referral code opens signup here when it is not open to the public (spec RC11, RC11a)
    referral_codes = db.Column(db.Boolean)
    lapse_grace_days = db.Column(db.Integer)   # paid: how long access outlasts a member's subscription
    paid_since = db.Column(db.DateTime)   # when it began charging: accounts made before it are grandfathered (plan M2)
    # What were keys of the settings table (`SETTING_COLUMNS`), read and written by get_setting and set_setting
    announcement = db.Column(db.Text)
    announcement_html = db.Column(db.Text)
    registration_approved_email = db.Column(db.Text)
    email_verification = db.Column(db.Boolean)
    captcha_enabled = db.Column(db.Boolean)
    captcha_kind = db.Column(db.String(20))   # 'image' or 'proof' (usability A11)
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

# What the default domain starts with: these were Site's defaults. A sister domain's row starts empty, inheriting all.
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

# What were settings keys and are now each domain's: get_setting and set_setting read and write them here, a NULL
# being the caller's default as a missing key was. logo_192 and logo_512 were the default domain's PWA icons.
SETTING_COLUMNS = (
    'logo_192', 'logo_512', 'announcement', 'announcement_html', 'registration_approved_email', 'email_verification',
    'captcha_enabled', 'captcha_kind', 'choose_topics', 'filter_selection', 'auto_decline_countries',
    'nsfw_country_restriction',
    'referral_generators', 'referral_max_per_code', 'referral_max_per_user', 'meme_comms_low_quality',
    'public_modlog', 'enable_report_em_dash_replies', 'limit_one_em_report_per_user', 'ban_posts',
    'allow_default_user_add_remote_community', 'allow_video_file_uploads', 'allow_audio_file_uploads',
    'max_video_upload_bytes', 'max_audio_upload_bytes', 'max_album_images', 'redirect_policy',
    'enable_instance_chooser', 'elevator_pitch', 'number_of_admins', 'financial_stability', 'daily_backups')
# What each reader took when the settings key was missing: the default domain's value until an admin sets one. The default
# domain's row holds a value for each (MT3), so no reader's default is ever the one that decides.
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

# The columns a sister domain inherits from the default domain when it leaves them NULL (or '')
TENANT_COLUMNS = tuple(name for name in DEFAULT_DOMAIN_VALUES if name not in OWN_COLUMNS)
# The ones Site had, which its instances still read and write as the default domain's
SITE_TENANT_COLUMNS = tuple(name for name in TENANT_COLUMNS if name not in SETTING_COLUMNS)

_DEFAULT_CONFIG = 'default_domain_config'


def chosen_default_id() -> int | None:
    """The site_domain row the admin made the default domain (Site row 1's `default_domain_id`), or None: the primary
    domain is the default. Read from the database, not memoised (app.storefront's DomainInfo carries it for requests)."""
    with db.session.no_autoflush:
        return db.session.scalar(select(Site.default_domain_id).where(Site.id == 1))


def default_config() -> DomainConfig:
    """The default domain's configuration row, made with DEFAULT_DOMAIN_VALUES the first time it is needed. A row made and not
    yet flushed is kept on the session, so that two writes before a flush land on the same row; a stored one is found
    by its id in the session's identity map, so a row deleted since (or rolled back) is never handed out. The session
    keeps the row itself too: the identity map holds its objects weakly, and a row nothing else holds would be
    collected and queried again on every call."""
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
# Who may register and who may read: a sister's own value (None: the default domain's), the default domain's the default row's
for _name in ('registration_mode', 'private_instance'):
    setattr(SiteDomain, _name, _forward(_name, SiteDomain.config))

class CustomTheme(db.Model):
    """A theme a domain's theme holders made by copying another: CSS plus uploaded files (custom themes spec §3.1).
    Theme columns name it `custom:<id>` (app.custom_themes). It counts only on its own domain."""
    __tablename__ = 'custom_theme'
    __table_args__ = (
        Index('ix_custom_theme_domain_name', 'site_domain_id', func.lower(text('name')), unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_custom_theme_site_domain_id',
                                                         ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    base_theme = db.Column(db.String(20), nullable=False)   # the shipped theme whose templates and scripts.js render
    css = db.Column(db.Text, nullable=False, default='', server_default='')
    retired = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # offered in no picker
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_custom_theme_updated_by', ondelete='SET NULL'))
    files = db.relationship('CustomThemeFile', backref='theme', cascade='all, delete-orphan', passive_deletes=True,
                            order_by='CustomThemeFile.filename')
    # Theme code (phase 6, app.theme_code): only holders of `manage theme code` set these.
    script = db.Column(db.Text)   # the theme's scripts.js; None: its base theme's
    # The last render that failed in its code and was rendered again without it (app.theme_code.last_failure)
    code_failed_template = db.Column(db.String(255))
    code_failure = db.Column(db.Text)
    code_failed_at = db.Column(db.DateTime)
    templates = db.relationship('CustomThemeTemplate', backref='theme', cascade='all, delete-orphan',
                                passive_deletes=True, order_by='CustomThemeTemplate.name')


class CustomThemeTemplate(db.Model):
    """A custom theme's override of the app template `name` (theme code spec §3.2), loaded from here by
    app.theme_code's loader."""
    __tablename__ = 'custom_theme_template'
    __table_args__ = (db.UniqueConstraint('custom_theme_id', 'name', name='uq_custom_theme_template_name'),)
    id = db.Column(db.Integer, primary_key=True)
    custom_theme_id = db.Column(db.Integer, db.ForeignKey('custom_theme.id', name='fk_custom_theme_template_theme_id',
                                                          ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    source = db.Column(db.Text, nullable=False, default='')
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class CustomThemeFile(db.Model):
    """An image or font a custom theme's CSS names as `url(files/<filename>)`; stored at `path`."""
    __tablename__ = 'custom_theme_file'
    __table_args__ = (db.UniqueConstraint('custom_theme_id', 'filename', name='uq_custom_theme_file_name'),)
    id = db.Column(db.Integer, primary_key=True)
    custom_theme_id = db.Column(db.Integer, db.ForeignKey('custom_theme.id', name='fk_custom_theme_file_theme_id',
                                                          ondelete='CASCADE'), nullable=False, index=True)
    filename = db.Column(db.String(100), nullable=False)
    path = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(64), nullable=False)
    size = db.Column(db.Integer, nullable=False)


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
    """The instance row a new non-default `domain` takes over, or None when no row is named for it (the domain then
    gets a new one). The row named for it in any case, the exact spelling first, because find_instance_id looks a host
    up by that. Only a sparse row may be taken, such as one find_instance_id made for the host: InstanceInUse for
    row 1 (the primary domain's) or a server whose users, communities or content are stored here."""
    instances = Instance.__table__
    found = connection.execute(select(instances.c.id).where(func.lower(instances.c.domain) == domain.lower())
                               .order_by((instances.c.domain == domain).desc(), instances.c.id).limit(1)).scalar()
    if found is not None and (found == storefront.PRIMARY_INSTANCE_ID or _instance_has_content(connection, found)):
        raise InstanceInUse(f'{domain} is already a server this site federates with')
    return found


@event.listens_for(SiteDomain, 'before_insert')
def _give_the_domain_its_instance(mapper, connection, target):
    """A new domain row gets its instance row in the same transaction, however it is added. The default keeps row 1,
    whatever is on it. Another domain takes the sparse row already named for it, if any (the unique domain index
    allows no second; `instance_row_to_take` refuses one with content), else a new one. Either way it is PieFed's and
    has no inbox: nothing is ever delivered to a domain of our own. An Instance already loaded in the session keeps
    its old inbox until the commit expires it. A non-primary domain also gets its instance actor's key pair, unless
    it was given one."""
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
        return owner.link()   # a sister domain's account is `name@domain`, as everywhere else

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
        result = self.ap_public_url if self.ap_public_url else f"{blocklist_base()}/b/{self.machine_name}"
        return result

    def is_local(self):
        # blocklists are named on the primary domain, as feeds are; a bare prefix test took a lookalike host for it
        return self.ap_id is None or is_local_url(self.profile_id())

    def local_url(self):
        if self.is_local():
            return self.ap_profile_id
        else:
            return f"{current_app.config['SERVER_URL']}/b/{self.ap_id}"

    # instances that have users which are subscribed to this blocklist. (excluding every hosted instance)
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
    name = db.Column(db.String(256), index=True)  # url; unique per hosted domain (ix_feed_domain_lower_name)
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
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_feed_site_domain_id'))  # the hosted domain it belongs to; NULL for remote rows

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
        (`name@domain` when the feed belongs to another hosted domain), and a remote feed's own segment is its handle, so
        a path never names a local namesake."""
        return_value = [storefront.path_name(self.machine_name, self.site_domain_id) if self.ap_id is None
                        else self.ap_id.lower()]
        parent_id = self.parent_feed_id
        while parent_id is not None:
            parent_feed = db.session.get(Feed, parent_id)
            if parent_feed is None:
                break
            return_value.append(parent_feed.machine_name)
            parent_id = parent_feed.parent_feed_id
        return_value = list(reversed(return_value))
        return '/'.join(return_value)

    def creator(self):
        owner = db.session.get(User, self.user_id)
        return owner.link()

    def parent_feed_name(self):
        # D1434, as D1422 in RssFeedItem.delete_dependencies: a top-level feed has
        # `parent_feed_id` NULL, and `db.session.get(Feed, None)` answers
        # "SAWarning: fully NULL primary key identity cannot load any object. This
        # condition may raise an error in a future release." The `if parent_feed`
        # below already treats it as no parent; asking the question at all is what
        # warns, once per render of every top-level feed.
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
        result = self.ap_public_url if self.ap_public_url else \
            f"{storefront.domain_base_url(self.home_domain())}/f/{self.name}"
        return result

    def is_local(self):
        return self.ap_id is None or is_local_url(self.profile_id())

    def local_url(self):
        if self.is_local():
            # a local feed with no stored URL is named on its home domain, as profile_id names it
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

    # instances that have users which are members of this feed. (excluding the current instance)
    def following_instances(self, include_dormant=False) -> List[Instance]:
        # D1365, the same copy-paste as `has_followers_from_domain` below: this
        # filtered `FeedMember.community_id`, which does not exist. Only
        # `Community.following_instances` has callers, so the AttributeError had
        # never been raised.
        instances = Instance.query.join(User, User.instance_id == Instance.id).join(FeedMember,
                                                                                    FeedMember.user_id == User.id)
        instances = instances.filter(FeedMember.feed_id == self.id, FeedMember.is_banned == False)
        if not include_dormant:
            instances = instances.filter(Instance.dormant == False)
        instances = instances.filter(Instance.id.not_in(storefront.hosted_instance_ids()), Instance.gone_forever == False)
        return instances.all()

    def has_followers_from_domain(self, domain: str) -> bool:
        # D1365. This filtered `FeedMember.community_id`, which does not exist --
        # the Community method above was copied with the model swapped and the
        # column left behind, so every call was `AttributeError: type object
        # 'FeedMember' has no attribute 'community_id'`. Nothing called it.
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
        if community is None:  # D626: no community to build the id from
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


class PaymentProvider(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, unique=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    credentials = db.Column(db.Text)   # sealed by app/payments/credentials.py
    settings = db.Column(db.JSON)      # nothing secret


class Offer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(20), nullable=False)   # donation, subscription, link
    title = db.Column(db.String(255), nullable=False)
    offer_group = db.Column(db.String(50), nullable=False)   # a new subscription replaces others in its group (M7)
    provider_price_id = db.Column(db.String(255))
    url = db.Column(db.String(1024))   # a link-out's address (kind 'link'), which is all a link-out has
    amount_minor = db.Column(db.BigInteger)   # NULL only for a plan migrated from the environment, until it is imported
    currency = db.Column(db.String(3))
    interval = db.Column(db.String(10))
    grants_donor = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    donor_days = db.Column(db.Integer)   # how long a one-off payment grants the label; NULL means for good
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime, default=utcnow)


class OfferDomain(db.Model):
    """Which domains an offer is on. No rows means all of them (M2)."""
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='CASCADE'), primary_key=True)


class Payment(db.Model):
    """The ledger (M6): no names, emails or IP addresses. Only app/payments/core.py writes it."""
    __table_args__ = (db.UniqueConstraint('provider_kind', 'provider_reference', name='uq_payment_provider_reference'),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id'), index=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    provider_reference = db.Column(db.String(255), nullable=False)
    amount_minor = db.Column(db.BigInteger, nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    status = db.Column(db.String(20), nullable=False)   # paid, refunded, mismatch
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    settled_at = db.Column(db.DateTime)


class MemberSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id'), index=True)   # NULL: migrated, and in group 'legacy'
    provider_kind = db.Column(db.String(20), nullable=False)
    provider_reference = db.Column(db.String(255), nullable=False, unique=True)
    status = db.Column(db.String(20), nullable=False)   # active, ended
    current_period_end = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow)
    ended_at = db.Column(db.DateTime)
    ends_at = db.Column(db.DateTime)   # cancelled, and paid up until then (plan phase 3, S22)
    reminded_at = db.Column(db.DateTime)   # last told their prepaid period is about to run out: daily, from 10 days before
    # One that renews by itself: the provider's next billing date, so what it is paid through. Prepaid ones keep their end
    # in current_period_end, which the expiry sweep keeps to; this one ends only when the provider says so.
    renews_at = db.Column(db.DateTime)
    # An organizer reward period: when its member was told the next one will not follow (organizer reward D4, OR13)
    renewal_noticed_at = db.Column(db.DateTime)
    reward_stopped_at = db.Column(db.DateTime)   # the organizer reward stopped it renewing at its provider


class BtcDailyRate(db.Model):
    """The price of one bitcoin in a currency, fixed at midnight UTC and held for that day (plan 2026-11-15 B1, B2)."""
    day = db.Column(db.Date, primary_key=True)
    currency = db.Column(db.String(3), primary_key=True)   # lower case, as offers keep it
    rate = db.Column(db.Numeric(24, 8), nullable=False)
    fixed_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class BtcpayInvoice(db.Model):
    """A BTCPay invoice this site made, with what it asked: its settlement is checked against this, not against the
    invoice's metadata (B3, B4)."""
    invoice_id = db.Column(db.String(255), primary_key=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    expected_minor = db.Column(db.BigInteger, nullable=False)   # the price in the site's currency, after any code
    currency = db.Column(db.String(3), nullable=False)
    sats = db.Column(db.BigInteger, nullable=False)
    rate_day = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


# The roles a subscription tier carries (plan 2026-11-16-tier-roles D1): its members hold them while they have access
offer_role = db.Table('offer_role',
                      db.Column('offer_id', db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True),
                      db.Column('role_id', db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'), primary_key=True,
                                index=True))


class PromoCode(db.Model):
    """A code to join or renew with (spec 2026-11-15-paid-membership-design.md D3, plan phase 2 G1): a gift of a free
    period of a tier now; percent and amount off later (phase 3). A member's referral code has a row too (owner_id),
    which carries the gift that joining with it gives (PM7)."""
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(64), nullable=False, unique=True)   # stored lower case and stripped (gifts.normalise)
    kind = db.Column(db.String(10), nullable=False)   # gift, percent, amount
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)   # a gift's tier
    periods = db.Column(db.Integer)   # a gift's length: how many of its tier's billing periods (owner 2026-11-17)
    percent = db.Column(db.Integer)
    amount_minor = db.Column(db.BigInteger)
    max_uses = db.Column(db.Integer)   # NULL: as many as come
    expires_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True)   # a referral code's
    # A referral code's one benefit (plan 2026-11-16 R1): NULL the site's default; 'gift' (offer_id, days), 'discount'
    # (discount_code_id) or 'none' of its own
    benefit = db.Column(db.String(10))
    discount_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='SET NULL'))
    # A gift or discount code an admin made for this member to hand out (owner 2026-11-16): listed on their referral
    # page, but not a referral; it stays a working code if the account goes
    assigned_to = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, default=utcnow)


class PromoCodeUse(db.Model):
    """Each use of a code, which max_uses counts and the admin sees (G1, G7)."""
    __table_args__ = (db.UniqueConstraint('promo_code_id', 'user_id', name='uq_promo_code_use_once'),)

    id = db.Column(db.Integer, primary_key=True)
    promo_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('member_subscription.id', ondelete='SET NULL'))
    used_at = db.Column(db.DateTime, default=utcnow)
    # A discount's use is reserved at checkout (plan phase 3 D4): the offer and the price expected, then the payment
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'))
    expected_minor = db.Column(db.BigInteger)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id', ondelete='SET NULL'))


class PaymentEvent(db.Model):
    """Which provider events have been applied, so a repeated webhook does nothing."""
    __table_args__ = (db.UniqueConstraint('provider_kind', 'event_id', name='uq_payment_event'),)

    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    event_id = db.Column(db.String(255), nullable=False)
    received_at = db.Column(db.DateTime, default=utcnow)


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
    if not isinstance(value, str):   # a stored value of another JSON type filters nothing, rather than raising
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
    """(emoji, url, count, authors) of the reactions in `vote_model` matching `of_target`, most first. A custom
    emoji's image is the reactor's instance's first, then ours (spec 2026-12-10-mastodon-custom-emoji); for a member
    of a hosted domain only, who may pick another server's from search or favourites, then any instance's the admin's
    emoji filter allows (spec 2026-12-10-favourite-emoji). A remote reactor never gets a third server's image. A
    Unicode one has none. Scalar subqueries, so a token several instances share never multiplies the votes."""
    def image_of(instance_id):   # None: any instance's, the lowest id, unfiltered only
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
    """One of a member's favourite custom emoji, shown first in their reaction picker, in `position` order (spec
    2026-12-10-favourite-emoji). At most app.emoji_favourites.FAVOURITE_EMOJI_MAX a member."""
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
        elif self.name == 'check_deliveries':
            return timedelta(hours=1)  # runs every 15 minutes
        elif self.name == 'fix_btc_price':
            return timedelta(hours=2)  # runs hourly
        # D1334. This used to fall off the end and answer None for any name not
        # listed above, and `app/admin/routes.py` does
        # `if diff_last_run > cron_task.get_frequency():`, so the admin dashboard
        # answered `TypeError: '>' not supported between instances of
        # 'datetime.timedelta' and 'NoneType'`. `log_cron_task_to_db` writes its
        # row with `frequency` NULL, so ADDING OR RENAMING A CRON TASK broke the
        # first page an admin opens, with the failure landing nowhere near the
        # change that caused it.
        #
        # A day is the conservative answer: a task whose schedule nobody declared
        # is still watched, and an operator is told late rather than not at all.
        # `tests/test_admin_cron_overdue.py` asserts that every name actually
        # passed to `log_cron_task_to_db` is listed above, so a rename fails a
        # test rather than quietly falling back to this.
        return timedelta(days=1)


class RevokedToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    jti = db.Column(db.String(36), unique=True, index=True)  # JWT ID
    revoked_at = db.Column(db.DateTime, default=utcnow)


# A domain's PeerTube local client (app.peertube.auth): the only app that may use the password grant (ruling P1)
PEERTUBE_LOCAL_CLIENT_PREFIX = 'peertube-local-'


class OAuthApp(db.Model):
    """A client app registered with POST /api/v1/apps (plan W0.2), a domain's PeerTube local client, or one named by
    a Client ID Metadata Document (app.oauth_server.cimd), whose client_id is that document's https URL and which has
    no secret. A registered app's secret is shown once and kept as a SHA-256 digest; its redirect URIs are matched
    exactly."""
    __tablename__ = 'oauth_app'
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.String(2000), unique=True, nullable=False)
    client_secret_hash = db.Column(db.String(64), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    website = db.Column(db.String(1024))
    redirect_uris = db.Column(db.Text, nullable=False)   # one per line
    scope = db.Column(db.String(1024), nullable=False, default='read')
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    metadata_until = db.Column(db.DateTime)   # a metadata-document client's: when its document is fetched again

    @property
    def from_metadata_document(self) -> bool:
        """Named by a Client ID Metadata Document: a registered client_id never contains '://'."""
        return self.client_id.startswith('https://')

    def redirect_uri_list(self) -> list[str]:
        return [uri for uri in self.redirect_uris.split('\n') if uri]

    def check_client_secret(self, client_secret: str) -> bool:
        if not client_secret:
            return False
        return secrets.compare_digest(sha256(client_secret.encode()).hexdigest(), self.client_secret_hash)

    # What Authlib's authorization server asks of a client (authlib.oauth2.rfc6749.ClientMixin)
    def get_client_id(self) -> str:
        return self.client_id

    def get_default_redirect_uri(self) -> str | None:
        uris = self.redirect_uri_list()
        return uris[0] if len(uris) == 1 else None

    def get_allowed_scope(self, scope: str | None) -> str | None:
        """The scopes asked for (`read` when none are), or None when this app did not register one of them."""
        names = (scope or '').split() or ['read']
        return ' '.join(names) if all(covers(self.scope, name) for name in names) else None

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        return redirect_uri in self.redirect_uri_list()

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        if self.from_metadata_document:   # no secret to send: one that sends one is refused (CIMD draft §5)
            return method == 'none'
        return method in ('client_secret_basic', 'client_secret_post', 'none')

    def check_response_type(self, response_type: str) -> bool:
        return response_type == 'code'

    def check_grant_type(self, grant_type: str) -> bool:
        if grant_type == 'password':   # the password grant also checks it is this domain's (app.oauth_server.server)
            return self.client_id.startswith(PEERTUBE_LOCAL_CLIENT_PREFIX)
        if self.from_metadata_document:   # a public client's one grant here (spec 2026-12-18-c2s-api-design §8.6)
            return grant_type == 'authorization_code'
        return grant_type in ('authorization_code', 'refresh_token', 'client_credentials')


class PushSubscription(db.Model):
    """An app's Web Push subscription (owner ruling 2026-11-09; app.mastodon.push), one per token and gone with it:
    where the push service waits (`endpoint`), the keys to encrypt for (`p256dh`, `auth`), which notifications it wants
    (`alerts`, Mastodon's names) and from whom (`policy`: all, followed, follower or none). Clearnet only: none is made
    on an onion, and a token bound to an onion is never sent to."""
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
    """A caption track of a video or an episode (modern UI P3; app/media_captions.py): cleaned WebVTT, never the upload
    as it came. `source` is 'uploaded'; machine-made captions would be 'generated' (Q12)."""
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True, nullable=False)
    language = db.Column(db.String(16), nullable=False)
    label = db.Column(db.String(64), nullable=False)
    source = db.Column(db.String(16), nullable=False, default='uploaded', server_default='uploaded')
    vtt = db.Column(db.Text, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class VideoUpload(db.Model):
    """A video uploaded in parts through PeerTube's resumable upload (W2.3, spec 2026-11-10-peertube-upload-design §3):
    who sends it, to which community, its declared size and type, the bytes held so far in `path` (a file named by 160
    random bits, never shown), and its post once made. The post is made when the details come (`details`, or those the
    start carried), so its visibility is fixed when it is made. Kept 24 hours past its last part while unfinished
    (ruling U2)."""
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
    details = db.Column(db.JSON)   # what the start carried beyond the file, to make the post with at its last byte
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
    domain = db.Column(db.String(255), nullable=False)   # the storefront it was given on: exchanged only there
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def get_redirect_uri(self) -> str:
        return self.redirect_uri

    def get_scope(self) -> str:
        return self.scope


class OAuthToken(db.Model):
    """An access token, with its refresh token when it has one, kept as SHA-256 digests. It never expires; it ends
    when revoked (ruling M6). An app's own token (client credentials) has no user. It works only on the domain it was
    issued on (owner ruling 2026-11-08)."""
    __tablename__ = 'oauth_token'
    id = db.Column(db.Integer, primary_key=True)
    app_id = db.Column(db.Integer, db.ForeignKey('oauth_app.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), index=True)
    access_token_hash = db.Column(db.String(64), unique=True, nullable=False)
    refresh_token_hash = db.Column(db.String(64), unique=True)
    scope = db.Column(db.String(1024), nullable=False)
    domain = db.Column(db.String(255), nullable=False)   # the storefront it was issued on
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime)
    revoked_at = db.Column(db.DateTime)

    app = db.relationship('OAuthApp', lazy='joined')

    # What Authlib asks of a token (authlib.oauth2.rfc6749.TokenMixin)
    def check_client(self, client) -> bool:
        return client is not None and client.id == self.app_id

    def get_scope(self) -> str:
        return self.scope

    def get_expires_in(self) -> int:
        return 0   # never expires (ruling M6)

    def is_expired(self) -> bool:
        return False

    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def get_user(self):
        return db.session.get(User, self.user_id) if self.user_id else None

    def get_client(self):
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
        # D1422. `db.session.get(Post, None)` is a real state here -- the RSS importer
        # records an item with `post_id=None` when it decides not to create a post
        # (app/cli.py) -- and SQLAlchemy answers it with
        # "SAWarning: fully NULL primary key identity cannot load any object. This
        # condition may raise an error in a future release." The `if post:` below already
        # treats it as nothing to delete; asking the question at all is what warns.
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


class DiscoveryEntry(db.Model):
    """An actor an opt-in directory lists (interop D24): a PeerTube channel, a Castopod podcast, or a
    Mastodon/Pixelfed person. Third-party data, stored as plain text and escaped on render; nothing is
    fetched from `actor_url` or `avatar_url` until someone follows or joins. Built daily by
    `flask refresh_discovery` (app/discovery/refresh.py), which upserts on `actor_url`.
    """
    __tablename__ = 'discovery_entry'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False, index=True)         # 'community' or 'person'
    platform = db.Column(db.String(20), nullable=False)                 # 'peertube', 'castopod', 'mastodon', 'pixelfed'
    actor_url = db.Column(db.String(1024), nullable=False, unique=True, index=True)
    name = db.Column(db.String(256), nullable=False)
    host = db.Column(db.String(255), nullable=False, index=True)
    avatar_url = db.Column(db.String(1024))
    followers = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    nsfw = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    source = db.Column(db.String(50), nullable=False)
    first_seen = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_seen = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    unresolved_at = db.Column(db.DateTime, nullable=True)   # sync_discovery found no community here: retried after UNRESOLVED_RETRY


class DiscoverySync(db.Model):
    """A community this instance keeps synced on its own (interop D24 proactive sync): followed by the instance
    actor (/actor) and polled daily. Built by app/discovery/sync.py's reconcile; the community and its posts
    outlive the row."""
    __tablename__ = 'discovery_sync'
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'), primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey('discovery_entry.id', ondelete='SET NULL'), nullable=True)
    follow_target = db.Column(db.String(1024), nullable=False)   # the actor the Follow goes to, case kept
    follow_uuid = db.Column(db.String(36), nullable=True, index=True)
    follow_state = db.Column(db.String(10), nullable=False, default='none', server_default='none')
    followed_at = db.Column(db.DateTime, nullable=True)
    last_polled_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class DiscoveryPersonSync(db.Model):
    """A Pixelfed account this instance keeps seeded into microblogs (spec 2026-10-29): followed by the instance actor
    (/actor) and its Atom feed polled daily. discovery_sync's twin for a person, whose key is a community. Built by
    app/discovery/people.py's reconcile; the account and its posts outlive the row."""
    __tablename__ = 'discovery_person_sync'
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey('discovery_entry.id', ondelete='SET NULL'), nullable=True)
    follow_target = db.Column(db.String(1024), nullable=False)   # the actor the Follow goes to, case kept
    follow_uuid = db.Column(db.String(36), nullable=True, index=True)
    follow_state = db.Column(db.String(10), nullable=False, default='none', server_default='none')
    followed_at = db.Column(db.DateTime, nullable=True)
    last_polled_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class DiscoveryExclusion(db.Model):
    """An actor URL (lower-cased) the proactive sync must never follow again, because an admin deleted the community
    it resolved to (interop D24). Written by app/discovery/sync.py's forget_synced_community."""
    __tablename__ = 'discovery_exclusion'
    actor_url = db.Column(db.String(1024), primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Relay(db.Model):
    """An ActivityPub relay the instance actor subscribes to (spec 2026-10-08-activitypub-relays)."""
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


class ErrorCount(db.Model):
    """How many times an error of one kind was logged on one day by one unit (app/error_counts.py). The kind is a
    class and a source line, never a message; the rows are pruned after 21 days."""
    __tablename__ = 'error_count'
    day = db.Column(db.Date, primary_key=True)
    unit = db.Column(db.String(32), primary_key=True)
    kind = db.Column(db.String(256), primary_key=True)
    level = db.Column(db.String(8), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)


class DeliveryCount(db.Model):
    """How many outbound deliveries to one host got one status in one hour (app/delivery_health.py). The status is the
    peer's HTTP status code, or 'timeout' or 'error'; last_error is the last non-success answer, cut short. Pruned
    after 21 days."""
    __tablename__ = 'delivery_count'
    hour = db.Column(db.DateTime, primary_key=True)
    host = db.Column(db.String(256), primary_key=True)
    status = db.Column(db.String(16), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.String(256))


class DeliveryAlert(db.Model):
    """One episode of peers refusing our deliveries (app/delivery_health.py): its scope ('software:lemmy' or
    'host:example.social'), when it was raised and when it ended (NULL while open), and what was seen."""
    __tablename__ = 'delivery_alert'
    id = db.Column(db.Integer, primary_key=True)
    scope = db.Column(db.String(300), nullable=False, index=True)
    opened_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    closed_at = db.Column(db.DateTime)
    detail = db.Column(db.Text)


class SocialConnection(db.Model):
    """A member's account on another service that their posts are published to (connected accounts, spec
    2026-11-13). The tokens are sealed under CONNECTIONS_SECRETS_KEY (app.connections.tokens), never stored plain."""
    __tablename__ = 'social_connection'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    service = db.Column(db.String(20), nullable=False)          # app.connections.SERVICES key
    variant = db.Column(db.String(20))                          # Instagram: facebook_login | instagram_login (C6)
    remote_id = db.Column(db.String(255), nullable=False)       # DID, Page id, IG user id, channel id
    remote_name = db.Column(db.String(255), nullable=False, default='')   # handle, Page or channel name, for display
    sealed_tokens = db.Column(db.Text, nullable=False)
    default_on = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
    state = db.Column(db.String(10), nullable=False, default='ok', server_default='ok')   # ok | reauth
    reauth_at = db.Column(db.DateTime)   # since when it is `reauth`: a service may allow its data only so long after
    last_error = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # which app issued its tokens (spec 18, C10, C11): the domain whose own app it was (NULL: the instance's), and
    # that app's client id, so a different app later means the member connects again
    app_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='SET NULL'))
    app_client_id = db.Column(db.String(255))
    # Bluesky (ATProto spec 2026-11-23 §5): variant is hosted | oauth; the member's one identity on the network (the
    # account their likes, replies and follows go out as); whether posts written outside PieFed come in as theirs;
    # and a hosted account's place: active | waiting | deactivated | moved (NULL for every other connection)
    is_identity = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    import_own = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    slot_state = db.Column(db.String(12))
    slot_pinned = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # an admin's grant: kept whatever the policy

    user = db.relationship('User', backref=db.backref('social_connections', passive_deletes=True))

    __table_args__ = (db.UniqueConstraint('user_id', 'service', 'remote_id', name='uq_social_connection_account'),
                      db.Index('uq_social_connection_identity', 'user_id', unique=True,
                               postgresql_where=db.text('is_identity')),)


class SocialCrosspost(db.Model):
    """One post's copy on one connected account, from the member's choice on the post form to its deletion there."""
    __tablename__ = 'social_crosspost'
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey('social_connection.id', ondelete='SET NULL'), index=True)
    service = db.Column(db.String(20), nullable=False)
    variant = db.Column(db.String(20))       # the connection's, when sent: which API can delete it (C6)
    # waiting (chosen, post not published) | queued | sent | failed | deleted | skipped | manual (delete by hand)
    # | unconfirmed (its publishing call got no answer: it may be there, spec 19.2)
    state = db.Column(db.String(20), nullable=False, default='waiting', index=True)
    remote_id = db.Column(db.String(512))
    remote_url = db.Column(db.String(1024))
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    next_attempt_at = db.Column(db.DateTime, index=True)
    last_error = db.Column(db.String(255))
    sent_at = db.Column(db.DateTime)
    edited_at = db.Column(db.DateTime)
    progress = db.Column(db.JSON)            # what attempts at sending it have done so far (Progress, spec 19.2)

    post = db.relationship('Post', backref=db.backref('social_crossposts', passive_deletes=True))
    connection = db.relationship('SocialConnection', backref=db.backref('crossposts', passive_deletes=True))

    __table_args__ = (db.UniqueConstraint('post_id', 'connection_id', name='uq_social_crosspost_post_connection'),)


class AtprotoRecord(db.Model):
    """An ATProto record that is not a post's copy (ATProto spec §5), either way: a reply, like, repost, follow or
    block a member's identity made (out), or a post or reply that came in. A write whose row exists is not sent
    again, and a record that comes in under a URI of ours is our own echo."""
    __tablename__ = 'atproto_record'
    id = db.Column(db.Integer, primary_key=True)
    uri = db.Column(db.String(512), nullable=False, unique=True)    # at://<did>/<collection>/<rkey>
    cid = db.Column(db.String(128))
    did = db.Column(db.String(255), nullable=False, index=True)
    collection = db.Column(db.String(64), nullable=False)
    rkey = db.Column(db.String(64), nullable=False)
    direction = db.Column(db.String(3), nullable=False)             # out | in
    connection_id = db.Column(db.Integer, db.ForeignKey('social_connection.id', ondelete='CASCADE'), index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('post.id', ondelete='CASCADE'), index=True)
    post_reply_id = db.Column(db.Integer, db.ForeignKey('post_reply.id', ondelete='CASCADE'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), index=True)   # followed, blocked
    vote_kind = db.Column(db.String(10))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class AtprotoCursor(db.Model):
    """Where the Jetstream consumer is in the stream (ATProto spec §5, §7): one row, its `seq`."""
    __tablename__ = 'atproto_cursor'
    id = db.Column(db.Integer, primary_key=True)
    seq = db.Column(db.BigInteger, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class ConnectionApp(db.Model):
    """A domain's own developer app for connected accounts (spec 18, C8): a Meta app, an Instagram app, a Google
    client or a Bluesky key, used by the domain's members instead of the instance's. The client id is public; the
    secret (or the Bluesky key) is sealed under CONNECTIONS_SECRETS_KEY."""
    __tablename__ = 'connection_app'
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='CASCADE'), nullable=False,
                               index=True)
    kind = db.Column(db.String(20), nullable=False)   # app.connections.apps.KINDS
    client_id = db.Column(db.String(255), nullable=False)
    sealed_secret = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (db.UniqueConstraint('site_domain_id', 'kind', name='uq_connection_app_domain_kind'),)


class EmailTemplate(db.Model):
    """An admin's text for a built-in email (spec 2026-11-24-admin-messaging D3): its subject and Markdown body, with
    the catalogue's placeholders. No row means the bundled templates."""
    __tablename__ = 'email_template'
    key = db.Column(db.String(50), primary_key=True)   # app.messaging.catalog
    subject = db.Column(db.String(255), nullable=False)
    body = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))


class AdminMessage(db.Model):
    """A message an admin writes to members (spec 2026-11-24-admin-messaging D10-D17)."""
    __tablename__ = 'admin_message'
    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(255), nullable=False)
    body = db.Column(db.Text, nullable=False)   # Markdown, with {name}, {site_name}, {site_url}
    audience = db.Column(db.String(10), nullable=False, default='all')   # all, filtered, picked (D12)
    domain_ids = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))   # filtered: home domain is one of these
    role_ids = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))   # filtered: holds one of these roles
    subscription = db.Column(db.String(10))   # filtered: None, 'any', 'none' or 'offers'
    offer_ids = db.Column(MutableList.as_mutable(ARRAY(db.Integer)))   # subscription 'offers': holds one of these
    service_notice = db.Column(db.Boolean, nullable=False, default=False)   # reaches opted-out members (MS4)
    # The domain every copy is sent from, its name and links (MS6, D24); None: each reader's home domain
    from_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='SET NULL'))
    status = db.Column(db.String(10), nullable=False, default='draft')   # draft, scheduled, sending, sent (D11)
    scheduled_for = db.Column(db.DateTime, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    heartbeat_at = db.Column(db.DateTime)   # last sign of life of the task sending it (D17)
    sent_at = db.Column(db.DateTime)
    sent_count = db.Column(db.Integer, nullable=False, default=0)
    failed_count = db.Column(db.Integer, nullable=False, default=0)


class AdminMessagePick(db.Model):
    """An account an admin message with audience 'picked' goes to (D12)."""
    __tablename__ = 'admin_message_pick'
    message_id = db.Column(db.Integer, db.ForeignKey('admin_message.id', ondelete='CASCADE'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)


class AdminMessageDelivery(db.Model):
    """One recipient of an admin message, claimed before the mail is handed over, so nobody gets it twice (D16)."""
    __tablename__ = 'admin_message_delivery'
    message_id = db.Column(db.Integer, db.ForeignKey('admin_message.id', ondelete='CASCADE'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True)
    claimed_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    sent_at = db.Column(db.DateTime)
    error = db.Column(db.String(255))
