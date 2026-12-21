from __future__ import annotations

import base64
import bisect
import copy
import gzip
import hashlib
from html import escape as html_escape
import io
import logging
import mimetypes
import math
import random
import time
import unicodedata
import urllib
import warnings
import zlib
from collections import defaultdict, OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, date, timezone
from encodings.idna import nameprep
from functools import wraps, lru_cache
from json import JSONDecodeError
from time import sleep
from typing import List, Tuple, Optional
from urllib.parse import urlparse, parse_qs, quote, urlencode
from zoneinfo import available_timezones
import socket
import os
import ipaddress

import pendulum
import flask
import httpx
import jwt
from jwt.exceptions import InvalidTokenError
import markdown2
import redis
from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning, NavigableString
from babel.numbers import format_compact_decimal
import meteorjson as orjson

from app.markdown_extras import apply_enhanced_image_attributes
from app.translation import LibreTranslateAPI

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

from furl import furl
from flask import current_app, json, redirect, url_for, request, make_response, Response, g, flash, abort
from flask_babel import _, force_locale, lazy_gettext as _l
from flask_login import current_user, logout_user
from flask_wtf.csrf import validate_csrf
from sqlalchemy import text, or_, and_, desc, asc, event, select, func, update, inspect, not_
from sqlalchemy.orm import Session, object_session
from wtforms.fields import SelectMultipleField, StringField
from wtforms.widgets import ListWidget, CheckboxInput, TextInput
from wtforms.validators import ValidationError
from markupsafe import Markup, escape as markup_escape
import boto3
from app import plugins
from app.extensions import db, cache, httpx_client, celery, get_ip_address, shaped_memo_name
from app.bearer import bearer_credentials
from app.anoobis import CHALLENGE as ANOOBIS_CHALLENGE, TARPIT as ANOOBIS_TARPIT, decision as anoobis_decision, \
    tarpit_url as anoobis_tarpit_url
from app.onion import is_onion_request, stamp_activity
from app.onion_store import onion_store_needed, onion_store_optional, request_redis
from app.pinned_http import fetch_deadline, is_refused_address
from app.rsa_keys import RsaKeys
from app.feed_domains import feeds_on_domain_clause
from app.local_only import hidden_here, hidden_here_clause, hidden_here_sql, shown_here, without_local_only_actors
from app import plain_names   # its names are read at call time: it imports this module too
from app.visibility import OPEN_VISIBILITIES, listable_sql, visible_to_sql
from app.constants import *
import re
from PIL import Image, ImageOps, ImageCms, ImageDraw, ImageFont
from py_svg_hush import filter_svg

from captcha.audio import AudioCaptcha
from captcha.image import ImageCaptcha

from app.complimentary import grant_to_new_account
from app.email_address import normalised_ip
from app.preview_cookies import ENVIRON as PREVIEW_ENVIRON   # no imports of its own: safe at the top
from app.models import SETTING_COLUMNS, emoji_filter_patterns, CronJobLog, Settings, default_config, Domain, Instance, BannedInstances, User, Community, DomainBlock, IpBan, IP_BAN_FROM_BAN, user_email_refused, \
    Site, Post, utcnow, Filter, CommunityMember, InstanceBlock, CommunityBan, Topic, UserBlock, Language, \
    File, ModLog, CommunityBlock, Feed, FeedMember, CommunityFlair, CommunityJoinRequest, Notification, UserNote, \
    PostReply, PostReplyBookmark, AllowedInstances, InstanceBan, Tag, Emoji, UserExtraField, ArchivedPostReply, \
    RevokedToken, CommunityFavorite, UserFollower, CommunityFlairBlock, s3_key_from_url, Role, RolePermission, \
    ServerViewMember, federation_base, served_path, Blocklist
from app.local_names import local_named
from app.storefront import ON_DOMAIN_PARAM, URL_STRIPPED_BY_BROWSERS, DomainInfo, current_storefront, primary_domain, default_domain, canonicalise_links, canonicalise_text, domain_base_url, \
    act_in_this_request, acting_as_primary, acting_domain, domain_authority, \
    boosted_order_by, boosted_top_sql, domain_by_id, hosted_instance_ids, is_hosted_uri, is_local_host, is_local_link, on_domain, storefront_host, storefront_html, storefront_url
from app.branding import branding_for
from app import theme_code
from app import ui
import app.domain_config as domain_config
from app.custom_themes import THEME_PREVIEW, custom_identifier, custom_theme_here, custom_theme_id, custom_themes_for, \
    is_shipped, manages_themes, theme_counts, theme_version
from collections import Counter
from flask import has_request_context
import app.extensions as app_pkg
from app import permissions

logger = logging.getLogger(__name__)

# Flask's render_template function, with support for themes added
def render_template(template_name: str, skip_protocol_replacement: bool = False, **context) -> Response:
    # R219: on a private instance a page's RSS link carries the member's token, which is what opens the feed
    if isinstance(context.get('rss_feed'), str) and login_required_here() and current_user.is_authenticated:
        context['rss_feed'] += f"?token={ensure_rss_token(current_user)}"
    def render():
        if ui.is_modern():   # the modern UI (modern UI spec §3.2): its own template, else the classic one in its shell
            return ui.render_modern(template_name, context)
        override = theme_code.override_for(template_name)   # a custom theme's own template first (phase 6)
        if override is not None:
            return flask.render_template(override, **context)
        theme = template_theme()
        if theme != '' and os.path.exists(f'app/templates/themes/{theme}/{template_name}'):
            return flask.render_template(f'themes/{theme}/{template_name}', **context)
        return flask.render_template(template_name, **context)
    content = theme_code.render_with_fallback(render, template_name)

    if not skip_protocol_replacement and current_app.config['HTTP_PROTOCOL'] == 'mixed':  # mixed mode is for instances like retro.piefed.com which has a web ui that uses http while federation happens over https
        server_name = storefront_host()
        content = content.replace(f"https://{server_name}", f"http://{server_name}")

    # Browser caching using ETags and Cache-Control
    resp = make_response(content)
    if current_user.is_anonymous:
        if 'etag' in context:
            resp.headers.add_header('ETag', quoted_etag(context['etag']))
        resp.headers.add_header('Cache-Control', 'no-cache, must-revalidate')

    # Early Hints-compatible Link headers (for Cloudflare or supporting proxies)
    resp.headers['Link'] = (
        '</bootstrap/static/css/bootstrap.min.css>; rel=preload; as=style, '
        '</bootstrap/static/umd/popper.min.js>; rel=preload; as=script, '
        '</bootstrap/static/js/bootstrap.min.js>; rel=preload; as=script, '
        '</static/js/htmx.min.js>; rel=preload; as=script, '
        '</static/fonts/feather/feather.woff>; rel=preload; as=font; crossorigin'
    )

    return resp


_AP_ALTERNATE_FORBIDDEN = re.compile(r'[\s\x00-\x1f\x7f<>"\',;\\`]')


def ap_alternate_url(actor) -> str | None:
    """The ActivityPub id an HTML page about `actor` (a User, Community or Feed) advertises as its alternate (C1
    item 1). A local actor's is public_url(), the id its actor document serves. A remote actor's is its own id,
    ap_profile_id -- not ap_public_url, which a peer may point at its HTML page (Mastodon's /@name).
    A remote server chose that id and it goes into a Link header, so it is returned only when it is a clean
    http(s) URL with a host and none of the characters that could add Link values or parameters; else None."""
    return clean_ap_url(actor.public_url() if actor.is_local() else actor.ap_profile_id)


def clean_ap_url(url: str | None) -> str | None:
    """`url` if it is a clean http(s) URL with a host, else None (see ap_alternate_url)."""
    if not url or not url.isascii() or _AP_ALTERNATE_FORBIDDEN.search(url):
        return None
    parts = urlparse(url)
    return url if parts.scheme in ('http', 'https') and parts.netloc else None


def mark_site_active():
    # Record that new content has arrived, so ETags based on site_last_active() change.
    app_pkg.redis_client.set('site_last_active', str(int(time.time() * 1000)))


def site_last_active() -> str:
    # timestamp of when the most recent post or comment arrived, for use in ETags.
    # Read only: a page view (an onion one too, which writes nothing to the main redis) never sets it. Until the first
    # new content marks it, every ETag carries the same '0', which is as stable as a stamp would be.
    return app_pkg.redis_client.get('site_last_active') or '0'


# The characters an entity-tag may hold unescaped (RFC 9110 section 8.8.3: etagc is %x21 / %x23-7E / obs-text) that
# quote() would otherwise escape; space, DQUOTE, backslash, controls and '%' itself are percent-encoded instead.
_ETAGC_SAFE = "!#$&'()*+,-./:;<=>?@[]^_`{|}~"


def etag_opaque(value) -> str:
    """The opaque part of the entity-tag for `value` (a view's state string): only etagc characters, the rest
    percent-encoded, so a sort or a host taken from the request can never break the header."""
    return quote(str(value), safe=_ETAGC_SAFE)


def quoted_etag(value) -> str:
    """The ETag header value for `value`: a strong entity-tag, quoted as RFC 9110 section 8.8.3 requires."""
    return f'"{etag_opaque(value)}"'


def request_etag_matches(etag) -> bool:
    """Whether the request's If-None-Match matches the current state `etag` (unquoted, as views build it), by RFC
    9110 section 13.1.2: the field is a list, compared weakly (`W/"x"` matches `"x"`, as a proxy that compresses
    weakens it), and `*` matches any current representation. An unquoted validator, as this app sent before it
    quoted them, still matches its own value."""
    if 'If-None-Match' not in request.headers:
        return False
    return request.if_none_match.contains_weak(etag_opaque(etag))


def return_304(etag, content_type=None):
    """A 304 for the current state `etag`: anonymous visitors get its ETag, quoted, whatever list or `*` they sent."""
    resp = make_response('', 304)
    resp.headers.add_header('Cache-Control', 'no-cache, must-revalidate')
    if current_user.is_anonymous:
        resp.headers.add_header('ETag', quoted_etag(etag))
        resp.headers.add_header('Vary', 'Accept, Accept-Language')
    else:
        resp.headers.add_header('Vary', 'Accept, Cookie, Accept-Language')
    if content_type:
        resp.headers.set('Content-Type', content_type)
    return resp


# Jinja: when a file was modified. Useful for cache-busting
def getmtime(filename):
    if os.path.exists('app/static/' + filename):
        return os.path.getmtime('app/static/' + filename)


# The cap every outbound GET reads under unless its caller passes a bigger one: at most FETCH_MAX_BYTES of decoded
# body, all of it within FETCH_MAX_SECONDS. A peer answering with an endless, huge or trickled body would otherwise
# pin the worker and its memory.
FETCH_MAX_BYTES = 1024 * 1024
FETCH_MAX_SECONDS = 15
# The status an ActivityPub GET of a URL on one of our own domains answers without a request (plan C4): 421
# Misdirected Request. The object is ours already, so it is never fetched over HTTP. No caller treats 421 as
# anything but a failed fetch: not 200 (found), 401/403 (sign and ask again), 404/410 (deleted), 429/5xx (retry).
HOSTED_FETCH_STATUS = 421
# The bigger caps, for the callers whose bodies are legitimately bigger.
PAGE_MAX_BYTES = 5 * 1024 * 1024                # an HTML page; one page of a remote directory or community list
MEDIA_MAX_BYTES = 10 * 1024 * 1024              # an image (R207's upload cap), an RSS feed, an archived post
MEDIA_MAX_SECONDS = 30
# A peer's image our resizer copies: it keeps only the resized copies, and REMOTE_THUMBNAIL_PIXEL_CAP, checked at the
# header, bounds the decoding. A 16 MP screenshot as PNG is often over MEDIA_MAX_BYTES, and an image we cannot copy
# is one a feed would load from the peer at full size (usability L1).
REMOTE_IMAGE_MAX_BYTES = 40 * 1024 * 1024
# A list of domains: a Lemmy /api/v3/federated_instances (768 KB on lemmy.world), the disposable-email domains.txt
# (1.5 MB).
DOMAIN_LIST_MAX_BYTES = 8 * 1024 * 1024
DOMAIN_LIST_MAX_SECONDS = 30
LEMMYVERSE_MAX_BYTES = 32 * 1024 * 1024         # data.lemmyverse.net's community.full.json (4.8 MB)
LEMMYVERSE_MAX_SECONDS = 120

# The headers that describe the body as it came over the wire. _capped_get's Response holds the decoded bytes, so
# with these kept httpx would decode them a second time (or check a stale length).
_WIRE_HEADERS = ('content-encoding', 'content-length', 'transfer-encoding')


class ResponseTooLarge(httpx.HTTPError):
    """A response body over the byte cap, or too slow: still arriving when the wall-clock deadline passed.
    _capped_get raises it instead of reading on; get_request never retries it."""


class UnreadableEncoding(ResponseTooLarge):
    """A body in a Content-Encoding _capped_get will not decode within the cap: anything but gzip or deflate, or
    stacked encodings. Refused, like a body over the cap, and likewise never retried."""


# The most one decompression step may output. _capped_get inflates a compressed body in steps of at most this much
# and never past the bytes left in the cap, so a bomb is refused having inflated at most the cap plus one step.
_DECODE_STEP = 64 * 1024


class _Inflater:
    """A zlib decompressor for a gzip or deflate body. HTTP's deflate is zlib-wrapped (RFC 9110 section 8.4.1.2),
    but some servers send raw deflate, and the first bytes cannot always say which (one byte cannot; a raw stored
    block can begin like a zlib header). So deflate is read as zlib-wrapped first and, on a zlib.error before any
    output, read again as raw deflate from the bytes buffered so far -- what httpx's DeflateDecoder does. Until
    there is output no step leaves an unconsumed_tail, so each byte is buffered once."""

    def __init__(self, encoding: str):
        gzipped = encoding in ('gzip', 'x-gzip')
        self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if gzipped else zlib.MAX_WBITS)
        self._seen = None if gzipped else bytearray()   # input so far, while the raw fallback is still open

    def decompress(self, data: bytes, max_length: int) -> bytes:
        if self._seen is None:
            return self._decoder.decompress(data, max_length)
        self._seen.extend(data)
        try:
            output = self._decoder.decompress(data, max_length)
        except zlib.error:
            self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
            seen, self._seen = bytes(self._seen), None
            return self._decoder.decompress(seen, max_length)
        if output:
            self._seen = None
        return output

    def flush(self) -> bytes:
        return self._decoder.flush()

    @property
    def unconsumed_tail(self) -> bytes:
        return self._decoder.unconsumed_tail

    @property
    def unused_data(self) -> bytes:
        return self._decoder.unused_data

    @property
    def eof(self) -> bool:
        return self._decoder.eof


class RequestNotSendable(httpx.HTTPError):
    """httpx refused the request itself (InvalidURL, ValueError, StreamError -- none an httpx.HTTPError), normalised
    so callers need only one handler. Retrying the same request cannot help, so get_request does not."""


def _read_capped_body(response: httpx.Response, uri, max_bytes: int, deadline: float, max_seconds: float) -> bytes:
    """The decoded body of a streamed `response`, read under _capped_request's caps: at most max_bytes raw and
    decoded, only gzip, deflate or identity, nothing after the end of a compressed stream, done by `deadline`
    (time.monotonic()). Raises ResponseTooLarge (UnreadableEncoding) or httpx.DecodingError otherwise."""
    encoding = response.headers.get('Content-Encoding', '').strip().lower()
    if encoding not in ('', 'identity', 'gzip', 'x-gzip', 'deflate'):
        raise UnreadableEncoding(f'{uri} sent a body in Content-Encoding {encoding!r}')
    declared = response.headers.get('Content-Length', '')
    if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:   # '\u00b2'.isdigit() too
        raise ResponseTooLarge(f'{uri} declares a body of {declared} bytes, over the cap of {max_bytes}')
    compressed = encoding not in ('', 'identity')
    decoder = None
    body = bytearray()
    wire_bytes = 0
    for chunk in response.iter_raw():
        # The raw bytes count too: a compressed body can carry data that inflates to nothing (empty
        # deflate blocks), and compressed input as large as the decoded cap is never one we want.
        wire_bytes += len(chunk)
        if wire_bytes > max_bytes:
            raise ResponseTooLarge(f'{uri} sent a body over the cap of {max_bytes} bytes')
        if not compressed:
            body.extend(chunk)
        else:
            if decoder is None:
                decoder = _Inflater(encoding)
            elif decoder.eof:
                raise ResponseTooLarge(f'{uri} sent data after the end of its {encoding} stream')
            data = chunk
            while data and not decoder.eof:   # what one step leaves unread is fed back in
                try:
                    body.extend(decoder.decompress(data, min(_DECODE_STEP, max_bytes - len(body) + 1)))
                except zlib.error as error:
                    raise httpx.DecodingError(f'{uri} sent a corrupt {encoding} body: {error}',
                                              request=response.request) from None
                if len(body) > max_bytes:
                    break
                data = decoder.unconsumed_tail
            if decoder.unused_data:   # zlib holds what follows the end of the stream here, uncounted
                raise ResponseTooLarge(f'{uri} sent data after the end of its {encoding} stream')
        if len(body) > max_bytes:
            raise ResponseTooLarge(f'{uri} sent a body over the cap of {max_bytes} bytes')
        if time.monotonic() > deadline:
            raise ResponseTooLarge(f'{uri} was still sending after {max_seconds} seconds')
    if decoder is not None:
        body.extend(decoder.flush())   # all input is consumed, so only a few pending bytes are left
        if len(body) > max_bytes:
            raise ResponseTooLarge(f'{uri} sent a body over the cap of {max_bytes} bytes')
    if time.monotonic() > deadline:   # the body ended (or the response came) only after the deadline
        raise ResponseTooLarge(f'{uri} took longer than {max_seconds} seconds')
    return bytes(body)


def _capped_request(method: str, uri, *, params=None, headers=None, content=None, data=None, json=None, timeout=10,
                    max_bytes: int = FETCH_MAX_BYTES, max_seconds: float = FETCH_MAX_SECONDS,
                    keep_status: bool = False) -> httpx.Response:
    """Send `method` to `uri` (with `content`, form `data` or `json`) through the pinned client and read the answer
    as a stream: at most max_bytes of DECODED body within a wall-clock deadline of max_seconds over the whole
    exchange; timeout is the per-read timeout. A declared Content-Length over the cap is refused before reading. Only
    gzip and deflate are offered (Accept-Encoding), and a compressed body is inflated here, from the raw bytes, in
    steps of at most _DECODE_STEP that never pass the bytes left in the cap -- so a gzip bomb is refused having
    inflated at most max_bytes plus one step. The raw bytes read are capped at max_bytes too, and anything after the
    end of a compressed stream is refused. Returns an httpx.Response built from the bytes read: the peer's status and
    headers (less _WIRE_HEADERS), the decoded body, and the request.

    Raises only httpx.HTTPError subclasses: ResponseTooLarge over the cap or past the deadline, UnreadableEncoding for
    any other or stacked Content-Encoding, httpx.DecodingError for a corrupt compressed body, RequestNotSendable when
    httpx refuses the request, and httpx's own transport errors. No SSRF check, no User-Agent and no retry: the
    caller does those. A redirect is never followed: with no SSRF check here it could reach an address the caller's
    is_invalid_get_request_uri would refuse. The deadline also holds at the transport (fetch_deadline,
    app/pinned_http.py): every connect, read and write gets at most the time left, so a peer that keeps the
    connection busy without sending body bytes is cut off too, and a timeout at the deadline is ResponseTooLarge.
    Limit: DNS resolution is a blocking lookup the deadline does not interrupt.

    keep_status is for a request that does something, such as a POST delivering an activity: once a status line has
    come back the request was delivered, so a body over the cap, past the deadline, unreadable or corrupt is dropped
    -- the Response keeps the peer's status and headers with an empty body -- rather than raised, which would make a
    delivered request look like a transport failure and send it again. No status line by the deadline is still
    raised, as the transport's own timeout (not ResponseTooLarge)."""
    deadline = time.monotonic() + max_seconds
    headers = httpx.Headers(headers)
    headers['Accept-Encoding'] = 'gzip, deflate'
    try:
        with fetch_deadline(max_seconds), \
                httpx_client.stream(method, uri, params=params, headers=headers, content=content, data=data,
                                    json=json, timeout=timeout, follow_redirects=False) as response:
            try:
                body = _read_capped_body(response, uri, max_bytes, deadline, max_seconds)
            except (ResponseTooLarge, httpx.DecodingError):
                if not keep_status:
                    raise
                body = b''
            except httpx.TimeoutException:
                if not (keep_status and time.monotonic() >= deadline):
                    raise
                body = b''   # the transport refused a read at the deadline, after the status line
            kept = [(name, value) for name, value in response.headers.multi_items()
                    if name.lower() not in _WIRE_HEADERS]
            return httpx.Response(response.status_code, headers=kept, content=body, request=response.request)
    except httpx.TimeoutException:
        if not keep_status and time.monotonic() >= deadline:   # the transport refused a call at the deadline
            raise ResponseTooLarge(f'{uri} took longer than {max_seconds} seconds') from None
        raise
    except (httpx.InvalidURL, ValueError, httpx.StreamError) as error:
        raise RequestNotSendable(f"HTTPError: {str(error)}") from None


def _capped_get(uri, params=None, headers=None, timeout=10, max_bytes: int = FETCH_MAX_BYTES,
                max_seconds: float = FETCH_MAX_SECONDS) -> httpx.Response:
    """A GET through _capped_request: over the cap or past the deadline raises ResponseTooLarge."""
    return _capped_request('GET', uri, params=params, headers=headers, timeout=timeout, max_bytes=max_bytes,
                           max_seconds=max_seconds)


def user_agent(domain=None) -> str:
    """The User-Agent a request this server makes names itself by: `domain`'s, else the `acting_domain`'s (plan C3:
    a request a shop account caused names the shop, never the primary domain). For the primary domain it is the string it has
    always been, `+https://` then SERVER_NAME verbatim."""
    return f'PieFed/{current_app.config["VERSION"]}; +https://{domain_authority(domain or acting_domain())}'


# The discovery documents a server answers about itself. A GET of one on our own host is refused whatever its Accept
# (plan C4): WebFinger, host-meta and NodeInfo are asked of a peer, never of ourselves.
_DISCOVERY_PATHS = ('/.well-known/webfinger', '/.well-known/host-meta', '/.well-known/nodeinfo',
                    '/.well-known/x-nodeinfo2', '/nodeinfo/')


def _refused_hosted_fetch(uri, headers) -> bool:
    """True, after an INFO line, when `uri` is on one of our own domains (`is_hosted_uri`) and is federation: an
    Accept naming activity+json or ld+json, or a discovery document (_DISCOVERY_PATHS). Such a document is ours
    already and is never fetched over HTTP (plan C4). Any other GET of ours, a link preview or an image, is an
    ordinary web fetch and goes out."""
    accept = ' '.join(str(value) for name, value in (headers or {}).items() if str(name).lower() == 'accept')
    try:   # the path as our routes read it: httpx's, percent-decoded and with dot segments resolved
        path = httpx.URL(uri).path.lower() if isinstance(uri, str) else ''
    except (httpx.InvalidURL, ValueError):   # left to get_request's own validation, which raises httpx.HTTPError
        path = ''
    # The raw string too: a handle's server is put into https://{server}/.well-known/webfinger as given, and one
    # carrying '#', '?', '/' or '\\' (shop.example#x) moves that path out of the one httpx reads
    raw = uri.lower() if isinstance(uri, str) else ''
    federation = 'activity+json' in accept or 'ld+json' in accept or \
        any(path == prefix.rstrip('/') or path.startswith(prefix) or prefix in raw
            for prefix in _DISCOVERY_PATHS)
    if federation and is_hosted_uri(uri):
        current_app.logger.info(f'hosted domain, not fetched: {uri}')
        return True
    return False


def _single_type_headers(headers, status: int, content_type: str | None) -> dict | None:
    """The headers to send an ActivityPub GET again with, or None to take its answer. Some peers' web servers compare
    Accept with the one string AP_MEDIA_TYPE and answer AP_FETCH_ACCEPT, which names both ActivityPub types, with their
    web page: a 200 of text/html. Such a fetch is sent once more asking for that one type. Not a signed one: Accept is
    among the headers its signature covers."""
    sent = {str(name).lower(): value for name, value in (headers or {}).items()}
    if status != 200 or sent.get('accept') != AP_FETCH_ACCEPT or 'signature' in sent or 'signature-input' in sent:
        return None
    if (content_type or '').partition(';')[0].strip().lower() != 'text/html':
        return None
    return {**{name: value for name, value in headers.items() if str(name).lower() != 'accept'}, 'Accept': AP_MEDIA_TYPE}


# do a GET request to a uri, return the result. At most max_bytes of body within max_seconds (_capped_get), or
# ResponseTooLarge, which is not retried. A transport error is not retried either: one attempt, no sleep, so no
# request or inbox path can wait (D738/D775). Only a housekeeping Celery task passes retry=True, which sleeps 3-10 s
# and tries once more with a doubled timeout. An ActivityPub GET answered with a web page is sent once more, for one type
# (_single_type_headers), within what is left of max_seconds; if that fails the page is the answer.
def get_request(uri, params=None, headers=None, *, max_bytes: int = FETCH_MAX_BYTES,
                max_seconds: float = FETCH_MAX_SECONDS, retry: bool = False) -> httpx.Response:
    if _refused_hosted_fetch(uri, headers):   # a non-200, as every caller handles a miss
        return httpx.Response(HOSTED_FETCH_STATUS)
    if is_invalid_get_request_uri(uri):
        current_app.logger.info(f"invalid get request {uri}")
        raise httpx.HTTPError("HTTPError: invalid uri") from None
    timeout = 15 if 'washingtonpost.com' in uri else 10  # Washington Post is really slow on og:image for some reason
    if headers is None:
        headers = {'User-Agent': user_agent()}
    else:
        headers.update({'User-Agent': user_agent()})
    if params and '/webfinger' in uri:
        payload_str = urllib.parse.urlencode(params, safe=':@')
    else:
        payload_str = urllib.parse.urlencode(params) if params else None
    def fetch(read_timeout):
        return _capped_get(uri, params=payload_str, headers=headers, timeout=read_timeout, max_bytes=max_bytes,
                           max_seconds=max_seconds)

    started = time.monotonic()
    try:
        response = fetch(timeout)
    except (ResponseTooLarge, RequestNotSendable):
        # Neither is retried. Retrying a hostile body doubles what it costs. RequestNotSendable is httpx refusing
        # the request (InvalidURL, ValueError, StreamError), normalised by _capped_get for the same reason these
        # were always normalised here: callers of get_request catch httpx.HTTPError. httpx.InvalidURL is neither an
        # HTTPError nor a ValueError -- it descends straight from Exception -- so without this it escaped past
        # every handler here. Reachable whenever is_invalid_get_request_uri lets the uri through: under DEBUG it
        # short-circuits to False, and 'http://[v1.x]/y' passes its checks even with DEBUG off.
        raise
    except httpx.ReadError as connection_error:
        if not retry:
            raise
        try:  # retry, this time with a longer timeout
            sleep(random.randint(3, 10))
            response = fetch(timeout * 2)
        except Exception as e:
            current_app.logger.info(f"{uri} {connection_error}")
            # httpx.ReadError, not httpx_client.ReadError: httpx_client is an
            # httpx.Client INSTANCE and carries no such attribute, so the old
            # spelling raised AttributeError out of this handler instead of the
            # intended read error. That broke the invariant every caller relies
            # on -- that get_request normalises transport failure to
            # httpx.HTTPError -- and it is load-bearing for fixup_url's narrowed
            # except below, which would otherwise let the AttributeError escape.
            raise httpx.ReadError(f"HTTPReadError: {str(e)}") from connection_error
    except httpx.HTTPError as read_timeout:
        if not retry:
            raise
        try:  # retry, this time with a longer timeout
            sleep(random.randint(3, 10))
            response = fetch(timeout * 2)
        except Exception as e:
            current_app.logger.info(f"{uri} {read_timeout}")
            raise httpx.HTTPError(f"HTTPError: {str(e)}") from read_timeout

    again = _single_type_headers(headers, response.status_code, response.headers.get('Content-Type'))
    seconds_left = max_seconds - (time.monotonic() - started)
    if again and seconds_left > 0:
        try:
            return _capped_get(uri, params=payload_str, headers=again, timeout=timeout, max_bytes=max_bytes,
                               max_seconds=seconds_left)
        except httpx.HTTPError as error:
            current_app.logger.info(f'{uri} asked again for {AP_MEDIA_TYPE}: {error}')
    return response


def get_request_capped(uri, max_bytes: int, headers=None, max_seconds: float = 15) -> tuple[int, bytes | None]:
    """GET with get_request's guards (uri validation, User-Agent, timeout, no redirects, errors normalised to
    httpx.HTTPError) that reads the body as a stream and gives up once it passes max_bytes, so a chunked or
    lying response is never buffered whole. The whole download also has a wall-clock deadline (max_seconds), and
    only an identity-encoded body is read (raw bytes), so a compressed body cannot expand past the cap. Returns
    (status_code, body); body is None when over max_bytes or when the body is complete only after the deadline.
    The deadline also holds at the transport (fetch_deadline): every connect, read and write gets at most the time
    left, and one past it raises httpx.ReadTimeout (or another httpx.TimeoutException). Limit: DNS resolution is a
    blocking lookup that neither httpx's timeouts nor the deadline interrupt, so a slow resolver can hold the call
    past max_seconds.
    No retry: callers use it for optional, best-effort fetches. But an ActivityPub GET answered with a web page is
    sent once more, for one type (_single_type_headers), under the same deadline; if that fails the page is the answer."""
    if _refused_hosted_fetch(uri, headers):
        return HOSTED_FETCH_STATUS, None
    if is_invalid_get_request_uri(uri):
        current_app.logger.info(f"invalid get request {uri}")
        raise httpx.HTTPError("HTTPError: invalid uri") from None
    headers = dict(headers or {})
    headers.setdefault('User-Agent', user_agent())   # a signed GET's names its signer (HttpSignature.signed_request)
    headers['Accept-Encoding'] = 'identity'
    deadline = time.monotonic() + max_seconds
    status, body, content_type = _read_capped(uri, max_bytes, headers, max_seconds, deadline)
    again = _single_type_headers(headers, status, content_type)
    if again:
        seconds_left = deadline - time.monotonic()
        if seconds_left > 0:
            try:
                status, body, _content_type = _read_capped(uri, max_bytes, again, seconds_left, deadline)
            except httpx.HTTPError as error:
                current_app.logger.info(f'{uri} asked again for {AP_MEDIA_TYPE}: {error}')
    return status, body


def _read_capped(uri, max_bytes: int, headers: dict, max_seconds: float,
                 deadline: float) -> tuple[int, bytes | None, str | None]:
    """One GET of get_request_capped, which see: (status_code, body, the answer's Content-Type)."""
    try:
        with fetch_deadline(max_seconds), \
                httpx_client.stream('GET', uri, headers=headers, timeout=min(10, max_seconds),
                                    follow_redirects=False) as response:
            status, content_type = response.status_code, response.headers.get('Content-Type')
            if response.headers.get('Content-Encoding', 'identity').strip().lower() not in ('', 'identity'):
                return status, None, content_type
            declared = response.headers.get('Content-Length', '')
            if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:   # '\u00b2'.isdigit() too
                return status, None, content_type
            body = bytearray()
            for chunk in response.iter_raw():
                body.extend(chunk)
                if len(body) > max_bytes or time.monotonic() > deadline:
                    return status, None, content_type
            if time.monotonic() > deadline:   # the body ended (or headers came) only after the deadline
                return status, None, content_type
            return status, bytes(body), content_type
    except (httpx.InvalidURL, ValueError, httpx.StreamError) as error:
        raise httpx.HTTPError(f"HTTPError: {str(error)}") from None


# Same as get_request except updates instance on failure and does not raise any exceptions. retry as get_request's.
def get_request_instance(uri, instance: Instance, params=None, headers=None, retry: bool = False) -> httpx.Response:
    try:
        return get_request(uri, params, headers, retry=retry)
    except:
        instance.failures += 1
        instance.update_dormant_gone()
        db.session.commit()
        return httpx.Response(status_code=500)


def is_local_microblogs(community) -> bool:
    """A local `microblogs` community (find_microblogging_community; one per domain), marked by kind (spec §10 A15.3): the only
    place a local user may publish a followers-only post (Amendment B, S7.1). A remote community does not count."""
    return community.kind == COMMUNITY_KIND_MICROBLOGS and community.is_local()


def get_setting(name: str, default=None):
    """A setting: for one of `SETTING_COLUMNS`, the request's domain's (app.domain_config; outside a request, the primary
    domain's), else the instance's, from the key-value store. `default` when it has none."""
    if name in SETTING_NAMES:
        value = domain_config.effective(current_storefront())[name]
        return default if value is None else value
    return stored_setting(name, default)


# Saves an arbitrary object into a persistent key-value store. cached.
# Similar to g.site.* except g.site.* is populated on every single page load so g.site is best for settings that are
# accessed very often (e.g. every page load)
@cache.memoize(timeout=500)
def stored_setting(name: str, default=None):
    """An instance-wide setting from the key-value store, memoised."""
    setting = db.session.query(Settings).filter_by(name=name).first()
    if setting is None:
        return default
    else:
        try:
            return json.loads(setting.value)
        except JSONDecodeError:
            return default


SETTING_NAMES = frozenset(SETTING_COLUMNS)


def captcha_enabled() -> bool:
    """Whether registration asks for a captcha. One default for every reader (D1398): required until an admin turns
    it off, because no migration or seed writes a `captcha_enabled` row."""
    return bool(get_setting('captcha_enabled', True))


CAPTCHA_KINDS = ('image', 'proof')


def registration_check() -> str | None:
    """Which check the registration form asks for while `captcha_enabled` is on (usability A11): 'image', the
    transcription captcha with its audio, or 'proof', the proof-of-work the onion forms ask for (app/onion_guard.py),
    with its no-JavaScript wait. None while it is off. An unknown value is the image, what was asked before. The
    app API's registration asks for the image either way: an app cannot solve a form's puzzle."""
    return captcha_kind() if captcha_enabled() else None


def captcha_kind() -> str:
    """The admin's `captcha_kind`, 'image' or 'proof', asked or not; anything else is the image."""
    kind = get_setting('captcha_kind', 'image')
    return kind if kind in CAPTCHA_KINDS else 'image'


def set_setting(name: str, value):
    """Store a setting: one of `SETTING_COLUMNS` as the default domain's, any other as the instance's."""
    if name in SETTING_NAMES:
        setattr(default_config(), name, value)
        db.session.commit()   # which clears the domains' memoised values (app.domain_config)
        return
    setting = Settings.query.filter_by(name=name).first()
    if setting is None:
        db.session.add(Settings(name=name, value=json.dumps(value)))
    else:
        setting.value = json.dumps(value)
    db.session.commit()
    cache.delete_memoized(stored_setting)


def max_album_images() -> int:
    """How many images a local album post may hold: the domain's `max_album_images` (an integer column), held to
    1..MAX_ALBUM_IMAGES_CEILING whatever it says, else MAX_ALBUM_IMAGES_DEFAULT. Every reader goes through here, so
    there is one default."""
    return min(max(get_setting('max_album_images', MAX_ALBUM_IMAGES_DEFAULT), 1), MAX_ALBUM_IMAGES_CEILING)


# Return the contents of a file as a string. Inspired by PHP's function of the same name.
def file_get_contents(filename):
    with open(filename, 'r') as file:
        contents = file.read()
    return contents


# Return saved SQL from app/sql/*
def sql_file(filename):
    if '../' in filename:
        return ''
    return file_get_contents(f'app/sql/{filename}.sql')


random_chars = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'


def etag_stamp(value) -> str:
    """A stable stand-in for a datetime (or any value) in an ETag. `hash()` of a datetime is salted per process, so
    each worker and each restart computed another ETag for the same state and a client's If-None-Match never matched."""
    return hashlib.md5(str(value).encode(), usedforsecurity=False).hexdigest()[:16]


def gibberish(length: int = 10) -> str:
    return "".join([random.choice(random_chars) for x in range(length)])


# used by @cache.cached() for home page and post caching
def make_cache_key(sort=None, post_id=None, view_filter=None):
    if current_user.is_anonymous:
        return f'{request.url}_{sort}_{post_id}_anon_{request.headers.get("Accept")}_{request.headers.get("Accept-Language")}'  # The Accept header differentiates between activitypub requests and everything else
    else:
        return f'{request.url}_{sort}_{post_id}_user_{current_user.id}'


def is_image_url(url):
    if url is None or url == '':
        return False
    common_image_extensions = ['.jpg', '.jpeg', '.jxl', '.png', '.gif', '.bmp', '.tiff', '.webp', '.avif', '.svg+xml',
                               '.svg+xml; charset=utf-8']
    if not url:
        # THE FALSY GUARD, and the reason every url-shaped helper below carries
        # one. `except ValueError` cannot stand in for it: urlparse(None) does
        # NOT raise. It returns a ParseResultBytes whose members are all b'',
        # and the crash arrives one line later from a str method called on
        # bytes -- b''.endswith('.jpg') is
        # "TypeError: endswith first arg must be bytes or a tuple of bytes".
        # TypeError is not a ValueError, so the guard this branch added for
        # malformed STRINGS is blind to None.
        #
        # A None url is a normal state in this codebase now, not an error: this
        # branch made Post.url NULL-able in practice (Post.new() and
        # update_post_from_activity both store None for a url they will not
        # keep, without resetting post.type). So it belongs in a plain
        # conditional and not in exception handling.
        #
        # False is the same answer this returns for a url with no image
        # extension, and it also skips the mime_type_using_head HEAD request,
        # which has nothing to fetch.
        return False
    # D1408. This predicate decided whether a user's or peer's url was safe to
    # store as `File.source_url` at six sites in app/shared, and it sniffed the
    # extension off `urlparse(url).path` -- which for a `javascript:` url is
    # everything after the colon. Measured:
    #
    #     is_image_url('javascript:alert(1)')            False
    #     is_image_url('javascript:alert(1)/x.png')      True
    #     is_image_url('javascript:x//y.png')            True
    #     is_image_url('data:image/svg+xml,<svg/>.png')  True
    #
    # So `javascript:alert(1)/x.png` was an image url, and in an href the script
    # evaluated is `alert(1)/x.png`: the alert runs and the division is nonsense
    # nobody sees. `admin/edit_community.html:35` puts `header_image()` in a bare
    # href, and `icon_image()`/`header_image()` return `source_url` unchanged.
    #
    # A BLOCKLIST here rather than the http(s) allowlist the ingest paths use,
    # because the callers legitimately pass values that are not http urls at all:
    # `process_upload` returns `app/static/media/...` for a web upload when S3 is
    # off, and an allowlist would refuse every uploaded community icon. A path
    # with no scheme has no scheme to block, so it still passes. The API's own
    # icon and banner fields get the allowlist separately, at their boundary.
    # UNSAFE_URL_SCHEMES, the href set, which is UNSAFE_SRC_SCHEMES plus `data:`.
    # `data:` belongs here even though an <img src="data:image/png;..."> is
    # harmless: what this predicate gates is storing the string as
    # `File.source_url`, and `make_image_sizes` cannot fetch a data: url, so one
    # was never a working image for this codebase.
    if has_unsafe_url_scheme(url):
        return False
    mime_type = mime_type_using_head(url)
    if mime_type:
        mime_type_parts = mime_type.split('/')
        return f'.{mime_type_parts[1]}' in common_image_extensions
    else:
        try:
            parsed_url = urlparse(url)
        except ValueError:
            # Malformed netloc (unbalanced IPv6 bracket, bad IPv6 literal, or a
            # host urllib rejects under NFKC normalization). No path to inspect,
            # so not an image -- the same answer this gives for a path with no
            # image extension.
            return False
        path = parsed_url.path.lower()
        return any(path.endswith(extension) for extension in common_image_extensions)


def is_local_image_url(url):
    if not is_image_url(url):
        return False
    f = furl(url)
    return f.host in ["127.0.0.1", current_app.config['S3_PUBLIC_URL']] or is_local_host(f.host)


def is_video_url(url: str) -> bool:
    common_video_extensions = ['.mp4', '.webm', '.mov']
    if not url:
        # See is_image_url above for why this is a conditional and not a wider
        # `except`. This is the site the guard's absence actually reached
        # users: app/post/routes.py's post_edit calls is_video_url(post.url)
        # while building the form, BEFORE its ownership check, so any logged-in
        # reader of a VIDEO post with a NULL url got a 500 where the route owed
        # them a 401. tests/test_post_edit_null_url.py drives that route.
        return False
    try:
        parsed_url = urlparse(url)
    except ValueError:
        # Malformed netloc (unbalanced IPv6 bracket, bad IPv6 literal, or a
        # host urllib rejects under NFKC normalization). No path to inspect, so
        # not a video -- the same answer this gives for a path with no video
        # extension.
        return False
    # D1409, the twin of D1408 one function up: an extension sniffed off
    # `urlparse(url).path` is the attacker's to choose, because for a
    # `javascript:` url the whole string after the colon IS the path.
    # `is_video_url('javascript:x/y.mp4')` was True.
    #
    # Smaller reach than the image case and fixed for the same reason
    # `livescript` and `mocha` are in UNSAFE_URL_SCHEMES: nothing currently
    # stores a url on this answer -- callers use it to set POST_TYPE_VIDEO, and
    # `Post.url` can no longer hold one of these schemes (D1404, D1407) -- so
    # this closes the shape rather than a live hole, and it means the two
    # predicates cannot drift apart again.
    if has_unsafe_url_scheme(url):
        return False
    path = parsed_url.path.lower()
    return any(path.endswith(extension) for extension in common_video_extensions)


def is_video_hosting_site(url: str) -> bool:
    if url is None or url == '':
        return False
    video_hosting_sites = ['https://youtube.com', 'https://www.youtube.com', 'https://youtu.be',
                           'https://www.vimeo.com', 'https://vimeo.com', 'https://streamable.com',
                           'https://www.redgifs.com/watch/']
    for starts_with in video_hosting_sites:
        if url.startswith(starts_with):
            return True

    # D1409. Every other entry above is an anchored `https://` prefix; this one is
    # an unbounded substring test, so ANY url carrying those eleven characters
    # anywhere is "a video hosting site" -- `javascript:videos/watch` included.
    # `_post_full.html:195` and `post_teaser/_macros.html:403` gate a PeerTube
    # iframe on the same substring and feed it `Post.peertube_embed()`
    # (`self.url.replace('watch', 'embed')`), so the template shares the shape.
    #
    # Requiring an http(s) scheme is the narrow fix: it leaves every real
    # PeerTube url matching (they are all https) and stops the class, without
    # guessing at a path-segment anchor that some peer's url shape might not
    # match. Same argument as the D1402 validators: the check is a boundary, so
    # it should be exact about what it admits.
    if url.lower().startswith(('http://', 'https://')) and 'videos/watch' in url:  # PeerTube
        return True

    return False


@cache.memoize(timeout=10)
def mime_type_using_head(url):
    # Find the mime type of a url by doing a HEAD request - this is the same as GET except only the HTTP headers are transferred
    try:
        response = httpx_client.head(url, timeout=5)
        response.raise_for_status()  # Raise an exception for HTTP errors
        content_type = response.headers.get('Content-Type')
        if content_type:
            if content_type == 'application/octet-stream':
                return ''
            return content_type
        else:
            return ''
    except (httpx.HTTPError, httpx.InvalidURL):
        # httpx.InvalidURL is NOT an httpx.HTTPError -- it descends straight
        # from Exception -- and httpx raises it while BUILDING the request, so
        # no transport-level handler ever sees it. A submitted post URL like
        # 'https://[::1/x' or 'http://exa℀mple.com/' lands here, and before
        # this clause it escaped into is_image_url and 500'd post creation.
        # '' is the same "no Content-Type could be determined" answer the
        # HTTPError case returns, which sends the caller to extension sniffing.
        return ''


allowed_tags = ['p', 'strong', 'a', 'ul', 'ol', 'li', 'em', 'blockquote', 'cite', 'br', 'h1', 'h2', 'h3', 'h4', 'h5',
                'h6', 'pre', 'div', 'video', 'source',
                'code', 'img', 'details', 'summary', 'table', 'tr', 'td', 'th', 'tbody', 'thead', 'hr', 'span', 'small',
                'sub', 'sup',
                's', 'tg-spoiler', 'ruby', 'rt', 'rp', 'input']


# The host used to be its own group, \w[\w_\-]*(?:\.\w[\w_\-]*)*, followed by the rest of the url, [^<>\s\"']*.
# Every host character is also a rest-of-url character, so a link with nowhere to end could be split between the
# two in as many ways as it has characters, and each split was retried: 'https://' and 4 KiB of letters ending
# in a quote took 0.8 s, 'www.' repeated over 4 KiB took 163 s. A word character followed by rest-of-url
# characters is exactly the same set of strings, and greedy backtracking over it still finds the longest end the
# two lookarounds allow, so _LINK_RE matches what the old pattern matched, in time linear in the run.
_LINK_HEAD = r"""
        \b
        (?:https?://|(?<!//)www\.)    # prefix - https:// or www.
        \w[^<>\s\"']*                 # host and rest of url: a word character, then anything a url may hold
"""
_LINK_RE = re.compile(
    r"""
        (
            """ + _LINK_HEAD + r"""
            (?<![?!.,:*_~;])(?<!\)\))     # exclude trailing punctuation
            (?=[?!.,:*_~);]?(?:[<\s]|$))  # make sure that we're not followed by " or ', i.e. we're outside of href="...".
        )
    """,
    re.X
)
# Where _LINK_RE fails at a start, it fails at every later start in the same run of url characters: they all end
# where it does, at the first space, quote or angle bracket, and the lookarounds depend only on that end. So the
# scan consumes the rest of the run (the second alternative, which has no group) instead of retrying each later
# position, which was quadratic in the run's length when 'www.' or 'https://' repeated.
_LINK_SCAN_RE = re.compile(_LINK_RE.pattern + r"|" + _LINK_HEAD, re.X)


class _LinkPattern:
    """LINK_PATTERN: the auto-link pattern, as markdown2's link-patterns extra and escape_non_html_angle_brackets
    use it. Not a re.Pattern: .match is _LINK_RE's, and .finditer gives _LINK_RE's matches, scanning linearly."""
    pattern = _LINK_RE.pattern

    @staticmethod
    def match(text: str):
        return _LINK_RE.match(text)

    @staticmethod
    def finditer(text: str):
        return (match for match in _LINK_SCAN_RE.finditer(text) if match.group(1) is not None)


LINK_PATTERN = _LinkPattern()

PERSON_PATTERN = re.compile(r"(?<![\/])@([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")
# Not after '<' either: the '!' of '<!--' or '<!DOCTYPE' opens markup, and linking it broke the comment open.
COMMUNITY_PATTERN = re.compile(r"(?<![\/<])!([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")
FEED_PATTERN = re.compile(r"(?<![\/])~([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")

# The WHATWG URL Standard's basic URL parser normalises a URL BEFORE it reads
# the scheme (https://url.spec.whatwg.org/#concept-basic-url-parser):
#
#   step 1 - "remove any leading and trailing C0 control or space from input";
#            a C0 control or space is U+0000 to U+001F, or U+0020.
#   step 2 - "remove all ASCII tab or newline from input", from anywhere in it;
#            an ASCII tab or newline is U+0009, U+000A or U+000D.
#
# So a browser resolves href=" jav<TAB>ascript:alert(1)" to javascript:alert(1)
# and runs it on click. Deciding the scheme from the raw attribute value - which
# is what furl(href).scheme does, since furl performs none of this - misses every
# padded spelling. These two constants are that normalisation, and nothing else
# in this module may decide a scheme without applying them first.
_URL_LEADING_TRAILING_STRIP = ''.join(chr(c) for c in range(0x21))
_URL_TAB_OR_NEWLINE = str.maketrans('', '', '\t\n\r')

# WHATWG URL Standard, scheme start state and scheme state: a scheme is an ASCII
# alpha followed by any number of ASCII alphanumerics, '+', '-' and '.', ending
# at the first ':'. It is ASCII-lowercased before it is compared to anything,
# which is why the comparison below is case-insensitive.
_URL_SCHEME_PATTERN = re.compile(r'\A([A-Za-z][A-Za-z0-9+.\-]*):')

# Schemes an anchor's href may never carry out of sanitisation.
#
# THIS IS A BLOCKLIST, AND A BLOCKLIST IS THE WEAKER DESIGN. Its whole failure
# mode is the entry nobody thought of: 'livescript' and 'mocha' were missing
# until they were noticed in review, and there is no argument that the set is
# now complete - only that nothing else is currently known to be missing. An
# ALLOWLIST of known-safe schemes (http, https, mailto, and whatever else is
# genuinely needed) would be strictly stronger, because an unknown scheme would
# then be refused rather than admitted.
#
# It was not changed to an allowlist here, and the reason is scope rather than
# preference: allowlisting means auditing every scheme that legitimately appears
# in federated content across the fediverse - matrix:, xmpp:, gemini:, magnet:,
# ipfs:, tel:, ftp:, and the long tail of app-specific schemes remote software
# emits - and getting that audit wrong silently destroys legitimate links in
# every remote post, comment and profile that carries one. That audit is a
# separate piece of work with its own evidence and its own review. Until it
# happens this stays a blocklist, documented as one.
#
# What is in it and why:
#
# 'javascript' and 'vbscript' execute script in the current document's origin.
# 'livescript' (Netscape 4) and 'mocha' (Netscape 2/3) are the two legacy
# spellings of the same thing; no current browser executes either, so they are
# not a live hole - they are here because the set is a blocklist and they belong
# in it.
# 'data' lets an attacker supply the whole document (data:text/html,... or
# data:image/svg+xml,...); current browsers block top-level navigation to a
# data: URL, so blocking it here is defence in depth rather than a live hole,
# but PieFed has no reason to carry a data: URL in a link.
UNSAFE_URL_SCHEMES = frozenset({'javascript', 'vbscript', 'livescript', 'mocha', 'data'})

# Schemes a `src` may never carry out of sanitisation.
#
# The same set MINUS 'data', because href and src are not the same control:
#
# * A data: href is a whole document the attacker wrote, reached by top-level
#   navigation. Blocked.
# * A data: src is decoded as an image, or as media for video/source. Browsers
#   render an <img> in a NON-SCRIPTED context, so even data:image/svg+xml cannot
#   run script through it, and data:text/html in an <img> is not a document at
#   all - it is a decode failure. Against that inertness stands a real cost:
#   inline data: images are an ordinary way to embed a small image, and
#   allowlist_html is the sanitisation boundary for every federated post,
#   comment, profile field and community description, so blanking them would
#   silently destroy legitimate remote content. PieFed already takes this
#   position in sanitize_svg_bytes, which passes keep_data_url_mime_types for
#   image/jpeg|png|gif|webp|avif. So: permitted.
#
# Derived from UNSAFE_URL_SCHEMES rather than written out again, so a scheme
# added above is blocked in both places by default and only the deliberate
# exception needs stating.
UNSAFE_SRC_SCHEMES = UNSAFE_URL_SCHEMES - {'data'}


def url_scheme(url: str) -> str:
    """The scheme a browser would read from `url`, lowercased, or '' if it has none.

    Applies the WHATWG normalisation described above before looking, so
    url_scheme(' jav\\tascript:alert(1)') is 'javascript'.
    """
    normalized = url.strip(_URL_LEADING_TRAILING_STRIP).translate(_URL_TAB_OR_NEWLINE)
    match = _URL_SCHEME_PATTERN.match(normalized)
    return match.group(1).lower() if match else ''


def has_unsafe_url_scheme(url: str, unsafe_schemes: frozenset = UNSAFE_URL_SCHEMES) -> bool:
    """True if `url` names a scheme that must not survive sanitisation.

    The comparison is against a whole scheme, never a prefix: 'javascriptic:'
    and a path segment spelt 'javascript:' inside an https URL are both safe and
    must keep working.

    `unsafe_schemes` selects WHICH set to compare against; it does not change
    how the URL is read. There is deliberately one implementation of the
    normalisation and one implementation of the comparison, with href and src
    differing only in the set they pass (see UNSAFE_SRC_SCHEMES). Two
    implementations of one control is exactly what produced the back()/referrer()
    divergence this branch had to unpick.
    """
    return url_scheme(url) in unsafe_schemes


def url_is_storable(url) -> bool:
    """Whether a peer's url may be stored in `Post.url` at all.

    D1404. `Post.url` is rendered as a bare `href` in ten templates --
    `post/_post_full.html:8`, five sites in `post/post_teaser/_macros.html`, four in
    `post/_post_teaser_masonry.html`, two of which also make it an `img src` -- and
    `post_to_page` (app/activitypub/util.py:174) federates it back out again as a Link
    attachment. The only guard between a peer's attachment url and all of that was
    `url_is_parseable`, whose docstring says outright that it checks no scheme, so

        {"attachment": [{"type": "Link", "href": "javascript:alert(document.domain)"}]}

    was stored verbatim and clicked from the post page. Measured for all six attachment
    shapes this codebase reads (Lemmy's `href`, NodeBB's `url`, Mastodon's Document,
    WordPress's Audio, PixelFed's Image, a.gup.pe's dict) and through
    `update_post_from_activity`, which replaced an already-stored `https://` url with it.

    THE SET IS THE HREF BLOCKLIST, NOT AN http(s) ALLOWLIST, and the reason is the one
    recorded at UNSAFE_URL_SCHEMES: this is a url REMOTE software chose, and allowlisting
    means auditing every scheme that legitimately appears in a link post across the
    fediverse. All four local producers of `Post.url` do require `^https?://`
    (`CreateLinkForm.link_url`, `CreateVideoForm.video_url`, and the two Event fields),
    so the allowlist is defensible here and would be strictly stronger -- but taking it
    needs evidence about what peers actually send, and getting it wrong silently drops
    real links from every remote instance. The blocklist closes the hole with no such
    risk. Upgrading it later is a separate piece of work with its own evidence.

    Parseability is tested first and kept: it is what stops `domain_from_url` returning
    None into a `.banned` dereference at three of the four call sites, and the scheme
    test is about a different failure.
    """
    return url_is_parseable(url) and not has_unsafe_url_scheme(url) and _host_reads_alike(url)


# The WHATWG "special" schemes whose host a browser reads by its own rules -- backslash
# as slash, slashes skipped, host percent-decoded and IDNA-mapped. 'file' is special
# too, but a file: url's host is not one a domain ban applies to.
_HOSTED_URL_SCHEMES = frozenset({'http', 'https', 'ws', 'wss', 'ftp'})

# The longest a DNS name can be written (RFC 1035: 255 octets on the wire, 253 characters as text). A url whose
# host is longer names no reachable host, and refusing it before the IDNA checks below bounds their cost, about
# 10 microseconds a character.
MAX_URL_HOST_LENGTH = 253

# The label separators IDNA reads besides '.' (RFC 3490 section 3.1).
_IDNA_LABEL_SEPARATORS = ('\u3002', '\uff0e', '\uff61')

# WHATWG forbidden host code points that urlparse can leave in a hostname (C0 controls and '%' are refused anyway).
_FORBIDDEN_HOST_CHARACTERS = frozenset(' <>^|')

# The WHATWG URL Standard's "ends in a number" test, on a lower-cased last label.
_ENDS_IN_A_NUMBER = re.compile(r'[0-9]+|0x[0-9a-f]*')


def _host_reads_alike(url: str) -> bool:
    """Whether a browser visits the host `domain_from_url` reads from `url`.

    The ban check in `Post.new` bans by `urlparse(url.lower()).hostname`, and for the
    special schemes a browser reads a different host from some urls that string can
    hold: 'https:///banned.example' (urlparse: no host), 'https://banned.example\\@good.example'
    (urlparse: good.example), 'https://banned%2Eexample', a fullwidth letter, a trailing
    dot. Each of those got a link to a banned domain stored and linked from the post page.

    Refuses the shapes, not a guess at the host the browser picks: no host, a backslash
    in the authority, a '%' in the host, an empty label, or a label IDNA would map to
    something else. Other schemes are answered True -- they have no such host -- unless
    their host, like any, is longer than MAX_URL_HOST_LENGTH.
    """
    parsed = urlparse(url.lower())
    host = parsed.hostname
    if host and len(host) > MAX_URL_HOST_LENGTH:
        return False
    if url_scheme(url) not in _HOSTED_URL_SCHEMES:
        return True
    if not host or '\\' in parsed.netloc or '%' in host:
        return False
    # IDNA splits labels on the ideographic, fullwidth and halfwidth full stops as well as '.', so a browser visits
    # banned.example for 'banned\u3002example', which urlparse reads as one label. NFKC maps the latter two to
    # '.' and U+3002, but U+3002 maps to itself and would pass every label check below.
    if any(stop in host for stop in _IDNA_LABEL_SEPARATORS):
        return False
    # A host holding a WHATWG forbidden host code point urlparse can leave in one: a browser refuses such a url, or,
    # for a space at its very end ('https://banned.example '), strips it first and visits banned.example.
    if any(char in _FORBIDDEN_HOST_CHARACTERS for char in host):
        return False
    # A host whose last label is a number is an IPv4 address to a browser, which reads decimal, octal and hex parts
    # and fewer than four of them: https://2130706433/ and https://0x7f.1/ both visit 127.0.0.1, and urlparse reads
    # the text. Only the dotted-decimal spelling, which ipaddress alone accepts, reads alike.
    if ':' not in host and _ENDS_IN_A_NUMBER.fullmatch(host.rpartition('.')[2]):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    for label in host.split('.'):
        if not label:
            return False
        try:
            if nameprep(label) != label:
                return False
        except UnicodeError:
            return False
        # nameprep reads Unicode 3.2; a browser maps by UTS46 on current Unicode, so a
        # newer compatibility character ('b\U0001F130nned' is 'banned') or a newer
        # default-ignorable one passes nameprep unchanged and still reaches another host.
        if unicodedata.normalize('NFKC', label).casefold() != label:
            return False
        if any(_is_ignorable_or_unassigned(char) for char in label):
            return False
    return True


# Unicode's Default_Ignorable_Code_Point ranges (DerivedCoreProperties.txt), which UTS46
# drops from a host. Python's unicodedata does not expose the property.
_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _is_ignorable_or_unassigned(char: str) -> bool:
    """A host character a browser may drop, or one this Python's tables cannot map."""
    code = ord(char)
    if any(low <= code <= high for low, high in _DEFAULT_IGNORABLE_RANGES):
        return True
    return unicodedata.category(char) in ('Cc', 'Cf', 'Cn', 'Co', 'Cs')


def url_host(url: str) -> Optional[str]:
    """The host furl reads from `url`, or None when furl refuses to parse it.

    furl reports every parse refusal by raising ValueError, and it refuses more
    than IPv6 literals: an unterminated bracket ('http://['), a bracketed value
    that is not an address ('http://[zzz]'), a port that is not a number
    ('http://example.com:notaport/') and a host holding characters it will not
    accept ('http://%zz/') are four separate refusals, all ValueError.

    allowlist_html called furl unguarded, purely to read .host for the
    instance_domains comparison, so a single anchor with an unparseable
    authority raised out of the sanitisation boundary and took the whole
    federated document with it. A URL whose host cannot be parsed has no host,
    so it cannot be one of our instances: None is the honest answer and it is
    the same answer furl already gives for a URL with no authority at all
    (mailto:, a bare path), which the caller already handles.

    Only ValueError is caught, deliberately narrowly: anything else furl raises
    is a new defect and should surface with its own traceback rather than be
    swallowed here. That covers every refusal found by probing furl with 200,000
    random short strings plus targeted malformed URLs. The one exotic spelling
    that turned up, UnicodeEncodeError from the idna codec on a lone surrogate
    in the host: a lone-surrogate escape in remote JSON decodes to exactly
    such a string. It is caught too, because UnicodeEncodeError is itself a
    subclass of ValueError.
    """
    try:
        return furl(url).host
    except ValueError:
        return None


def sub_skipping(pattern: re.Pattern, replacement: str, text: str) -> str:
    """pattern.sub(replacement, text) for a pattern whose LAST alternative has no groups: a match of that
    alternative is put back unchanged rather than replaced.

    That alternative is how a lazy pattern is kept linear. Python's re retries a pattern at every position, and a
    pattern like \\{(.+?)\\|(.+?)\\} scans to the end of the line from each one before it fails, so a line of
    unclosed openers costs the square of its length. Where a failure at one start means failure at every later
    start up to some point (for that pattern, the end of the line), a last alternative that consumes up to that
    point skips the doomed starts and leaves the text as it was."""
    return pattern.sub(lambda match: match.group(0) if match.lastindex is None else match.expand(replacement), text)


# {base|ruby}, the ruby markup allowlist_html renders, as \{(.+?)\|(.+?)\} matched it. Each lazy group ends at
# the first delimiter after its first character, and if no '}' follows the first '|' none follows a later one, so
# the possessive classes give the same matches. When a start fails, every later start on the line fails as well
# (the '|' and the '}' it needs come later still), so the last alternative skips the rest of the line: a line of
# '{|' took 31 s per 4 KiB, cubic.
_RUBY_RE = re.compile(r'\{(.[^|\n]*+)\|(.[^}\n]*+)\}|\{[^\n]*')



@lru_cache(maxsize=None)
def _embedded_media_re(extension: str) -> re.Pattern:
    """<img ... src="https://....EXT" ... /> as <img .*?src="(https://.*?\\.EXT)".*?/> matched it. That pattern took
    the first src="https:// on the line, the first .EXT" after it and the first /> after that, and when no />
    followed it retried every later .EXT" and every later src=" -- cubic: a line of '<img src="https://' took 21 s
    per 16 KiB. Every retry fails where the first did (a later candidate has no /> after it either), so atomic
    groups give the same matches, and the skip alternative ends a failed start's line, where every later start
    fails too."""
    return re.compile(r'<img (?>.*?src="(?=https://))(https://(?>.*?\.' + extension + r'(?=")))".*?/>|<img [^\n]*')


# An image hotlinked from fandom's static host. The lazy alt text ends at the first point the rest matches, and a
# start that fails (nothing on the line matches the rest) leaves nothing for a later start on the line, so the skip
# alternative ends the line: a line of '<img alt="' took 2.4 s per 64 KiB.
_FANDOM_HOTLINK_RE = re.compile(r'<img alt="(.*?)" loading="lazy" src="https://static.wikia.nocookie.net|<img alt="[^\n]*')


# An anchor with no text whose href is not a same-page one. No part of it may hold a '<', so a start that fails stops
# at the next tag: a line of '<a href="' stays linear.
_EMPTY_ANCHOR_RE = re.compile(r'(<a href="((?!#)[^"<>]*+)"[^<>]*+>)</a>')


# Lemmy's '::: spoiler title' block left in HTML. The title ends at the first newline or </p>; if no closing
# ':::' follows that, none follows a later one either, so the atomic group gives the same matches as the old
# lazy group that retried every later newline (quadratic per start). And when a start fails, so does every later
# start, which needs its title end and its ':::' later still: the skip alternative takes the rest of the text.
# 64 KiB of ':::spoiler x</p>' took minutes.
_SPOILER_RE = re.compile(r':{3}\s*?spoiler\s+?(?>(\S.+?)(?:\n|</p>))(.+?)(?:\n|<p>):{3}'
                         r'|:{3}\s*?spoiler\s+?\S[\s\S]*', re.S)

# sanitise HTML using an allow list
def allowlist_html(html: str, a_target='_blank', test_env=False, link_base=None, emoji: dict | None = None) -> str:
    # RUN THE TESTS in tests/test_allowlist_html.py whenever you alter this function, it's fragile and bugs are hard to spot.
    if html is None or html == '':
        return ''

    # Produce a short, random string that is used for footnotes
    if test_env:
        fn_string = test_env.get('fn_string', 'fn-test')
    else:
        fn_string = gibberish(6)

    code_placeholder = gibberish(10)
    link_placeholder = gibberish(10)

    # substitute out the <code> snippets so that they don't inadvertently get formatted
    code_snippets, clean_html = stash_code_html(html, code_placeholder)

    # avoid returning empty anchors, except a same-page one (href starting with #), which is a place, not a link
    clean_html = _EMPTY_ANCHOR_RE.sub(r'\1\2</a>', clean_html)

    # replace lemmy's spoiler markdown left in HTML
    clean_html = clean_html.replace('<h2>:::</h2>',
                                    '<p>:::</p>')  # this is needed for lemmy.world/c/hardware's sidebar, for some reason.
    clean_html = sub_skipping(_SPOILER_RE, r'<details><summary>\1</summary><div class="spoiler_block"><p>\2</p></div></details>', clean_html)

    # replace strikethough markdown left in HTML
    re_strikethough = re.compile(r'~~(.*)~~')
    clean_html = re_strikethough.sub(r'<s>\1</s>', clean_html)

    # replace subscript markdown left in HTML, don't break links that have a ~ in them
    re_subscript = re.compile(r'~([^~\r\n\t\f\v ]+)~')
    link_snippets, clean_html = stash_link_html(clean_html, link_placeholder)
    clean_html = re_subscript.sub(r'<sub>\1</sub>', clean_html)
    clean_html = pop_link(link_snippets, clean_html, link_placeholder)

    # replace superscript markdown left in HTML
    re_superscript = re.compile(r'\^([^\^\r\n\t\f\v ]+)\^')
    clean_html = re_superscript.sub(r'<sup>\1</sup>', clean_html)

    # replace <img src> for mp4 with <video> - treat them like a GIF (autoplay, but initially muted)
    clean_html = sub_skipping(
        _embedded_media_re('mp4'),
        r'<video class="responsive-video" controls preload="auto" autoplay muted loop playsinline disablepictureinpicture><source src="\1" type="video/mp4"></video>',
        clean_html)

    # replace <img src> for webm with <video> - treat them like a GIF (autoplay, but initially muted)
    clean_html = sub_skipping(
        _embedded_media_re('webm'),
        r'<video class="responsive-video" controls preload="auto" autoplay muted loop playsinline disablepictureinpicture><source src="\1" type="video/webm"></video>',
        clean_html)

    # replace <img src> for mp3 with <audio>
    clean_html = sub_skipping(_embedded_media_re('mp3'),
                              r'<audio controls><source src="\1" type="audio/mp3"></audio>', clean_html)

    # replace the 'static' for images hotlinked to fandom sites with 'vignette'
    clean_html = sub_skipping(_FANDOM_HOTLINK_RE,
                              r'<img alt="\1" loading="lazy" src="https://vignette.wikia.nocookie.net', clean_html)

    # replace ruby markdown like {漢字|かんじ}
    clean_html = sub_skipping(_RUBY_RE, r'<ruby>\1<rp>(</rp><rt>\2</rt><rp>)</rp></ruby>', clean_html)

    # replace :emoji: with images: `emoji` when the caller gives one (remote content: its author's instance's,
    # spec 2026-12-10-mastodon-custom-emoji), else every one we know (local content)
    if emoji is None:
        emoji = get_emoji_replacements() if test_env is False else None
    clean_html = replace_emoji(clean_html, emoji)

    # bring back the <code> snippets
    clean_html = pop_code(code_snippets, clean_html, code_placeholder)

    # Pre-escape angle brackets that aren't valid HTML tags before BeautifulSoup parsing
    # We need to distinguish between:
    # 1. Valid HTML tags (allowed or disallowed) - let BeautifulSoup handle them
    # 2. Invalid/non-HTML content in angle brackets - escape them
    def escape_non_html_brackets(match):
        tag_content = match.group(1).strip().lower()
        if tag_content == '':
            return f"&lt;{match.group(1)}&gt;"
        # Handle closing tags by removing the leading slash before extracting tag name
        if tag_content.startswith('/'):
            words = tag_content[1:].split()
        elif tag_content.endswith('/'):
            words = tag_content[:-1].split()
        else:
            words = tag_content.split()
        # words is empty when the brackets name no tag at all: '</>' strips to
        # '', and ''.split() is []. Taking words[0] there raised IndexError, so
        # a three-character string in any federated post, comment or profile was
        # an unhandled 500 on the ingest path. An empty tag name matches nothing
        # in html_tags below, so the content is escaped as text - the same
        # treatment the tag_content == '' guard above gives '<>'.
        tag_name = words[0] if words else ''

        # Check if this looks like a valid HTML tag (allowed or not)
        # Valid HTML tags have specific patterns
        html_tags = ['a', 'abbr', 'acronym', 'address', 'area', 'article', 'aside', 'audio', 'b', 'bdi', 'bdo', 'big',
                     'blockquote', 'body', 'br', 'button', 'canvas', 'caption', 'center', 'cite', 'code', 'col',
                     'colgroup', 'data', 'datalist', 'dd', 'del', 'details', 'dfn', 'dialog', 'dir', 'div', 'dl', 'dt',
                     'em', 'embed', 'fieldset', 'figcaption', 'figure', 'font', 'footer', 'form', 'frame', 'frameset',
                     'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'head', 'header', 'hr', 'html', 'i', 'iframe', 'img', 'input',
                     'ins', 'kbd', 'label', 'legend', 'li', 'link', 'main', 'map', 'mark', 'meta', 'meter', 'nav',
                     'noframes', 'noscript', 'object', 'ol', 'optgroup', 'option', 'output', 'p', 'param', 'picture',
                     'pre', 'progress', 'q', 'rp', 'rt', 'ruby', 's', 'samp', 'script', 'section', 'select', 'small',
                     'source', 'span', 'strike', 'strong', 'style', 'sub', 'summary', 'sup', 'svg', 'table', 'tbody',
                     'tg-spoiler', 'td', 'template', 'textarea', 'tfoot', 'th', 'thead', 'time', 'title', 'tr', 'track',
                     'tt', 'u', 'ul', 'var', 'video', 'wbr']

        if tag_name in html_tags:
            # This is a valid HTML tag - let BeautifulSoup handle it (it will remove if not allowed)
            return match.group(0)
        else:
            # This doesn't look like a valid HTML tag - escape it
            return f"&lt;{match.group(1)}&gt;"

    html = re.sub(r'<([^<>]+?)>', escape_non_html_brackets, clean_html)

    # Parse the HTML using BeautifulSoup
    soup = BeautifulSoup(html, 'html.parser')

    if not test_env:
        instance_domains = fediverse_domains()
    else:
        instance_domains = []

    # Filter tags, leaving only safe ones
    for tag in soup.find_all():
        # If the tag is not in the allowed_tags list, remove it and its contents
        if tag.name not in allowed_tags:
            tag.extract()
        else:
            # Filter and sanitize attributes
            allowed_attrs = ['href', 'src', 'alt', 'class', 'id']
            # Add image-specific attributes for enhanced-images markdown extra
            if tag.name == 'img':
                allowed_attrs.extend(['width', 'height', 'align', 'title', 'data-enhanced-img'])
                if tag.attrs.get('referrerpolicy') == 'no-referrer':   # replace_emoji's; no other value
                    allowed_attrs.append('referrerpolicy')

            if tag.name == 'video':
                allowed_attrs.extend(['controls', 'loop', 'preload', 'autoplay', 'muted', 'playsinline',
                                      'disablepictureinpicture'])

            if tag.name == 'source':
                allowed_attrs.extend(['type'])

            if tag.name == 'ol':
                allowed_attrs.extend(['start'])

            if tag.name == 'input':
                allowed_attrs.extend(['type', 'checked', 'disabled'])
                # only allow checkboxes (from markdown task lists), strip any other input type
                if tag.attrs.get('type') != 'checkbox':
                    tag.extract()
                    continue

            if tag.name in ['th', 'td']:
                allowed_attrs.extend(['style'])

            for attr in list(tag.attrs):
                if attr not in allowed_attrs:
                    del tag[attr]
            # Scheme-check `src`, the same way `href` is checked below.
            #
            # `src` is on allowed_attrs for EVERY element and used to be
            # scheme-checked nowhere, so <img src="javascript:alert(1)">
            # survived sanitisation verbatim - safe only because no current
            # browser executes it, which is an argument about browsers rather
            # than about filtering. allowed_tags carries no iframe/object/embed/
            # svg, so src is loadable on img, video and source and nowhere else,
            # but the check is applied wherever the attribute survives rather
            # than to a hardcoded list of three: the attribute filter above is
            # what decides where src can appear, and this should not have to be
            # kept in step with it by hand.
            #
            # Same helper and same normalisation as the href path, differing
            # only in the scheme set: UNSAFE_SRC_SCHEMES permits `data:`, which
            # href blocks. The reasoning for that difference is at
            # UNSAFE_SRC_SCHEMES.
            #
            # A rejected src is blanked, matching what the href path does with a
            # rejected href: the element stays, its URL goes nowhere. An
            # accepted src is kept exactly as it arrived - the normalisation
            # decides, it does not rewrite.
            if tag.attrs.get('src') is not None and has_unsafe_url_scheme(tag['src'], UNSAFE_SRC_SCHEMES):
                tag['src'] = ''
            # Unwrap Mastodon's hidden URL fragments: without them the link's text is not its address
            if tag.name == 'span' and 'class' in tag.attrs and ('invisible' in tag.attrs['class'] or
                                                                'ellipsis' in tag.attrs['class']):
                tag.unwrap()
            # Add nofollow and target=_blank to anchors
            if tag.name == 'a' and tag.attrs.get('href') is not None:
                if not tag.attrs.get('href', "").startswith("#"):
                    tag.attrs['rel'] = 'nofollow ugc'
                    tag.attrs['target'] = a_target
                    # The scheme test comes FIRST, and is has_unsafe_url_scheme
                    # rather than furl(...).scheme: furl does not perform the
                    # WHATWG normalisation a browser performs before reading a
                    # scheme, so it saw no javascript scheme in
                    # href=" javascript:alert(1)" or href="java<LF>script:..."
                    # and left the attribute intact - stored XSS on every piece
                    # of federated content. Testing the scheme before the host
                    # also means a hostile href can never reach rewrite_href.
                    #
                    # A rejected href is blanked, which is what this function
                    # already did for an unpadded javascript: URL. An ACCEPTED
                    # href is kept exactly as it arrived: the normalisation
                    # above decides, it does not rewrite. Every browser applies
                    # the same normalisation itself when it follows the link, so
                    # rewriting would change stored content for no gain.
                    #
                    # `src` is checked too, a few lines above, against
                    # UNSAFE_SRC_SCHEMES rather than this set - same helper,
                    # same normalisation, one scheme's difference.
                    if has_unsafe_url_scheme(tag['href']):
                        tag['href'] = ''
                    elif url_host(tag['href']) in instance_domains:
                        # url_host, not furl(...).host: furl raises ValueError on
                        # a host it cannot parse, and an unguarded call here made
                        # one malformed anchor fail the whole document to render.
                        tag['href'] = rewrite_href(tag['href'])
                else:
                    # This is a same-page anchor - a footnote, give unique suffix for href
                    tag.attrs['href'] = tag.attrs.get('href', '') + '-' + fn_string
            # Add unique suffix for footnote id's
            if 'class' in tag.attrs and 'footnote-ref' in tag.attrs.get('class'):
                tag.attrs['id'] = tag.attrs.get('id', '') + '-' + fn_string
            if tag.name == 'li' and tag.attrs.get('id', '').startswith('fn-'):
                tag.attrs['id'] = tag.attrs.get('id', '') + '-' + fn_string
            # Add loading=lazy to images
            if tag.name == 'img':
                tag.attrs['loading'] = 'lazy'
            if tag.name == 'table':
                tag.attrs['class'] = 'table'

    # Links to a local-only host of this site are stored on `link_base`, the federating owner's (the canonical one when
    # none is given; spec §3.5, plan C3); test_env reads no domains, like fediverse_domains above
    return str(soup) if test_env else canonicalise_links(str(soup), link_base)


def escape_non_html_angle_brackets(text: str) -> str:
    placeholder = gibberish(10)
    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Escape <...> unless they look like valid HTML tags
    def escape_tag(match):
        tag_content = match.group(1).strip().lower()
        # Handle closing tags by removing the leading slash before extracting tag name
        words = tag_content[1:].split() if tag_content.startswith('/') else tag_content.split()
        # Same defect as escape_non_html_brackets, plus one more case: this
        # function has no empty-content guard, so '< >' raised IndexError here
        # as well as '</>'. An empty tag name is in neither allowed_tags nor
        # emoticons and matches no LINK_PATTERN, so the content is escaped as
        # text, which is what it is.
        tag_name = words[0] if words else ''
        emoticons = ['3', # heart
                     '\\3', # broken heart
                     '|:‑)', # santa claus *<|:‑)
                     ':‑|' # dumb, dunce-like
                     ]
        if tag_name in allowed_tags or LINK_PATTERN.match(tag_content) or tag_content in emoticons:
            return match.group(0)
        else:
            return f"&lt;{match.group(1)}&gt;"

    bracket_regex = re.compile(r'<([^<>\n]+?)>', re.M)
    text = re.sub(bracket_regex, escape_tag, text)

    # Step 3: Restore code blocks
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text

def _wrap_emphasis(text: str, width: int, opening: str, closing: str) -> str:
    """re.sub(r"(D|U)(?=\\S)(.+?)(?<=\\S)\\1", opening + r"\\2" + closing, text, flags=re.S), D being `width`
    asterisks and U `width` underscores, without the regex.

    The regex scanned to the end of the text from every opening delimiter that had no closing one after it:
    64 KiB of '**x ' took 12 s. The matches it makes are these: from an opening delimiter followed by a non-space,
    the first matching delimiter after at least one character that follows a non-space. If an opening delimiter
    has no such closing one, no later opening delimiter of the same kind has one either, so that kind is not
    looked for again; the other kind still is."""
    delimiters = ('*' * width, '_' * width)
    closings = {delimiter: [match.start() for match in re.finditer(r'(?<=\S)(?=' + re.escape(delimiter) + ')', text)]
                for delimiter in delimiters}
    openings = re.finditer(r'(?=(' + '|'.join(re.escape(d) for d in delimiters) + r')\S)', text)
    pieces, position, exhausted = [], 0, set()
    for opening_match in openings:
        start, delimiter = opening_match.start(), opening_match.group(1)
        if start < position or delimiter in exhausted:
            continue
        candidates = closings[delimiter]
        index = bisect.bisect_left(candidates, start + width + 1)
        if index == len(candidates):
            exhausted.add(delimiter)
            continue
        end = candidates[index]
        pieces.append(text[position:start] + opening + text[start + width:end] + closing)
        position = end + width
    pieces.append(text[position:])
    return ''.join(pieces)


def handle_bold_em(text: str) -> str:
    """
    Handles properly assigning <strong> tags to **bolded** words in markdown even if there are **two** of them in the
    same sentence.
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Wrap **bold** sections with <strong></strong>
    # First, sub any that are both italics and bold
    text = _wrap_emphasis(text, 3, '<em><strong>', '</strong></em>')

    # Second, sub any that are just bold
    text = _wrap_emphasis(text, 2, '<strong>', '</strong>')

    # Step 3: Restore code blocks
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_escaped_angle_brackets(text: str) -> str:
    """
    Handles cases where users try to escape the < and > characters with a leading slash "\" ironically leading to them
    not being rendered properly.
    """

    placeholder = gibberish(10)
    
    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Replace \< and \> with just < or > instead
    text = re.sub(r"\\([<>])", r"\1", text)

    # Step 3: Restore code blocks
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


# An <img ...> tag, up to the first '>' after it. In any case and across lines, as the HTML parser reads it: <img.+?>
# missed <IMG src=...> and an <img whose attributes start on the next line, and both loaded on the pages that render
# with allow_img=False. Without a '>' after one '<img' there is none after a later one, so the skip alternative (no
# group) takes the rest instead of each scanning it again: 5 s per 64 KiB line.
_IMG_TAG_RE = re.compile(r"(<img[\s\S]+?>)|<img[\s\S]*", re.IGNORECASE)


def escape_img(raw_html: str) -> str:
    """Prevents embedding images for places where an image would break formatting."""

    raw_html = sub_skipping(_IMG_TAG_RE, r"<code><image placeholder></code>", raw_html)

    return raw_html


# [!c@host](url), [@u@host](url) or [~f@host](url) as \[((!|@|~).*?)\]\(.*?\) matched it. That pattern retried
# every later '](' when no ')' followed the first, though none can follow a later one either: the atomic group
# commits to the first. A start that fails leaves nothing for a later start on the line, so the skip alternative
# ends the line. A line of '[!' took 12 s per 64 KiB.
_LEMMY_AUTOCOMPLETE_RE = re.compile(r"\[((!|@|~)(?>.*?(?=\]\()))\]\(.*?\)|\[[!@~][^\n]*")


def handle_lemmy_autocomplete(text: str) -> str:
    """
    Handles markdown formatted links that are in the format that lemmy autocompletes users/communities to and replaces
    them with instance-agnostic links.

    Lemmy autocomplete format:
        [!news@lemmy.world](https://lemmy.world/c/news)
    Convert this to:
        !news@lemmy.world

    ...which will be later converted to an instance-local link
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: ID all the markdown-formatted links and check the part in [] if it matches comm/person/feed formats
    def sub_non_formatted_actor(match):
        if match.lastindex is None:
            return match.group(0)   # the skip alternative: no link starts here or later on the line
        bracket_part = match.group(1)
        if re.match(COMMUNITY_PATTERN, bracket_part):
            return bracket_part
        elif re.match(PERSON_PATTERN, bracket_part):
            return bracket_part
        elif re.match(FEED_PATTERN, bracket_part):
            return bracket_part
        return match.group(0)

    text = _LEMMY_AUTOCOMPLETE_RE.sub(sub_non_formatted_actor, text)

    # Step 3: Restore code blocks
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_lemmy_spoilers(text: str) -> str:
    """
    Handles the block spoiler syntax inherited from lemmy
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_html(text, placeholder)

    # Step 2: Regex stuff
    spoiler_opening = re.compile(r'^<p>:{3}\sspoiler\s+?(\S.+?)?</p>$', re.M)
    spoiler_closing = re.compile(r'^<p>:{3}\s*?</p>$', re.M)

    # Step 3: Count the number of openings and closings so that we know we are closing each html tag we open
    num_openings = re.findall(spoiler_opening, text)
    num_closings = re.findall(spoiler_closing, text)

    # Step 4: If the number of openings and closings match, make the html substitutions
    # If they don't match, then process the block spoilers in allowlist_html instead (can't nest spoilers, more quirks)
    if len(num_openings) == len(num_closings):
        text = spoiler_opening.sub(r'<details><summary>\1</summary><div class="spoiler_block symmetric">', text)
        text = spoiler_closing.sub(r'</div></details>', text)

    # Step 5: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_naked_spoilers(text: str) -> str:
    """
    Makes lemmy spoiler blocks without a summary block actually work
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Regex stuff
    empty_spoilers = re.compile(r'^:{3}\sspoiler[ ]*?$', re.M)
    text = empty_spoilers.sub('::: spoiler Spoiler', text)

    # Step 3: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_spoiler_spacing(text: str) -> str:
    """
    Inserts a blank line in the markdown after a spoiler block opening (see #1612)
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Regex stuff
    spoiler_opening = re.compile(r'^:{3}\sspoiler\s+?(\S.+?)?$', re.M)
    spoiler_closing = re.compile(r'^:{3}\s*?$', re.M)
    text = spoiler_opening.sub(r'::: spoiler \1\n', text)
    text = spoiler_closing.sub(r'\n:::\n', text)

    # Step 3: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


_WHITESPACE = re.compile(r'\s')


def _markdown_images(text: str) -> list:
    """(start, end, alt, link) for each ![alt](link) that re.sub over !\\[(.*?)\\]\\((\\S*?)\\) replaced, left to right.

    That regex retried every '](' on the line from every '![', and for each one scanned the rest of the word
    after it looking for ')': cubic, 11 s for 4 KiB of '![]('. The matches it makes are these: from a '![', the
    first '](' on the same line whose word (the run of non-space characters it starts) holds a ')' after it; the
    alt is what lies between, the link is the word up to that first ')'. A '](' later in a word that holds no ')'
    cannot do better, so the next candidate is after the word; and when a '![' finds nothing, no later '![' on its
    line can, so the search moves to the next line."""
    matches, position, length = [], 0, len(text)
    # The candidates only move right, so the whitespace found for one serves every later one before it: searching
    # again from each '](' scanned the same run to the end of the text, 0.4 s for 25,000 characters of '![a](b)'.
    word_end = -1
    while True:
        start = text.find('![', position)
        if start == -1:
            return matches
        line_end = text.find('\n', start)
        line_end = length if line_end == -1 else line_end
        bracket = text.find('](', start + 2, line_end)
        while bracket != -1:
            if word_end < bracket + 2:
                space = _WHITESPACE.search(text, bracket + 2)
                word_end = space.start() if space else length
            close = text.find(')', bracket + 2, word_end)
            if close != -1:
                matches.append((start, close + 1, text[start + 2:bracket], text[bracket + 2:close]))
                position = close + 1
                break
            bracket = text.find('](', word_end, line_end)
        else:
            position = line_end


def handle_video_embeds(text: str) -> str:
    """
    Takes markdown video embedding format and turns it into html.
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Function to handle each ![alt](link)
    def sub_video_markdown(whole, alt_text, link):
        if is_video_url(link):
            output = ('<video class="responsive-video" muted controls loop ' +
                      'playsinline disablepictureinpicture" preload="metadata">')
            download_text = _('You can download a copy of the file instead.')
            if link.endswith('.webm'):
                output += f'<source type="video/webm" src="{link}"> '
            elif link.endswith('.mp4') or link.endswith('.mov'):
                output += f'<source type="video/mp4" src="{link}"> '

            output += _('Your browser does not support playing HTML5 video.')
            output += " " + f'<a href="{link}" download>' + download_text + '</a>'
            output += " " + _("Here is a description of the content: %s" % alt_text)
            output += '</video>'

            return output
        else:
            # return things unchanged (probably an image link)
            return whole

    # Step 3: Do the matching and substitutions
    pieces, position = [], 0
    for start, end, alt_text, link in _markdown_images(text):
        pieces.append(text[position:start])
        pieces.append(sub_video_markdown(text[start:end], alt_text, link))
        position = end
    pieces.append(text[position:])
    text = ''.join(pieces)

    # Step 4: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def make_quotes_straight(text: str) -> str:
    """
    Don't do the stylized opening and ending quotation marks as part of the smartypants extra inside angle brackets.
    It breaks too many things.
    """

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_html(text, placeholder)

    # Step 2: function to do replacements
    def replace_quotes_in_brackets(match):
        left_dquot = match.group(0).replace('&#8220;', '"')
        right_dquot = left_dquot.replace('&#8221;', '"')
        left_squot = right_dquot.replace("&#8216;", "'")
        right_squot = left_squot.replace("&#8217;", "'")

        return right_squot

    # Step 3: regex stuff
    potential_html = re.compile(r'<([^<>\n]+?)>', re.M)
    text = re.sub(potential_html, replace_quotes_in_brackets, text)

    # Step 4: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


# >!spoiler!<, as >!\s?(.+?)\s?!< matched it. When a start fails, no '!<' ends a spoiler anywhere later on its
# line, so every later start on the line fails too -- except a '>!' that ends the line, whose optional space can
# be the newline itself, carrying it to the next line. The skip alternative ends at the line or just before such
# a '>!'. A line of '>!' took 32 s per 64 KiB.
_REDDIT_SPOILER_RE = re.compile(r'>!\s?(.+?)\s?!<|>![^\n]*?(?=>!\n|\n|\Z)')


def handle_reddit_spoilers(text: str) -> str:
    """Handle reddit-style in-line spoilers >! like this !<"""

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Do the regex matching and substitutions
    text = sub_skipping(_REDDIT_SPOILER_RE, r'<tg-spoiler>\1</tg-spoiler>', text)

    # Step 3: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_blockquotes(text: str) -> str:
    """Handle blockquotes so that special syntax is handled correctly (spoiler blocks, etc.)"""

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Regex to capture all groups of lines preceded by > (roughly based on markdown2 regex)
    md_quotes = re.compile(r'((^[ \t]*>[ \t]?.*(\n|$))+)', re.M)

    # Step 3: Function to do replacements
    def wrap_blockquotes(match):
        contents = match.group(1)

        # Add attribute so that markdown2 later knows to format the contents of this html tag
        output = '<blockquote markdown="1">'

        # Remove one layer of > from the contents since we are directly appending html around it
        strip_leading_angle = re.compile(r'(^[ \t]*>[ \t]?)', re.M)
        contents = strip_leading_angle.sub(r'', contents)

        # Recursively handle blockquotes to deal with more layers of quoting
        if re.search(strip_leading_angle, contents):
            contents = handle_blockquotes(contents)

        output += contents + "</blockquote>\n"

        return output

    # Step 4: Do the regex substitution work
    text = re.sub(md_quotes, wrap_blockquotes, text)

    # Step 5: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def links_with_parens(text: str) -> str:
    """Try to fix links that have trailing parentheses"""

    soup = BeautifulSoup(text, 'html.parser')

    for link in soup.find_all("a"):
        target_url = link.get("href")
        if target_url is None:
            continue  # an <a name=...> has no URL whose parens could need balancing
        following_text = link.next_sibling
        # Plain text only. A Comment (or CDATA, a doctype...) subclasses NavigableString, and rewriting one as a str
        # turned it into visible text (owner ruling 2026-10-14).
        if type(following_text) is not NavigableString:
            following_text = None

        num_left_paren = target_url.count("(")
        num_right_paren = target_url.count(")")

        # The ')' moves into or out of the end of the link's last text node. Rewriting the link's whole content as
        # text instead (link.string = ...) dropped every element inside it -- nested markup and nested links -- and
        # cut the last character off text that did not end in ')' (owner ruling 2026-10-13).
        if following_text and following_text.startswith(")"):
            if num_left_paren - num_right_paren == 1:
                # Link dropped the trailing paren, add it back and remove it from trailing text
                link['href'] = link['href'] + ")"
                following_text.replace_with(following_text[1:])
                link.append(")")
        elif target_url.endswith(")"):
            if num_right_paren - num_left_paren == 1:
                # Trailing paren added to link, strip it and, when the link's text shows it, move it to the
                # trailing text
                link['href'] = link['href'][:-1]
                texts = [node for node in link.descendants if type(node) is NavigableString]
                if texts and texts[-1].endswith(")"):
                    texts[-1].replace_with(texts[-1][:-1])
                    if not following_text:
                        link.insert_after(")")
                    else:
                        following_text.replace_with(")" + following_text)

    better_html = str(soup)

    return better_html


def fix_www_links(text: str) -> str:
    """Add https:// to links that start with www."""

    soup = BeautifulSoup(text, 'html.parser')

    for link in soup.find_all("a"):
        target_url = link.get("href")
        if target_url and target_url.startswith("www."):
            # Add https:// to links that start with www. but don't have a protocol
            link['href'] = "https://" + target_url

    return str(soup)


def handle_better_lists(text: str) -> str:
    """Handles lists that don't have a blank line preceding them."""

    placeholder = gibberish(10)

    # Step 1: Extract inline and block code, replacing with placeholders
    code_snippets, text = stash_code_md(text, placeholder)

    # Step 2: Split the whole entry into each newline
    text_list = text.splitlines()

    # Step 3: Define regex for beginning of line of each list type
    re_numbered_list = re.compile(r'^\d+\.\s+')
    re_bulleted_list = re.compile(r'^-\s+')

    # Step 4: Loop through the lines, inserting an extra entry where needed to help markdown processing
    new_text_list = []  # list that will store processed text, each item is a line of text
    prev_line = ""
    for line in text_list:
        if not prev_line:
            # First line in string
            prev_line = line
            new_text_list.append(line)
            continue

        # Check for bulleted lists preceded by hyphen and space
        if re.search(re_bulleted_list, line) and not re.search(re_bulleted_list, prev_line):
            # First line in a bulleted list, insert a blank line first to make it render correctly
            new_text_list.append("")

        # Check for numbered lists preceded by number(s), period, and then space
        if re.search(re_numbered_list, line) and not re.search(re_numbered_list, prev_line):
            # First line in a numbered list, insert a blank line first to make it render correctly
            new_text_list.append("")

        # End of iteration, add line to processed output and set new prev_line
        new_text_list.append(line)
        prev_line = line

    # Step 5: Join the lines into one string
    text = "\n".join(new_text_list)

    # Step 6: Restore code snippets
    text = pop_code(code_snippets=code_snippets, text=text, placeholder=placeholder)

    return text


def handle_indented_codeblocks(text: str) -> str:
    """Handles some special processing of indented code blocks (disgusting though they may be)"""

    # Stash footnotes since they can inadvertently interfere with indented code blocks
    placeholder = gibberish(10)
    footnote_snippets, text = stash_footnotes(text, placeholder)

    # Stash normal codeblocks
    code_placeholder = gibberish(10)
    code_snippets, text = stash_code_md(text, code_placeholder, ignore_indented=True)

    # Stash lists since nested lists can interfere with indented code blocks
    list_placeholder = gibberish(10)
    list_snippets, text = stash_lists(text, list_placeholder)

    # Regex to capture groups of lines starting with at least four spaces or a tab (ignoring lines with only a \n)
    block_regex = re.compile(r'(^(?: {4,}|\t)[^\r\n]*(?:\r?\n|$))+', re.M)

    def wrap_indented_block(match):
        contents = match.group(0)

        if contents.isspace():
            # This is only whitespace - don't wrap it in a code block
            return contents

        # Add attribute so that markdown2 later knows not to format the contents of this html tag
        output = '<pre><code>'

        # Figure out how much whitespace the first line of the match has - then strip that from the whole match
        firstline = contents.splitlines()[0]
        if firstline.startswith("\t"):
            leading_chars = "\t"
        else:
            leading_chars = "    "

        # Commence stripping
        lines = contents.splitlines(keepends=True)
        new_lines = []
        for line in lines:
            if line.startswith(leading_chars):
                new_lines.append(line.removeprefix(leading_chars))
            elif leading_chars == "\t" and line.startswith("    "):
                # Default to tab = 4 spaces if needed
                new_lines.append(line.removeprefix("    "))
            else:
                # Shouldn't ever get here if we did our regex right, just a fallback
                new_lines.append(line)

        # Join it all back up
        contents = "".join(new_lines)

        # Add the matched group
        output += contents

        # Close the html
        output += '</code></pre>'

        return output

    # Do the regex work
    text = re.sub(block_regex, wrap_indented_block, text)

    # Return the lists
    text = pop_lists(list_snippets, text, list_placeholder)

    # Return the footnotes
    text = pop_footnotes(footnote_snippets, text, placeholder)

    # Return the codeblocks
    text = pop_code(code_snippets, text, code_placeholder)

    return text


# markdown2 2.5.5 reads several constructs in time that grows with the square of their number (or worse), and
# remote markdown has no length cap on ingest. markdown_to_html therefore (a) rewrites each such construct, when a
# text holds enough of it to be slow, into numeric character references markdown2 does not read as markup, and
# (b) renders at most MARKDOWN_RENDER_CAP characters. (a) leaves every ordinary text unchanged -- the trigger
# levels below sit far above anything the markdown tests, the fuzz corpus or this repository's own docs reach
# (tests/test_markdown_to_html.py checks that) -- so their output is byte-identical. A text over a trigger loses
# that construct's markup (its links, its long backtick runs ...) and keeps the characters, which a browser shows
# as before outside code; inside code it shows the reference.
#
# Measured in the test container, 2026-10-13, on 64 KiB of one construct (the markdown_to_html/pump_* fuzz seeds).
# Before: '![a::b](' 32 s, '<img ' 9 s, '![' 7 s, a quoted line 21 s, a run of spaces 21 s; at 16 KiB, '[a](' 4.3 s,
# '[' 3.7 s, a backtick run 2.7 s, '<div ' 1.5 s, '<a ' 1.2 s, '|a' 1.0 s, and the quadratic ones four times as
# slow per doubling. After, each cut to the cap: every pump under 0.6 s (pump_image_links 0.57, pump_quote_depth
# 0.44, pump_bare_urls 0.33, the rest under 0.25). What is left is linear, about 40 microseconds a character for
# the heaviest shapes (64 KiB of '`*', "'`", '# a\n' or '\n=' all render in 1.0-1.1 s at the cap), most of it
# BeautifulSoup reading the output: so the cap is 25,000 characters, not the local form's 50,000, which took
# 2.1 s for those shapes. A 60 s fuzz campaign on markdown_to_html (9,667 inputs, up to 16 KiB) found no input
# slower than a second.

# The most characters of one text markdown_to_html renders; the rest is dropped and '…' put in its place.
MARKDOWN_RENDER_CAP = 25_000
# markdown2's link reader scans from each '[' for its balancing ']' (at most 3000 characters) and from the '(' after
# a ']' for its balancing ')' (to the end of the text), in Python. Past this many characters scanned in all, every
# '[' is written '&#91;'.
MARKDOWN_LINK_SCAN_LIMIT = 1_000_000
_MARKDOWN_LINK_TEXT_SENTINEL = 3000   # markdown2's MAX_LINK_TEXT_SENTINEL
# ... and it rebuilds the whole text for every link and image it makes. Only as many as keep that under this many
# characters copied are given to it; the '[' of each later one is written '&#91;'.
MARKDOWN_LINK_COPY_LIMIT = 50_000_000
# A backtick run longer than this is written as '&#96;' characters: markdown2's code-span regex backtracks over a
# run in time quadratic in its length, and no fence or code span needs more than a handful.
MARKDOWN_MAX_BACKTICK_RUN = 32
# markdown2 tokenises HTML with lazy regexes that, from a '<' they cannot end, run to the end of the line: a '<tag'
# or '<https:' with another '<' before any '>' ('<tag(?:.*?)>' and the autolink regex), a '<!--' with no '-->' and
# a '<?' with no '?>' after it on the line. Past this many characters scanned that way in all, each such '<' is
# written '&lt;', as markdown2 writes a '<' that opens no tag.
MARKDOWN_TAG_SCAN_LIMIT = 1_000_000
# markdown2's table regex backtracks over a line in time proportional to its '|' count times its length (about
# 9 ns a unit: 0.1 s for 500 '|' in 20,000 characters). When the lines' products add up past the first limit, each
# line whose product is past the second has its '|' written '&#124;'. A table row with long cells is about 100,000
# (5 '|' in 20,000 characters, in this repository's own docs); a whole document of them stays far under 20,000,000.
MARKDOWN_PIPE_SCAN_LIMIT = 20_000_000
MARKDOWN_LINE_PIPE_LIMIT = 100_000
# Quote levels past this have their '>' written '&gt;'; markdown2's cost grows faster than the square of the depth.
MARKDOWN_MAX_QUOTE_DEPTH = 32
# For every bare URL markdown2's link-patterns extra links, it searches the whole text again with two regexes
# (its <url> autolink and [text](url) patterns). It is given only as many bare URLs as keep those searches under
# this many characters in all; the rest stay text.
MARKDOWN_AUTOLINK_SCAN_LIMIT = 10_000_000

_MARKDOWN_QUOTE_MARKERS_RE = re.compile(r'^[ \t>]+', re.M)
_MARKDOWN_LONG_BACKTICK_RUN_RE = re.compile('`{%d,}' % (MARKDOWN_MAX_BACKTICK_RUN + 1))
# markdown2's markdown-in-html extra splits the first line of a block tag carrying markdown="1" (handle_blockquotes
# writes <blockquote markdown="1">) after the tag with re.split(r'(.*?<tag.*markdown=.*?>)'), which retries from
# every character after the tag to the end of the line: 2.8 s for 24,000 characters. When more than this many follow
# the tag on its line, the rest goes on the next line first -- the split markdown2 makes itself.
MARKDOWN_IN_HTML_LINE_LIMIT = 2000
# markdown2's breaks extra looks for a hard break with '(?: *\\| {2,})\n', which from every space of a run that no
# newline ends scans the rest of the run: 0.9 s for 12,000 spaces. In such a run, the spaces past this many are
# written '&#32;' (each still a space to a browser).
MARKDOWN_MAX_SPACE_RUN = 64
_MARKDOWN_LONG_SPACE_RUN_RE = re.compile(' {%d,}' % (MARKDOWN_MAX_SPACE_RUN + 1))
# markdown2's block tags (Markdown._block_tags_a), at the start of a line.
_MARKDOWN_BLOCK_TAG_RE = re.compile(
    r'^<(?:blockquote|body|dd|del|div|dl|dt|fieldset|form|h[1-6]|head|hr|html|iframe|ins|li|math|noscript|ol|p|pre|'
    r'script|style|table|tfoot|ul|address|article|aside|canvas|figcaption|figure|footer|header|main|nav|section|'
    r'video)\b[^<>\n]*>', re.M)
_MARKDOWN_IN_HTML_ATTR_RE = re.compile(r'\s+markdown=("1"|\'1\')')   # markdown2's _html_markdown_attr_re


def limit_quote_depth(text: str) -> str:
    """`text` with the '>' that would open a quote level past MARKDOWN_MAX_QUOTE_DEPTH written '&gt;'. A line's
    depth is the number of '>' in its leading run of spaces, tabs and '>', as handle_blockquotes reads it."""
    def limit(match):
        markers, depth = match.group(), 0
        for index, char in enumerate(markers):
            if char == '>':
                depth += 1
                if depth > MARKDOWN_MAX_QUOTE_DEPTH:
                    return markers[:index] + '&gt;' + markers[index + 1:]
        return markers
    return _MARKDOWN_QUOTE_MARKERS_RE.sub(limit, text)


def _neutralise_links(text: str) -> str:
    """`text` with '[' written '&#91;' where markdown2's link reader would be slow on it.

    It scans from each '[' for its balancing ']' (at most _MARKDOWN_LINK_TEXT_SENTINEL characters) and from the
    '(' after a ']' for its balancing ')' (to the end of the text); past MARKDOWN_LINK_SCAN_LIMIT characters in all,
    every '[' is written '&#91;'. And it rebuilds the whole text for every link and image it makes; past
    MARKDOWN_LINK_COPY_LIMIT characters copied, the '[' of each later link -- a '[' whose ']' is followed by '(' or
    '[' -- is written '&#91;', so it stays text."""
    cost, opened, links = 0, [], []
    for match in re.finditer(r'[\[\]]', text):
        if match.group() == '[':
            opened.append(match.start())
        elif opened:
            start = opened.pop()
            cost += min(_MARKDOWN_LINK_TEXT_SENTINEL, match.start() - start)
            if text[match.end():match.end() + 1] in ('(', '['):
                links.append(start)
    cost += sum(min(_MARKDOWN_LINK_TEXT_SENTINEL, len(text) - start) for start in opened)
    opened = []
    for match in re.finditer(r'[()]', text):
        if match.group() == '(':
            opened.append(match.start() if text[match.start() - 1:match.start()] == ']' else None)
        elif opened:
            start = opened.pop()
            cost += 0 if start is None else match.start() - start
    cost += sum(len(text) - start for start in opened if start is not None)
    if cost > MARKDOWN_LINK_SCAN_LIMIT:
        return text.replace('[', '&#91;')
    allowed = MARKDOWN_LINK_COPY_LIMIT // len(text)
    if len(links) <= allowed:
        return text
    pieces, last = [], 0
    for start in sorted(links)[allowed:]:
        pieces += [text[last:start], '&#91;']
        last = start + 1
    return ''.join(pieces) + text[last:]


def _unended_tag_openers(line: str) -> list:
    """The positions in `line` of each '<' markdown2's HTML tokenising scans to the end of the line from (see
    MARKDOWN_TAG_SCAN_LIMIT)."""
    found = []
    next_lt = next_gt = len(line)
    for match in reversed(list(re.finditer(r'[<>]', line))):
        position = match.start()
        if match.group() == '>':
            next_gt = position
            continue
        following = line[position + 1:position + 2]
        if following == '!':
            if line.startswith('<!--', position) and line.find('-->', position + 4) == -1:
                found.append(position)
        elif following == '?':
            if line.find('?>', position + 2) == -1:
                found.append(position)
        elif (following == '/' or following.isascii() and following.isalpha()) and next_lt < next_gt:
            found.append(position)
        next_lt = position
    return found


def _neutralise_tag_scans(text: str) -> str:
    lines = text.split('\n')
    cost, openers = 0, []
    for index, line in enumerate(lines):
        if '<' in line:
            found = _unended_tag_openers(line)
            cost += sum(len(line) - position for position in found)
            openers.append((index, found))
    if cost <= MARKDOWN_TAG_SCAN_LIMIT:
        return text
    for index, found in openers:
        line, pieces, last = lines[index], [], 0
        for position in reversed(found):   # found runs right to left
            pieces += [line[last:position], '&lt;']
            last = position + 1
        lines[index] = ''.join(pieces) + line[last:]
    return '\n'.join(lines)


def _neutralise_pipes(text: str) -> str:
    lines = text.split('\n')
    costs = [line.count('|') * len(line) for line in lines]
    if sum(costs) <= MARKDOWN_PIPE_SCAN_LIMIT:
        return text
    return '\n'.join(line.replace('|', '&#124;') if cost > MARKDOWN_LINE_PIPE_LIMIT else line
                     for line, cost in zip(lines, costs))


def _split_markdown_in_html(match: re.Match, text: str) -> str:
    tag = match.group()
    line_end = text.find('\n', match.end())
    rest = (len(text) if line_end == -1 else line_end) - match.end()
    return tag + '\n' if rest > MARKDOWN_IN_HTML_LINE_LIMIT and _MARKDOWN_IN_HTML_ATTR_RE.search(tag) else tag


def _neutralise_space_runs(text: str) -> str:
    def shorten(match):
        run = match.group()
        if text[match.end():match.end() + 1] in ('\n', '\\', ''):
            return run   # a hard break ends it, and markdown2 reads it in one step
        return run[:MARKDOWN_MAX_SPACE_RUN] + '&#32;' * (len(run) - MARKDOWN_MAX_SPACE_RUN)
    return _MARKDOWN_LONG_SPACE_RUN_RE.sub(shorten, text)


def neutralise_quadratic_markdown(text: str) -> str:
    """`text`, about to be given to markdown2, with each construct markdown2 reads in super-linear time written as
    character references when the text holds enough of it to be slow (see MARKDOWN_RENDER_CAP above), and a long
    line after a markdown="1" block tag moved to the next line, as markdown2 would split it. The identity on ordinary
    markdown."""
    if '[' in text:
        text = _neutralise_links(text)
    text = _MARKDOWN_LONG_BACKTICK_RUN_RE.sub(lambda match: '&#96;' * len(match.group()), text)
    if '<' in text:
        text = _neutralise_tag_scans(text)
        text = _MARKDOWN_BLOCK_TAG_RE.sub(lambda match: _split_markdown_in_html(match, text), text)
    if '|' in text:
        text = _neutralise_pipes(text)
    return _neutralise_space_runs(text)


class _MarkdownAutolinks:
    """LINK_PATTERN as markdown2's link-patterns extra is given it, one per markdown_to_html call: the same
    matches, but only as many of those the extra searches the whole text again for as keep the searches of all its
    calls (it is called once per block) under MARKDOWN_AUTOLINK_SCAN_LIMIT characters. The matches it skips without
    searching -- a URL in a link's [text] or (url), or in triple quotes -- are always given and cost nothing."""
    pattern = _LINK_RE.pattern

    def __init__(self):
        self.remaining = MARKDOWN_AUTOLINK_SCAN_LIMIT

    def finditer(self, text: str):
        # Each search reads the whole text, and from every '[' and '<' up to the end of its line.
        per_link = len(text) + sum(len(line) - match.start()
                                   for line in text.split('\n') for match in re.finditer(r'[\[<]', line))
        for match in LINK_PATTERN.finditer(text):
            start, end = match.span(1)
            skipped = (text[start - 1:start] == '[' and text[end:end + 1] == ']') or text[start - 2:start] == '](' \
                or text[end:end + 2] == '")' or (text[start - 3:start] == '"""' and text[end:end + 3] == '"""')
            if not skipped:
                if self.remaining < per_link:
                    continue
                self.remaining -= per_link
            yield match


# use this for Markdown irrespective of origin, as it can deal with both soft break newlines ('\n' used by PieFed) and hard break newlines ('  \n' or ' \\n')
# ' \\n' will create <br /><br /> instead of just <br />, but hopefully that's acceptable.
def markdown_to_html(markdown_text, anchors_new_tab=True, allow_img=True, a_target="_blank", test_env=False,
                     link_base=None, emoji: dict | None = None) -> str:
    if markdown_text:
        # Cut before anything else, so no stash placeholder exists yet for the cut to split.
        if len(markdown_text) > MARKDOWN_RENDER_CAP:
            markdown_text = markdown_text[:MARKDOWN_RENDER_CAP] + '…'
        if not test_env:   # the HTML is stored and federated: its text names no other host of ours either
            markdown_text = canonicalise_text(markdown_text, link_base)
        markdown_text = limit_quote_depth(markdown_text)

        placeholder = gibberish(10)

        markdown_text = handle_reddit_spoilers(markdown_text)

        # Ironically, need to unescape angle brackets that users escaped in their markdown (e.g. \< becomes <)
        # This prevents it from being garbled by escape_non_html_angle_brackets next
        markdown_text = handle_escaped_angle_brackets(markdown_text)
        # Escape <...> if it's not a real HTML tag to handle situations like https://ani.social/comment/9666667
        markdown_text = escape_non_html_angle_brackets(markdown_text)

        markdown_text = handle_blockquotes(markdown_text) # handle blockquotes ourselves to do it better in some cases
        markdown_text = handle_bold_em(markdown_text)  # Some preprocessing to better handle bold and italics
        markdown_text = handle_better_lists(markdown_text)  # preprocessing to handle lists not preceded by blank line
        markdown_text = handle_lemmy_autocomplete(markdown_text)
        markdown_text = handle_naked_spoilers(markdown_text)
        markdown_text = handle_spoiler_spacing(markdown_text)
        markdown_text = handle_video_embeds(markdown_text)
        markdown_text = neutralise_quadratic_markdown(markdown_text)

        # These need to be the final pre-processing functions prior to converting to html, or code blocks can get mangled
        markdown_text = handle_indented_codeblocks(markdown_text)
        code_snippets, markdown_text = stash_code_html(markdown_text, placeholder)

        try:
            md = markdown2.Markdown(extras={'middle-word-em': False,
                                            'tables': True,
                                            'fenced-code-blocks': None,
                                            'strike': True,
                                            'tg-spoiler': True,
                                            'task_list': True,
                                            'link-patterns': [(_MarkdownAutolinks(), r'\1')],
                                            'breaks': {'on_backslash': True},
                                            'tag-friendly': True,
                                            'smarty-pants': True,
                                            'enhanced-images': True,
                                            'footnotes': True,
                                            'markdown-in-html': True})
            raw_html = md.convert(markdown_text)
            # Apply enhanced image attributes after markdown processing
            raw_html = apply_enhanced_image_attributes(raw_html, md)
        except RecursionError:
            # markdown2 recurses once per nesting level (a blockquote level costs it several frames), so a few
            # hundred nested '>' -- a few hundred bytes -- exhaust the stack. Such a body is refused: nothing renders.
            raw_html = ''
        except TypeError:
            # weird markdown, like https://mander.xyz/u/tty1 and https://feddit.uk/comment/16076443,
            # causes "markdown2.Markdown._color_with_pygments() argument after ** must be a mapping, not bool" error, so try again without fenced-code-blocks extra
            try:
                md = markdown2.Markdown(extras={'middle-word-em': False,
                                                'tables': True,
                                                'strike': True,
                                                'tg-spoiler': True,
                                                'task_list': True,
                                                'link-patterns': [(_MarkdownAutolinks(), r'\1')],
                                                'breaks': {'on_backslash': True},
                                                'tag-friendly': True,
                                                'smarty-pants': True,
                                                'enhanced-images': True,
                                                'footnotes': True})
                raw_html = md.convert(markdown_text)
                # Apply enhanced image attributes after markdown processing
                raw_html = apply_enhanced_image_attributes(raw_html, md)
            except:
                raw_html = ''

        raw_html = pop_code(code_snippets, raw_html, placeholder)

        if not allow_img:
            raw_html = escape_img(raw_html)

        raw_html = handle_lemmy_spoilers(raw_html)
        raw_html = make_quotes_straight(raw_html)
        raw_html = links_with_parens(raw_html)
        raw_html = fix_www_links(raw_html)

        return allowlist_html(raw_html, a_target=a_target if anchors_new_tab else '', test_env=test_env, link_base=link_base,
                              emoji=emoji)
    else:
        return ''


# this function lets local users use the more intuitive soft-breaks for newlines, but actually stores the Markdown in Lemmy-compatible format
# Reasons for this:
# 1. it's what any adapted Lemmy apps using an API would expect
# 2. we've reverted to sending out Markdown in 'source' because:
#    a. Lemmy doesn't convert '<details><summary>' back into its '::: spoiler' format
#    b. anything coming from another PieFed instance would get reduced with html_to_text()
#    c. raw 'https' strings in code blocks are being converted into <a> links for HTML that Lemmy then converts back into []()
def piefed_markdown_to_lemmy_markdown(piefed_markdown: str, link_base=None):
    """Markdown a person wrote, as it is stored and federated: soft breaks made hard (the only difference from
    Lemmy's Markdown), and links to a local-only host of this site moved onto `link_base`, its federating owner's
    base, or the canonical origin when none is given (`canonicalise_text`)."""
    re_breaks = re.compile(r'(\S)(\r\n)')
    lemmy_markdown = re_breaks.sub(r'\1  \2', piefed_markdown)
    return canonicalise_text(lemmy_markdown, link_base)


def markdown_to_text(markdown_text) -> str:
    if not markdown_text or markdown_text == '':
        return ''
    return markdown_text.replace("# ", '')


def html_to_text(html) -> str:
    if html is None or html == '':
        return ''
    soup = BeautifulSoup(html, 'html.parser')
    return soup.get_text()


def _emoji_filter_patterns() -> list[str]:
    """The admin's emoji filter: URL fragments (SQL LIKE syntax) whose emoji are never shown."""
    return emoji_filter_patterns(get_setting('emoji_filter', ''))


def unfiltered_emoji(query):
    """`query` (of Emoji, or with Emoji in it) without the rows the admin's emoji filter excludes."""
    conditions = [~Emoji.url.like(f'%{pattern}%') for pattern in _emoji_filter_patterns()]
    return query.filter(and_(*conditions)) if conditions else query


def emoji_url_filtered(url: str) -> bool:
    """Whether the admin's emoji filter excludes `url`, with the LIKE semantics the queries use."""
    for pattern in _emoji_filter_patterns():
        regex = ''.join('.*' if c == '%' else '.' if c == '_' else re.escape(c) for c in pattern)
        if re.search(regex, url, re.DOTALL):
            return True
    return False


@cache.memoize(timeout=5000)
def get_emoji_replacements():
    # Keyed lowercase: allowlist_html matches tokens case-insensitively and looks the match up lowercased, and
    # remote emoji keep their instance's spelling (':Blobhaj_Knife:').
    # ours win a token several instances have, then the lowest instance id: the one the Emoji tags we send name
    query = db.session.query(Emoji).order_by(Emoji.instance_id.desc(), Emoji.id.desc())
    return {e.token.lower(): e.url for e in unfiltered_emoji(query) if e.token and e.url}


@cache.memoize(timeout=300)
def instance_emoji(instance_id: int) -> dict:
    """One instance's emoji, {lowercased token: url}: what its content and its people's names render with."""
    query = db.session.query(Emoji).filter(Emoji.instance_id == instance_id).order_by(Emoji.id)
    return {e.token.lower(): e.url for e in unfiltered_emoji(query) if e.token and e.url}


def forget_emoji() -> None:
    """Drop the memoised emoji maps, after an Emoji row or the emoji filter changed."""
    cache.delete_memoized(get_emoji_replacements)
    cache.delete_memoized(instance_emoji)


def emoji_img(token: str, url: str) -> str:
    """The <img> a custom emoji is drawn with; `token` (':blobcat:') is its alt text, for screen readers and copying."""
    token, url = html_escape(token, quote=True), html_escape(url, quote=True)
    return (f'<img class="custom-emoji" alt="{token}" title="{token}" src="{url}" '
            f'referrerpolicy="no-referrer">')


def replace_emoji(text: str, emoji: dict | None) -> str:
    """`text` (HTML) with each `:token:` of `emoji` ({lowercased token: url}) drawn as its image. Tokens inside a
    tag (an attribute such as title=":x:") are left alone, so the markup stays well formed."""
    if not emoji or not text:
        return text
    tokens = sorted(emoji, key=len, reverse=True)
    pattern = re.compile('(<[^>]*>)|(' + '|'.join(re.escape(token) for token in tokens) + ')', re.IGNORECASE)
    return pattern.sub(lambda m: m.group(1) or emoji_img(m.group(2), emoji[m.group(2).lower()]), text)


def name_emoji(user) -> Markup:
    """Jinja filter: `user`'s display name, escaped, with a remote user's own instance's custom emoji drawn (the
    ones its actor's tags taught us). A local user's name is only escaped."""
    name = str(markup_escape(user.display_name() or ""))
    if user.is_local() or not user.instance_id:
        return Markup(name)
    return Markup(replace_emoji(name, instance_emoji(user.instance_id)))


EMOJI_IMG_RE = re.compile(r'<img\b[^>]*\bclass="custom-emoji"[^>]*>', re.IGNORECASE)
_EMOJI_ALT_RE = re.compile(r'\balt="(:[A-Za-z0-9_+-]{1,48}:)"')


def emoji_as_text(text: str) -> str:
    """`text` (HTML) with each image replace_emoji drew put back as its `:token:`, for clients that draw it."""
    def token(m):
        alt = _EMOJI_ALT_RE.search(m.group(0))
        return alt.group(1) if alt else m.group(0)
    return EMOJI_IMG_RE.sub(token, text) if text else text


def mastodon_extra_field_link(extra_field: str) -> str:
    """The href of the first anchor in a Mastodon PropertyValue field.

    Returns `extra_field` unchanged when the value carries no anchor with an
    href. A str in every path, so a caller may .strip() the result without
    checking it -- which is what app/activitypub/util.py:648 and :1157 do.

    Both of those call sites reach this function whenever the literal '<a '
    appears in a remote actor's attachment value, which is a substring test and
    not HTML validation. Two remote-controlled inputs used to get past it and
    crash:

      '<a class="x">link</a>'  -> KeyError('href') on tag['href'] here
      'text <a '               -> None here, then AttributeError on the
                                  caller's .strip()

    An anchor without an href does not hide a later one that has it: the first
    href found wins, which is what the callers want from a profile field.
    """
    soup = BeautifulSoup(extra_field, 'html.parser')
    for tag in soup.find_all('a'):
        href = tag.get('href')
        if href is not None:
            return href
    return extra_field


def boost_cache_entries(rows) -> list:
    """Shape (user_id, ap_id, display_name, created_at) rows into the post_boosts cache.

    Kept separate from the query so the stored JSON shape can be tested without
    a database. Input order is preserved; the caller chooses the ordering.
    """
    return [
        {
            'user_id': user_id,
            'ap_id': ap_id if ap_id else '',
            'display_name': display_name,
            'created_at': created_at.isoformat() if created_at else '',
        }
        for user_id, ap_id, display_name, created_at in rows
    ]


def _text_with_whole_links(tag) -> str:
    """`tag`'s text, words apart, each link's text in one piece: Mastodon and Loops mark a hashtag up as
    `#<span>tag</span>` and a mention as `@<span>bob</span>`, which a separator would split into `# tag` (I3)."""
    tag = copy.copy(tag)   # the caller still reads the original's links
    for a in tag.find_all('a'):
        a.replace_with(a.get_text())
    return tag.get_text(separator=" ")


def microblog_content_to_title(html: str) -> Tuple[str, str]:
    title = ''
    link = ''
    if '<h1>' in html.lower():
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup.find_all('h1'):
            text = _text_with_whole_links(tag)
            if len(text) >= 5:
                title = text
                a = tag.find('a', href=True)
                if a:
                    link = a['href']
                break
    elif '<p>' in html:
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup.find_all('p'):
            title = _text_with_whole_links(tag)
            if title and title.strip() != '' and len(title.strip()) >= 5:
                break
    else:
        title = html_to_text(html)
    # one space per run: get_text's separator doubles the space before a link (`album <a>#tag</a>`), and a newline
    # has no place in a title (P4)
    title = ' '.join(title.split())

    period_index = title.find('.')
    question_index = title.find('?')
    exclamation_index = title.find('!')

    # Find the earliest occurrence of either '.' or '?' or '!'
    end_index = min(period_index if period_index != -1 else float('inf'),
                    question_index if question_index != -1 else float('inf'),
                    exclamation_index if exclamation_index != -1 else float('inf'))

    # there's no recognised punctuation
    if end_index == float('inf'):
        if len(title) >= 10:
            title = shorten_string(title, 197)
        else:
            title = '(content in post body)'
        return title.strip(), link

    if end_index != -1:
        if question_index != -1 and question_index == end_index:
            end_index += 1  # Add the ? back on
        if exclamation_index != -1 and exclamation_index == end_index:
            end_index += 1  # Add the ! back on
        title = title[:end_index]

    if len(title) > 150:
        for i in range(149, -1, -1):
            if title[i] == ' ':
                break
        title = title[:i] + ' ...' if i > 0 else ''

    return title.strip(), link


def microblog_title(body_html: str) -> str:
    """The title stored for a microblog post, which has none of its own: taken from its text the way an incoming
    Mastodon Note's is (activitypub.util's microblog branch), so a local one is stored as a remote one would be."""
    title = microblog_content_to_title(body_html or '')[0]
    return ('[Microblog] ' + title if len(title) < 20 else title).strip()[:255]


def _nothing_follows(node, ancestor) -> bool:
    """Whether, from `node` up to `ancestor`, only whitespace text and <br> come after it: `node` ends the text."""
    while node is not ancestor:
        for sibling in node.next_siblings:
            if getattr(sibling, 'name', None) != 'br' and not (isinstance(sibling, NavigableString) and not sibling.strip()):
                return False
        node = node.parent
    return True


_VISIBLE_WITHOUT_TEXT = frozenset(('img', 'video', 'audio', 'iframe', 'picture', 'embed', 'object', 'svg', 'canvas', 'hr', 'input'))


def _is_visible_element(tag) -> bool:
    """An element that shows something with no text of its own: media or a rule, not a <br> or an empty wrapper."""
    return tag.name in _VISIBLE_WITHOUT_TEXT


def strip_quote_fallback(html: str, quote_id: str | None) -> str:
    """`html` without the "RE: <link>" a quote's sender adds for software that cannot show quotes (C2): Mastodon's
    `quote-inline` element, and a final `RE: <a href=quote_id>` -- its own paragraph, or the tail of the last one after
    line breaks (Misskey). Text the author wrote is never removed."""
    if not quote_id or not html:
        return html
    soup = BeautifulSoup(html, 'html.parser')
    changed = False
    for element in soup.select('.quote-inline'):
        element.decompose()
        changed = True
    paragraphs = soup.find_all('p', recursive=False)
    if paragraphs:
        last = paragraphs[-1]
        links = last.find_all('a')
        link = links[-1] if links else None
        before = link.previous_sibling if link is not None else None
        if (link is not None and link.get('href') == quote_id
                and _nothing_follows(link, soup)   # to the end of the post, not just of its last <p>
                and isinstance(before, NavigableString) and before.strip() == 'RE:'):
            previous = before.previous_sibling
            link.decompose()
            before.extract()
            while previous is not None and (getattr(previous, 'name', None) == 'br' or
                                            (isinstance(previous, NavigableString) and not previous.strip())):
                earlier = previous.previous_sibling
                previous.extract()
                previous = earlier
            if not last.get_text().strip() and last.find(_is_visible_element) is None:
                last.decompose()
            changed = True
    return str(soup) if changed else html


def microblog_content_to_link(html: str, exclude: str, skip: str | None = None, tagged=()):
    """The first link in a microblog post's body that is its link: not on the author's host (`exclude`), not the
    quoted post (`skip`, C2), and not a mention or a hashtag. Those are the links the post names in its `tag` list
    (`tagged`), and the links whose text starts with @ or # (a mention a peer did not tag); a mention of someone on
    another server made the post a link to their profile (federation contracts §6.2)."""
    soup = BeautifulSoup(html, "html.parser")

    for link in soup.find_all("a"):
        try:
            host = furl(link.get("href")).host
        except ValueError:  # an href furl cannot parse (an unbalanced IPv6 bracket) names no page to link to
            continue
        if link.get("href") in tagged or link.get_text().strip().startswith(('@', '#')):
            continue
        if link.get("href") != skip and host != exclude:  # C2: skip is the quoted id
            return link.get("href")
    return None


def tagged_hrefs(note) -> set:
    """The hrefs of the mentions and hashtags a post names in its `tag` list (a dict or a list of them)."""
    tags = note.get('tag') if isinstance(note, dict) else None
    tags = [tags] if isinstance(tags, dict) else tags if isinstance(tags, list) else []
    return {tag['href'] for tag in tags
            if isinstance(tag, dict) and tag.get('type') in ('Mention', 'Hashtag') and isinstance(tag.get('href'), str)}


def first_paragraph(html):
    soup = BeautifulSoup(html, 'html.parser')

    # Get all <p> tags, but ignore any that are inside a <details> tag (spoiler block)
    paragraphs = [paragraph for paragraph in soup.find_all('p')
                      if not paragraph.find_parent('details')]

    if paragraphs:
        first_para = paragraphs[0]
        if first_para.text.strip() == 'Summary' or \
                first_para.text.strip() == '*Summary*' or \
                first_para.text.strip() == 'Comments' or \
                first_para.text.lower().startswith('cross-posted from:'):
            if len(paragraphs) > 1:
                second_paragraph = paragraphs[1]
                # D1381. This branch returned the same construction as the line
                # below WITHOUT allowlist_html, and the result is rendered
                # `{{ first_paragraph(post.body_html) | safe }}` in four post
                # teaser macros -- the feed listing.
                #
                # `.text` DECODES entities, so a body carrying
                # `&lt;img src=x onerror=alert(1)&gt;` -- which is exactly what
                # allowlist_html produces from an author who typed a literal
                # `<img ...>` -- came back out as live markup:
                #
                #     second.text = '<img src=x onerror=alert(1)>'
                #     returned    = '<p><img src=x onerror=alert(1)></p>'
                #
                # Reached by any author: the branch needs a first paragraph of
                # `Summary`, `*Summary*`, `Comments`, or one starting
                # `cross-posted from:`, all of which they write.
                return allowlist_html(f'<p>{second_paragraph.text}</p>')
        return allowlist_html(f'<p>{first_para.text}</p>')
    else:
        return ''


def community_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first: a placeholder of letters and digits right after a handle was read as more of its host.
    code_placeholder = '\x00' + gibberish(10)
    link_placeholder = '\x00' + gibberish(10)
    tag_placeholder = '\x00' + gibberish(10)

    # Stash the <code> portions so they are not formatted
    code_snippets, link = stash_code_html(link, code_placeholder, _ANY_CODE_HTML_RE)

    # Stash the existing links so they are not formatted
    link_snippets, link = stash_link_html(link, link_placeholder, _ANY_LINK_HTML_RE)

    # Stash every other tag, so a handle in an attribute value (an image's alt text) is not formatted
    tag_snippets, link = stash_code_html(link, tag_placeholder, _ANY_TAG_HTML_RE)

    pattern = COMMUNITY_PATTERN
    server = r'<a href="' + origin + r'/community/lookup/'
    link = re.sub(pattern, server + r'\g<1>/\g<2>">' + r'!\g<1>@\g<2></a>', link)

    # Bring back the tags, then the links
    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


def feed_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first: a placeholder of letters and digits right after a handle was read as more of its host.
    code_placeholder = '\x00' + gibberish(10)
    link_placeholder = '\x00' + gibberish(10)
    tag_placeholder = '\x00' + gibberish(10)

    # Stash the <code> portions so they are not formatted
    code_snippets, link = stash_code_html(link, code_placeholder, _ANY_CODE_HTML_RE)

    # Stash the existing links so they are not formatted
    link_snippets, link = stash_link_html(link, link_placeholder, _ANY_LINK_HTML_RE)

    # Stash every other tag, so a handle in an attribute value (an image's alt text) is not formatted
    tag_snippets, link = stash_code_html(link, tag_placeholder, _ANY_TAG_HTML_RE)

    pattern = FEED_PATTERN
    server = r'<a href="' + origin + r'/feed/lookup/'
    link = re.sub(pattern, server + r'\g<1>/\g<2>">' + r'~\g<1>@\g<2></a>', link)

    # Bring back the tags, then the links
    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


def person_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first: a placeholder of letters and digits right after a handle was read as more of its host.
    code_placeholder = '\x00' + gibberish(10)
    link_placeholder = '\x00' + gibberish(10)
    tag_placeholder = '\x00' + gibberish(10)

    # Stash the <code> portions so they are not formatted
    code_snippets, link = stash_code_html(link, code_placeholder, _ANY_CODE_HTML_RE)

    # Stash the existing links so they are not formatted
    link_snippets, link = stash_link_html(link, link_placeholder, _ANY_LINK_HTML_RE)

    # Stash every other tag, so a handle in an attribute value (an image's alt text) is not formatted
    tag_snippets, link = stash_code_html(link, tag_placeholder, _ANY_TAG_HTML_RE)

    # Substitute @user@instance.tld with <a> tags, but ignore if it has a preceding / or [ character
    pattern = PERSON_PATTERN
    server = f'{origin}/user/lookup/'
    replacement = (r'<a href="' + server + r'\g<1>/\g<2>" rel="nofollow noindex">@\g<1>@\g<2></a>')
    link = re.sub(pattern, replacement, link)

    # Bring back the tags, then the links
    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


# <code>...</code>, the leftmost <code> to the first </code> after it. Without a </code> after a <code>, there is
# none after any later one either, so the second alternative (no group) takes the rest of the text in one step
# instead of every later <code> scanning to the end again: 3.6 s for 64 KiB of '<code>'.
_CODE_HTML_RE = re.compile(r'(<code>[\s\S]*?</code>)|<code>[\s\S]*')
# <a href=...</a>, the same shape and the same skip: 2.5 s for 64 KiB of '<a href='.
_LINK_HTML_RE = re.compile(r'(<a href=[\s\S]*?</a>)|<a href=[\s\S]*')
# Any <code> or <a> element, whatever its attributes, for the actor-link filters. allowlist_html keeps class and id
# and keeps attribute order, so a peer's <a class="mention" href=...>, an <a> whose only attribute was dropped,
# and a <code class="language-x"> all reach them; the two patterns above, written for markdown2's own output,
# miss those, and the filters then linked a handle inside an existing link or code span. A start that fails here
# fails for every later one too (each needs a '>' and then a closing tag later still), so the skip takes the rest.
_ANY_CODE_HTML_RE = re.compile(r'(<code\b[^>]*>[\s\S]*?</code>)|<code\b[\s\S]*')
_ANY_LINK_HTML_RE = re.compile(r'(<a\b[^>]*>[\s\S]*?</a>)|<a\b[\s\S]*')
# Any tag, for the actor-link filters, which never rewrite inside one (owner ruling 2026-10-13): a handle in an
# attribute value, such as the alt text markdown2 makes of '![shot of @u@h](img)', was linked and broke the tag
# open. allowlist_html writes '<' and '>' in an attribute value as entities, so a tag is a '<', no '<' or '>', and
# a '>'. Linear: a failed start stops at the next '<', where the next attempt begins.
_ANY_TAG_HTML_RE = re.compile(r'(<[^<>]*>)')


def stash_code_html(text: str, placeholder: str, pattern: re.Pattern = _CODE_HTML_RE) -> tuple[list, str]:
    code_snippets = []

    def store_code(match):
        if match.group(1) is None:
            return match.group(0)   # an unclosed <code>: nothing to stash
        code_snippets.append(match.group(0))
        return f"{placeholder}{len(code_snippets) - 1}$"

    text = pattern.sub(store_code, text)

    return (code_snippets, text)


def stash_code_md(text: str, placeholder: str, ignore_indented: bool = False) -> tuple[list, str]:
    code_snippets = []

    def store_code(match):
        code_snippets.append(match.group(0))
        return f"{placeholder}{len(code_snippets) - 1}$"

    # Closed <code> elements: markdown passes inline HTML through, so the preprocessors that use this must leave a
    # <code> block's lines alone as they leave a fence's (the property tests/fuzz/targets/markdown.py checks)
    text = _CODE_HTML_RE.sub(lambda match: match.group(0) if match.group(1) is None else store_code(match), text)

    # Fenced code blocks (```...```)
    fenced_regex = re.compile(r'^```[^\n]*\n([\s\S]*?)^```[ \t]*$', re.M)
    text = re.sub(fenced_regex, store_code, text)

    if not ignore_indented:
        # Indented code blocks
        text_regex = re.compile(r'(^(?: {4,}|\t)[^\r\n]*(?:\r?\n|$))+', re.M)
        text = re.sub(text_regex, store_code, text)
    
    # Inline code (`...`)
    text = re.sub(r'`[^`\n]+`', store_code, text)

    return (code_snippets, text)


def _restore_snippets(snippets: list, text: str, placeholder: str) -> str:
    """Every '{placeholder}{i}$' in `text` replaced by snippets[i], in one pass over the text.

    It used to be one str.replace over the whole text per snippet, which is the number of snippets times the
    length of the text: 2 s for one preprocessor over 64 KiB of `a` spans, and markdown_to_html runs eight.
    A snippet can hold an earlier snippet's placeholder (stash_code_md lifts inline code after fenced blocks, so an
    inline span can carry a block's), so a restored snippet is restored in turn. An index no snippet has is left
    as it is, as replace() left it."""
    if not snippets:
        return text
    token = re.compile(re.escape(placeholder) + r'(0|[1-9][0-9]*)\$')

    def restore(match):
        index = int(match.group(1))
        return token.sub(restore, snippets[index]) if index < len(snippets) else match.group(0)

    return token.sub(restore, text)


def pop_code(code_snippets: list, text: str, placeholder: str) -> str:
    return _restore_snippets(code_snippets, text, placeholder)


def stash_footnotes(text: str, placeholder: str) -> tuple[list, str]:
    """
    Stash footnote annotations so that they don't conflict with indented code blocks.
    """

    lines = text.splitlines(keepends=True)

    # Regex to catch the beginning of a footnote annotation
    footnote_beginning = re.compile(r'^\[\^.*\]:', re.M)

    # Initialize stuff
    footnote_snippets = []
    temp_footnote = []
    candidate_lines = []
    footnote_continuations = ["\n", "\t", "    "]
    output_lines = []
    extra_line = gibberish(10)

    # Add an extra line onto the end to make iterating easier, just ignore it later
    lines.append(extra_line)

    # Function to help stash a footnote
    def get_placeholder(temp_footnote, len_snippets):
        footnote_text = "".join(temp_footnote)
        placeholder_text = f"{placeholder}{len_snippets}$"
        
        return [footnote_text, placeholder_text]

    # Iterate through lines, handling the different cases
    for line in lines:
        # There are a bunch of different cases we can run into
        if footnote_beginning.match(line):
            # This line begins a new footnote
            if temp_footnote:
                # The previous line was part of another footnote, stash that one before beginning the new one
                footnote_info = get_placeholder(temp_footnote, len(footnote_snippets))
                
                footnote_snippets.append(footnote_info[0])
                output_lines.append(footnote_info[1] + "\n")

                # If there was one or more candidate lines, append that before moving to the new footnote
                if candidate_lines:
                    for candidate_line in candidate_lines:
                        output_lines.append(candidate_line)

                # Stashed footnote, clear these placeholders
                temp_footnote = []
                candidate_lines = []
            
            # Start preserving the new footnote
            temp_footnote = [line]

        elif line == extra_line:
            # This is the last line we added. Deal with any ongoing footnotes and don't include this text in the output
            if temp_footnote:
                # There is an ongoing footnote, stash it
                footnote_info = get_placeholder(temp_footnote, len(footnote_snippets))
                
                footnote_snippets.append(footnote_info[0])
                output_lines.append(footnote_info[1] + "\n")

                # If there was one or more candidate lines, append that before moving to the new footnote
                if candidate_lines:
                    for candidate_line in candidate_lines:
                        output_lines.append(candidate_line)
                
                # Stashed footnote, clear these placeholders
                temp_footnote = []
                candidate_line = ""

        elif not temp_footnote:
            # Previous line was not part of a footnote and this line doesn't start one
            output_lines.append(line)

        elif temp_footnote and not any(line.startswith(prefix) for prefix in footnote_continuations):
            # There is an ongoing footnote, but this line isn't part of one. Stash the footnote and append the lines
            footnote_info = get_placeholder(temp_footnote, len(footnote_snippets))

            footnote_snippets.append(footnote_info[0])
            output_lines.append(footnote_info[1] + "\n")

            # If there was one or more candidate lines, append that before moving on
            if candidate_lines:
                for candidate_line in candidate_lines:
                    output_lines.append(candidate_line)

            # Clear the placeholders
            temp_footnote = []
            candidate_lines = []

            # Append the current line that isn't part of a footnote
            output_lines.append(line)

        elif temp_footnote and any(line.startswith(prefix) for prefix in footnote_continuations):
            # This line potentially continues the ongoing footnote
            
            # If it is just a line of whitespace, keep it provisionally before adding it to the footnote
            if line.isspace():
                candidate_lines.append(line)
                continue

            # This line is more than just whitespace - the footnote continues
            # First, add any candidate lines saved up
            if candidate_lines:
                for candidate_line in candidate_lines:
                    temp_footnote.append(candidate_line)
                candidate_lines = []   # they are the footnote's now; kept, they were written out again after it

            # Then, add the non-whitespace line
            temp_footnote.append(line)

    # Done looping through the text, build the response
    text = "".join(output_lines)

    return (footnote_snippets, text)


def pop_footnotes(footnote_snippets: list, text:str, placeholder: str) -> str:
    for i, footnote in enumerate(footnote_snippets):
        text = text.replace(f"{placeholder}{i}$", footnote)

    return text


def stash_lists(text: str, placeholder: str) -> tuple[list, str]:
    """
    Stash numbered or bulleted lists so they don't interfere with indented code blocks.
    """

    lines = text.splitlines(keepends=True)

    # Regex to catch the beginning of a list
    any_level_list = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
    first_level_list = re.compile(r"^(?:[-*+]|\d+[.)])\s+")

    # Initialize some stuff
    list_snippets = []
    output_lines = []
    line_index = 0

    # Loop through lines
    while line_index < len(lines):
        if not first_level_list.match(lines[line_index]):
            # This is a line that does not match the beginning of a list, don't need a placeholder for it
            output_lines.append(lines[line_index])

            # Iterate the counter and proceed to the next loop
            line_index += 1
            continue

        # Getting here means that this line is the start of a new list
        list_start = line_index

        # Start looking at the following lines to see if they continue the list or not
        line_index += 1
        while line_index < len(lines):
            line = lines[line_index]
            if any_level_list.match(line) or line.startswith(("    ", "\t")):
                # This line continues the list, either as another item or as indented content.
                line_index += 1
            elif line.isspace():
                # Keep blank lines only if followed by indented content in this list item.
                blank_line_start = line_index
                while line_index < len(lines) and lines[line_index].isspace():
                    # Looping through blank lines
                    line_index += 1

                # This conditional is kind of complex, but basically tries to include any line that is part of a list or
                # is indented under a list item as part of the stashed list
                if line_index < len(lines) and (
                    any_level_list.match(lines[line_index])
                    or lines[line_index].startswith(("    ", "\t"))
                ):
                    line_index += 1
                else:
                    # Here we realized that below the blank line is not continuing the list, so just go back to the
                    # blank line and stash
                    line_index = blank_line_start
                    break
            else:
                # Getting here means we have reached the end of a stashable section
                break

        # Getting here means that the list has ended, stash it
        list_snippets.append("".join(lines[list_start:line_index]))

        # Insert the placeholder text to the output text
        output_lines.append(f"{placeholder}{len(list_snippets) - 1}$\n")

    text = "".join(output_lines)

    return (list_snippets, text)


def pop_lists(list_snippets: list, text: str, placeholder: str) -> str:
    return _restore_snippets(list_snippets, text, placeholder)


def stash_link_html(text: str, placeholder: str, pattern: re.Pattern = _LINK_HTML_RE) -> tuple[list, str]:
    link_snippets = []

    def store_link(match):
        if match.group(1) is None:
            return match.group(0)   # an unclosed <a href=: nothing to stash
        link_snippets.append(match.group(0))
        return f"{placeholder}{len(link_snippets) - 1}$"

    text = pattern.sub(store_link, text)

    return (link_snippets, text)


def pop_link(link_snippets: list, text: str, placeholder: str) -> str:
    return _restore_snippets(link_snippets, text, placeholder)


def url_is_parseable(url) -> bool:
    """Whether urlparse() can read `url` at all, without raising.

    This is an INGRESS check, and it exists because the guards that stop
    urlparse's ValueError escaping (domain_from_url, remove_tracking_from_link,
    fixup_url, ...) all return a safe value instead. That is right for those
    functions, but it means "no domain" and "not a URL at all" arrive at their
    callers as the same answer -- so a caller that has to REFUSE an unparseable
    URL cannot tell the two apart from the return value and has to ask here
    first.

    Deliberately narrow: it answers only "does urlparse accept this", not "is
    this a good URL". No scheme check, no host check, no length check -- those
    belong to the callers that want them, and widening this predicate would
    reject legitimate URLs (ports, userinfo, IDN and percent-encoded hosts all
    parse fine and must keep passing). A non-str is not parseable; the empty
    string is, and callers that care about emptiness already say so.
    """
    if not isinstance(url, str):
        return False
    try:
        urlparse(url)
        # domain_from_url parses url.lower(), not the raw string, and every
        # caller of this predicate hands the same string to it. Checking only
        # one of the two would let a string that diverged between them be
        # stored AND skip the banned-domain check, since domain_from_url would
        # return None for it. No divergent shape is known -- raw and lowered
        # agree for every case-changing codepoint in Python's Unicode tables,
        # which tests/test_unparseable_url_ingress.py sweeps -- so this costs
        # nothing today and removes the need to keep re-deriving that.
        urlparse(url.lower())
    except ValueError:
        # The shapes urlparse itself refuses: an unbalanced IPv6 bracket
        # ('https://youtube.com[abc'), two '::' runs in an address, a netloc
        # that fails urllib's NFKC confusability check.
        return False
    return True


def canonical_host(host: str) -> str:
    """`host` in the form a domain or instance ban is stored and compared in.

    An IPv6 literal, bracketed or not, becomes ipaddress's compressed form WITHOUT brackets, because that is how
    every stored name holds one: domain_from_url and inbox_domain store urlparse(...).hostname, which drops them.
    A browser reads [0:0::1], [0:0:0:0:0:0:0:1] and [::1] as one address, so a ban on one spelling has to match
    the others (owner ruling 2026-10-13). Anything else, an IPv4 address or a 'host:port' included, is returned
    unchanged.
    """
    if ':' not in host:
        return host
    literal = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    try:
        return ipaddress.IPv6Address(literal).compressed
    except ValueError:
        return host


def domain_name_from_url(url: str) -> Optional[str]:
    """The Domain.name a link to `url` is filed, blocked and banned under, or None when it has no host.

    The host as urlparse reads it from the lower-cased url, an IPv6 literal in canonical_host's form, a trailing
    dot and a leading 'www.' dropped and youtu.be read as youtube.com.
    """
    if not url:
        # See is_image_url for why this is a conditional. This one does not even
        # reach urlparse: url.lower() on None is AttributeError, which no
        # ValueError handler sees either. None is the answer this already gives
        # for a url whose host it cannot determine, and every caller in app/
        # writes `if domain:` before dereferencing it.
        return None
    try:
        parsed_url = urlparse(url.lower())
    except ValueError:
        # urlparse itself refuses some netlocs a person can put in the URL box:
        # an unbalanced IPv6 bracket ('https://[::1/x'), an address with two
        # '::' runs, or a host that fails its NFKC confusability check. No host
        # could be determined, which is the same answer the hostless case below
        # gives.
        return None
    if not parsed_url.hostname:
        return None
    find_this = canonical_host(parsed_url.hostname.lower().rstrip('.'))   # 'example.com.' is example.com, to a ban too
    if not find_this:
        return None
    if find_this.startswith('www.'):
        find_this = find_this[4:]
    if find_this == 'youtu.be':
        find_this = 'youtube.com'
    return find_this


def domain_from_url(url: str, create=True) -> Domain:
    find_this = domain_name_from_url(url)
    if find_this is None:
        return None
    # The Domain query below raises its own ValueError from the Postgres driver
    # when the host contains a NUL byte; domain_name_from_url's guard is scoped
    # to the parse alone so that it does not swallow that (see
    # tests/test_urlparse_valueerror_guards.py).
    domain = db.session.query(Domain).filter_by(name=find_this).first()
    if create and domain is None:
        domain = Domain(name=find_this)
        db.session.add(domain)
        db.session.commit()
    return domain


def domain_refused(domain: Domain) -> bool:
    """Whether no post may link to `domain`: an admin banned it, or it is a Cloudflare Pages site (*.pages.dev) while
    the `block_pages_dev` setting is on, which it is until an admin turns it off."""
    return bool(domain.banned) or (domain.name.endswith('.pages.dev') and bool(get_setting('block_pages_dev', True)))


def domain_from_email(email: str) -> str:
    if email is None or email.strip() == '':
        return ''
    else:
        if '@' in email:
            parts = email.split('@')
            return parts[-1]
        else:
            return ''


def sanitise_posting_warning(html: str) -> str:
    """A posting warning that is safe to render, cut to its column.

    D1377. `Community.posting_warning` and `Instance.posting_warning` are rendered
    `{{ ...|safe }}` (app/templates/post/post.html:91, :94). That is deliberate --
    a moderator may format the warning -- so the value has to be sanitised where it
    is WRITTEN, which is what every other `|safe` field in this codebase relies on
    (`description_html`, `about_html`, `rules_html` all come out of
    `allowlist_html`). Four writers had no sanitiser at all: the community create
    and edit forms, the admin community form, and the two ActivityPub paths, where
    the warning is whatever a peer published.

    Cut after sanitising because escaping can lengthen the string, and the column
    is `String(512)`. A tag the cut splits is dropped by the browser, and nothing
    that survives `allowlist_html` can execute.
    """
    return allowlist_html(html)[:512]


def community_link_markup(community) -> Markup:
    """A safe `<a>` for a community, for the flash messages that need markup.

    D1376. Four places built this by hand as

        community_name=f'<a href="/c/{community.link()}">{community.display_name()}</a>'

    and handed the result to `Markup(_(...))`. `Markup` marks a string safe, and
    Jinja renders a safe string verbatim -- so `{{ message }}` in base.html put
    both interpolated values straight into the DOM. Neither is safe to put there:
    `display_name()` is `title` (or `title@ap_domain`) and `link()` is `name` or
    `ap_id`, and for a REMOTE community all of those come from the peer's actor
    document, which restricts no characters (fact 797). Measured, the whole
    rendered message for a community whose title a peer set:

        You joined <a href="/c/memes@peer.example"></a><img src=x
        onerror=alert(1)>@peer.example</a>

    `Markup.format` escapes its arguments, which is the construction that cannot
    be got wrong; the four call sites could each be fixed and one of them missed.
    """
    return Markup('<a href="/c/{link}">{name}</a>').format(
        link=community.link(), name=community.display_name())


def shorten_string(input_str, max_length=50):
    if input_str:
        if len(input_str) <= max_length:
            return input_str
        else:
            return input_str[:max_length - 3] + '…'
    else:
        return ''


def shorten_url(input: str, max_length=20):
    if input:
        return shorten_string(input.replace('https://', '').replace('http://', ''), max_length)
    else:
        return ''


def remove_images(html) -> str:
    # Parse the HTML content
    soup = BeautifulSoup(html, 'html.parser')

    # Remove all <img> tags
    for img in soup.find_all('img'):
        img.decompose()

    # Remove all <video> tags
    for video in soup.find_all('video'):
        video.decompose()

    # Return the modified HTML
    return str(soup)


# the number of digits in a number. e.g. 1000 would be 4
def digits(input: int) -> int:
    return len(shorten_number(input))


def decrement_unread_counts(user_ids) -> None:
    """Take one off `User.unread_notifications` for each id in `user_ids`.

    D1360. Three places did this as

        update(User).where(User.id.in_(user_ids))
                    .values({User.unread_notifications: User.unread_notifications - 1})

    and an `IN` list is a SET: the arithmetic runs ONCE per matching user however
    many times their id appears, so an admin with two unread notifications from one
    registration lost one of them and kept a badge for a notification that had been
    marked read. There was no floor either, so a list naming somebody with nothing
    unread drove the count NEGATIVE. Measured through `finalize_user_setup` with an
    admin holding notifications from one registration:

        2 unread  -> 1   (expected 0)
        1 unread  -> 0   (expected 0)
        0 unread  -> -1  (expected 0)

    `user_ids` may hold duplicates and is counted, not de-duplicated. `GREATEST(...,
    0)` is the floor, which is what `app/api/alpha/utils/reply.py`'s single-row
    decrement already had as `AND unread_notifications > 0`.
    """

    for user_id, how_many in Counter(user_ids).items():
        db.session.execute(
            text('UPDATE "user" SET unread_notifications = '
                 'GREATEST(unread_notifications - :how_many, 0) WHERE id = :user_id'),
            {'how_many': how_many, 'user_id': user_id})


def user_access(permission: str, user_id: int, on=None, anywhere: bool = False) -> bool:
    """Whether `user_id` may `permission`: instance-wide, or on `on`'s home domain for a scopable permission. See
    app/permissions.py, which holds the rule and its cache."""
    return permissions.user_access(permission, user_id, on=on, anywhere=anywhere)


def can_moderate(community, user, permission: str = 'moderate all communities') -> bool:
    # D422/D521/D642/D963: the one moderation gate -- a moderator (owners included), or a holder of `permission`, which
    # an action split out of 'moderate all communities' names. Deleting or restoring a whole community is narrower:
    # owner and admins (D615).
    return community.is_moderator(user) or user_access(permission, user.id, on=community)


def can_moderate_at_all(community, user) -> bool:
    """Whether `user` may take any of the moderation actions here, so may reach content they could not otherwise view
    in order to act on it (D22)."""
    return community.is_moderator(user) or user_access('moderate all communities', user.id, on=community) or \
        user_access('remove and restore content', user.id, on=community) or \
        user_access('turn comments off', user.id, on=community)


def may_see_removed(obj, user_id) -> bool:
    """Whether an instance role lets `user_id` open removed content: those who restore it have to find it."""
    return user_access('moderate all communities', user_id, on=obj) or \
        user_access('remove and restore content', user_id, on=obj)


def role_access(permission: str, role_id: int) -> bool:
    has_access = db.session.execute(text('SELECT * FROM "role_permission" as rp ' +
                                         'WHERE rp.role_id = :role_id AND rp.permission = :permission'),
                                    {'role_id': role_id, 'permission': permission}).first()
    return has_access is not None


@cache.memoize(timeout=10)
def community_membership(user: User, community: Community) -> int:
    if community is None:
        return False
    return user.subscribed(community.id)


@cache.memoize(timeout=10)
def feed_membership(user: User, feed: Feed) -> int:
    if feed is None:
        return False
    return feed.subscribed(user.id)


@cache.memoize(timeout=10)
def blocklist_membership(user: User, blocklist: Blocklist) -> int:
    if blocklist is None:
        return False
    return blocklist.subscribed(user.id)


@cache.memoize(timeout=86400)
def communities_banned_from(user_id: int) -> List[int]:
    if user_id == 0:
        return []
    community_bans = db.session.query(CommunityBan).filter(CommunityBan.user_id == user_id).all()
    instance_bans = db.session.query(Community).join(InstanceBan, Community.instance_id == InstanceBan.instance_id).\
        filter(InstanceBan.user_id == user_id).all()
    return [cb.community_id for cb in community_bans] + [cb.id for cb in instance_bans]


def user_banned_from_community(user_id: int, community_id: int) -> bool:
    """D995: the one answer to "is this user banned from this community".

    A community ban or a ban from the community's whole instance, through the
    memoized `communities_banned_from` -- and, because that list is cached for a
    day and a ban arriving by a path that does not invalidate it would leave it
    stale, a fresh read of the CommunityBan row as well (D991).
    """
    if community_id in communities_banned_from(user_id):
        return True
    return db.session.query(CommunityBan).filter_by(user_id=user_id, community_id=community_id).first() is not None


@cache.memoize(timeout=86400)
def communities_banned_from_all_users() -> dict[int, List[int]]:
    """Returns dict mapping user_id to list of community_ids they are banned from."""
    rows = db.session.execute(text("""
        SELECT user_id, ARRAY_AGG(DISTINCT community_id) as community_ids
        FROM (
            SELECT user_id, community_id FROM community_ban
            UNION
            SELECT ib.user_id, c.id as community_id
            FROM instance_ban ib
            JOIN community c ON c.instance_id = ib.instance_id
        ) all_bans
        GROUP BY user_id
    """)).fetchall()

    return {user_id: list(community_ids) for user_id, community_ids in rows}


@cache.memoize(timeout=86400)
def blocked_domains(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(DomainBlock).filter_by(user_id=user_id)
    return [block.domain_id for block in blocks]


@cache.memoize(timeout=86400)
def blocked_communities(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(CommunityBlock).filter_by(user_id=user_id)
    return [block.community_id for block in blocks]


@cache.memoize(timeout=86400)
def blocked_or_banned_instances(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(InstanceBlock).filter_by(user_id=user_id)
    return [block.instance_id for block in blocks] + banned_instances(user_id)


@cache.memoize(timeout=86400)
def blocked_instances(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(InstanceBlock).filter_by(user_id=user_id)
    return [block.instance_id for block in blocks]


@cache.memoize(timeout=86400)
def blocked_users(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(UserBlock).filter_by(blocker_id=user_id)
    return sorted([block.blocked_id for block in blocks])  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=86400)
def blocked_phrases() -> List[str]:
    site = db.session.get(Site, 1)
    # D1429. `site.blocked_phrases` was read outright, so with no Site row this
    # raised `AttributeError: 'NoneType' object has no attribute
    # 'blocked_phrases'` -- and `PostReply.new` two lines above its own
    # `if site is None: site = Site()` calls this, so that default could only
    # ever be reached by a reply with an EMPTY BODY. The row is written by
    # `flask init-db`, and an instance whose migrations have run but whose setup
    # has not can already be delivered to: every incoming post and reply with a
    # body was lost, `Post.new` and `PostReply.new` alike. No row means no
    # blocked phrases, which is the same answer as an empty setting.
    if site and site.blocked_phrases:
        blocked_phrases = []
        for phrase in site.blocked_phrases.split('\n'):
            if phrase != '':
                if phrase.endswith('\r'):
                    blocked_phrases.append(phrase[:-1])
                else:
                    blocked_phrases.append(phrase)
        return blocked_phrases
    else:
        return []


def blocked_referrers() -> List[str]:
    """The referrers the domain the request is on declines registration from (its `auto_decline_referrers`, one per
    line). Not memoised here: each domain's configuration is (app.domain_config)."""
    referrers = domain_config.here('auto_decline_referrers')
    return [referrer for referrer in referrers.split('\n') if referrer != ''] if referrers else []


def block_honey_pot():
    # Return 403 for any IP address that has visited /honey/* too many times. See honey_pot()
    # An onion request has no address of its own (every onion visitor shares the tor container's), so it is never
    # banned by address; honey_pot ends its session instead.
    if is_onion_request():
        return
    if current_user.is_anonymous and g.site.honeypot:
        if app_pkg.state_redis_client.exists(f"ban:{ip_address()}"):
            abort(403)


def instance_community_ids(instance_id) -> List[int]:
    rows = db.session.execute(select(Community.id).where(Community.instance_id == instance_id)).scalars()
    return list(rows)


@cache.memoize(timeout=86400)
def banned_instances(user_id) -> List[int]:
    if user_id == 0:
        return []
    blocks = db.session.query(InstanceBan).filter_by(user_id=user_id)
    return [block.instance_id for block in blocks]


@cache.memoize(timeout=86400)
def silenced_instances() -> List[int]:
    instances = db.session.query(Instance).filter(Instance.silenced == True)
    return [block.id for block in instances]


@cache.memoize(timeout=86400)
def allowed_instance_domains() -> List[str]:
    allowed = db.session.query(AllowedInstances).all()
    return [instance.domain for instance in allowed]


def retrieve_block_list():
    try:
        response = _capped_get('https://raw.githubusercontent.com/rimu/no-qanon/master/domains.txt', timeout=1)
    except:
        return None
    if response and response.status_code == 200:
        return response.text


def retrieve_peertube_block_list():
    try:
        response = _capped_get('https://peertube_isolation.frama.io/list/peertube_isolation.json', timeout=1)
    except:
        return None
    list = ''
    if response and response.status_code == 200:
        response_data = response.json()
        for row in response_data['data']:
            list += row['value'] + "\n"
    response.close()
    return list.strip()


def ensure_directory_exists(directory):
    """Ensure a directory exists and is writable, creating it if necessary.

    Handles absolute and relative paths alike. It previously handled only
    relative ones: it split the argument on '/' and rebuilt the path one
    component at a time starting from '', and an absolute path's split always
    begins with an empty component, so the very first os.mkdir('') raised
    FileNotFoundError before any real directory was created or touched. That
    was unconditional for every absolute path, not an edge case. It stayed
    latent because every caller in app/ happens to pass a relative path
    ('app/static/...'), but this function is used for upload directories and a
    future absolute path would have failed confusingly.

    os.makedirs does the component-at-a-time creation the loop was hand-rolling,
    and exist_ok=True gives the same tolerance of an already-existing directory
    the `if not os.path.isdir(...)` test gave. Relative paths still resolve
    against the working directory - nothing is absolutised here.
    """
    os.makedirs(directory, exist_ok=True)

    # Check if the final directory is writable
    if not os.access(directory, os.W_OK):
        current_app.logger.warning(f"Directory '{directory}' is not writable")


def feed_entry_body(post) -> str | None:
    """What a feed entry says for a post: a content warning stands in for the body, which a reader cannot collapse.
    Its links are on the current storefront."""
    if post.content_warning:
        return f'<p>{html_escape(post.content_warning)}</p>'
    return storefront_html(post.body_html)   # no response rewrite reaches a feed: its links follow the storefront here


def mimetype_from_url(url):
    if not url:
        # See is_image_url for why this is a conditional. Without it,
        # urlparse(None).path is b'' and b''.split('?') raises
        # "TypeError: a bytes-like object is required, not 'str'". None is the
        # same "no mimetype could be determined" answer mimetypes.guess_type
        # gives for an unrecognised path, and every one of the seven RSS
        # callers already writes `if type and not type.startswith('text/')`.
        return None
    try:
        parsed_url = urlparse(url)
    except ValueError:
        # Malformed netloc (unbalanced IPv6 bracket, bad IPv6 literal, or a host
        # urllib rejects under NFKC normalization). No path to guess from, which
        # is the same None mimetypes.guess_type returns for an unrecognised one.
        return None
    path = parsed_url.path.split('?')[0]  # Strip off anything after '?'
    try:
        mime_type, _ = mimetypes.guess_type(path)
    except ValueError:
        # guess_type urlparses the path too, and a path opening '//' has a netloc of its own: the path of the
        # storable 'https://tps://[x/a.png' is '//[x/a.png', an unbalanced bracket. The same None as above.
        return None
    return mime_type


def _split_outside_quotes(text: str, separator: str) -> list:
    """text split at each separator that is not inside a double-quoted string (a backslash escapes in one)."""
    pieces, current, quoted, escaped = [], [], False, False
    for char in text:
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            pieces.append(''.join(current))
            current = []
            continue
        current.append(char)
    pieces.append(''.join(current))
    return pieces


def _parameter_value(value: str) -> str:
    """A parameter value as RFC 9110 section 5.6.6 reads it: a quoted-string loses its quotes and each quoted-pair
    its backslash (section 5.6.4, `\\"` is `"`); a token, or a value whose quotes do not close it, only has its
    quotes stripped, as before."""
    inner = value[1:-1]
    escaped_close = (len(inner) - len(inner.rstrip('\\'))) % 2 == 1   # an odd run of backslashes escapes the last "
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"' and not escaped_close:
        return re.sub(r'\\(.)', r'\1', inner)
    return value.strip('"')


def accepted_media_ranges(accept_header: str) -> list:
    """(media type, parameters, q) for each media range of an Accept header, in order. The media type and the
    parameter names are lowercased and a quoted value is unquoted (_parameter_value); an absent or unreadable q is 1, and q is
    clamped to 0..1 (RFC 9110 section 12.4.2)."""
    ranges = []
    for part in _split_outside_quotes(accept_header, ','):
        pieces = [piece.strip() for piece in _split_outside_quotes(part, ';')]
        media_type = pieces[0].lower()
        if not media_type:
            continue
        params, quality = {}, 1.0
        for piece in pieces[1:]:
            name, _, value = piece.partition('=')
            name, value = name.strip().lower(), _parameter_value(value.strip())
            if name == 'q':
                try:
                    quality = float(value)
                except ValueError:
                    quality = 1.0
                # NaN is unreadable too: it compares false with everything, so clamping would leave it NaN
                quality = 1.0 if quality != quality else min(max(quality, 0.0), 1.0)
            else:
                params[name] = value
        ranges.append((media_type, params, quality))
    return ranges


def is_activitypub_request():
    """Whether the Accept header asks for ActivityPub: it lists application/activity+json or application/ld+json with
    a q-value above 0. A wildcard does not count. (A substring test used to count q=0, which means "not this".)"""
    return any(media_type in AP_MEDIA_TYPES and quality > 0
               for media_type, _params, quality in accepted_media_ranges(request.headers.get('Accept', '')))


def validation_required(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if current_user.verified or not get_setting('email_verification', True):
            return func(*args, **kwargs)
        else:
            return redirect(url_for('auth.validation_required'))

    return decorated_view


def approval_required(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not (current_user.private_key is None and (g.site.registration_mode == 'RequireApplication' or g.site.registration_mode == 'Closed')):
            return func(*args, **kwargs)
        else:
            return redirect(url_for('auth.please_wait'))

    return decorated_view


def trustworthy_account_required(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if current_user.trustworthy() or user_access('exempt from account limits', current_user.get_id()):
            return func(*args, **kwargs)
        else:
            return redirect(url_for('auth.not_trustworthy'))

    return decorated_view


def aged_account_required(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if user_access('exempt from account limits', current_user.get_id()) or not current_user.created_very_recently():
            return func(*args, **kwargs)
        else:
            return redirect(url_for('auth.not_trustworthy'))

    return decorated_view


def login_required_here() -> bool:
    """Whether this storefront requires login to browse (M11): its `private_instance`, a sister's blank one being the
    default domain's (MT7), as the request's `g.site` has it. What app.login_gate and each decorator below ask."""
    return g.site.private_instance is not False


def login_redirect():
    """To the login page, and back again afterwards. A page asked for is where to come back to; the referrer was the
    page before it, and on the login page itself that nested the login URL in its own `next`. A POST came from the page
    the visitor was on. From request.args, not request.full_path: the args are where a query that is not UTF-8 becomes
    a 400."""
    if request.method in ('GET', 'HEAD'):
        query = urlencode(list(request.args.items(multi=True)))
        next_url = f'{request.path}?{query}' if query else request.path
    else:
        next_url = referrer()
    return redirect(url_for('auth.login', next=next_url))


def login_required_if_private_instance(func):
    return login_required_if_private_instance_unless(None)(func)


def login_required_if_private_instance_unless(opens):
    """`login_required_if_private_instance`, except that a logged-out reader is also let through when `opens`, given the
    view's arguments, says so: a members-only domain's page that one member has chosen to make public (their profile,
    app.profile_search). The content warning still comes first. None opens nothing."""
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if is_activitypub_request():
                return func(*args, **kwargs)
            if current_app.config['CONTENT_WARNING'] and request.cookies.get('warned') is None:
                return redirect(url_for('main.content_warning', next=request.path))   # a preview too: it shows nothing
            if current_user.is_authenticated or not login_required_here():
                return func(*args, **kwargs)
            if request.environ.get(PREVIEW_ENVIRON) is not None:   # a customizer's signed preview, as nobody (P8)
                return func(*args, **kwargs)
            if opens is not None and opens(*args, **kwargs):
                return func(*args, **kwargs)
            return login_redirect()

        return decorated_view
    return decorator


def refuse_if_private_instance(func):
    """404 every request to this view while the instance is private.

    D1410 put this rule inline at the top of six RSS views. D1411's commit review found
    the hole that leaves: `show_community_rss`, `show_profile_rss` and `show_topic_rss`
    carry `@cache.cached`, which is ABOVE the function body, so a response cached while
    the instance was public is replayed for up to 600 seconds after an admin makes it
    private -- and an inline check inside the function never runs at all. The same
    arithmetic in reverse leaves a cached 404 answering for ten minutes after an instance
    is made public again.

    As a decorator listed directly under `@bp.route` it is the OUTERMOST wrapper, so it
    runs before `cache.cached` consults its store and the cached body is never reached.
    That is the same "refuse first, then answer conditionally" ordering `index_rss`'s
    comment argues for against its own 304 -- whose `@cache.cached` line is commented out,
    which is why its inline check was enough.

    An RSS reader presents no session and follows no redirect to a login form, so an
    anonymous request gets 404 as `index_rss` writes it. A member's reader gets in with the
    `?token=` of their RSS token (R219, `rss_token_user`); that is the only way in.
    `login_required_if_private_instance` is the right decorator for a route a person opens
    in a browser (D1411 uses it on the embeds); this one is for the machine-readable views.
    """

    @wraps(func)
    def decorated_view(*args, **kwargs):
        if login_required_here() and rss_token_user() is None:  # R219: a member's RSS token opens the feed
            abort(404)
        return func(*args, **kwargs)

    decorated_view.has_own_login_gate = True   # app.login_gate leaves a feed to this
    return decorated_view


def ensure_rss_token(user) -> str:
    """The user's RSS token, created on first use so a private feed can be generated for them."""
    if user.rss_token is None:
        user.rss_token = gibberish(20)
        db.session.commit()
    return user.rss_token


def rss_token_user():
    """The local account whose RSS token this request's `?token=` carries, or None.

    R219 (owner ruling): an RSS reader presents no session, so on a private instance the
    token in the url is how a member's reader gets in; anonymous readers still get 404.
    D1356's rules for the token: a banned or deleted account's token no longer works.
    """
    rss_token = request.args.get('token')
    if not rss_token:
        return None
    # Asked up to three times per RSS request (refuse_if_private_instance, as_rss_reader, local_only_visible_rss), so
    # the answer is kept on g for this request object: g can outlive one request where an app context stays open
    request_now = request._get_current_object()
    kept = g.get('_rss_token_user')
    if kept is None or kept[0] is not request_now:
        kept = g._rss_token_user = (request_now, User.query.filter(
            User.rss_token == rss_token.strip(),
            User.ap_id == None,  # noqa: E711 -- a local account
            User.banned == False,  # noqa: E712
            User.deleted == False).first())  # noqa: E712
    return None if kept[1] is not None and kept[1].access_has_lapsed() else kept[1]


def as_rss_reader(func):
    """Run an RSS view as the account its `?token=` names (rss_token_user), else as an anonymous reader: never as
    the session's user. Listed under `@cache.cached`, so a cached feed depends only on its key, which holds the token
    and not the session; otherwise one member's blocks, NSFW settings and memberships were replayed to every reader
    of the same URL.

    flask-login keeps the request's user in `g._login_user` (login_user sets it the same way); the session's user is
    put back afterwards for whatever runs after the view.
    """
    @wraps(func)
    def decorated_view(*args, **kwargs):
        session_user = g.pop('_login_user', None)
        g._login_user = rss_token_user() or current_app.login_manager.anonymous_user()
        try:
            return func(*args, **kwargs)
        finally:
            g.pop('_login_user', None)
            if session_user is not None:   # else it is looked up again, from the session, if anything asks
                g._login_user = session_user
    return decorated_view


def auth_required_if_private(func):
    """An alpha API view that refuses a caller with no valid token while the instance is private (upstream #1953).

    app.login_gate already refuses such a caller for every /api/ path before the view runs; this is the same rule at the
    view, so it holds wherever the view is reached from. login_required_here() is the fork's test of "private", so a
    sister storefront that inherits the default domain's setting counts (M11, MT7)."""
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if not login_required_here():
            return func(*args, **kwargs)

        # Session-authenticated web users are allowed too - the web UI calls some API endpoints (e.g. image upload from the comment editor) with cookies only
        if current_user.is_authenticated:
            return func(*args, **kwargs)

        # Make sure header is present
        auth = request.headers.get('Authorization')
        if not auth:
            raise Exception("instance_is_private")

        # Make sure credentials valid - raises an exception if it doesn't validate
        authorise_api_user(auth)

        return func(*args, **kwargs)

    return decorated_view


def check_anoobis(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        # app/anoobis.py: who is asked, and the signed pass that lets them through; app/anoobis_gate.py asked already
        outcome = g.get('anoobis_decision') or anoobis_decision()
        if outcome == ANOOBIS_TARPIT:
            return redirect(anoobis_tarpit_url())
        if outcome == ANOOBIS_CHALLENGE:
            return redirect(url_for('main.anoobis', next=request.path))
        return func(*args, **kwargs)

    return decorated_view


def permission_required(permission):
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if user_access(permission, current_user.get_id()):
                return func(*args, **kwargs)
            else:
                # Handle the case where the user doesn't have the required permission
                return redirect(url_for('auth.permission_denied'))

        return decorated_view

    return decorator


def permission_held_anywhere(permission):
    """For a list route a holder scoped to some domains may open: it passes anyone who holds `permission` on any domain,
    and the route filters what it lists to `app.admin.scope.scope_for(permission)` (spec 2026-11-03-rbac-design.md,
    What scoped holders see). tests/test_rbac_lint.py checks each such route asks scope_for."""
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if user_access(permission, current_user.get_id(), anywhere=True):
                return func(*args, **kwargs)
            return redirect(url_for('auth.permission_denied'))

        return decorated_view

    return decorator


def admin_required(func):
    """For the pages only the built-in Admin (and user 1) may reach: roles and grants (RB5)."""
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if current_user.is_authenticated and current_user.is_admin():
            return func(*args, **kwargs)
        return redirect(url_for('auth.permission_denied'))

    return decorated_view


def login_required(csrf=True):
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if request.method in {"OPTIONS"} or current_app.config.get("LOGIN_DISABLED"):
                pass
            elif not current_user.is_authenticated:
                return current_app.login_manager.unauthorized()

            # Validate CSRF token for POST requests
            if request.method == 'POST' and csrf:
                try:
                    validate_csrf(request.form.get('csrf_token',
                                                   request.headers.get('x-csrftoken')))
                except ValidationError:
                    # abort(400), not the bare ValidationError. There is no
                    # CSRFProtect registered on this app, so nothing turned
                    # that into a response and a POST with a missing or stale
                    # token answered 500 with a traceback -- on every route
                    # using this decorator. A stale token is what an ordinary
                    # user gets from a page left open too long, so it is a
                    # request error, not a server error.
                    abort(400, description='The CSRF token is missing or invalid.')

            # flask 1.x compatibility
            # current_app.ensure_sync is only available in Flask >= 2.0
            if callable(getattr(current_app, "ensure_sync", None)):
                return current_app.ensure_sync(func)(*args, **kwargs)
            return func(*args, **kwargs)

        return decorated_view

    # Handle both @login_required and @login_required()
    if callable(csrf):
        # Called as @login_required (csrf is actually the function)
        func = csrf
        csrf = True
        return decorator(func)
    else:
        # Called as @login_required(csrf=False)
        return decorator


def debug_mode_only(func):
    @wraps(func)
    def decorated_function(*args, **kwargs):
        if current_app.debug:
            return func(*args, **kwargs)
        else:
            return abort(403,
                         description="Not available in production mode. Set the FLASK_DEBUG environment variable to 1.")

    return decorated_function


def block_bots(func):
    @wraps(func)
    def decorated_function(*args, **kwargs):
        if not is_bot(request.user_agent.string):
            return func(*args, **kwargs)
        else:
            return abort(403, description="Do not index this.")

    return decorated_function


def is_bot(user_agent) -> bool:
    user_agent = user_agent.lower()
    if 'bot' in user_agent:
        return True
    if 'meta-externalagent' in user_agent:
        return True
    return False


# The admin-configurable redirect policy: which HOSTS is_safe_redirect_target will
# accept, over and above this server itself. Stored in the Setting table (no
# migration), read through the memoized get_setting.
#
# The default is SAME_ORIGIN, and is the value get_setting is asked for whenever
# no row exists -- so an install that upgrades into this feature keeps exactly the
# behaviour it had before, without an admin touching anything. Any value that is
# not one of the four below is also treated as SAME_ORIGIN: this fails closed, so
# a typo, a hand-edited row or a value written by a future version can only ever
# narrow the check, never widen it.
REDIRECT_POLICY_SETTING = 'redirect_policy'
REDIRECT_POLICY_SAME_ORIGIN = 'same_origin'
REDIRECT_POLICY_TRUSTED_SERVERS = 'trusted_servers'
REDIRECT_POLICY_FEDERATED_SERVERS = 'federated_servers'
REDIRECT_POLICY_ALL_REFERRERS = 'all_referrers'


@cache.memoize(timeout=150)
def instance_redirect_allowed(host: str, trusted_only: bool) -> bool:
    """True when `host` is a federated instance a redirect may point at.

    `trusted_only` narrows the answer to instances an admin has marked
    `trusted`; otherwise any instance we know about qualifies.

    Memoized like its siblings instance_banned / instance_online /
    instance_gone_forever, because is_safe_redirect_target runs on every "go
    back" and every `?next=`. None of those siblings answers this question:
    instance_allowed reads the AllowedInstances federation allowlist rather than
    Instance; instance_online adds `dormant` to the test, which is not wanted
    here (see below); and instance_gone_forever would answer it only by relying
    on its "unknown domain -> True" convention, which is a fragile thing for a
    security decision to lean on -- flipping that default, a defensible change
    on its own terms, would silently turn this mode into "any host".
    trusted_instance_ids() returns ids, not domains, so it cannot match a host.

    BANNED and GONE_FOREVER instances are excluded, in both modes:

    * Banned: an admin has declared the instance unwanted and we send it no
      activities. Sending it a *person* -- which is what a redirect does -- is
      strictly worse than sending it an activity, and a redirect to a hostile
      host is exactly the phishing shape this whole check exists to prevent. A
      ban is also a later and more deliberate act than the `trusted` flag, so
      where a row is both banned and trusted, the ban wins.
    * Gone forever: set after ~12 days of unreachability. The row then records
      that nobody has answered on that domain for nearly a fortnight, so it is no
      longer evidence about who *does* answer -- a lapsed domain can be
      re-registered by anyone, and the stale row would hand them our users.

    `dormant` is NOT excluded. It is a transient five-day send-failure state
    that clears itself once the instance responds again; it says nothing about
    who owns the domain, so it is not a reason to refuse a person's own "go
    back".

    Host matching is case-insensitive, done the way every other instance lookup
    in this module does it: the input is lower-cased with inbox_domain() and
    compared to the stored `Instance.domain`, which is written lower-case by the
    same function. That keeps the unique index on `domain` in play on a hot
    path. A row somehow stored with upper-case would not match and the redirect
    would be refused -- failing closed, which is the right direction here.
    """
    if not host:
        return False
    domain = inbox_domain(host.strip())
    if not domain:
        return False
    instance = db.session.query(Instance).filter_by(domain=domain).first()
    if instance is None:
        return False
    if instance.gone_forever:
        return False
    if trusted_only and not instance.trusted:
        return False
    return not instance_banned(domain)


def is_safe_redirect_target(url) -> bool:
    """True when `url` can be handed to `redirect()` under the site's policy.

    This is THE origin check. Every place a user-influenced URL becomes a
    redirect target -- `back()`, and all three of `referrer()`'s sources -- goes
    through it, so there is one implementation and one behaviour.

    Accepted:
      - relative URLs (`/foo`, `foo`, `?x=1`, `#frag`): same-origin by definition.
      - absolute `http://` or `https://` URLs whose HOST is this site's: `SERVER_NAME`
        or any registered storefront domain (`app.storefront.is_local_host`).
      - absolute `http://` or `https://` URLs whose HOST the admin's
        `redirect_policy` setting additionally allows (see below).

    Rejected: any host the policy does not allow, protocol-relative `//host/x`, a
    backslash standing in for the authority slashes, any non-http(s) scheme
    (`javascript:`, `data:`, ...), control characters, and anything `urlparse`
    will not parse.

    THE POLICY WIDENS WHICH HOSTS ARE ACCEPTABLE. IT NEVER CHANGES HOW A URL IS
    PARSED, NOR HOW ITS HOST IS DETERMINED.

    Everything above the `POLICY` marker in the body below is parsing, and runs
    identically in all four modes. Only the host decision underneath it branches.
    That split is what keeps `javascript:`, a control character, an unparseable
    URL and a bare authority rejected even under `all_referrers`, and it is what
    makes userinfo smuggling impossible to use as a disguise: the host every mode
    matches on is `urlparse(...).hostname`, the part after any `@`, which is the
    host the browser will actually navigate to. Under `all_referrers`,
    `https://our.host@evil.example/` IS accepted -- because its real host is
    `evil.example` and that mode accepts every host, not because the userinfo
    fooled anything. Under `trusted_servers` the identical URL is rejected unless
    `evil.example` itself is a trusted instance.

    The four modes, from `redirect_policy` (default `same_origin`):

      same_origin        this server only. What every install had before this
                         setting existed, and what one that has never been
                         configured still gets.
      trusted_servers    plus instances marked `trusted`.
      federated_servers  plus every instance we federate with.
      all_referrers      any host. DANGEROUS -- this is an open redirect by
                         choice, and the admin form says so.

    Consequence worth knowing: this function is no longer pure. Under the default
    it touches the database only for an absolute URL off SERVER_NAME -- a relative
    URL and SERVER_NAME are both decided before anything is read; the registered
    domains are read (cached) next, the setting after that -- but it can query, so
    it needs an app context with a working database, not just a request context.

    Two decisions worth stating, because they are the ones that make this
    different from what it replaces:

    * It compares the parsed HOST, not `SERVER_NAME in url`. The substring form
      that used to guard `referrer()` and two community routes accepts
      `https://evil.example/?x=<SERVER_NAME>` -- the server name is in the query
      string -- and also `https://<SERVER_NAME>@evil.example/`, where everything
      before the `@` is userinfo the browser ignores.

    * `SERVER_NAME` may carry a port (`env.sample` ships `127.0.0.1:5000`), so the
      port is stripped from it before comparing, and the URL's port is IGNORED.
      Ports are a deployment detail -- a dev server on :5000, a public origin on
      :443 behind a proxy -- and a same-host different-port URL requires an
      attacker to already control a service on this very host, at which point a
      redirect is not the weak link. Host identity is the control that matters.
      Requiring an exact port match would instead break "go back" on real
      deployments whose `SERVER_NAME` and public port disagree.

    Scheme mismatch (`http://` to an https site, or the reverse) is ACCEPTED.
    Rejecting it buys nothing: an attacker cannot make `http://<our host>` serve
    their content, so both schemes land on this site either way. PieFed also
    supports `HTTP_PROTOCOL = 'mixed'`, and a Referer legitimately arrives with
    either scheme from behind a TLS-terminating proxy. Every scheme that is
    actually dangerous is not http(s) at all, and those are rejected outright.
    """
    if not isinstance(url, str):
        return False
    candidate = url.strip().translate(URL_STRIPPED_BY_BROWSERS)
    if not candidate:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7f for char in candidate):
        return False
    # WHATWG URL treats a backslash in the authority position as a forward slash,
    # so `/\evil.example` navigates to another origin even though urlparse reports
    # it as an ordinary relative path. Normalise before deciding.
    candidate = candidate.replace('\\', '/')
    try:
        parsed = urlparse(candidate)
        host = parsed.hostname
        parsed.port  # raises ValueError on a port that is not a number in range
    except ValueError:
        # Malformed IPv6 literals ('http://[::1') and out-of-range ports land
        # here. Unparseable is not same-origin.
        return False

    if not parsed.scheme and not parsed.netloc:
        # Relative -- unless it opens with the authority marker. urlparse reports
        # '///evil.example' as the relative path '/evil.example' with no netloc,
        # but a browser reads three-or-more leading slashes as an authority and
        # navigates off-site. Anything starting '//' is not relative here.
        return not candidate.startswith('//')

    if parsed.scheme.lower() not in ('http', 'https'):
        return False

    if not host:
        return False

    # ---- POLICY ------------------------------------------------------------
    # Everything above this line is parsing, and is identical in all four modes.
    # Below it, only WHICH HOSTS are acceptable changes. `host` is
    # urlparse's .hostname -- the authority with any userinfo already discarded,
    # which is the host the browser will navigate to -- and it is the only value
    # any mode below is allowed to match on.

    # `.lower()` is belt-and-braces: urlparse's .hostname normalises the case of
    # an ASCII host, so it is not discriminated by a test. It is here so the
    # comparison stays correct if that normalisation goes away.
    host = host.lower()

    if is_local_host(host):
        # Our own hosts -- SERVER_NAME and every registered storefront domain
        # (spec 2026-10-17 §3.4) -- are acceptable under every policy, and
        # deciding them here means the common case never reads the setting.
        return True

    policy = get_setting(REDIRECT_POLICY_SETTING, REDIRECT_POLICY_SAME_ORIGIN)
    if policy == REDIRECT_POLICY_ALL_REFERRERS:
        return True
    if policy == REDIRECT_POLICY_TRUSTED_SERVERS:
        return instance_redirect_allowed(host, True)
    if policy == REDIRECT_POLICY_FEDERATED_SERVERS:
        return instance_redirect_allowed(host, False)
    # REDIRECT_POLICY_SAME_ORIGIN, and anything unrecognised: fail closed.
    return False


def safe_redirect_target(candidate, default: str) -> str:
    """`candidate` if it is safe to redirect to, otherwise `default`.

    The single-source form of the origin check, for the ~25 route sites that
    take ONE user-supplied redirect target out of the request -- `?next=`,
    `?redirect=`, `?return_to=`, a posted `referrer` field -- and have their own
    per-site fallback. `referrer()` is the multi-source form of the same
    decision; both defer to `is_safe_redirect_target`, so there is still exactly
    one implementation of the control.

    A rejected candidate is REPLACED, not raised on: these are ordinary
    navigations, and a user who arrives with a mangled `?redirect=` should land
    on the page the route would have chosen anyway.

    `candidate` is deliberately untyped. `request.args.get` returns None when the
    parameter is absent, and a form field can hand back a list; both are handled
    here rather than at 25 call sites, because `is_safe_redirect_target` returns
    False for any non-`str`.

    Callers whose default is expensive or has a side effect (the login flow's
    `determine_next_page` commits `finished_onboarding`) call
    `is_safe_redirect_target` directly instead, so the default stays lazy.
    """
    if candidate and is_safe_redirect_target(candidate):
        return candidate
    return default


# sends the user back to where they came from
def back(default_url):
    # Get the referrer from the request headers
    referrer = request.referrer

    # Redirect to the referrer when there is one, it is not the URL being requested
    # (which would be a loop), and it points at this site (an unchecked Referer is an
    # open redirect -- see is_safe_redirect_target).
    if referrer and referrer != request.url and is_safe_redirect_target(referrer):
        return redirect(referrer)

    # Otherwise the default URL.
    return redirect(default_url)


# format a datetime in a way that is used in ActivityPub
def ap_datetime(date_time: datetime) -> str:
    """An RFC 3339 UTC time for ActivityPub. A naive datetime is UTC here (utcnow); an aware one is converted to UTC
    first, rather than given a second offset ('...+00:00+00:00', which RFC 3339 parsers refuse)."""
    if date_time.utcoffset() is not None:   # None for a naive datetime
        date_time = date_time.astimezone(timezone.utc).replace(tzinfo=None)
    return date_time.isoformat() + '+00:00'


class MultiCheckboxField(SelectMultipleField):
    widget = ListWidget(prefix_label=False)
    option_widget = CheckboxInput()


# The client IP address. One implementation, shared with Flask-Limiter's key function:
# this used to be a copy of app.get_ip_address and the two drifted apart, so rate
# limiting and IP bans could bucket the same request differently. It lives in
# app/__init__.py because that module builds the limiter at import time and cannot
# import from app.utils (app.utils imports from app). See app.get_ip_address for what
# is trusted and why.
ip_address = get_ip_address

# What fail2ban may be handed: an address is hex digits, '.' and ':' and nothing else, so the value can never carry
# a second log line or a field of its own.
LOGGABLE_IP_RE = re.compile(r'[0-9a-fA-F:.]+')


def loggable_client(client: str | None = None) -> str:
    """What a fail2ban line may say about the caller: the address, or `invalid` for anything outside [0-9a-fA-F:.].
    `client` is a peer address given by a caller with no HTTP request to read one from (NNTP, which is not served on
    the onion). An onion request never reaches here: its fail2ban lines are not written at all."""
    client = ip_address() if client is None else client
    return client if client and LOGGABLE_IP_RE.fullmatch(client) else 'invalid'


def fetched_by_hand() -> bool:
    """False for a request a web page made (an <img>, a form, a fetch); true for a typed URL, or a client that sends
    no Sec-Fetch-Site (scanners and bots). Browsers always send it, as `none` only for a typed URL. A fail2ban line
    written for a page-made request would let any web page get its visitors' addresses banned, so register attempts
    and refused probes are logged only when this is true."""
    return request.headers.get('Sec-Fetch-Site', 'none') == 'none'


# The rule: this logs failed CREDENTIAL checks only -- a wrong password, an unknown name, a failed LDAP bind, a failed
# NNTP credential check. A refusal of an account that authenticated correctly (banned, deleted, unverified,
# registrations closed, a declined country, an OAuth profile with no email or an email already in use) is not one,
# whichever way the credential was accepted. The one exception is the onion's hidden-backoff refusal, which logs as the
# wrong password it imitates; it is not logged at all on the onion.
def log_login_failure(client: str | None = None):
    """One WARNING line for a failed credential check: `auth: login failed ip=<ip>`, which fail2ban on the host
    matches to ban a clearnet address that keeps failing. `client` is the peer address of a login that has no HTTP
    request to read one from (NNTP, which is not served on the onion); otherwise the request's address is used.

    An onion request writes no line: they all share the proxy's address, so no ban could act on one, and the line
    would only record that the onion was used. An address with anything outside [0-9a-fA-F:.] logs as
    `ip=invalid`. The line never holds the user name or email. Callers log only after a password was really
    checked (or the account was not found): a refused proof-of-work or wait token, and a visible wait refusal,
    are not failed checks.
    """
    if not is_onion_request():
        current_app.logger.warning('auth: login failed ip=%s', loggable_client(client))


def log_register_attempt():
    """One WARNING line per registration POST, valid or not: `auth: register attempt ip=<ip>`, which fail2ban on the
    host matches to ban a clearnet address that keeps posting the form. The address is as in log_login_failure."""
    if not is_onion_request():
        current_app.logger.warning('auth: register attempt ip=%s', loggable_client())


# What scanners ask for: WordPress, dotenv files, phpMyAdmin, CGI, XML-RPC. Matched at the start of the path, so a
# community called wp-fans (/c/wp-fans) is not one.
PROBE_PATH_RE = re.compile(r'/(?:wp-|\.env|phpmyadmin|cgi-bin|xmlrpc\.php)')


def log_probe_refused():
    """One WARNING line for a probe path the site answered with a 4xx: `scan: probe refused ip=<ip>`, for fail2ban."""
    if not is_onion_request():
        current_app.logger.warning('scan: probe refused ip=%s', loggable_client())


def record_ip_ban(raw_ip: str, notes: str) -> None:
    """A ban's IP ban of `raw_ip`: a new row, or the row already there for that address (in any spelling) made the
    ban's, so the blocklists may no longer lift it (app.shared.sign_up_blocks). Every ban that bans an address comes
    through here."""
    ip = normalised_ip(raw_ip) or raw_ip
    existing = IpBan.query.filter(IpBan.ip == ip).first()
    if existing is None:
        db.session.add(IpBan(ip_address=ip, notes=(notes or '')[:150], source=IP_BAN_FROM_BAN))
    else:
        existing.source = IP_BAN_FROM_BAN
    db.session.commit()
    cache.delete_memoized(banned_ip_addresses)


def user_ip_banned() -> bool:
    current_ip_address = ip_address()
    if current_ip_address:   # both sides in one form (app.email_address.normalised_ip): any spelling of a banned one
        return (normalised_ip(current_ip_address) or current_ip_address) in banned_ip_addresses()


@cache.memoize(150)
def instance_allowed(host: str) -> bool:
    # An absent host is NOT on the allowlist. This returned True until
    # 2026-08-29 -- "allowed by default" -- which made the function fail OPEN on
    # the one input its callers cannot vouch for. Two producers hand it an empty
    # host and both are fed by remote input: extract_domain_and_actor returns
    # ('', '') when urlparse refuses an actor id the peer chose, and
    # inbox_domain returns '' for the same reason on a peer-chosen inbox URL.
    # See instance_banned below, which was inverted in the same change; read
    # together the pair used to admit an empty host in both federation modes.
    if host is None or host == '':
        return False
    host = inbox_domain(host)
    instance = db.session.query(AllowedInstances).filter_by(domain=host.strip()).first()
    return instance is not None


@cache.memoize(timeout=150)
def instance_banned(domain: str) -> bool:
    session = get_task_session()  # noqa: F811
    try:
        # An absent domain is refused rather than waved through. This returned
        # False -- "not banned" -- until 2026-08-29; with instance_allowed's
        # empty case returning True, the pair failed open in both federation
        # modes, and a banned instance evaded its ban either by malforming its
        # actor id or simply by being referenced as a webfinger handle.
        #
        # This direction has a cost and it is deliberate: many callers read
        # `not instance_banned(instance.domain)` as an outbound delivery gate,
        # and Instance.domain is nullable, so a row with no domain now stops
        # receiving deliveries. Not federating with a row whose identity is
        # unknown is the safe direction, and such a row is already broken.
        if domain is None or domain == '':
            return True
        domain = inbox_domain(domain.strip())
        banned = session.query(BannedInstances).filter_by(domain=domain).first()
        if banned is not None:
            return True

        # Mastodon sometimes bans with a * in the domain name, meaning "any letter", e.g. "cum.**mp"
        #
        # re.escape first, then reinstate the wildcard. Interpolating the domain
        # raw made every '.' in a wildcard ban a metacharacter, so 'ev*l.com'
        # banned 'evilXcom' as well as 'evXl.com' -- and an entry that also held
        # a regex metacharacter did not compile at all: 'ev*l.co(m' raised
        # re.PatternError out of this function, which re-raises. This gates
        # inbound activity processing and outbound delivery, so one malformed
        # entry in the admin blocklist box took federation down instance-wide.
        regex_patterns = [re.compile('^' + re.escape(cond.domain).replace(r'\*', '[a-zA-Z0-9]') + '$')
                          for cond in
                          session.query(BannedInstances).filter(BannedInstances.domain.like('%*%')).all()]
        return any(pattern.match(domain) for pattern in regex_patterns)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@cache.memoize(timeout=150)
def instance_online(domain: str) -> bool:
    if domain is None or domain == '':
        return False
    domain = inbox_domain(domain.strip())
    session = get_task_session()  # noqa: F811
    try:
        instance = session.query(Instance).filter_by(domain=domain).first()
        if instance is not None:
            return instance.online()
        else:
            return False
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@cache.memoize(timeout=150)
def instance_gone_forever(domain: str) -> bool:
    if domain is None or domain == '':
        return False
    domain = inbox_domain(domain.strip())
    session = get_task_session()  # noqa: F811
    try:
        instance = session.query(Instance).filter_by(domain=domain).first()
        if instance is not None:
            return instance.gone_forever
        else:
            return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def user_cookie_banned() -> bool:
    cookie = request.cookies.get('sesion', None)
    return cookie is not None


@cache.memoize(timeout=30)
def banned_ip_addresses() -> List[str]:
    session = get_task_session()  # noqa: F811
    try:
        ips = session.query(IpBan).all()
        return [normalised_ip(ip.ip_address) or ip.ip_address for ip in ips]
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def guess_mime_type(file_path: str) -> str:
    # D1435. An `if content_type is None:` arm stood above this, duplicating the
    # fallback below it, and it was unreachable: `mimetypes.guess_type` returns a
    # (type, encoding) TUPLE and never None, so the tuple's own `[0] is None` was
    # always the live test. The duplicate is gone rather than both being kept in
    # step by hand.
    try:
        guessed_type = mimetypes.guess_type(file_path)[0]
    except ValueError:
        # mimetypes urlparses its argument, which refuses an unbalanced IPv6 bracket ('https://[x/e.png'). A peer's
        # custom emoji url is one such argument; its type is then guessed from the extension, as for an unknown one.
        guessed_type = None
    if guessed_type is None:
        ext = os.path.splitext(file_path)[1].lower().lstrip('.')  # get extension without dot
        return f'image/{ext}' if ext else 'application/octet-stream'
    return guessed_type


def can_downvote(user, community: Community, communities_banned_from_list=None, incoming: bool = False) -> bool:
    """Whether `user` may downvote in `community`. A peer's downvote (`incoming`) is stored when any domain counts
    downvotes (spec 2026-11-20-multitenant-domain-config, the storage rule); a local user's is the request's domain's."""
    if user is None or community is None or user.banned or user.bot or user.bot_override or community.is_gone() or user.ban_votes:
        return False

    if incoming:
        allowed = domain_config.any_domain('enable_downvotes')
    else:
        try:
            site = g.site
        except:
            site = db.session.get(Site, 1)
        allowed = site.enable_downvotes

    if not allowed:
        return False

    if community.local_only and not user.is_local():
        return False

    if (user.attitude is not None and user.attitude < 0.0) or user.reputation < -10:
        return False

    if community.downvote_accept_mode != DOWNVOTE_ACCEPT_ALL:
        if community.downvote_accept_mode == DOWNVOTE_ACCEPT_NONE:
            return False
        elif community.downvote_accept_mode == DOWNVOTE_ACCEPT_MEMBERS:
            if not community.is_member(user):
                return False
        elif community.downvote_accept_mode == DOWNVOTE_ACCEPT_INSTANCE:
            if user.instance_id != community.instance_id:
                return False
        elif community.downvote_accept_mode == DOWNVOTE_ACCEPT_TRUSTED:
            if community.instance_id == user.instance_id:
                pass
            else:
                if user.instance_id not in trusted_instance_ids():
                    return False

    if communities_banned_from_list is not None:
        if community.id in communities_banned_from_list:
            return False
    else:
        if community.id in communities_banned_from(user.id):
            return False

    return True


def can_upvote(user, community: Community, communities_banned_from_list=None) -> bool:
    if user is None or community is None or user.banned or user.bot or user.bot_override or community.is_gone() or user.ban_votes:
        return False

    if communities_banned_from_list is not None:
        if community.id in communities_banned_from_list:
            return False
    else:
        if community.id in communities_banned_from(user.id):
            return False

    return True


def can_create_post(user, content: Community) -> bool:
    if content is None:
        return False

    if user is None or content is None or user.banned:
        return False

    if user.ban_posts and not user.is_local():
        return False

    # D24: a Castopod podcast owns its Community twin (same ap_profile_id, user_id is the podcast's User), so it
    # posts its episodes there even when the twin is restricted_to_mods or private, and a newly seen podcast is not
    # held to the new-account cap there (its backfill brings up to 50 episodes at once); every other check still
    # applies. Inline rather than app.discovery.podcast, which imports this module.
    is_podcast_owner = content.user_id == user.id and not user.is_local() and bool(user.ap_profile_id) and \
        content.ap_profile_id == user.ap_profile_id

    if user.is_local():
        if not user.verified or user.private_key is None:
            return False
    else:
        if not hasattr(g, 'site'):
            g.site = db.session.get(Site, 1)
        if get_setting('use_allowlist') and g.site.allowlist_mode == ALLOWLIST_INTENSE:
            if not instance_allowed(user.ap_domain):
                return False
        else:
            if instance_banned(user.ap_domain):   # don't allow posts from defederated instances
                return False
        if user.created_very_recently() and user.post_count > 3 and not is_podcast_owner:    # new users can only do 3 posts in their first 24h
            return False

    if content.banned or content.is_gone():   # interop C1 item 10: a Group deleted on its home server is read-only
        return False

    if user.is_rss_bot() or content.is_moderator(user) or user_access('administer all communities', user.id, on=content):
        return True

    if content.restricted_to_mods and not is_podcast_owner:
        return False

    if content.local_only and not user.is_local():
        return False

    # Private communities are invite-only (Community.private, app/models.py:594):
    # only members may post. Placed after the moderator/admin early return above,
    # alongside the ban checks, so the existing mod/admin model is preserved.
    if content.private and not is_podcast_owner and content.id not in community_membership_private(user.id):
        return False

    if content.id in communities_banned_from(user.id):
        return False

    if content.instance_id in banned_instances(user.id):
        return False

    return True


def can_create_post_reply(user, content: Community) -> bool:
    if user is None or content is None or user.banned:
        return False

    if user.ban_comments:
        return False

    if user.is_local():
        if not user.verified or user.private_key is None:
            return False
    else:
        if not hasattr(g, 'site'):
            g.site = db.session.get(Site, 1)
        if get_setting('use_allowlist') and g.site.allowlist_mode == ALLOWLIST_INTENSE:
            if not instance_allowed(user.ap_domain):
                return False
        else:
            if instance_banned(user.ap_domain):
                return False

    if content.banned or content.is_gone():   # interop C1 item 10: a Group deleted on its home server is read-only
        return False

    if content.is_moderator(user) or user_access('administer all communities', user.id, on=content):
        return True

    if content.local_only and not user.is_local():
        return False

    if content.id in communities_banned_from(user.id):
        return False

    return True


def upload_access_allows(setting: str, user: User | None = None) -> bool:
    """One rule for every upload switch (spec §5.1): 'no', 'user 1', 'admins' or 'users'.

    :param setting: The name of the Setting that holds the switch.
    :param user: The user to check, e.g. for API contexts. If not provided, uses the current_user from flask_login.
    """
    upload_access = get_setting(setting, 'no')
    upload_user = user or current_user
    if upload_access == 'no':
        return False
    elif upload_access == 'user 1' and upload_user.get_id() != 1:
        return False
    elif upload_access == 'admins' and not user_access('exempt from upload limits', upload_user.get_id()):
        return False
    elif upload_access == 'users' and not upload_user.is_authenticated:
        return False
    return True


def can_upload_video(user: User | None = None):
    """Checks if the user can upload a video.

    :param user: The user to check, e.g. for API contexts. If not provided, uses the current_user from flask_login.
    """
    return upload_access_allows('allow_video_file_uploads', user)


def can_upload_audio(user: User | None = None):
    """Checks if the user can upload an audio file. Same rule as `can_upload_video`, its own switch."""
    return upload_access_allows('allow_audio_file_uploads', user)


def reply_already_exists(user_id, post_id, parent_id, body) -> bool:
    if parent_id is None:
        num_matching_replies = db.session.execute(text(
            'SELECT COUNT(*) as c FROM "post_reply" WHERE deleted is false and user_id = :user_id AND post_id = :post_id AND parent_id is null AND body = :body'),
            {'user_id': user_id, 'post_id': post_id, 'body': body}).scalar()
    else:
        num_matching_replies = db.session.execute(text(
            'SELECT COUNT(*) as c FROM "post_reply" WHERE deleted is false and user_id = :user_id AND post_id = :post_id AND parent_id = :parent_id AND body = :body'),
            {'user_id': user_id, 'post_id': post_id, 'parent_id': parent_id, 'body': body}).scalar()
    return num_matching_replies != 0


def reply_is_just_link_to_gif_reaction(body) -> bool:
    # D1333. `body` reaches here from a peer's Note, where
    # `request_json['object']['source']['content']` is whatever the peer put
    # there -- including null, which made this `AttributeError: 'NoneType' object
    # has no attribute 'strip'` and lost the comment. A comment with no body is
    # not a gif link.
    if not isinstance(body, str):
        return False
    tmp_body = body.strip()
    if tmp_body.startswith('https://media.tenor.com/') or \
            tmp_body.startswith('https://media1.tenor.com/') or \
            tmp_body.startswith('https://media2.tenor.com/') or \
            tmp_body.startswith('https://media3.tenor.com/') or \
            tmp_body.startswith('https://i.giphy.com/') or \
            tmp_body.startswith('https://i.imgflip.com') or \
            tmp_body.startswith('https://media1.giphy.com/') or \
            tmp_body.startswith('https://media2.giphy.com/') or \
            tmp_body.startswith('https://media3.giphy.com/') or \
            tmp_body.startswith('https://media4.giphy.com/'):
        return True
    else:
        return False


def reply_is_low_effort(body) -> bool:
    # D1333's sibling, reached from the same call site with the same value.
    if not isinstance(body, str):
        return False
    lower_body = body.lower().strip()
    if lower_body == 'this' or lower_body == 'this.' or lower_body == 'this!':
        return True
    return False


@cache.memoize(timeout=3000)
def trusted_instance_ids() -> List[int]:
    return [instance.id for instance in Instance.query.filter(Instance.trusted == True)]


def inbox_domain(inbox: str) -> str:
    """Reduce an ActivityPub URL, or a bare domain, to a lower-case hostname.

    Accepts both forms because callers hold values from either source: an inbox
    or actor URL from a remote payload, or a domain already stored on a row. A
    value with no scheme is only lower-cased. `.hostname` rather than `.netloc`,
    so any port is dropped.

    This is the single implementation of a normalisation that used to be copied
    inline into instance_allowed, instance_banned, instance_online and
    instance_gone_forever. It does not strip surrounding whitespace: those
    callers strip before or after to preserve their own long-standing behaviour.
    """
    inbox = inbox.lower()
    if 'https://' in inbox or 'http://' in inbox:
        try:
            # `or ''` for the adjacent empty-host case: 'https:///x' PARSES,
            # but .hostname is None, and returning that None broke the same two
            # callers named below -- no exception involved, so the guard alone
            # did not cover it.
            inbox = urlparse(inbox).hostname or ''
        except ValueError:
            # A remote instance chooses its own `inbox` URL -- refresh_instance
            # copies it verbatim out of the JSON that instance served -- and
            # instance_banned() is later handed it whole, so a peer can send a
            # netloc urlparse refuses. '' is the no-domain answer this already
            # returns for input with nothing URL-shaped in it, and is the only
            # one that leaves every caller on a defined path: instance_allowed
            # calls .strip() on the result and instance_banned matches it
            # against a regex, neither of which accepts None.
            return ''
    # The root label's trailing dot is stripped LAST, so it is removed whether
    # the value arrived as a URL or as a bare domain. 'evil.com.' is the
    # fully-qualified form of 'evil.com' -- DNS resolves the two identically and
    # TLS works either way -- but it is a different string, so a banned instance
    # that presented its actor ids as 'https://evil.com./users/x' missed its own
    # row in banned_instances and federated normally. The allowlist direction
    # failed safe (an unrecognised string is simply not on the list), which is
    # why this only ever showed up as a ban bypass.
    #
    # An IPv6 literal is put in canonical_host's one spelling for the same
    # reason: [0:0::1] and [::1] are one address, and a ban stored as '::1'
    # missed the other spelling (owner ruling 2026-10-13).
    return canonical_host(inbox.rstrip('.'))


def awaken_dormant_instance(instance):
    """Decide whether a dormant instance is due another try, called from the
    inbox when something arrives from it.

    `start_trying_again` is meaningful only while the instance is dormant: it is
    the time the wait ends. D1380 -- waking the instance left the timestamp
    behind, so the value outlived the dormancy that produced it, and two
    different readers then believed it:

    * this function. `Instance.update_dormant_gone` sets `dormant = True` without
      setting the timestamp, so on the SECOND dormancy the `else` arm ran against
      a value already in the past and woke the instance immediately. The backoff
      applied once per instance, ever. Measured -- `dormant=False` straight out of
      a fresh dormancy, with `sta` still holding the previous one's time;
    * `app/shared/tasks/maintenance.py:435`, which gives up on
      `dormant == True, start_trying_again < five_days_ago`. A stale value is
      older than five days by definition, so an instance that was dormant once
      months ago and has a brief failure spell now is marked `gone_forever` on the
      next maintenance pass -- never delivered to again -- without having waited
      five days for anything. Measured: the query matches.

    Clearing it on wake restores the invariant, and both readers then behave: the
    next dormancy recomputes the backoff from `failures`, and `NULL < x` is NULL,
    so the give-up query cannot match an instance that is not actually waiting.
    """
    if instance and not instance.gone_forever:
        if instance.dormant:
            if instance.start_trying_again is None:
                instance.start_trying_again = utcnow() + timedelta(seconds=instance.failures ** 4)
                db.session.commit()
            else:
                if instance.start_trying_again < utcnow():
                    instance.dormant = False
                    instance.start_trying_again = None
                    db.session.commit()
        # give up after ~5 days of trying
        if instance.start_trying_again and utcnow() + timedelta(days=5) < instance.start_trying_again:
            instance.gone_forever = True
            instance.dormant = True
            db.session.commit()


def shorten_number(number) -> str:
    if number < 1000:
        return str(number)
    elif number < 1000000:
        return f'{number / 1000:.1f}k'
    else:
        return f'{number / 1000000:.1f}M'


@cache.memoize(timeout=300)
def user_filters_home(user_id):
    filters = Filter.query.filter_by(user_id=user_id, filter_home=True).filter(
        or_(Filter.expire_after > date.today(), Filter.expire_after == None))
    result = defaultdict(set)
    for filter in filters:
        keywords = [keyword.strip().lower() for keyword in filter.keywords.splitlines()]
        if filter.hide_type == 0:
            result[filter.title].update(keywords)
        else:  # type == 1 means hide completely. These posts are excluded from output by the jinja template
            result['-1'].update(keywords)
    return result


@cache.memoize(timeout=300)
def user_filters_posts(user_id):
    filters = Filter.query.filter_by(user_id=user_id, filter_posts=True).filter(
        or_(Filter.expire_after > date.today(), Filter.expire_after == None))
    result = defaultdict(set)
    for filter in filters:
        keywords = [keyword.strip().lower() for keyword in filter.keywords.splitlines()]
        if filter.hide_type == 0:
            result[filter.title].update(keywords)
        else:
            result['-1'].update(keywords)
    return result


@cache.memoize(timeout=300)
def user_filters_replies(user_id):
    filters = Filter.query.filter_by(user_id=user_id, filter_replies=True).filter(
        or_(Filter.expire_after > date.today(), Filter.expire_after == None))
    result = defaultdict(set)
    for filter in filters:
        keywords = [keyword.strip().lower() for keyword in filter.keywords.splitlines()]
        if filter.hide_type == 0:
            result[filter.title].update(keywords)
        else:
            result['-1'].update(keywords)
    return result


def reply_filter_keyword(post_reply) -> str | None:
    """The keyword of the viewer's reply filters that `post_reply` matches, or None.

    R168 (owner ruling): the reader views of post/_post_reply_teaser.html render a match as a collapsed
    'Filtered: <keyword>' stub, 'hide completely' filters included; admin and moderation views pass
    no_content_filter. `PostReply.blocked_by_content_filter` decides the match, as Post's does for posts.
    """
    if not current_user.is_authenticated:
        return None
    for name, keywords in user_filters_replies(current_user.id).items():
        for keyword in sorted(keywords):
            if post_reply.blocked_by_content_filter({name: [keyword]}, current_user.id):
                return keyword
    return None


@cache.memoize(timeout=300)
def user_filters_languages(user_id):
    user = db.session.get(User, user_id)
    if user.read_language_ids and len(user.read_language_ids) > 0:
        return user.read_language_ids
    else:
        return None


@cache.memoize(timeout=300, make_name=shaped_memo_name)
def moderating_communities(user_id) -> List[Community]:
    if user_id is None or user_id == 0:
        return []
    communities = Community.query.join(CommunityMember, Community.id == CommunityMember.community_id). \
        filter(Community.banned == False). \
        filter(or_(CommunityMember.is_moderator == True, CommunityMember.is_owner == True)). \
        filter(CommunityMember.is_banned == False). \
        filter(CommunityMember.user_id == user_id).order_by(Community.title).all()

    # Track display names to identify duplicates
    display_name_counts = {}
    for community in communities:
        display_name = community.title
        display_name_counts[display_name] = display_name_counts.get(display_name, 0) + 1

    # Flag communities as duplicates if their display name appears more than once
    for community in communities:
        community.is_duplicate = display_name_counts[community.title] > 1

    return communities


@cache.memoize(timeout=300)
def moderating_communities_ids(user_id) -> List[int]:
    """
    Raw SQL version of moderating_communities() that returns community IDs instead of full objects.
    """
    if user_id is None or user_id == 0:
        return []

    sql = text("""
        SELECT c.id
        FROM community c
        JOIN community_member cm ON c.id = cm.community_id
        WHERE c.banned = false
          AND (cm.is_moderator = true OR cm.is_owner = true)
          AND cm.is_banned = false
          AND cm.user_id = :user_id
        ORDER BY c.title
    """)

    return db.session.execute(sql, {'user_id': user_id}).scalars().all()


@cache.memoize(timeout=86400)
def moderating_communities_ids_all_users() -> dict[int, List[int]]:
    """Returns dict mapping user_id to list of community_ids they moderate."""
    rows = db.session.execute(text("""
        SELECT cm.user_id, ARRAY_AGG(c.id ORDER BY c.title) as community_ids
        FROM community c
        JOIN community_member cm ON c.id = cm.community_id
        WHERE c.banned = false
          AND (cm.is_moderator = true OR cm.is_owner = true)
          AND cm.is_banned = false
        GROUP BY cm.user_id
    """)).fetchall()

    return {user_id: list(community_ids) for user_id, community_ids in rows}


@cache.memoize(timeout=300)
def joined_server_views(user_id) -> set:
    """The instance ids of the server views (/c/microblogs@<host>) a user joined. Deleted from the
    cache on join and leave (spec 2026-10-13-server-view-join-design.md)."""
    if not user_id:
        return set()
    return set(db.session.scalars(select(ServerViewMember.instance_id).where(ServerViewMember.user_id == user_id)))


@cache.memoize(timeout=300, make_name=shaped_memo_name)
def joined_communities(user_id) -> List[Community]:
    if user_id is None or user_id == 0:
        return []
    banned_instance_ids = banned_instances(user_id)
    communities = Community.query.join(CommunityMember, Community.id == CommunityMember.community_id). \
        filter(Community.banned == False). \
        filter(CommunityMember.is_moderator == False, CommunityMember.is_owner == False). \
        filter(CommunityMember.is_banned == False). \
        filter(CommunityMember.user_id == user_id)

    if banned_instance_ids:
        communities = communities.filter(Community.instance_id.notin_(banned_instances(user_id)))

    communities = communities.order_by(Community.title).all()

    # track display names to identify duplicates
    display_name_counts = {}
    for community in communities:
        display_name = community.title
        display_name_counts[display_name] = display_name_counts.get(display_name, 0) + 1

    # flag communities as duplicates if their display name appears more than once
    for community in communities:
        community.is_duplicate = display_name_counts[community.title] > 1

    return communities


def joined_or_modding_communities(user_id):
    if user_id is None or user_id == 0:
        return []
    return db.session.execute(text(
        'SELECT c.id FROM "community" as c INNER JOIN "community_member" as cm on c.id = cm.community_id WHERE c.banned = false AND cm.user_id = :user_id'),
                              {'user_id': user_id}).scalars().all()


def pending_communities(user_id):
    if user_id is None or user_id == 0:
        return []
    result = []
    for join_request in CommunityJoinRequest.query.filter_by(user_id=user_id).all():
        result.append(join_request.community_id)
    return result


@cache.memoize(timeout=3000)
def menu_topics():
    return Topic.query.filter(Topic.parent_id == None).order_by(Topic.name).all()


@cache.memoize(timeout=3000)
def menu_instance_feeds(site_domain_id: int | None):
    """The instance menu's feeds on one domain (a cached list is per domain: it holds nothing of the reader). The
    caller narrows it with `shown_here`, which does."""
    return Feed.query.filter(Feed.parent_feed_id == None).filter(Feed.is_instance_feed == True).filter(
        feeds_on_domain_clause(domain_by_id(site_domain_id))).order_by(Feed.name).all()


# @cache.memoize(timeout=3000)
def menu_my_feeds(user_id):
    return Feed.query.filter(Feed.parent_feed_id == None).filter(Feed.user_id == user_id).order_by(Feed.name).all()


@cache.memoize(timeout=3000)
def menu_subscribed_feeds(user_id):
    return Feed.query.join(FeedMember, Feed.id == FeedMember.feed_id).filter(FeedMember.user_id == user_id).filter_by(
        is_owner=False).order_by(Feed.name).all()


# @cache.memoize(timeout=3000)
def subscribed_feeds(user_id: int) -> List[int]:
    if user_id is None or user_id == 0:
        return []
    return [feed.id for feed in
            Feed.query.join(FeedMember, Feed.id == FeedMember.feed_id).filter(FeedMember.user_id == user_id)]


@cache.memoize(timeout=300, make_name=shaped_memo_name)   # CommunityMember rows, each with its User
def community_moderators(community_id):
    mods = CommunityMember.query.filter((CommunityMember.community_id == community_id) &
                                        (or_(
                                            CommunityMember.is_owner,
                                            CommunityMember.is_moderator
                                        ))
                                        ).all()
    # D174: only real moderator rows; community.user_id without one is not synthesised in
    return mods


def finalize_user_setup(user):
    user.verified = True
    stamp_activity(user)
    user.ban_posts = get_setting('ban_posts', False) is True    # despite the name, this doesn't ban posts it holds their posts for review by an admin. See admin_misc()
    if user.private_key is None and user.public_key is None:
        private_key, public_key = RsaKeys.generate_keypair()
        user.private_key = private_key
        user.public_key = public_key

    # Only set AP profile IDs if they haven't been set already
    if user.ap_profile_id is None:
        base_url = domain_base_url(user.home_domain())
        user.ap_profile_id = f"{base_url}/u/{user.user_name}".lower()
        user.ap_public_url = f"{base_url}/u/{user.user_name}"
        user.ap_inbox_url = f"{base_url}/u/{user.user_name.lower()}/inbox"

    # find all notifications from this registration and mark them as read
    #
    # D1360. `Notification.read == False` is part of the WHERE now: without it the
    # update returned every notification of this type from this author, READ ONES
    # INCLUDED, and each of those took another one off the admin's count -- so
    # approving a registration whose notification had already been read left the
    # count at -1. And the decrement itself is `decrement_unread_counts`, which
    # counts the ids rather than treating them as a set.
    unread_notification_users = db.session.scalars(
        update(Notification)
            .where(Notification.notif_type == NOTIF_REGISTRATION, Notification.author_id == user.id,
                   Notification.read == False)  # noqa: E712
            .values({Notification.read: True})
            .returning(Notification.user_id)
    ).all()
    decrement_unread_counts(unread_notification_users)

    grant_to_new_account(user)   # complimentary membership, for one that holds no subscription (K2)

    db.session.commit()

    # fire hook for plugins to use upon a new user
    plugins.fire_hook("new_user", user)


def notification_subscribers(entity_id: int, entity_type: int) -> List[int]:
    return list(db.session.execute(
        text('SELECT user_id FROM "notification_subscription" WHERE entity_id = :entity_id AND type = :type '),
        {'entity_id': entity_id, 'type': entity_type}).scalars())


def num_topics() -> int:
    return db.session.execute(text('SELECT COUNT(*) as c FROM "topic"')).scalar_one()


def num_feeds() -> int:
    return db.session.execute(text('SELECT COUNT(*) as c FROM "feed"')).scalar_one()


# topics, in a tree
def topic_tree() -> List:
    topics = Topic.query.order_by(Topic.name)

    topics_dict = {topic.id: {'topic': topic, 'children': []} for topic in topics.all()}

    for topic in topics:
        if topic.parent_id is not None:
            parent_topic = topics_dict.get(topic.parent_id)
            if parent_topic:
                parent_topic['children'].append(topics_dict[topic.id])

    # A topic whose parent row is gone is shown at the top rather than not at
    # all (D1310): the tree used to root on `parent_id is None` alone, so a
    # dangling parent_id -- which nothing in the schema forbids, the column
    # being a plain Integer -- hid the topic and everything under it.
    return [topic for topic in topics_dict.values()
            if topic['topic'].parent_id is None or topic['topic'].parent_id not in topics_dict]


# feeds, in a tree
def feed_readable_by(feed: Feed, user_id) -> bool:
    """Whether the holder of `user_id` may see what is inside `feed`.

    D1394. One rule for every caller that takes a feed id from the request.
    `show_feed` serves a private feed to its owner and its members only, and
    `/f/<name>/following`, `/f/<name>/outbox` and the API's `get_feed` refuse one
    outright -- but nine other readers of a caller-supplied feed id asked
    nothing, and each of them reports the feed's community membership in one
    form or another.

    `user_id` is the id of the account making the request, or None for an
    anonymous one; callers in the web app pass `current_user.id` and callers in
    the API pass the id they authorised, because `user` is not bound there
    unless a token was presented.

    `>= SUBSCRIPTION_MEMBER`, not a bare truth test: `subscribed()` answers -1
    for an unapproved join request and -2 for a member the owner banned, and
    both of those are truthy. `show_feed` tested truth, so asking to join a
    private feed was enough to read it and being thrown out of one did not stop
    you -- which is the same reading the rest of the codebase avoids by
    comparing (app/feed/routes.py:134, :781, app/community/routes.py:229).
    """
    if feed is None:
        return False
    if hidden_here(feed, bool(user_id)):   # an onion feed is unreadable off the onion, as one nobody holds (task 7)
        return False
    return feed_open_to(feed, user_id)


def feed_open_to(feed: Feed, user_id) -> bool:
    """`feed_readable_by` without the storefront's part: whether `feed` is public, or `user_id` owns it or is a
    member. For a reader with no storefront, a task notifying the feed's subscribers wherever they read it."""
    if feed.public:
        return True
    if not user_id:
        return False
    if feed.user_id == user_id:
        return True
    return feed.subscribed(user_id) >= SUBSCRIPTION_MEMBER


def feed_open_to_clause(user_id):
    """`feed_open_to` as a filter on Feed: public, owned by `user_id`, or with an unbanned member row for it."""
    member = db.select(FeedMember.id).where(FeedMember.feed_id == Feed.id, FeedMember.user_id == user_id,
                                            or_(FeedMember.is_banned == False, FeedMember.is_banned == None))
    return or_(Feed.public == True, Feed.user_id == user_id, member.exists())


def feed_tree(user_id, domain: DomainInfo | None = None) -> List[dict]:
    """`user_id`'s feeds as a tree; with `domain`, only the ones on that domain (a feed tree lives on one domain).
    Never one this storefront hides (`hidden_here`): an onion account's onion feeds are listed on the onion only. The
    reader is the owner, so only the storefront's part of the rule is asked."""
    feeds = Feed.query.filter(Feed.user_id == user_id, not_(hidden_here_clause(Feed, True))).order_by(Feed.name)
    if domain is not None:
        feeds = feeds.filter(on_domain(domain, Feed))

    feeds_dict = {feed.id: {'feed': feed, 'children': []} for feed in feeds.all()}

    for feed in feeds:
        if feed.parent_feed_id is not None:
            parent_feed = feeds_dict.get(feed.parent_feed_id)
            if parent_feed:
                parent_feed['children'].append(feeds_dict[feed.id])

    return [feed for feed in feeds_dict.values() if feed['feed'].parent_feed_id is None]


def feed_tree_public(search_param=None, domain: DomainInfo | None = None, signed_in: bool | None = None) -> List[dict]:
    """The public feeds as a tree; with `domain`, its feeds and the remote ones. The feeds this storefront hides from
    its reader are never in it (`signed_in` as in `hidden_here`: the session's login unless a caller with no session
    says). With `signed_in=False` that is `federating_feed_clause`, the list other servers may read (ruling a2)."""
    feeds = Feed.query.filter(Feed.public == True).filter(not_(hidden_here_clause(Feed, signed_in)))
    if domain is not None:
        feeds = feeds.filter(feeds_on_domain_clause(domain))
    if search_param:
        feeds = feeds.filter(Feed.title.ilike(f"%{search_param}%"))
    feeds = feeds.order_by(Feed.title)

    feeds_dict = {feed.id: {'feed': feed, 'children': []} for feed in feeds.all()}

    for feed in feeds:
        if feed.parent_feed_id is not None:
            parent_feed = feeds_dict.get(feed.parent_feed_id)
            if parent_feed:
                parent_feed['children'].append(feeds_dict[feed.id])

    return [feed for feed in feeds_dict.values() if feed['feed'].parent_feed_id is None]


@cache.memoize(timeout=600)
def opengraph_parse(url):
    if url == '':
        return None
    if '?' in url:
        url = url.split('?')
        url = url[0]
    try:
        return parse_page(url)
    except Exception:
        return None


# The extensions a remote thumbnail may be written under. Taken from
# `app/community/util.py:allowed_extensions`, which is what PieFed accepts from
# its own users, plus the two Pillow reads that are not in that list. Anything
# else becomes '.img': see D1327 in `url_to_thumbnail_file`.
allowed_thumbnail_extensions = ('.gif', '.jpg', '.jpeg', '.png', '.webp', '.heic',
                                '.mpo', '.avif', '.svg', '.bmp', '.tiff')


def refuse_over_remote_thumbnail_cap(img: Image.Image) -> None:
    """Raise ValueError for an image a peer served that is larger than REMOTE_THUMBNAIL_PIXEL_CAP, counting its
    width x height once per frame. Read from the header Image.open has parsed, so call it before anything decodes:
    n_frames walks a GIF's frame headers without decoding them, and every other format states its count."""
    pixels = img.width * img.height * getattr(img, 'n_frames', 1)
    if pixels > REMOTE_THUMBNAIL_PIXEL_CAP:
        raise ValueError(f'{pixels} pixels is over the remote thumbnail cap of {REMOTE_THUMBNAIL_PIXEL_CAP}')


def url_to_thumbnail_file(filename) -> File:
    if is_invalid_get_request_uri(filename):
        return None
    try:
        timeout = 15 if 'washingtonpost.com' in filename else 5  # Washington Post is really slow for some reason
        response = _capped_get(filename, timeout=timeout, max_bytes=MEDIA_MAX_BYTES, max_seconds=MEDIA_MAX_SECONDS)
    except:
        return None

    if response.status_code == 200:
        # D1427. Case-folded once, because RFC 9110 section 8.3.1 makes a media
        # type and its subtype case-insensitive and both readings below used to
        # be case-sensitive. `Content-Type: IMAGE/PNG` failed `startswith` and
        # the whole thumbnail was silently discarded, and `image/SVG+XML` --
        # which is what a peer serving an SVG may legitimately send -- failed the
        # `"svg" in content_type` test, so the sanitiser was not reached and the
        # extension fell through to `.img`, where Pillow refused it. Both
        # spellings are a peer's, so neither should decide whether the fetch
        # works.
        content_type = response.headers.get('content-type')
        if content_type:
            content_type = content_type.lower()
        if content_type and content_type.startswith('image'):
            # Sanitize SVG files to remove potentially dangerous elements.
            #
            # sanitize_svg_bytes raises ValueError on input it will not sanitize
            # -- an entity declaration, a UTF-16 encoding, or over MAX_SVG_SIZE.
            # A remote thumbnail we cannot sanitize is DROPPED, exactly as a
            # thumbnail we could not fetch is dropped a few lines above: this
            # function reports failure by returning None, and letting the
            # ValueError out instead would crash edit_post, which calls this and
            # does not catch it. The two sanitize_svg_bytes calls are the only
            # statements below that raise ValueError.
            response_content = response.content
            try:
                if "svg" in content_type:
                    response_content = sanitize_svg_bytes(response_content)
                    file_extension = final_ext = ".svg"
                else:
                    # Generate file extension from mime type
                    if ';' in content_type:
                        content_type_parts = content_type.split(';')
                        content_type = content_type_parts[0]
                    # D1327. This used to be `'.' + content_type.split('/')[-1]`,
                    # so the REMOTE SERVER chose the extension of a file written
                    # into `app/static/media/posts`, which this instance serves.
                    # `Content-Type: image/html` passed the `startswith('image')`
                    # gate above and wrote the peer's body to `<name>.html` --
                    # measured, `<html><script>alert(document.domain)</script>`
                    # served from our own origin, which is stored XSS. Other
                    # measured spellings: `.php`, an extension with a space in
                    # it, a bare `.`, and a 200-character one.
                    #
                    # An extension PieFed itself accepts is kept, because Pillow
                    # and the code below read it; anything else becomes `.img`,
                    # which no web server serves as script. Pillow sniffs the
                    # CONTENT, so a format it supports under a content type not
                    # listed here still works -- and one it does not support is
                    # dropped below either way.
                    #
                    # The `else` this replaces was dead: `str.split` never
                    # returns an empty list, so `if content_type_parts:` was
                    # always true and the url-derived fallback never ran.
                    subtype = content_type.split('/')[-1].strip().lower()
                    file_extension = '.jpg' if subtype == 'jpeg' else '.' + subtype
                    if file_extension not in allowed_thumbnail_extensions:
                        file_extension = '.img'

                # D1428. A second `if file_extension == '.svg' and "svg" not in
                # content_type: sanitize` stood here, and with D1427's case-fold
                # above it is unreachable: `file_extension` is `'.svg'` only when
                # `subtype` is `svg`, `subtype` is a substring of `content_type`,
                # and a `content_type` containing `svg` takes the arm above
                # instead. It was reachable before the case-fold, for the single
                # spelling `image/SVG`, which now takes that arm too. Every SVG
                # still passes through `sanitize_svg_bytes` exactly once.
            except ValueError as e:
                current_app.logger.info(f"Discarding unsanitizable remote SVG {filename}: {e}")
                response.close()
                return None

            new_filename = gibberish(15)
            if store_files_in_s3():
                directory = 'app/static/tmp'
            else:
                directory = 'app/static/media/posts/' + new_filename[0:2] + '/' + new_filename[2:4]
            ensure_directory_exists(directory)
            temp_file_path = os.path.join(directory, new_filename + file_extension)
            # D1345. Keep the name the peer's bytes were written under. When the
            # configured medium format differs from the fetched one, the resize
            # below moves `temp_file_path` to a new extension, and the original
            # was then orphaned AT WRITE TIME: no column names it, so nothing
            # later can find it. Measured, for one remote PNG with
            # MEDIA_IMAGE_MEDIUM_FORMAT=WEBP (the default):
            #
            #   posts/Rq/Mk/RqMkzFBw22MVyW1.png       <- left for ever
            #   posts/Rq/Mk/RqMkzFBw22MVyW1.webp      <- thumbnail_path
            #   posts/Rq/Mk/RqMkzFBw22MVyW1_512.webp  <- file_path
            #
            # On the S3 arm the leftover lands in `app/static/tmp`, where
            # `clean_up_tmp` sweeps only eight extensions after a day, so `.img`
            # -- D1327's fallback for a content type PieFed does not accept --
            # and `.avif`, `.bmp`, `.tiff`, `.mpo` were never swept at all. Both
            # directories are under `app/static`, which this instance serves.
            original_file_path = temp_file_path

            with open(temp_file_path, 'wb') as f:
                f.write(response_content)
            response.close()

            if file_extension != ".svg":
                # Use environment variables to determine URL thumbnail

                medium_image_format = current_app.config['MEDIA_IMAGE_MEDIUM_FORMAT']
                medium_image_quality = current_app.config['MEDIA_IMAGE_MEDIUM_QUALITY']

                final_ext = file_extension.lower()

                # D1328. This used to run unguarded, so a body Pillow refuses --
                # anything that is not an image, and a peer chooses what it serves --
                # raised `UnidentifiedImageError` out of this function AND LEFT THE
                # DOWNLOAD ON DISK, under `app/static/media/posts`, which this
                # instance serves. That is how the html measured in D1327 stayed
                # reachable. The exception also reached `edit_post`, which does not
                # catch it.
                #
                # A thumbnail that cannot be processed is dropped, exactly as one
                # that cannot be fetched or sanitized is, and its bytes go with it.
                # So is one over REMOTE_THUMBNAIL_PIXEL_CAP, refused at its header.
                try:
                    with Image.open(temp_file_path) as img:
                        refuse_over_remote_thumbnail_cap(img)
                        img = ImageOps.exif_transpose(img)
                        img = img.convert('RGB' if (medium_image_format == 'JPEG' or final_ext in ['.jpg', '.jpeg']) else 'RGBA')

                        # Create 170px thumbnail
                        img_170 = img.copy()
                        img_170.thumbnail((170, 170), resample=Image.LANCZOS)

                        kwargs = {}
                        if medium_image_format:
                            kwargs['format'] = medium_image_format.upper()
                            final_ext = '.' + medium_image_format.lower()
                            temp_file_path = os.path.splitext(temp_file_path)[0] + final_ext
                        if medium_image_quality:
                            kwargs['quality'] = int(medium_image_quality)

                        save_image_without_metadata(img_170, temp_file_path, optimize=True, **kwargs)
                        thumbnail_width = img_170.width
                        thumbnail_height = img_170.height

                        # Create 512px thumbnail
                        img_512 = img.copy()
                        img_512.thumbnail((512, 512), resample=Image.LANCZOS)

                        # Create filename for 512px thumbnail
                        temp_file_path_512 = os.path.splitext(temp_file_path)[0] + '_512' + final_ext
                        save_image_without_metadata(img_512, temp_file_path_512, optimize=True, **kwargs)
                        thumbnail_512_width = img_512.width
                        thumbnail_512_height = img_512.height
                except Exception as e:
                    current_app.logger.info(
                        f'Discarding remote thumbnail {filename}: {e}')
                    for path in (original_file_path, temp_file_path,
                                 os.path.splitext(temp_file_path)[0] + '_512' + final_ext):
                        if os.path.isfile(path):
                            os.unlink(path)
                    return None

                # The resize wrote its own files, so the peer's original bytes are
                # no longer wanted (D1345). `os.path.isfile` rather than a plain
                # unlink because a format that matched the fetched extension leaves
                # the two paths equal, and that one file IS the thumbnail.
                if original_file_path != temp_file_path and \
                        os.path.isfile(original_file_path):
                    os.unlink(original_file_path)
            else:
                thumbnail_width = thumbnail_height = None
                thumbnail_512_width = thumbnail_512_height = None

            if store_files_in_s3():
                content_type = guess_mime_type(temp_file_path)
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
                # Upload 170px thumbnail
                s3.upload_file(temp_file_path, current_app.config['S3_BUCKET'], 'posts/' +
                               new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext,
                               ExtraArgs=extra_args)
                os.unlink(temp_file_path)
                thumbnail_170_url = f"https://{current_app.config['S3_PUBLIC_URL']}/posts/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                    '/' + new_filename + final_ext

                if final_ext != ".svg":
                    # Upload 512px thumbnail
                    s3.upload_file(temp_file_path_512, current_app.config['S3_BUCKET'], 'posts/' +
                                new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + '_512' + final_ext,
                                ExtraArgs=extra_args)
                    os.unlink(temp_file_path_512)
                    thumbnail_512_url = f"https://{current_app.config['S3_PUBLIC_URL']}/posts/{new_filename[0:2]}/{new_filename[2:4]}" + \
                                        '/' + new_filename + '_512' + final_ext
                else:
                    thumbnail_512_url = thumbnail_170_url
            else:
                # For local storage, use the temp file paths as final URLs
                thumbnail_170_url = temp_file_path
                thumbnail_512_url = temp_file_path_512 if not file_extension == ".svg" else temp_file_path
            return File(file_path=thumbnail_512_url, file_written_by_us=True, thumbnail_width=thumbnail_width, width=thumbnail_512_width,
                        height=thumbnail_512_height,
                        thumbnail_height=thumbnail_height, thumbnail_path=thumbnail_170_url,
                        thumbnail_written_by_us=True,   # our thumbnailer wrote it (follow-up F3)
                        source_url=filename)


# By no means is this a complete list, but it is very easy to search for the ones you need later.



def parse_page(page_url):
    '''
    Parses a page, returns a JSON style dictionary of all OG tags found on that page.

    Passing in tags_to_search is optional. By default it will search through KNOWN_OPENGRAPH_TAGS constant, but for the sake of efficiency, you may want to only search for 1 or 2 tags

    Returns False if page is unreadable
    '''

    tags_to_search = [
        "og:site_name",
        "og:title",
        "og:locale",
        "og:type",
        "og:image",
        "og:url",
        "og:image:url",
        "og:image:secure_url",
        "og:image:type",
        "og:image:width",
        "og:image:height",
        "og:image:alt",
        "og:description"
    ]

    #todo: do a head request head_request() and check content-type and size before proceeding

    # read the html from the page
    response = get_request(page_url, max_bytes=PAGE_MAX_BYTES)

    if response.status_code != 200:
        return False

    if 'text/html' not in response.headers.get('Content-Type', ''):
        return False

    # set up beautiful soup
    soup = BeautifulSoup(response.content, 'html.parser')

    # loop through the known list of opengraph tags, searching for each and appending a dictionary as we go.
    found_tags = {}

    for og_tag in tags_to_search:
        new_found_tag = soup.find("meta", property=og_tag)
        if new_found_tag is not None:
            found_tags[new_found_tag["property"]] = new_found_tag["content"]

    desc = soup.find("meta", attrs={"name": "description"})
    if desc and desc.get("content"):
        found_tags["description"] = desc["content"]
        if "og:description" not in found_tags:
            found_tags["og_description"] = desc["content"]

    if "og:description" in found_tags and "description" not in found_tags:
        found_tags["description"] = found_tags["og:description"]

    if len(found_tags) == 0 or 'og:title' not in found_tags:
        title = soup.find("title")
        if title:
            found_tags['og:title'] = title.get_text()
    return found_tags


def current_theme():
    """The theme a page is shown in (per-domain branding, spec 3.2): the user's own theme if they set one, else the
    domain's default theme, else the site's, else piefed. A stored default theme no longer shipped is passed over, so
    the page renders in the next one. piefed has no theme directory, so it is never shipped, but it is a theme a domain
    or the site can choose. A custom theme (`custom:<id>`) counts only on the domain that owns it (custom themes
    spec §3.4); a user's pick of one is passed over elsewhere and kept for its own domain."""
    domain = current_storefront()
    previewed = theme_preview(domain)
    if previewed is not None:
        return previewed
    if current_user.is_authenticated and current_user.theme and \
            (custom_theme_id(current_user.theme) is None or theme_counts(current_user.theme, domain)):
        return current_user.theme
    return domain_default_theme(domain)


def domain_default_theme(domain) -> str:
    """The theme `domain`'s pages default to: its own default theme, else the default domain's (app.domain_config: one
    value for the default domain), the first that counts there; else piefed."""
    themes = (branding_for(domain).default_theme, branding_for(default_domain()).default_theme)
    return next((theme for theme in themes if theme_counts(theme, domain)), 'piefed')


def theme_preview(domain) -> str | None:
    """The theme the logged-in theme holder is previewing on `domain` (custom themes spec §3.5), or None. A preview
    of a theme that no longer counts here, or by someone who no longer manages the domain's themes, is ended."""
    preview = flask.session.get(THEME_PREVIEW) if has_request_context() else None
    if not isinstance(preview, dict) or preview.get('domain_id') != domain.id:
        return None
    if current_user.is_authenticated and theme_counts(preview.get('theme'), domain) and \
            manages_themes(current_user.id, domain):
        return preview['theme']
    flask.session.pop(THEME_PREVIEW, None)
    return None


def theme_preview_name() -> str | None:
    """The name of the theme being previewed on this request's domain, for the page's banner; None when there is none."""
    previewed = theme_preview(current_storefront()) if has_request_context() else None
    return theme_label(previewed) if previewed is not None else None


def template_theme() -> str:
    """The shipped theme whose templates and scripts.js a page renders with: `current_theme()`, or for a custom theme
    its base theme, `piefed` once that no longer ships. This is the Jinja global `theme`."""
    theme = current_theme()
    custom = custom_theme_here(theme, current_storefront())
    if custom is None:
        return theme
    return custom.base_theme if is_shipped(custom.base_theme) else 'piefed'


def custom_stylesheet_url(identifier: str | None) -> str | None:
    """The stylesheet URL of the custom theme `identifier` when it counts on this request's domain, else None."""
    custom = custom_theme_here(identifier, current_storefront())
    if custom is None:
        return None
    return url_for('custom_themes.stylesheet', theme_id=custom.id, v=theme_version(custom))


def theme_stylesheet_url(identifier: str | None) -> str | None:
    """The stylesheet a page in theme `identifier` links: a custom theme's (`custom_stylesheet_url`), a shipped theme's
    styles.css, or None (piefed, a theme with no styles.css, or one that does not count here)."""
    custom = custom_stylesheet_url(identifier)
    if custom is not None:
        return custom
    if is_shipped(identifier) and os.path.exists(f'app/templates/themes/{identifier}/styles.css'):
        return url_for('static', filename=f'themes/{identifier}/styles.css',
                       changed=getmtime(f'themes/{identifier}/styles.css'))
    return None


def theme_script_url() -> str | None:
    """The scripts.js a page loads: the custom theme in effect's own (theme code spec §3.3), else its base theme's,
    else None. Never both."""
    custom = custom_theme_here(current_theme(), current_storefront())
    if custom is not None and custom.script:
        return url_for('custom_themes.script', theme_id=custom.id, v=theme_version(custom))
    theme = template_theme()
    if theme and os.path.exists(f'app/templates/themes/{theme}/scripts.js'):
        return url_for('static', filename=f'themes/{theme}/scripts.js')
    return None


def theme_label(identifier: str) -> str:
    """How a page names theme `identifier`: a custom theme that counts here by its name, anything else as stored."""
    custom = custom_theme_here(identifier, current_storefront())
    return custom.name if custom is not None else identifier


def is_shipped_theme(name: str | None) -> bool:
    """Whether `name` is one of `theme_list()`'s themes other than piefed: a directory with its <name>.json."""
    return bool(name) and os.path.exists(f'app/templates/themes/{name}/{name}.json')


def theme_list():
    """ All the themes available, by looking in the templates/themes directory """
    result = []
    for root, dirs, files in os.walk('app/templates/themes'):
        for dir in dirs:
            if os.path.exists(f'app/templates/themes/{dir}/{dir}.json'):
                theme_settings = json.loads(file_get_contents(f'app/templates/themes/{dir}/{dir}.json'))
                result.append((dir, theme_settings['name']))
    return [('piefed', 'PieFed')] + sorted(result)


def theme_choices(domain_id: int | None, current: str | None = '') -> list[tuple[str, str]]:
    """What a theme picker for something on domain `domain_id` offers (custom themes spec §3.4): `theme_list()`, then
    that domain's custom themes that are not retired. A retired one is added only when it is `current`, the field's
    saved value, so a form saved unchanged keeps it (CT9)."""
    custom = [(custom_identifier(theme.id), _('%(name)s (custom)', name=theme.name))
              for theme in custom_themes_for(domain_id, include_retired=False)] if domain_id is not None else []
    retired = custom_theme_here(current, domain_by_id(domain_id)) if domain_id is not None else None
    if retired is not None and retired.retired:
        custom.append((current, _('%(name)s (retired)', name=retired.name)))
    return theme_list() + custom


def sha256_digest(input_string):
    """
    Compute the SHA-256 hash digest of a given string.

    Args:
    - input_string: The string to compute the hash digest for.

    Returns:
    - A hexadecimal string representing the SHA-256 hash digest.
    """
    sha256_hash = hashlib.sha256()
    sha256_hash.update(input_string.encode('utf-8'))
    return sha256_hash.hexdigest()


# still used to hint to a local user that a post to a URL has already been submitted
def remove_tracking_from_link(url):
    if not url:
        # See is_image_url for why this is a conditional. Alone among these
        # helpers this one SURVIVES None today, and only by accident: the
        # bytes netloc b'' can never equal the str 'youtu.be', so the rewrite
        # branch (which does call str methods on the parse result) is never
        # entered. That is one added line away from being a crash, so the
        # passthrough is made explicit rather than left to the accident.
        return url
    try:
        parsed_url = urlparse(url)
    except ValueError:
        # Malformed netloc (unbalanced IPv6 bracket, bad IPv6 literal, or a
        # host urllib rejects under NFKC normalization). Nothing to rewrite --
        # the same answer the else: arm gives for any non-youtu.be link.
        return url

    if parsed_url.netloc == 'youtu.be':
        # Extract video ID
        video_id = parsed_url.path[1:]  # Remove leading slash

        # Preserve 't' parameter if it exists
        query_params = parse_qs(parsed_url.query)
        if 't' in query_params:
            new_query_params = {'t': query_params['t']}
            new_query_string = urlencode(new_query_params, doseq=True)
        else:
            new_query_string = ''

        cleaned_url = f"https://youtube.com/watch?v={video_id}"
        if new_query_string:
            new_query_string = new_query_string.replace('t=', 'start=')
            cleaned_url += f"&{new_query_string}"

        return cleaned_url
    else:
        return url


# Fixes URLs so we're more likely to get a thumbnail from youtube, and more posts from streaming sites are embedded
# Also duplicates link tracking removal from the function above.
def fixup_url(url):
    thumbnail_url = embed_url = url
    if not url:
        # See is_image_url for why this is a conditional. This one crashes
        # before the parse result is ever touched -- len(None) at the peertube
        # length test below is TypeError -- so guarding the urlparse alone
        # could never have covered it. (url, url) is this function's own
        # passthrough, and it is what an empty string already returns.
        return url, url
    try:
        parsed_url = urlparse(url)
    except ValueError:
        # Malformed netloc (unbalanced IPv6 bracket, bad IPv6 literal, or a
        # host urllib rejects under NFKC normalization). Nothing to fix up --
        # the same passthrough this returns for any host outside
        # youtube_domains.
        return url, url

    # fixup embed_url for peertube videos shared outside of the channel
    if len(url) > 25 and url[-25:][:3] == '/w/':
        peertube_domains = db.session.execute(text("SELECT domain FROM instance WHERE software = 'peertube'")).scalars()
        if parsed_url.netloc in peertube_domains:
            try:
                response = get_request(url, headers={'Accept': AP_FETCH_ACCEPT})
                if response.status_code == 200:
                    try:
                        video_json = response.json()
                        if 'id' in video_json:
                            embed_url = video_json['id']
                        response.close()
                    except (ValueError, TypeError):
                        # ValueError: the body is not JSON at all. httpx's
                        # .json() is json.loads(self.content) over BYTES, so a
                        # malformed body surfaces as json.JSONDecodeError for
                        # some inputs (b'not json') and UnicodeDecodeError for
                        # others (b'\x80\x81\x82'). Both descend from
                        # ValueError; neither descends from the other.
                        # TypeError: the body is valid JSON but not a mapping.
                        # `'id' in None` and `'id' in 5` raise, and a bare
                        # string body that happens to contain "id" gets past
                        # the membership test and raises on the subscript
                        # ("string indices must be integers").
                        response.close()
            except httpx.HTTPError:
                # get_request normalises every transport failure it can raise
                # to httpx.HTTPError: the is_invalid_get_request_uri refusal,
                # httpx.InvalidURL, ValueError, httpx.StreamError, and both
                # retry paths (one re-raises httpx.ReadError, an HTTPError
                # subclass). urlparse's own ValueError cannot reach here -- it
                # is caught at the top of this function.
                pass

    youtube_domains = ['www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtube.com', 'youtu.be']

    if not parsed_url.netloc in youtube_domains:
        return thumbnail_url, embed_url
    else:
        video_id = timestamp = None
        path = parsed_url.path
        query_params = parse_qs(parsed_url.query)

        # Handle YouTube playlists and posts - let them through unmolested
        if path == '/playlist' and 'list' in query_params or path.startswith("/post/"):
            thumbnail_url = ''
            embed_url = url
            return thumbnail_url, embed_url

        if path:
            if path.startswith('/shorts/') and len(path) > 8:
                video_id = path[8:]
            elif path == '/watch' and 'v' in query_params:
                video_id = query_params['v'][0]
            else:
                video_id = path[1:]
        if not video_id:
            return thumbnail_url, embed_url
        if 'start' in query_params:
            timestamp = query_params['start'][0]
        elif 't' in query_params:
            timestamp = query_params['t'][0]

        thumbnail_url = 'https://youtu.be/' + video_id
        embed_url = 'https://www.youtube.com/watch?v=' + video_id
        if timestamp:
            timestamp_param = {'start': timestamp}
            timestamp_query = urlencode(timestamp_param, doseq=True)
            embed_url += f"&{timestamp_query}"

        return thumbnail_url, embed_url


def show_ban_message():
    flash(_('You have been banned.'), 'error')
    logout_user()
    resp = make_response(redirect(url_for('main.index')))
    resp.set_cookie('sesion', '17489047567495', expires=datetime(year=2099, month=12, day=30))
    return resp


# search a sorted list using a binary search. Faster than using 'in' with a unsorted list.
def in_sorted_list(arr, target):
    index = bisect.bisect_left(arr, target)
    return index < len(arr) and arr[index] == target


@cache.memoize(timeout=600)
def recently_upvoted_posts(user_id) -> List[int]:
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=600)
def recently_downvoted_posts(user_id) -> List[int]:
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)


@cache.memoize(timeout=600)
def recently_upvoted_post_replies(user_id) -> List[int]:
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=600)
def recently_downvoted_post_replies(user_id) -> List[int]:
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)


def languages_for_form(all_languages=False):
    used_languages = []
    if current_user.is_authenticated:
        if current_user.read_language_ids is None or len(current_user.read_language_ids) == 0:
            all_languages=True
        # if they've defined which languages they read, only present those as options for writing.
        # otherwise, present their most recently used languages and then all other languages
        if current_user.read_language_ids is None or len(current_user.read_language_ids) == 0:
            recently_used_language_ids = db.session.execute(text("""SELECT language_id
                                                                    FROM (
                                                                        SELECT language_id, posted_at
                                                                        FROM "post"
                                                                        WHERE user_id = :user_id
                                                                        UNION ALL
                                                                        SELECT language_id, posted_at
                                                                        FROM "post_reply"
                                                                        WHERE user_id = :user_id
                                                                    ) AS subquery
                                                                    GROUP BY language_id
                                                                    ORDER BY MAX(posted_at) DESC
                                                                    LIMIT 10"""),
                                                            {'user_id': current_user.id}).scalars().all()

            # note: recently_used_language_ids is now a List, ordered with the most recently used at the top
            # but Language.query.filter(Language.id.in_(recently_used_language_ids)) isn't guaranteed to return
            # language results in the same order as that List :(
            for language_id in recently_used_language_ids:
                if language_id is not None:
                    used_languages.append((language_id, ""))
        else:
            for language in Language.query.filter(Language.id.in_(tuple(current_user.read_language_ids))).order_by(Language.name).all():
                used_languages.append((language.id, language.name))

        if not used_languages:
            id = site_language_id()
            if id:
                used_languages.append((id, ""))

    other_languages = []
    for language in Language.query.order_by(Language.name).all():
        try:
            i = used_languages.index((language.id, ""))
            used_languages[i] = (language.id, language.name)
        except:
            if all_languages and language.code != "und":
                other_languages.append((language.id, language.name))

    return used_languages + other_languages


def flair_for_form(community_id):
    result = []
    for flair in CommunityFlair.query.filter(CommunityFlair.community_id == community_id).order_by(CommunityFlair.flair):
        result.append((flair.id, flair.flair))
    return result


def find_flair_id(flair: str, community_id: int) -> int | None:
    flair = CommunityFlair.query.filter(CommunityFlair.community_id == community_id,
                                        CommunityFlair.flair == flair.strip()).first()
    if flair:
        return flair.id
    else:
        return None


def site_language_id(site=None):
    if site is not None and site.language_id:
        return site.language_id
    if g and hasattr(g, 'site') and g.site.language_id:
        return g.site.language_id
    else:
        english = db.session.query(Language).filter(Language.code == 'en').first()
        return english.id if english else None


def site_language_code(site=None):
    if site is not None and site.language_id:
        return db.session.get(Language, site.language_id).code
    if g and hasattr(g, 'site') and g.site.language_id:
        return db.session.get(Language, g.site.language_id).code
    else:
        english = db.session.query(Language).filter(Language.code == 'en').first()
        return english.code if english else ''


def read_language_choices() -> List[tuple]:
    result = []
    for language in Language.query.order_by(Language.name).all():
        result.append((language.id, language.name))
    return result


def actor_contains_blocked_words(actor: str):
    """Whether an actor name is one the admin has blocked.

    D1388. `'' in anything` is True, and nothing skipped an empty entry -- so one
    blank line in the setting blocked EVERY actor. A textarea submits `'spam\r\n'`
    for one word and an Enter, and `'\r'.strip()` is `''`, so the most ordinary
    way to fill this setting was enough. Measured against an innocent actor:

        'spam'          not blocked   (correct)
        'spam\n'        BLOCKED
        'spam\r\n'      BLOCKED
        '\nspam'        BLOCKED
        'spam\n\nscam'  BLOCKED

    Three callers made that a silent outage: `find_actor_or_create`
    (app/activitypub/actor.py:72) resolves no remote actor at all,
    `app/auth/util.py:219` refuses every registration, and
    `app/auth/oauth_util.py:277` every OAuth signup. `blocked_phrases()` in this
    same module already skips empty entries with `if phrase != ''`.
    """
    actor = actor.lower().strip()
    blocked_words = get_setting('actor_blocked_words')
    if blocked_words and blocked_words.strip() != '':
        for blocked_word in blocked_words.split('\n'):
            blocked_word = blocked_word.lower().strip()
            if not blocked_word:
                continue
            if blocked_word in actor:
                return True
    return False


def actor_profile_contains_blocked_words(user: User) -> bool:
    if user is None or not isinstance(user, User):
        return False
    blocked_words = get_setting('actor_bio_blocked_words')
    if blocked_words and blocked_words.strip() != '':
        for blocked_word in blocked_words.split('\n'):
            blocked_word = blocked_word.lower().strip()
            # D1388, as in actor_contains_blocked_words above: an empty entry
            # matched every bio, so `find_actor_or_create` refused every user who
            # had one.
            if not blocked_word:
                continue
            if user.about_html and blocked_word in user.about_html.lower():
                return True
    return False


MODERATION_NOTICE_ACTIONS = frozenset({'delete_post', 'restore_post', 'lock_post', 'unlock_post', 'edit_post_labels',
                                       'delete_post_reply', 'restore_post_reply', 'lock_post_reply',
                                       'unlock_post_reply'})


def add_to_modlog(action: str, actor: User, target_user: User = None, reason: str = '',
                  community: Community = None, post: Post = None, reply: PostReply = None,
                  link: str = '', link_text: str = '', site_domain_id: int | None = None, public: bool = True,
                  remove_data: bool | None = None):
    """ Adds a new entry to the Moderation Log. `site_domain_id` is the domain a scoped grant acted under (RB9).
    `public` False keeps the entry out of a public modlog whatever the setting (a private community's theme). """
    if action not in ModLog.action_map.keys():
        raise Exception('Invalid action: ' + action)
    if actor.is_instance_admin() or user_access('view modlog', actor.id, on=community or target_user):
        action_type = 'admin'
    else:
        action_type = 'mod'
    community_id = community.id if community else None
    target_user_id = target_user.id if target_user else None
    if site_domain_id is None and (community or target_user):   # RB9: the domain the action was about
        site_domain_id = permissions.home_domain_id(community or target_user)
    # The modlog can be public. Content only some viewers may see (D19) is named neither by its title or body nor by its author.
    if any(obj is not None and (obj.visibility or 'public') not in OPEN_VISIBILITIES
           for obj in (post, reply, reply.post if reply else None)):
        link_text = 'followers-only content'  # the target user is kept; readers who are not admins never see it (R3)
    post_id = post.id if post else None
    reply_id = reply.id if reply else None
    reason = shorten_string(reason, 512)
    public = public and get_setting('public_modlog', False) and action not in ModLog.admin_only_actions
    modlog_item = ModLog(user_id=actor.id, type=action_type, action=action, target_user_id=target_user_id,
                         community_id=community_id, post_id=post_id, reply_id=reply_id,
                         reason=reason, link=link, link_text=link_text, public=public,
                         site_domain_id=site_domain_id, remove_data=remove_data)
    db.session.add(modlog_item)
    db.session.commit()

    # Fire hook for plugin, after commit so that it has an id field
    plugins.fire_hook("new_modlog_item", data=modlog_item)
    if action in MODERATION_NOTICE_ACTIONS:
        _tell_author(action, action_type, actor, target_user, community, post, reply, reason)


def _moderation_notice_title(action: str, action_type: str, community: Community, post: Post) -> str:
    """The notice's title, in the current locale. The community comes first: the title is cut to fit, from its end."""
    names = dict(who=_('An admin') if action_type == 'admin' else _('A moderator'),
                 community=shorten_string(community.title, 40), title=post.title)
    return shorten_string({
        'delete_post': _('%(who)s removed your post in %(community)s: %(title)s', **names),
        'restore_post': _('%(who)s restored your post in %(community)s: %(title)s', **names),
        'lock_post': _('%(who)s turned comments off for your post in %(community)s: %(title)s', **names),
        'unlock_post': _('%(who)s turned comments back on for your post in %(community)s: %(title)s', **names),
        'edit_post_labels': _('%(who)s changed the labels on your post in %(community)s: %(title)s', **names),
        'delete_post_reply': _('%(who)s removed your comment in %(community)s, on: %(title)s', **names),
        'restore_post_reply': _('%(who)s restored your comment in %(community)s, on: %(title)s', **names),
        'lock_post_reply': _('%(who)s turned replies off under your comment in %(community)s, on: %(title)s', **names),
        'unlock_post_reply': _('%(who)s turned replies back on under your comment in %(community)s, on: %(title)s',
                               **names),
    }[action], 150)


def _tell_author(action: str, action_type: str, actor: User, author: User | None, community: Community | None,
                 post: Post | None, reply: PostReply | None, reason: str) -> None:
    """Tell a local author that a moderator or admin acted on their content (spec 2026-11-03-rbac-design.md, follow-up
    3). The notice names no one, so it has no author_id, and nothing in it says who acted. A remote author is told by
    their own server, from the activity sent there."""
    post = post or (reply.post if reply else None)
    if post is None or author is None or author.id == actor.id or not author.is_local():
        return
    community = community or post.community
    if post.deleted and post.user_id != author.id:   # a removed post's page opens for its author alone
        url = f'/c/{community.link()}'
    else:
        url = f'/post/{post.id}' + (f'#comment_{reply.id}' if reply else '')
    targets = {'gen': '0', 'post_id': post.id, 'community_id': community.id, 'reason': reason}
    if reply:
        targets['comment_id'] = reply.id
    with force_locale(get_recipient_language(author.id)):
        db.session.add(Notification(title=_moderation_notice_title(action, action_type, community, post), url=url,
                                    user_id=author.id, author_id=None, notif_type=NOTIF_MODERATION, subtype=action,
                                    targets=targets))
    author.unread_notifications += 1
    db.session.commit()


def post_labels(post: Post) -> dict:
    """The labels on `post` that someone other than its author may change: take this before changing them, and give it
    to `record_label_change` after."""
    return {'NSFW': bool(post.nsfw), 'NSFL': bool(post.nsfl), 'AI': bool(post.ai_generated),
            'flair': sorted(flair.flair for flair in post.flair)}


def record_label_change(post: Post, before: dict, actor: User) -> None:
    """A change to someone else's labels goes in the modlog and tells a local author (spec 2026-11-03-rbac-design.md,
    follow-up 2). The reason says what changed, and stays in English as the modlog's other records do."""
    after = post_labels(post)
    if after == before or actor.id == post.user_id:
        return
    changes = [f"{name} {'on' if after[name] else 'off'}" for name in ('NSFW', 'NSFL', 'AI')
               if after[name] != before[name]]
    if after['flair'] != before['flair']:
        changes.append('flair: ' + (', '.join(after['flair']) or 'none'))
    add_to_modlog('edit_post_labels', actor=actor, target_user=post.author, reason='; '.join(changes),
                  community=post.community, post=post, link_text=shorten_string(post.title), link=f'post/{post.id}')


class Authorised:
    """A person a route has already authorised by other means than the alpha API's JWT (a Mastodon app's OAuth token,
    app.oauth_server.protect.require_oauth): what such a route passes the shared functions as their `auth`, which
    authorise_api_user takes in place of a bearer JWT. Only server code makes one, after its own check."""
    __slots__ = ('user',)

    def __init__(self, user: User):
        self.user = user


class ApiAuthError(Exception):
    """A bearer token is missing, malformed, revoked, expired or no longer usable
    (account unverified, banned, deleted or awaiting approval). The API error
    handler maps this to HTTP 401 so apps know to sign in again."""


def authorise_api_user(auth, return_type=None, id_match=None) -> User | dict | int:
    if isinstance(auth, Authorised):
        user = auth.user
        if user is None or user.ap_id is not None or not user.verified or user.banned is True or user.deleted is True \
                or user.login_disabled or user_email_refused(user):
            raise ApiAuthError('incorrect_login')
        if user.access_has_lapsed():
            raise Exception('access_lapsed')
        return _authorised_answer(user, return_type, id_match)
    if not auth:
        raise ApiAuthError('incorrect_login')
    token = bearer_credentials(auth)
    if token is None:
        raise ApiAuthError('incorrect_login')

    try:
        decoded = jwt.decode(token, current_app.config['SECRET_KEY'], algorithms=["HS256"])
    except InvalidTokenError as e:
        # InvalidTokenError, not DecodeError: PyJWT raises ExpiredSignatureError
        # for an expired token and ImmatureSignatureError for one dated in the
        # future, and both are SIBLINGS of DecodeError under InvalidTokenError
        # rather than subclasses of it. Catching only DecodeError let them
        # escape as themselves, and app/api/alpha/__init__.py's error handler
        # treats any exception whose message is not exactly 'incorrect_login' as
        # an application error -- logging it and capturing it to Sentry, and
        # echoing its text back to the caller. Expiry is the commonest
        # legitimate rejection there is; it is not an application error.
        #
        # InvalidTokenError covers every way a token itself can be bad
        # (DecodeError, InvalidSignatureError, ExpiredSignatureError,
        # ImmatureSignatureError, InvalidAlgorithmError, MissingRequiredClaimError,
        # and any future sibling) without swallowing InvalidKeyError, which sits
        # outside it and means this server's SECRET_KEY is unusable -- that one
        # IS an application error and must keep escaping.
        #
        # The reason goes to the log, where it is useful; the caller gets the
        # same bare 'incorrect_login' as every other rejection, because the
        # handler compares on that exact string and because telling a caller
        # WHICH check its token failed narrows an attacker's search.
        current_app.logger.info('authorise_api_user: bearer token rejected by jwt.decode: %s: %s',
                                type(e).__name__, e)
        raise ApiAuthError('incorrect_login')

    if decoded:
        if RevokedToken.query.filter_by(jti=decoded.get('jti')).first():
            raise ApiAuthError('incorrect_login')
        user_id = decoded['sub']
        user = db.session.get(User, user_id)
        if user is None:
            raise ApiAuthError('incorrect_login')
        if user.ap_id is not None or not user.verified or user.banned is True or user.deleted is True \
                or user.login_disabled or user_email_refused(user):
            raise ApiAuthError('incorrect_login')
        if user.access_has_lapsed():   # M12: renewing is the web page's
            raise Exception('access_lapsed')
        if user.password_updated_at:
            changed = user.password_updated_at.replace(tzinfo=timezone.utc)   # stamped naive, in UTC (utcnow)
            issued_us = decoded.get('iat_us')
            if isinstance(issued_us, int) and not isinstance(issued_us, bool):   # to the microsecond: no window
                if issued_us < round(changed.timestamp() * 1_000_000):
                    raise ApiAuthError('incorrect_login')
            elif decoded['iat'] < int(changed.timestamp()):   # a token from before `iat_us`: whole seconds
                raise ApiAuthError('incorrect_login')
        return _authorised_answer(user, return_type, id_match)


def _authorised_answer(user: User, return_type, id_match) -> User | dict | int:
    """What authorise_api_user answers for the account `user` it authorised: the model, a dict of what the alpha API
    reads of it, or its id."""
    if id_match and user.id != id_match:
        raise Exception('incorrect_login')
    if has_request_context():   # the account acting in this request: its fetches name its domain (acting_domain)
        act_in_this_request(user.home_domain())
    if return_type and return_type == 'model':
        return user
    elif return_type and return_type == 'dict':
        user_ban_community_ids = communities_banned_from(user.id)
        followed_community_ids = sorted(db.session.execute(text(
            'SELECT community_id FROM "community_member" WHERE user_id = :user_id'),
            {'user_id': user.id}).scalars())  # sorted so that in_sorted_list can be used
        bookmarked_reply_ids = list(db.session.execute(text(
            'SELECT post_reply_id FROM "post_reply_bookmark" WHERE user_id = :user_id'),
            {'user_id': user.id}).scalars())
        blocked_creator_ids = blocked_users(user.id)
        upvoted_reply_ids = recently_upvoted_post_replies(user.id)
        downvoted_reply_ids = recently_downvoted_post_replies(user.id)
        subscribed_reply_ids = list(db.session.execute(text(
            'SELECT entity_id FROM "notification_subscription" WHERE type = :type and user_id = :user_id'),
            {'type': NOTIF_REPLY, 'user_id': user.id}).scalars())
        moderated_community_ids = list(db.session.execute(text(
            'SELECT community_id FROM "community_member" WHERE user_id = :user_id AND is_moderator = true'),
            {'user_id': user.id}).scalars())
        user_dict = {
            'id': user.id,
            'user_ban_community_ids': user_ban_community_ids,
            'followed_community_ids': followed_community_ids,
            'bookmarked_reply_ids': bookmarked_reply_ids,
            'blocked_creator_ids': blocked_creator_ids,
            'upvoted_reply_ids': upvoted_reply_ids,
            'downvoted_reply_ids': downvoted_reply_ids,
            'subscribed_reply_ids': subscribed_reply_ids,
            'moderated_community_ids': moderated_community_ids
        }
        return user_dict
    else:
        return user.id


# Set up a new SQLAlchemy session specifically for Celery tasks
def get_task_session() -> Session:
    # Use the same engine as the main app, but create an independent session
    return Session(bind=db.engine)


@contextmanager
def patch_db_session(task_session):
    """Temporarily replace db.session with task_session for functions that use it internally"""

    # Only patch if we're not in a Flask request context (i.e., in a Celery worker)
    if has_request_context():
        # In Flask request context, don't patch - just use the existing session
        yield
        return

    original_session = db.session

    # Create a wrapper that makes the task session work with Flask-SQLAlchemy's Model.query
    class SessionWrapper:
        def __init__(self, session):  # noqa: F811
            self._session = session

        def __call__(self):
            return self._session

        def __getattr__(self, name):
            # Handle scoped session methods that don't exist on regular Session
            if name == 'remove':
                # For task sessions, we don't want to remove since we manage the lifecycle
                return lambda: None
            return getattr(self._session, name)

    db.session = SessionWrapper(task_session)
    try:
        yield
    finally:
        db.session = original_session


def get_redis_connection(connection_string=None, **options) -> redis.Redis:
    """A client for `connection_string` (default CACHE_REDIS_URL); `options` go to redis.Redis (e.g. timeouts)."""
    if connection_string is None:
        connection_string = current_app.config['CACHE_REDIS_URL']
    if connection_string.startswith('unix://'):
        unix_socket_path, db, password = parse_redis_pipe_string(connection_string)
        return redis.Redis(unix_socket_path=unix_socket_path, db=db, password=password, decode_responses=True, **options)
    else:
        host, port, db, password = parse_redis_socket_string(connection_string)
        return redis.Redis(host=host, port=port, db=db, password=password, decode_responses=True, **options)


def parse_redis_pipe_string(connection_string: str):
    if connection_string.startswith('unix://'):
        # Parse the connection string
        parsed_url = urlparse(connection_string)

        # Extract the path (Unix socket path)
        unix_socket_path = parsed_url.path

        # Extract query parameters (if any)
        query_params = parse_qs(parsed_url.query)

        # Extract database number (default to 0 if not provided)
        db = int(query_params.get('db', [0])[0])

        # Extract password (if provided)
        password = query_params.get('password', [None])[0]

        return unix_socket_path, db, password


def parse_redis_socket_string(connection_string: str):
    # Parse the connection string
    parsed_url = urlparse(connection_string)

    # Extract password
    password = parsed_url.password

    # Extract host and port
    host = parsed_url.hostname
    port = parsed_url.port

    # Extract database number (default to 0 if not provided)
    db_num = int(parsed_url.path.lstrip('/') or 0)

    return host, port, db_num, password


def download_defeds(defederation_subscription_id: int, domain: str, replace: bool = False):
    if current_app.debug:
        download_defeds_worker(defederation_subscription_id, domain, replace)
    else:
        download_defeds_worker.delay(defederation_subscription_id, domain, replace)


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it (plan C3)
def download_defeds_worker(defederation_subscription_id: int, domain: str, replace: bool = False):
    session = get_task_session()  # noqa: F811
    try:
        # Every host in canonical_host's spelling, the one instance_banned compares: a list's '[0:0::1]' is '::1'.
        allowed_instances = {canonical_host(instance.domain) for instance in session.query(AllowedInstances).all()}
        defederation_list = retrieve_defederation_list(domain)
        if defederation_list is None:
            # Could not fetch the list: that is not an empty list, so the
            # subscription's existing bans stay as they are.
            current_app.logger.warning(f'Could not download the defederation list from {domain}')
            return
        # The periodic sync replaces the subscription's bans. The old rows go in
        # the same transaction the new ones arrive in, and only once the new
        # list is in hand, so a failed download never leaves instances unbanned.
        if replace:
            session.query(BannedInstances).filter(
                BannedInstances.subscription_id == defederation_subscription_id).delete()
        # A domain the list names twice, or a subscription downloaded twice
        # from the admin screen, used to insert a second row: nothing here
        # looked for one, and `BannedInstances.domain` is not unique.
        already = {row.domain for row in session.query(BannedInstances).filter(
            BannedInstances.subscription_id == defederation_subscription_id)}
        for defederation_url in map(canonical_host, defederation_list):
            if defederation_url not in allowed_instances and defederation_url not in already:
                already.add(defederation_url)
                session.add(BannedInstances(domain=defederation_url, reason='auto', subscription_id=defederation_subscription_id))
        session.commit()
    finally:
        session.close()


def retrieve_defederation_list(domain: str) -> Optional[List[str]]:
    """The domains `domain` blocks, or None when the list could not be fetched
    (unreachable, not 200, not JSON, or not the expected shape)."""
    result = []
    software = instance_software(domain)
    if software == 'lemmy' or software == 'piefed' or software == 'pylova':
        try:
            response = get_request(f'https://{domain}/api/v3/federated_instances', max_bytes=DOMAIN_LIST_MAX_BYTES,
                                   max_seconds=DOMAIN_LIST_MAX_SECONDS, retry=True)
        except:
            response = None
        if not response or response.status_code != 200:
            return None
        # Everything below is another instance's answer, and this runs in a
        # Celery worker: a missing key was a KeyError that stopped the
        # subscription updating and left the task session open.
        try:
            instance_data = response.json()
        except ValueError:
            return None
        if not isinstance(instance_data, dict):
            return None
        blocked = instance_data.get('federated_instances') or {}
        if not isinstance(blocked, dict) or not isinstance(blocked.get('blocked') or [], list):
            return None
        for row in blocked.get('blocked') or []:
            if isinstance(row, dict) and row.get('domain'):
                result.append(row['domain'])
    else:  # Assume mastodon-compatible API
        try:
            response = get_request(f'https://{domain}/api/v1/instance/domain_blocks', retry=True)
        except:
            response = None
        if not response or response.status_code != 200:
            return None
        try:
            instance_data = response.json()
        except ValueError:
            return None
        if not isinstance(instance_data, list):
            return None
        for row in instance_data:
            if isinstance(row, dict) and row.get('domain'):
                result.append(row['domain'])

    return result


def instance_software(domain: str):
    instance = Instance.query.filter(Instance.domain == domain).first()
    return instance.software.lower() if instance else ''


NODEINFO_MAX_BYTES = 64 * 1024   # a nodeinfo document is a few hundred bytes


def remote_instance_software(remote_url: str, timeout: float | None = None) -> str:
    """Return a remote instance's software name, lowercased, from its nodeinfo.

    Raises if nodeinfo is missing, malformed, or advertises no schema 2.0/2.1
    link, so the caller can report that rather than failing further downstream on
    an endpoint the software does not have.

    When /.well-known/nodeinfo gives no 2.0/2.1 link, NodeInfo2
    (/.well-known/x-nodeinfo2, `server.software`) is read instead: Castopod
    1.13.5 answers /.well-known/nodeinfo with 404 and serves only NodeInfo2
    (interop D24, observed 2026-10-04 on casto.bitcoinaudible.de).

    `timeout`, in seconds, caps the whole read (every request together, no retry,
    through get_request_capped); None keeps get_request's own timeouts and retry.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        nodeinfo = _nodeinfo_json(f'{remote_url}/.well-known/nodeinfo', deadline)
    except ValueError:   # a 404 page in HTML: no nodeinfo 2.x, so NodeInfo2 below
        nodeinfo = None

    schemas = ('http://nodeinfo.diaspora.software/ns/schema/2.0',
               'http://nodeinfo.diaspora.software/ns/schema/2.1')
    instanceinfo_url = None
    links = nodeinfo.get('links') if isinstance(nodeinfo, dict) else None
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict) and link.get('rel') in schemas and _nodeinfo_href_on_host(link.get('href'), remote_url):
            instanceinfo_url = link.get('href')

    if not instanceinfo_url:
        return _nodeinfo2_software(remote_url, deadline)

    instanceinfo = _nodeinfo_json(instanceinfo_url, deadline)

    name = ((instanceinfo or {}).get('software') or {}).get('name')
    if not name:
        raise Exception(f'{remote_url} nodeinfo does not name its software')

    return name.lower()


def _nodeinfo_href_on_host(href, remote_url: str) -> bool:
    """True when a nodeinfo 2.x `href` is https on remote_url's own host (lower-case, no trailing dot): a host may
    not make this server fetch a URL on another host (interop D24 security review). Otherwise the NodeInfo2 path runs,
    as when no 2.x link exists."""
    if not isinstance(href, str) or not href.lower().startswith('https://'):
        return False
    href_host = (url_host(href) or '').lower().rstrip('.')
    own_host = (url_host(remote_url) or '').lower().rstrip('.')
    return bool(href_host) and href_host == own_host


def _nodeinfo_json(uri: str, deadline: float | None):
    """The decoded JSON at `uri`; ValueError when it is not JSON. With a deadline (time.monotonic()), one
    capped request in the time left, else get_request."""
    if deadline is None:
        response = get_request(uri)
        try:
            return response.json()
        finally:
            response.close()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.HTTPError(f'HTTPError: no time left to read {uri}')
    _status, body = get_request_capped(uri, NODEINFO_MAX_BYTES, max_seconds=remaining)
    if body is None:
        raise httpx.HTTPError(f'HTTPError: {uri} too large or too slow')
    return json.loads(body)


def _nodeinfo2_software(remote_url: str, deadline: float | None = None) -> str:
    """remote_instance_software's fallback: `server.software` from NodeInfo2, lowercased; raises when absent."""
    try:
        document = _nodeinfo_json(f'{remote_url}/.well-known/x-nodeinfo2', deadline)
    except ValueError:
        document = None
    server = document.get('server') if isinstance(document, dict) else None
    name = server.get('software') if isinstance(server, dict) else None
    if not isinstance(name, str) or not name:
        raise Exception(f'{remote_url} advertises no nodeinfo 2.0 or 2.1 endpoint and no NodeInfo2 software')
    return name.lower()


# ----------------------------------------------------------------------
# Return contents of referrer with a fallback
def referrer(default: str = None) -> str:
    """Where to send the user next, from the first source that is safe to use.

    All three sources are user-controlled and ~29 call sites hand the result
    straight to `redirect()`, so each one is checked with is_safe_redirect_target
    -- the same function `back()` uses. `?next=` and the posted `referrer` field
    used to be returned verbatim (`?next=https://evil.example` was an open
    redirect) and the header was guarded only by a bypassable substring test.

    A source that fails the check is skipped, not raised on: the next source is
    tried, and finally the default.
    """
    for candidate in (request.args.get('next'), request.form.get('referrer'), request.referrer):
        if candidate and is_safe_redirect_target(candidate):
            return candidate
    if default:
        return default
    return url_for('main.index')


def create_captcha(length=4):
    code = ""
    for i in range(length):
        code += str(random.choice(['2', '3', '4', '5', '6', '8', '9']))

    imagedata = ImageCaptcha().generate(code)
    image = "data:image/jpeg;base64," + base64.b64encode(imagedata.read()).decode()

    audiodata = AudioCaptcha().generate(code)
    audio = "data:audio/wav;base64," + base64.b64encode(audiodata).decode()

    uuid = os.urandom(12).hex()

    with onion_store_needed():
        captcha_store().set("captcha_" + uuid, code, ex=30 * 60)

    return {"uuid": uuid, "audio": audio, "image": image}


def captcha_store():
    """Where a captcha's code waits for its answer: the RAM-only onion store for an onion request
    (app/onion_store.py), the main Redis otherwise."""
    return app_pkg.onion_redis_client if is_onion_request() else get_redis_connection()


def decode_captcha(uuid: str, code: str):
    re_uuid = re.compile(r'^([a-fA-F0-9]{24})$')
    try:
        if not re.fullmatch(re_uuid, uuid):
            return False
    except TypeError:
        return False

    redis_client = captcha_store()
    # GETDEL reads and deletes in a single atomic command (requires Redis >= 6.2,
    # already the version pinned by compose.yaml/compose.dev.yaml/compose.test.yaml).
    # A separate get() then delete() left a TOCTOU window: two concurrent callers
    # could both read the code before either deleted it, so one solved captcha
    # could validate more than once.
    with onion_store_needed():
        saved_code = redis_client.getdel("captcha_" + uuid)
    if saved_code is not None and code is not None:
        if code.lower() == saved_code.lower():
            return True
    return False


class CaptchaField(StringField):
    widget = TextInput()

    def __call__(self, *args, **kwargs):
        self.data = ''
        captcha = create_captcha()
        input_field_html = super(CaptchaField, self).__call__(*args, **kwargs)
        return Markup("""<input type="hidden" name="captcha_uuid" value="{uuid}" id="captcha-uuid">
                         <img src="{image}" class="border mb-2" id="captcha-image" alt="{alt}">
                         <audio src="{audio}" type="audio/wav" controls aria-label="{audio_label}"></audio>
                         <button type="button" class="btn btn-outline-secondary btn-sm mb-2" id="captcha-refresh-button"
                                 data-url="{refresh_url}" data-done="{done}" data-failed="{failed}" hidden>{refresh}</button>
                         <span class="visually-hidden" id="captcha-status" aria-live="polite"></span>
                         <br />
                      """).format(uuid=captcha["uuid"], image=captcha["image"], audio=captcha["audio"],
                                  refresh_url=url_for('auth.new_captcha'), refresh=_('New code'), done=_('New code shown.'),
                                  failed=_('Could not get a new code. Reload the page to try again.'),
                                  alt=_('Captcha: distorted characters to type in the box below. The audio player '
                                        'reads them out.'),
                                  audio_label=_('Captcha, read aloud')) + input_field_html

    def post_validate(self, form, validation_stopped):
        if decode_captcha(request.form.get('captcha_uuid', None), self.data):
            pass
        else:
            raise ValidationError(_l('Wrong Captcha text.'))


user2_cache = {}


def wilson_confidence_lower_bound(ups, downs, z = 1.281551565545) -> float:
    if ups is None or ups < 0:
        ups = 0
    if downs is None or downs < 0:
        downs = 0
    n = ups + downs
    if n == 0:
        return 0.0
    p = float(ups) / n
    left = p + 1 / (2 * n) * z * z
    right = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    under = 1 + 1 / n * z * z
    return (left - right) / under


def jaccard_similarity(user1_upvoted: set, user2_id: int):
    if user2_id not in user2_cache:
        user2_upvoted_posts = ['post/' + str(id) for id in recently_upvoted_posts(user2_id)]
        user2_upvoted_replies = ['reply/' + str(id) for id in recently_upvoted_post_replies(user2_id)]
        user2_cache[user2_id] = set(user2_upvoted_posts + user2_upvoted_replies)

    user2_upvoted = user2_cache[user2_id]

    if len(user2_upvoted) > 12:
        intersection = len(user1_upvoted.intersection(user2_upvoted))
        union = len(user1_upvoted.union(user2_upvoted))

        return (intersection / union) * 100
    else:
        return 0


def dedupe_post_ids(post_ids: List[Tuple[int, Optional[List[int]], int, int]], limit_to_visible: bool = True) -> List[int]:
    # Remove duplicate posts based on cross-posting rules
    # post_ids is a list of tuples: (post_id, cross_post_ids, user_id, reply_count)
    result = []
    if post_ids is None or len(post_ids) == 0:
        return result

    seen_before = set()  # Track which post IDs we've already processed to avoid duplicates
    priority = set()     # Track post IDs that should be prioritized (kept over their cross-posts)
    lvp = low_value_reposters()  # Get set of bot user IDs
    visible_post_ids = {p[0] for p in post_ids}  # Set of all post IDs that are visible to the user
    # Maps post_id -> (reply_count, is_bot), built once. A post id listed twice keeps its last row.
    post_info = {p[0]: (p[3], p[2] in lvp) for p in post_ids}

    for post_id in post_ids:
        # If this post has cross-posts AND it's not already prioritized or seen
        if post_id[1] and post_id[0] not in priority and post_id[0] not in seen_before:
            # Get all cross-posts including the current post
            all_related_posts = [post_id[0]] + list(post_id[1])

            # If limit_to_visible=True, only consider cross-posts that are actually visible
            if limit_to_visible:
                all_related_posts = [cp for cp in all_related_posts if cp in visible_post_ids]

            # Only proceed if we have posts to consider
            if all_related_posts:
                # Only keep related posts that actually exist in post_ids
                all_related_posts = [pid for pid in all_related_posts if pid in post_info]

                # Only perform deduplication if we have at least 2 related posts
                # (if we only have 1, it's just the current post with no actual alternatives)
                if len(all_related_posts) >= 2:
                    # If current post is from a bot, try to find a non-bot alternative
                    current_is_bot = post_id[2] in lvp
                    if current_is_bot:
                        # Separate into bot and non-bot posts
                        non_bot_posts = [pid for pid in all_related_posts if not post_info[pid][1]]

                        if non_bot_posts:
                            # Choose the non-bot post with the most replies
                            best_post = max(non_bot_posts, key=lambda x: post_info[x][0])
                        else:
                            # No non-bot alternatives, choose the bot post with the most replies
                            best_post = max(all_related_posts, key=lambda x: post_info[x][0])
                    else:
                        # Current post is not from a bot, choose post with most replies (regardless of bot status)
                        best_post = max(all_related_posts, key=lambda x: post_info[x][0])

                    priority.add(best_post)

                    # Mark all other related posts as seen to avoid duplicates
                    for related_post in all_related_posts:
                        if related_post != best_post:
                            seen_before.add(related_post)

        # Only add the post to results if we haven't seen it before
        if post_id[0] not in seen_before:
            result.append(post_id[0])
    return result


def paginate_post_ids(post_ids, page: int, page_length: int):
    start = page * page_length
    end = start + page_length
    return post_ids[start:end]


# The two follow-based sources a post can reach an aggregate feed through, as SQL
# fragments OR'd into get_deduped_post_ids' WHERE clause. Module level rather than
# inline so tests exercise the production string itself: they used to hold a
# hand-copied duplicate, which cannot notice a restructure and had already drifted
# from the code it claimed to mirror. Both bind :local_user_id, and the session
# twins (FOLLOWED_*_SQL) also bind :visibility_viewer_id, so get_deduped_post_ids
# must add it whenever it appends either of those; the PUBLIC twins below bind
# :local_user_id only. Each is ANDed with a predicate on the POST (the viewer's, or
# publicly listable), so following a booster never grants the author's
# followers-only audience.
#
# NEITHER carries a `p.private is false` gate, deliberately. p.private is the
# microblog marker (Post.new(), app/models.py ~1796), and gating these excluded
# every ingested Mastodon post from the feed -- a boosted microblog SHOULD appear
# when you follow the booster. The gate belongs on the community source instead;
# see MICROBLOG_GATE below.
_FOLLOWED_AUTHOR = """(EXISTS (SELECT 1 FROM user_follower uf
                                  WHERE uf.local_user_id = :local_user_id
                                  AND uf.remote_user_id = p.user_id AND uf.is_inward is false
                                  AND uf.is_accepted is true)
                                  AND """
# A booster the viewer blocked, or one on an instance they blocked or that banned them, brings nothing: following
# someone does not lift a block (Microblog mode's Following has the same rule, app.reads.timeline).
_FOLLOWED_BOOSTER = """(EXISTS (SELECT 1 FROM post_boost pb
                                  INNER JOIN user_follower uf2 ON uf2.remote_user_id = pb.user_id
                                  INNER JOIN "user" ub ON ub.id = pb.user_id
                                  WHERE pb.post_id = p.id
                                  AND uf2.local_user_id = :local_user_id
                                  AND uf2.is_inward is false
                                  AND uf2.is_accepted is true
                                  AND NOT EXISTS (SELECT 1 FROM user_block ubk
                                                  WHERE ubk.blocker_id = :local_user_id AND ubk.blocked_id = pb.user_id)
                                  AND (ub.instance_id IS NULL OR ub.instance_id NOT IN (
                                      SELECT ibk.instance_id FROM instance_block ibk WHERE ibk.user_id = :local_user_id
                                      UNION SELECT ibn.instance_id FROM instance_ban ibn
                                      WHERE ibn.user_id = :local_user_id)))
                                  AND """
FOLLOWED_AUTHOR_SQL = _FOLLOWED_AUTHOR + visible_to_sql('p') + ')'
FOLLOWED_BOOSTER_SQL = _FOLLOWED_BOOSTER + visible_to_sql('p') + ')'
# The RSS twins (get_deduped_post_ids(public_only=True)): only what anyone may list, never a followers-only or
# unlisted post. A feed's ?token= is a bearer secret, and what it reads reaches whatever reader it was pasted into.
FOLLOWED_AUTHOR_PUBLIC_SQL = _FOLLOWED_AUTHOR + listable_sql('p') + ')'
FOLLOWED_BOOSTER_PUBLIC_SQL = _FOLLOWED_BOOSTER + listable_sql('p') + ')'

# A followed hashtag (ruling R7), for a person who asked for them in their home feed (User.home_followed_tags): the
# posts carrying a tag they follow that is not banned, in any community, as Mastodon's home timeline lists them.
# Exempt from MICROBLOG_GATE as the follow sources are (a microblog carrying the tag is what was asked for). Binds
# :local_user_id; the session twin :visibility_viewer_id too, as FOLLOWED_AUTHOR_SQL.
_FOLLOWED_TAG = """(EXISTS (SELECT 1 FROM post_tag ptf
                              INNER JOIN followed_tag ft ON ft.tag_id = ptf.tag_id
                              INNER JOIN tag tf ON tf.id = ft.tag_id
                              WHERE ptf.post_id = p.id AND ft.user_id = :local_user_id AND tf.banned is false)
                              AND """
FOLLOWED_TAG_SQL = _FOLLOWED_TAG + visible_to_sql('p') + ')'
FOLLOWED_TAG_PUBLIC_SQL = _FOLLOWED_TAG + listable_sql('p') + ')'

# Applied to the COMMUNITY source only, never to the whole query and never to the
# two disjuncts above. A microblog reaches an aggregate feed because you follow its
# author or its booster, never merely because you subscribed to a community that
# carries it.
MICROBLOG_GATE = 'p.private is false'

# A joined server view (spec 2026-10-13-server-view-join-design.md): that server's microblogs in
# the microblogs community, public only, as its /public/local timeline would list them. Like the
# two follow sources it is exempt from MICROBLOG_GATE: joining a server is following its authors.
# `c` is the post's community: any domain's local microblogs community (spec 2026-12-09-per-domain-microblogs-design.md
# PM5), is_local_microblogs()'s test. Binds :local_user_id.
JOINED_SERVER_SQL = """(EXISTS (SELECT 1 FROM server_view_member svm
                                WHERE svm.user_id = :local_user_id
                                AND svm.instance_id = p.instance_id)
                                AND c.kind = '""" + COMMUNITY_KIND_MICROBLOGS + """' AND c.ap_id IS NULL AND """ + listable_sql('p') + ')'


# The home Media tab's galleries (spec 2026-10-30 G2): image and gallery posts (spec 2026-11-01 G-7) in a community
# shown in All or in the local microblogs community (is_local_microblogs()'s test), where relayed Pixelfed posts
# land. Exempt from MICROBLOG_GATE, since a Pixelfed post is a titleless Note; the gate keeps holding for every
# other post and tab.
GALLERY_SQL = (f"p.type IN ({POST_TYPE_IMAGE}, {POST_TYPE_GALLERY}) AND (c.show_all is true OR (c.kind = '{COMMUNITY_KIND_MICROBLOGS}' "
               f"AND c.ap_id IS NULL)) AND {listable_sql('p')}")

# The sidebar's live feed box, set to all posts (spec 2026-11-22-sidebar-live-feed, amendment A): every incoming
# microblog as well, in a community shown in All or in the local microblogs community, where Mastodon posts land.
# Exempt from MICROBLOG_GATE as GALLERY_SQL is; every home tab keeps the gate.
MICROBLOG_SQL = (f"p.private is true AND (c.show_all is true OR (c.kind = '{COMMUNITY_KIND_MICROBLOGS}' "
                 f"AND c.ap_id IS NULL)) AND {listable_sql('p')}")


def get_deduped_post_ids(result_id: str, community_ids: List[int], sort: str, hashtag: str = '', include_following=False, community_sql: str = None, newer_than=None,
                         show_local_only: bool | None = None, public_only: bool = False, include_galleries=False,
                         include_microblogs=False) -> List[int]:
    """`public_only` (the RSS views): only publicly listable content, whoever reads it. The follow sources keep only
    public posts and no private community is listed, members included, since a feed's ?token= is a bearer secret.
    `include_galleries` (the Media tab) adds GALLERY_SQL's image posts; `include_microblogs` (the sidebar's live feed
    box) adds MICROBLOG_SQL's microblogs."""
    joined_servers = include_following and current_user.is_authenticated and joined_server_views(current_user.id)
    followed_tags = include_following and current_user.is_authenticated and current_user.home_followed_tags
    if not community_sql and (community_ids is None or len(community_ids) == 0):
        if not joined_servers and not followed_tags:
            return []
        community_ids = [0]     # no community matches id 0: the joined server views and followed tags are the sources
    # result_id is client-controlled (every web caller reads it from ?result_id= and
    # echoes it back into its pagination links), while the cached value is a list of
    # post ids filtered for ONE viewer's authorisation that nothing downstream
    # re-checks. So the key is namespaced per user, and the SAME key governs both the
    # read below and the write at the end of this function -- two separate conditions
    # could disagree, and did: the read used to require a non-empty result_id while
    # the write required only an authenticated user.
    # and per domain: the list was filtered for the domain it was built on (Local, local-only content)
    cache_key = f'feed:{current_storefront().domain}:{current_user.id}:{result_id}' if result_id and current_user.is_authenticated else None
    # the onion's in the RAM-only onion store (app/onion_store.py); a page does without it when that is down
    feed_cache = request_redis()
    cached = None
    if cache_key:
        with onion_store_optional():
            cached = feed_cache.get(cache_key) if feed_cache.exists(cache_key) else None
    if cached is not None:
        return json.loads(cached)

    params = {}                 # parameters provided to the SQL query
    post_id_sql = 'FROM "post" as p\nINNER JOIN "community" as c on p.community_id = c.id\n'
    if community_sql:
        community_disjunct = community_sql
        params[ON_DOMAIN_PARAM] = current_storefront().id   # community_sql may use on_domain_sql
    elif community_ids[0] == -1:  # A special value meaning to get posts from all communities
        community_disjunct = 'c.show_all is true'
    else:
        community_disjunct = 'c.id IN :community_ids'
        params['community_ids'] = tuple(community_ids)

    # The microblog gate rides with the community source, not with the whole query.
    # Gating the whole query instead meant the gate had to be dropped wholesale for
    # the subscribed feed (include_following=True), which put every ingested Mastodon
    # post in front of users who follow nobody. The extra parentheses are
    # load-bearing: community_sql is caller-supplied (app/main/routes.py) and must
    # not be able to bind looser than the AND.
    sources = [f'(({community_disjunct}) AND {MICROBLOG_GATE} AND {listable_sql("p")})']
    if current_user.is_authenticated and current_user.num_following and include_following:
        if public_only:
            sources.extend((FOLLOWED_AUTHOR_PUBLIC_SQL, FOLLOWED_BOOSTER_PUBLIC_SQL))
        else:
            sources.extend((FOLLOWED_AUTHOR_SQL, FOLLOWED_BOOSTER_SQL))
            params['visibility_viewer_id'] = current_user.id
        params['local_user_id'] = current_user.id
    if joined_servers:
        sources.append(JOINED_SERVER_SQL)
        params['local_user_id'] = current_user.id
    if followed_tags:
        if public_only:
            sources.append(FOLLOWED_TAG_PUBLIC_SQL)
        else:
            sources.append(FOLLOWED_TAG_SQL)
            params['visibility_viewer_id'] = current_user.id
        params['local_user_id'] = current_user.id
    if include_galleries:
        # low quality is left out as the Media tab's community_sql leaves it out (app/main/routes.py home_feed_source)
        hide_low_quality = current_user.is_anonymous or current_user.hide_low_quality
        sources.append(f'({GALLERY_SQL}{" AND c.low_quality is false" if hide_low_quality else ""})')
    if include_microblogs:
        sources.append(f'({MICROBLOG_SQL})')   # low quality goes with the All source's own filter below

    post_id_where =["(" + " OR ".join(sources) + ")", 'c.banned is false']
    if current_user.is_authenticated and current_user.hide_low_quality and community_ids[0] == -1:
        post_id_where.append('c.low_quality is false')

    # Filter by post tag
    if hashtag:
        tag_record = Tag.query.filter(Tag.name == hashtag.strip()).first()
        if tag_record:
            post_id_sql += 'INNER JOIN "post_tag" as pt ON p.id = pt.post_id\n'
            post_id_where.append('pt.tag_id = :tag_record_id')
            params['tag_record_id'] = tag_record.id

    # filter out posts in communities where the community name is objectionable to them or they blocked the instance
    if current_user.is_authenticated:
        filtered_out_community_ids = filtered_out_communities(current_user)
        if len(filtered_out_community_ids):
            post_id_where.append('c.id NOT IN :filtered_out_community_ids ')
            params['filtered_out_community_ids'] = tuple(filtered_out_community_ids)

        if bi := blocked_or_banned_instances(current_user.id):
            post_id_where.append('c.instance_id NOT IN :filtered_out_instance_ids ')
            params['filtered_out_instance_ids'] = tuple(bi)
            post_id_where.append('p.instance_id NOT IN :filtered_out_instance_ids2 ')
            params['filtered_out_instance_ids2'] = tuple(bi)

    # Private communities are invite-only real access control (Community.private,
    # not the Post.private microblog marker), so the base restriction applies to
    # EVERY viewer -- anonymous included -- and membership only WIDENS it. Unlike
    # the blocklist filters below, an empty list here does not mean "filter
    # nothing": it means this viewer has no exceptions, so the restriction must
    # still be appended. Kept as one unconditional site above the
    # anonymous/authenticated split so no branch can be added that lacks it.
    # `public_only` (the RSS views) leaves the restriction unwidened for members too: a feed's ?token= is a bearer
    # secret that people paste into third-party readers, so no feed lists a private community.
    if not public_only and current_user.is_authenticated and \
            (private_community_ids := community_membership_private(current_user.id)):
        post_id_where.append('(c.private is false OR c.id IN :private_community_ids) ')
        params['private_community_ids'] = tuple(private_community_ids)
    else:
        post_id_where.append('c.private is false ')

    # Local-only posts are for logged-in readers only (spec §3.4), and only on their own domain (follow-up F6); an
    # RSS view passes its token's answer instead. Never empty: a post hidden from the whole site is hidden everywhere
    post_id_where.append(f"NOT {hidden_here_sql('p', Post, show_local_only)} ")

    # filter out nsfw and nsfl if desired
    if current_user.is_anonymous:
        if current_app.config['CONTENT_WARNING']:
            post_id_where.append('p.from_bot is false AND p.nsfl is false AND p.deleted is false AND p.status > 0 ')
        else:
            post_id_where.append('p.from_bot is false AND p.nsfw is false AND p.nsfl is false AND p.deleted is false AND p.status > 0 ')
    else:
        if current_user.ignore_bots == 1:
            post_id_where.append('p.from_bot is false ')
        if current_user.ignore_reposters == 1:
            post_id_where.append('p.from_reposter is false ')
        if current_user.hide_nsfl == 1:
            post_id_where.append('p.nsfl is false ')
        if current_user.hide_nsfw == 1:
            post_id_where.append('p.nsfw is false ')
        if current_user.hide_read_posts:
            post_id_where.append('p.id NOT IN (SELECT read_post_id FROM "read_posts" WHERE user_id = :user_id) ')
        if current_user.hide_gen_ai == 1:
            post_id_where.append('p.ai_generated is false ')
        post_id_where.append('p.id NOT IN (SELECT hidden_post_id FROM "hidden_posts" WHERE user_id = :user_id) ')
        params['user_id'] = current_user.id

        # Language filter
        if current_user.read_language_ids and len(current_user.read_language_ids) > 0:
            post_id_where.append('(p.language_id IN :read_language_ids OR p.language_id is null) ')
            params['read_language_ids'] = tuple(current_user.read_language_ids)

        post_id_where.append('p.deleted is false AND p.status > 0 ')

        # filter blocked domains and instances
        if domains_ids := blocked_domains(current_user.id):
            post_id_where.append('(p.domain_id NOT IN :domain_ids OR p.domain_id is null) ')
            params['domain_ids'] = tuple(domains_ids)
        if instance_ids := blocked_or_banned_instances(current_user.id):
            post_id_where.append('(p.instance_id NOT IN :instance_ids OR p.instance_id is null) ')
            params['instance_ids'] = tuple(instance_ids)
        if blocked_community_ids := blocked_communities(current_user.id):
            post_id_where.append('p.community_id NOT IN :blocked_community_ids ')
            params['blocked_community_ids'] = tuple(blocked_community_ids)
        # filter blocked users
        if blocked_accounts := blocked_users(current_user.id):
            post_id_where.append('p.user_id NOT IN :blocked_accounts ')
            params['blocked_accounts'] = tuple(blocked_accounts)
        # filter communities banned from
        if banned_from := communities_banned_from(current_user.id):
            post_id_where.append('p.community_id NOT IN :banned_from ')
            params['banned_from'] = tuple(banned_from)
        if community_ids[0] != -1:
            blocked_flair = CommunityFlairBlock.query.filter(CommunityFlairBlock.user_id == current_user.id,
                                                             CommunityFlairBlock.community_id.in_(community_ids)).all()
            if blocked_flair:
                blocked_flair_ids = [bf.community_flair_id for bf in blocked_flair]
                post_id_where.append('p.id NOT IN (SELECT post_id FROM "post_flair" WHERE flair_id IN :blocked_flair_ids) ')
                params['blocked_flair_ids'] = tuple(blocked_flair_ids)

    # Live views (app/community/live.py): only posts newer than the client's cursor, inside the window.
    if newer_than is not None:
        post_id_where.append('p.id > :live_after AND p.posted_at > :live_since ')
        params['live_after'], params['live_since'] = newer_than

    # sorting
    post_id_sort = ''
    boosted = None   # (rank column, the columns that break its ties) of a sort the domain's boost applies to
    if sort == '' or sort == 'hot':
        boosted = ('ranking', ('posted_at',))
    elif sort == 'scaled':
        boosted = ('ranking_scaled', ('ranking', 'posted_at'))
        post_id_where.append('p.ranking_scaled is not null AND p.from_bot is false ')
    elif sort.startswith('top'):
        if sort != 'top_all':
            post_id_where.append('p.posted_at > :top_cutoff ')
        post_id_sort = 'ORDER BY p.score DESC'
        if sort == 'top_1h':
            params['top_cutoff'] = utcnow() - timedelta(hours=1)
        elif sort == 'top_6h':
            params['top_cutoff'] = utcnow() - timedelta(hours=6)
        elif sort == 'top_12h':
            params['top_cutoff'] = utcnow() - timedelta(hours=12)
        elif sort == 'top':
            params['top_cutoff'] = utcnow() - timedelta(hours=24)
        elif sort == 'top_1w':
            params['top_cutoff'] = utcnow() - timedelta(days=7)
        elif sort == 'top_1m':
            params['top_cutoff'] = utcnow() - timedelta(days=28)
        elif sort == 'top_1y':
            params['top_cutoff'] = utcnow() - timedelta(days=365)
        elif sort != 'top_all':
            params['top_cutoff'] = utcnow() - timedelta(days=1)
    elif sort == 'new':
        post_id_sort = 'ORDER BY p.posted_at DESC'
    elif sort == 'old':
        post_id_sort = 'ORDER BY p.posted_at ASC'
    elif sort == 'active':
        post_id_where.append('p.reply_count > 0 ')
        post_id_sort = 'ORDER BY p.last_active DESC'
    # Filter out posts stickied to the instance, they are handled separately
    post_id_where.append('p.instance_sticky is false ')
    from_where = f"{post_id_sql} WHERE {' AND '.join(post_id_where)}\n"
    columns = 'p.id, p.cross_posts, p.user_id, p.reply_count'
    if boosted:   # read tier by tier, so that ix_post_feed_hot still serves each read
        final_post_id_sql, boost_params = boosted_top_sql(columns, 't.id, t.cross_posts, t.user_id, t.reply_count',
                                                          from_where, *boosted, 1000)
    else:
        final_post_id_sql, boost_params = f'SELECT {columns} {from_where}{post_id_sort}\nLIMIT 1000', {}
    post_ids = db.session.execute(text(final_post_id_sql), {**params, **boost_params}).all()
    post_ids = dedupe_post_ids(post_ids, limit_to_visible=(community_ids[0] != -1))

    if cache_key:  # same key the read above used; see where it is derived
        with onion_store_optional():
            feed_cache.set(cache_key, json.dumps(post_ids), ex=86400)  # 86400 is 1 day
    return post_ids


def post_ids_to_models(post_ids: List[int], sort: str, segregate_instance_stickies: bool = False):
    posts = Post.query.filter(Post.id.in_([p for p in post_ids]))

    # Put instance stickies at top if set
    if segregate_instance_stickies:
        posts = posts.order_by(desc(Post.instance_sticky))

    # Final sorting
    if sort == '' or sort == 'hot':
        posts = posts.order_by(*boosted_order_by(Post.ranking, (Post.posted_at,), by_id=False))
    elif sort == 'scaled':
        posts = posts.order_by(*boosted_order_by(Post.ranking_scaled, (Post.ranking, Post.posted_at), by_id=False))
    elif sort.startswith('top'):
        posts = posts.order_by(desc(Post.score))
    elif sort == 'new':
        posts = posts.order_by(desc(Post.posted_at))
    elif sort == 'old':
        posts = posts.order_by(asc(Post.posted_at))
    elif sort == 'active':
        posts = posts.order_by(desc(Post.last_active))
    return posts


@cache.memoize(timeout=3600)
def instance_sticky_post_ids():
    post_ids = db.session.execute(text('SELECT id FROM "post" WHERE instance_sticky = :sticky AND deleted = :deleted AND status > 0'),
                                  {"sticky": True, "deleted": False}).all()
    post_ids = [post_id[0] for post_id in post_ids]
    return post_ids


@cache.memoize(timeout=3600, make_name=shaped_memo_name)
def instance_sticky_posts(sort: str):
    posts = Post.query.filter(Post.instance_sticky == True, Post.deleted == False, Post.status > 0)
    if sort == '' or sort == 'hot':
        posts = posts.order_by(desc(Post.ranking)).order_by(desc(Post.posted_at))
    elif sort == 'scaled':
        posts = posts.order_by(desc(Post.ranking_scaled)).order_by(desc(Post.ranking)).order_by(desc(Post.posted_at))
    elif sort.startswith('top'):
        posts = posts.order_by(desc(Post.up_votes - Post.down_votes))
    elif sort == 'new':
        posts = posts.order_by(desc(Post.posted_at))
    elif sort == 'old':
        posts = posts.order_by(asc(Post.posted_at))
    elif sort == 'active':
        posts = posts.order_by(desc(Post.last_active))
    return posts.all()


def get_instance_stickies(community_ids: List[int], sort: str):
    posts = instance_sticky_posts(sort=sort)
    visible_posts = []
    if len(community_ids) == 1 and community_ids[0] < 0:
        all_communities = True
    else:
        all_communities = False

    # Check each post in turn and only return list of posts that should be displayed
    if current_user.is_anonymous:
        for post in posts:
            if hidden_here(post):  # for logged-in readers only (spec §3.4)
                continue
            # Only show NSFW/NSFL to anon users if content warning enabled
            if not current_app.config['CONTENT_WARNING']:
                if post.nsfw or post.nsfl:
                    continue
            # Community not in main feed view filter
            if post.community_id not in community_ids and not all_communities:
                continue

            # Post should be visible
            visible_posts.append(post)
    else:
        hidden_post_ids = db.session.execute(text('SELECT hidden_post_id FROM "hidden_posts" WHERE user_id = :user_id'),
                                             {"user_id": current_user.id}).all()
        hidden_post_ids = [post_id[0] for post_id in hidden_post_ids]
        if current_user.hide_read_posts:
            read_post_ids = db.session.execute(text('SELECT read_post_id FROM "read_posts" WHERE user_id = :user_id'),
                                               {"user_id": current_user.id}).all()
            read_post_ids = [read_post_id[0] for read_post_id in read_post_ids]
        else:
            read_post_ids = []

        for post in posts:
            # All the different reasons a post might be filtered out
            # Hidden here: another domain's local-only post (follow-up F6)
            if hidden_here(post):
                continue
            # Community not in main feed view filter
            if post.community_id not in community_ids and not all_communities:
                continue
            # User hides NSFL posts
            if current_user.hide_nsfl == 1 and post.nsfl:
                continue
            # User hides NSFW posts
            if current_user.hide_nsfw == 1 and post.nsfw:
                continue
            # User has marked post as read and hides read posts
            if post.id in read_post_ids:
                continue
            # User has hidden the post
            if post.id in hidden_post_ids:
                continue

            # We made it past all the filters, this post should be displayed
            visible_posts.append(post)

    return visible_posts


def total_comments_on_post_and_cross_posts(post_id):
    sql = """SELECT
            p.reply_count + (
                SELECT COALESCE(SUM(cp.reply_count), 0)
                FROM post cp
                WHERE cp.id = ANY(p.cross_posts)
            ) AS total_reply_count
        FROM post p
        WHERE p.id = :post_id;
    """
    result = db.session.execute(text(sql), {'post_id': post_id}).scalar_one_or_none()
    return result if result is not None else 0


def store_files_in_s3():
    return current_app.config['S3_ACCESS_KEY'] != '' and current_app.config['S3_ACCESS_SECRET'] != '' and \
        current_app.config['S3_ENDPOINT'] != ''


def upload_file_to_s3(local_path: str, key: str, content_type: str) -> str:
    """Put `local_path` in the bucket at `key` and return its public URL; the local copy is the caller's to remove.

    The client and ExtraArgs are edit_post's uploaded-image block (app/shared/post.py)."""
    extra_args = {'ContentType': content_type}
    if current_app.config.get('S3_STORAGE_CLASS'):
        extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
    if current_app.config.get('S3_PUBLIC_ACL'):
        extra_args['ACL'] = 'public-read'
    s3 = boto3.session.Session().client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    try:
        s3.upload_file(local_path, current_app.config['S3_BUCKET'], key, ExtraArgs=extra_args)
    finally:
        s3.close()
    return f"https://{current_app.config['S3_PUBLIC_URL']}/{key}"


def read_from_s3(key: str) -> bytes:
    """The bytes of the object at `key` in our bucket, through the same client upload_file_to_s3 uses."""
    s3 = boto3.session.Session().client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    try:
        return s3.get_object(Bucket=current_app.config['S3_BUCKET'], Key=key)['Body'].read()
    finally:
        s3.close()


def download_from_s3(key: str, local_path: str) -> None:
    """The object at `key` in our bucket, written to `local_path`, through the client read_from_s3 uses: streamed,
    never held in memory whole, so a video fits."""
    s3 = boto3.session.Session().client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    try:
        s3.download_file(current_app.config['S3_BUCKET'], key, local_path)
    finally:
        s3.close()


def move_file_to_s3(file_id, s3):
    if store_files_in_s3():
        file: File = db.session.get(File, file_id)
        if file:
            if file.thumbnail_path and not file.thumbnail_path.startswith('http') and file.thumbnail_path.startswith(
                    'app/static/media'):
                if os.path.isfile(file.thumbnail_path):
                    content_type = guess_mime_type(file.thumbnail_path)
                    extra_args = {'ContentType': content_type}
                    if current_app.config.get('S3_STORAGE_CLASS'):
                        extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                    if current_app.config.get('S3_PUBLIC_ACL'):
                        extra_args['ACL'] = 'public-read'
                    new_path = file.thumbnail_path.replace('app/static/media/', "")
                    s3.upload_file(file.thumbnail_path, current_app.config['S3_BUCKET'], new_path,
                                   ExtraArgs=extra_args)
                    os.unlink(file.thumbnail_path)
                    file.thumbnail_path = f"https://{current_app.config['S3_PUBLIC_URL']}/{new_path}"
                    db.session.commit()

            if file.file_path and not file.file_path.startswith('http') and file.file_path.startswith(
                    'app/static/media'):
                if os.path.isfile(file.file_path):
                    content_type = guess_mime_type(file.file_path)
                    extra_args = {'ContentType': content_type}
                    if current_app.config.get('S3_STORAGE_CLASS'):
                        extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                    if current_app.config.get('S3_PUBLIC_ACL'):
                        extra_args['ACL'] = 'public-read'
                    new_path = file.file_path.replace('app/static/media/', "")
                    s3.upload_file(file.file_path, current_app.config['S3_BUCKET'], new_path,
                                   ExtraArgs=extra_args)
                    os.unlink(file.file_path)
                    file.file_path = f"https://{current_app.config['S3_PUBLIC_URL']}/{new_path}"
                    db.session.commit()

            if file.source_url and not file.source_url.startswith('http') and file.source_url.startswith(
                    'app/static/media'):
                if os.path.isfile(file.source_url):
                    content_type = guess_mime_type(file.source_url)
                    extra_args = {'ContentType': content_type}
                    if current_app.config.get('S3_STORAGE_CLASS'):
                        extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                    if current_app.config.get('S3_PUBLIC_ACL'):
                        extra_args['ACL'] = 'public-read'
                    new_path = file.source_url.replace('app/static/media/', "")
                    s3.upload_file(file.source_url, current_app.config['S3_BUCKET'], new_path,
                                   ExtraArgs=extra_args)
                    os.unlink(file.source_url)
                    file.source_url = f"https://{current_app.config['S3_PUBLIC_URL']}/{new_path}"
                    db.session.commit()


def days_to_add_for_next_month(start_date):
    """
    Calculate days to add to get to the same day next month.
    Uses the "try and backtrack" approach:
    1. Try to use the same day as start_date
    2. If that's invalid (e.g., Feb 31), subtract a day and try again
    3. Repeat until we find a valid date

    This ensures that posts scheduled for the 31st will:
    - Use the 31st in months that have 31 days
    - Use the last day (28-30) in months that don't have 31 days
    - Return to the 31st in subsequent months that have 31 days
    """
    # Calculate the new month and year
    new_month = start_date.month + 1
    new_year = start_date.year

    if new_month > 12:
        new_month = 1
        new_year += 1

    # Try to use the same day as start_date, backing off if needed
    new_day = start_date.day

    # Try to create the date, backing off one day at a time if invalid
    while True:
        try:
            target_date = datetime(new_year, new_month, new_day)
            break  # Success!
        except ValueError:
            # Invalid date (e.g., Feb 31), try the previous day
            new_day -= 1
            if new_day < 1:
                # Should never happen, but just in case
                new_day = 1

    # Calculate the number of days to add. On the DATES, not the datetimes:
    # `target_date` is midnight, so subtracting a `start_date` with any time of
    # day on it lost the remainder and answered one day short -- a post
    # scheduled for 12:00 on the 15th moved to the 14th, and again the month
    # after that.
    days_to_add = (target_date.date() - start_date.date()).days

    return days_to_add


def find_next_occurrence(post: Post) -> timedelta:
    if post.repeat is not None and post.repeat != 'none':
        if post.repeat == 'daily':
            return timedelta(days=1)
        elif post.repeat == 'weekly':
            return timedelta(days=7)
        elif post.repeat == 'monthly':
            days_to_add = days_to_add_for_next_month(post.scheduled_for)
            return timedelta(days=days_to_add)

    return timedelta(seconds=0)


def notif_id_to_string(notif_id) -> str:
    # -- user level ---
    if notif_id == NOTIF_USER:
        return _('User')
    if notif_id == NOTIF_COMMUNITY:
        return _('Community')
    if notif_id == NOTIF_TOPIC:
        return _('Topic/feed')
    if notif_id == NOTIF_POST:
        return _('Comment')
    if notif_id == NOTIF_REPLY:
        return _('Comment')
    if notif_id == NOTIF_FEED:
        return _('Topic/feed')
    if notif_id == NOTIF_MENTION:
        return _('Comment')
    if notif_id == NOTIF_MESSAGE:
        return _('Chat')
    if notif_id == NOTIF_BAN:
        return _('Admin')
    if notif_id == NOTIF_UNBAN:
        return _('Admin')
    if notif_id == NOTIF_NEW_MOD:
        return _('Admin')
    if notif_id == NOTIF_MODERATION:
        return _('Admin')
    if notif_id == NOTIF_ANSWER:
        return _('Answer')

    # --- mod/admin level ---
    if notif_id == NOTIF_REPORT:
        return _('Admin')

    # --- admin level ---
    if notif_id == NOTIF_REPORT_ESCALATION:
        return _('Admin')
    if notif_id == NOTIF_REGISTRATION:
        return _('Admin')

    # --model/db default--
    if notif_id == NOTIF_DEFAULT:
        return _('All')


@cache.memoize(timeout=6000)
def filtered_out_communities(user: User) -> List[int]:
    if user.community_keyword_filter:
        keyword_filters = []
        for community_filter in user.community_keyword_filter.split(','):
            keyword = community_filter.strip()
            if keyword:
                keyword_filters.append(or_(Community.name.ilike(f"%{keyword}%"),
                                           Community.title.ilike(f"%{keyword}%")))

        if keyword_filters:
            communities = Community.query.filter(or_(*keyword_filters))
            return [community.id for community in communities.all()]

    return []


@cache.memoize(timeout=300)
def retrieve_image_hash(image_url):
    def fetch_hash(retries_left):
        # D1336. Everything this reads comes out of the hashing endpoint's answer,
        # and none of it was checked. Measured against the four shapes an endpoint
        # can return with a 200:
        #
        #   quality as a string -> TypeError: '>=' not supported between
        #                          instances of 'str' and 'int'
        #   quality as null     -> the same (the key EXISTS, so `.get('quality', 0)`
        #                          answers None rather than the default)
        #   a body that is not json -> JSONDecodeError
        #   a json list         -> AttributeError: 'list' object has no attribute 'get'
        #
        # None of those is an `httpx.HTTPError`, so all four escaped the clauses
        # below -- and this function is called from `Post.new`, so a federated post
        # was lost, and from `app/post/routes.py` and `app/admin/routes.py`, where
        # it is a 500. A hash this instance cannot obtain is no hash, which is what
        # every caller already handles.
        try:
            response = get_request(current_app.config['IMAGE_HASHING_ENDPOINT'], {'image_url': image_url})
            if response.status_code == 200:
                try:
                    result = response.json()
                except ValueError:
                    return None
                if not isinstance(result, dict):
                    return None
                quality = result.get('quality', 0)
                # No `isinstance(quality, bool)` clause: `True >= 70` and
                # `False >= 70` are both False, so a boolean is refused by the
                # comparison itself and excluding it explicitly changes nothing.
                # A mutant removing such a clause survives, which is the test
                # telling the truth about it.
                if not isinstance(quality, (int, float)):
                    return None
                if quality >= 70:
                    pdq_hash = result.get('pdq_hash_binary', '')
                    # D1402. Stripped, so surrounding whitespace from the endpoint does
                    # not turn an otherwise good hash into no hash at all once
                    # `hash_matches_blocked_image` compares it exactly. Without this
                    # the blocklist would silently stop checking such an image rather
                    # than raising, which is the quieter of the two failures.
                    return pdq_hash.strip() if isinstance(pdq_hash, str) else None
            elif response.status_code == 429 and retries_left > 0:
                sleep(random.uniform(1, 3))
                return fetch_hash(retries_left - 1)
        # `httpx.ReadError` had a clause of its own below this one, and it is a
        # subclass of `HTTPError` (ReadError -> NetworkError -> TransportError ->
        # RequestError -> HTTPError), so it never ran.
        except httpx.HTTPError as e:
            current_app.logger.warning(f"Error retrieving image hash: {e}")
        finally:
            try:
                response.close()
            except:
                pass
        return None

    return fetch_hash(retries_left=2)


BINARY_RE = re.compile(r'^[01]+$')  # used in hash_matches_blocked_image()


def hash_matches_blocked_image(hash: str) -> bool:
    # calculate hamming distance between the provided hash and the hashes of all the blocked images.
    # the hamming distance is a value between 0 and 256 indicating how many bits are different.
    # 15 is the number of different bits we will accept. Anything less than that and we consider the images to be the same.

    # only accept a string with 0 and 1 in it. This makes it safe to use sql injection-prone code below, which greatly simplifies the conversion of binary strings
    #
    # D1402. `fullmatch`, not `match`. `$` also matches immediately BEFORE a trailing
    # newline, so `'0' * 256 + '\n'` passed this guard and reached Postgres as
    # `B'000...0\n'`:
    #
    #     BINARY_RE.match('0'*256 + '\n')   ->  True
    #     hash_matches_blocked_image(...)   ->  DataError:
    #         (psycopg2.errors.InvalidTextRepresentation)
    #
    # The newline stays inside the quoted literal, so it is not an injection -- it is a
    # DataError that poisons the transaction. `Post.new` (app/models.py:2685) calls
    # this, so a federated post was lost and the aborted transaction took the rest of
    # the inbox request; `app/shared/post.py:570` calls it on a local upload, where it
    # is a 500. Reachable because `retrieve_image_hash` returns the hashing endpoint's
    # `pdq_hash_binary` verbatim, and a service emitting a trailing newline is
    # ordinary.
    if not BINARY_RE.fullmatch(hash):
        current_app.logger.warning(f"Invalid binary hash: {hash}")
        return False

    sql = f"""SELECT id FROM blocked_image WHERE length(replace((hash # B'{hash}')::text, '0', '')) < 15;"""
    blocked_images = db.session.execute(text(sql)).scalars().first()
    return blocked_images is not None


def posts_with_blocked_images() -> List[int]:
    # A post's own image and the images of its gallery (post_file) are both held to the blocked hashes
    sql = """
    SELECT DISTINCT post.id
    FROM post
    JOIN (
        SELECT post.id AS post_id, post.image_id AS file_id FROM post
        UNION ALL
        SELECT post_id, file_id FROM post_file WHERE coalesce(weight, 0) >= 0
    ) AS post_image ON post_image.post_id = post.id
    JOIN file ON post_image.file_id = file.id
    JOIN blocked_image ON (
        length(replace((file.hash # blocked_image.hash)::text, '0', ''))
    ) < 15
    WHERE post.deleted = false AND file.hash is not null
    """

    return list(db.session.execute(text(sql)).scalars())


def recipients_for(permission: str, on=None) -> List[User]:
    """The accounts told of something `permission` deals with: the admins, its instance-wide holders and its holders
    on `on`'s domain (app.permissions.recipient_ids). This replaces `Site.admins()` and `Site.staff()` as a list of
    whom to notify (spec 2026-11-03-rbac-design.md, Notifications)."""
    ids = permissions.recipient_ids(permission, on=on)
    return User.query.filter(User.id.in_(ids)).order_by(User.id).all() if ids else []


def notify_admin(title, url, author_id, notif_type, subtype, targets):
    """About an account (an automatic ban): the admins and the instance-wide holders of `administer all users`."""
    for admin in recipients_for('administer all users'):
        notify = Notification(title=title, url=url,
                              user_id=admin.id,
                              author_id=author_id, notif_type=notif_type,
                              subtype=subtype,
                              targets=targets)
        admin.unread_notifications += 1
        db.session.add(notify)
    db.session.commit()


def reachable_community_ids(permission: str, user_id: int) -> set[int] | None:
    """The communities whose reports and content this user deals with: None (every one) for an instance-wide holder
    of `permission`; otherwise those they moderate and, under a grant on some domains, those homed there (spec
    2026-11-03-rbac-design.md, What scoped holders see)."""
    domains = permissions.domains_for(permission, user_id)
    if domains is None:
        return None
    community_ids = set(moderating_communities_ids(user_id))
    if domains:
        community_ids |= set(db.session.execute(select(Community.id).where(
            permissions.domain_clause(Community.site_domain_id, domains))).scalars())
    return community_ids


def _reported(table: str, user_id: int | None) -> List[int]:
    """The ids of `table`'s reported rows this user may deal with (`reachable_community_ids`, for `administer all
    communities`)."""
    if user_id is None:
        return []
    community_ids = reachable_community_ids('administer all communities', user_id)
    if community_ids is None:
        return list(db.session.execute(text(f'SELECT id FROM "{table}" WHERE reports > 0')).scalars())
    if not community_ids:
        return []
    return list(db.session.execute(
        text(f'SELECT id FROM "{table}" WHERE reports > 0 AND community_id IN :community_ids'),
        {'community_ids': tuple(sorted(community_ids))}).scalars())


@cache.memoize(timeout=60)
def reported_posts(user_id: int | None) -> List[int]:
    """The reported posts behind the sidebar's report count, called from nine route contexts."""
    return _reported('post', user_id)


def reported_post_replies(user_id: int | None) -> List[int]:
    """The reply twin of `reported_posts`.

    D1366. This one had no callers and could not have run either way. It passed a
    LIST to an `IN :community_ids` parameter, which `text()` renders as a Postgres
    array literal rather than expanding, and it had no guard for the empty case.
    Both share one body now, so they cannot disagree.
    """
    return _reported('post_reply', user_id)


def post_destination_sections():
    """The main menu's communities (communities_menu.html), as _community_picker.html's sections: favorites,
    moderating and joined. Every one is also in possible_communities(), which main.add_post checks a pick against."""
    user_id = current_user.get_id()
    favorites = Community.query.filter(Community.id.in_(favorite_communities(user_id))).order_by(Community.title).all()
    favorites, moderating, joined = plain_names.plain_communities(   # none hidden here (follow-up F6); one per name if plain
        shown_here(favorites), shown_here(moderating_communities(user_id)), shown_here(joined_communities(user_id)))
    return [('favorites', _('Favorites'), favorites),
            ('moderating', _('Moderating'), moderating),
            ('joined', _('Joined communities'), joined)]


def possible_communities(plain: bool = True):
    """The communities a user may post to, by section. `plain` lists each name once for a reader without instance
    details (plain_names.plain_choices); False keeps every one, for checking a pick made from another list."""
    which_community = {}
    favorites = favorite_communities(current_user.get_id())
    if len(favorites):
        favorites = Community.query.filter(Community.id.in_(favorites)).order_by(Community.title).all()
    joined = shown_here(joined_communities(current_user.get_id()))   # none hidden here (follow-up F6)
    moderating = shown_here(moderating_communities(current_user.get_id()))
    comms = []
    already_added = set()
    facts = {}   # id: (name, title, is_local, subscribers), for plain_choices
    for c in favorites:
        if c.id not in already_added:
            comms.append((c.id, c.display_name()))
            already_added.add(c.id)
            facts[c.id] = (c.name, c.title, plain_names.here(c), plain_names.subscribers(c))
    if len(comms) > 0:
        which_community['Favorites'] = comms
    comms = []
    for c in moderating:
        if c.id not in already_added:
            comms.append((c.id, c.display_name()))
            already_added.add(c.id)
            facts[c.id] = (c.name, c.title, plain_names.here(c), plain_names.subscribers(c))
    if len(comms) > 0:
        which_community['Moderating'] = comms
    comms = []
    for c in joined:
        if c.id not in already_added:
            comms.append((c.id, c.display_name()))
            already_added.add(c.id)
            facts[c.id] = (c.name, c.title, plain_names.here(c), plain_names.subscribers(c))
    if len(comms) > 0:
        which_community['Joined communities'] = comms
    comms = []
    # Private communities are invite-only real access control (Community.private,
    # app/models.py:594), so they must not be disclosed -- nor offered as a post
    # destination -- to anyone who is not a member. One unconditional filter,
    # base restriction widened by membership, rather than an if/else that a later
    # branch could drop the restriction out of. can_create_post carries the
    # matching authorisation check; the form field is client-supplied, so hiding
    # them here is not on its own enough.
    others = db.session.query(Community.id, Community.ap_id, Community.title, Community.ap_domain, Community.name,
                              Community.site_domain_id, Community.subscriptions_count,
                              Community.total_subscriptions_count).\
        filter(Community.banned == False).join(Instance, Instance.id == Community.instance_id).\
        filter(Instance.gone_forever == False, Community.name != MICROBLOGS_COMMUNITY_NAME).\
        filter(or_(Community.private == False,
                   Community.id.in_(community_membership_private(current_user.get_id()))))
    # a logged-out visitor (the share page) is offered no local-only community
    for c in without_local_only_actors(others, Community).order_by(Community.title).all():
        if c.id not in already_added:
            if c.ap_id is None:
                display_name = c.title
            else:
                display_name = f"{c.title}@{c.ap_domain}"
            comms.append((c.id, display_name))
            already_added.add(c.id)
            facts[c.id] = (c.name, c.title, plain_names.here(c), plain_names.subscribers(c))
    if len(comms) > 0:
        which_community['Others'] = comms
    return plain_names.plain_choices(which_community, facts) if plain else which_community


@cache.memoize(timeout=300)
def user_notes(user_id):
    if user_id is None:
        return {}
    result = {}
    for note in db.session.query(UserNote).filter(UserNote.user_id == user_id).all():
        result[note.target_id] = note.body
    return result


@cache.memoize(timeout=300)
def favorite_communities(user_id):
    if user_id is None:
        return []
    return (
        db.session.execute(
            select(CommunityFavorite.community_id)
            .where(CommunityFavorite.user_id == user_id)
        )
        .scalars()
        .all()
    )


def communities_run_by_inactive_mods():
    cutoff = utcnow() - timedelta(days=90)

    sql = """
        SELECT c.id
        FROM community c
        JOIN community_member cm
          ON cm.community_id = c.id
         AND cm.is_banned = false
         AND (cm.is_moderator OR cm.is_owner)
        JOIN "user" u
          ON u.id = cm.user_id
        GROUP BY c.id
        HAVING COUNT(*) > 0
           AND SUM(
                CASE
                    WHEN COALESCE(u.bot, false) = false
                     AND COALESCE(u.bot_override, false) = false
                     AND u.last_seen >= :cutoff
                    THEN 1 ELSE 0
                END
           ) = 0
    """

    return db.session.execute(text(sql), {"cutoff": cutoff}).scalars().all()


class SqlKeysetPagination:
    """Wrapper to make sqlakeyset pages more similar to existing Flask pagination interface"""

    def __init__(self, page_obj):
        self.items = page_obj
        self._page_obj = page_obj

    @property
    def has_next(self):
        return self._page_obj.paging.has_next

    @property
    def has_prev(self):
        return self._page_obj.paging.has_previous

    @property
    def next_bookmark(self):
        return self._page_obj.paging.bookmark_next if self.has_next else None

    @property
    def prev_bookmark(self):
        return self._page_obj.paging.bookmark_previous if self.has_prev else None


_NOTIFS_CHANGED = 'notifs_changed'   # session.info: the accounts whose unread count this transaction changed


def _publish_notifs_changed(user_id) -> None:
    # a change, not the count: the count shown depends on the storefront the page is on, which an event for the
    # account cannot know, so the page asks its own (/notifications/unread_count, follow-up F6)
    publish_sse_event(f"notifications:{user_id}", json.dumps({'notifs_changed': True}))


@event.listens_for(User.unread_notifications, 'set')
def on_unread_notifications_set(target, value, oldvalue, initiator):
    """Publish the change once its transaction commits, so the page's fetch of the count reads the new one
    (re-review 4, M4). An account in no session has no transaction to wait for."""
    if value != oldvalue and current_app.config['NOTIF_SERVER']:
        session = object_session(target)
        if session is None:
            _publish_notifs_changed(target.id)
        else:
            session.info.setdefault(_NOTIFS_CHANGED, {})[id(target)] = target


@event.listens_for(Session, 'after_commit')
def publish_changed_notification_counts(session):
    """One event per account whose count the committed transaction changed. An account taken out of the session
    before it was ever written has no row to announce. A savepoint's release is not the commit: the events wait for
    the outermost one (re-review 5, m2)."""
    if session.in_nested_transaction():
        return
    for target in session.info.pop(_NOTIFS_CHANGED, {}).values():
        identity = inspect(target).identity
        if identity:
            try:
                _publish_notifs_changed(identity[0])
            except Exception as error:   # the data is committed: a Redis failure must not reach the caller
                logger.warning('Could not publish the notification change for account %s: %s', identity[0], error)


@event.listens_for(Session, 'after_soft_rollback')
def forget_changed_notification_counts(session, previous_transaction):
    """A rolled-back change is never announced. Only the outermost rollback forgets the pending events: a
    savepoint's rollback leaves the outer transaction's alone (re-review 5, m2)."""
    if previous_transaction.parent is None:
        session.info.pop(_NOTIFS_CHANGED, None)


def publish_sse_event(key, value):
    r = get_redis_connection()
    r.publish(key, value)


# The one username charset rule, shared by both user-creation paths:
# RegistrationForm.validate_user_name (app/auth/forms.py, self-registration) and
# AddUserForm.validate_user_name (app/admin/forms.py, admin-created users).
# They used to differ -- the admin path checked only for '@' -- and
# apply_feed_url_rules below interpolates current_user.user_name into a regex,
# so an admin-created name carrying a metacharacter changed what that pattern
# matched. Both paths produce local User rows that are indistinguishable
# downstream (actor url, webfinger, feed namespace), so there is no consumer
# that could safely accept a wider charset from one of them.
USER_NAME_CHARSET_RE = re.compile(r'^[a-zA-Z0-9_]+$')


def validate_user_name_charset(user_name):
    """WTForms inline-validator body: reject a user name outside
    USER_NAME_CHARSET_RE. Called by both forms' validate_user_name hooks rather
    than copied into each, so the two cannot drift apart again.
    """
    # D1402, the same one character. `$` matches before a trailing newline, so
    # `'alice\n'` satisfied a guard whose message says letters, numbers and
    # underscores -- and `app/admin/routes.py:2125` stores `form.user_name.data`
    # unstripped, so that newline reached the `user_name` column and every actor url
    # built from it. Self-registration strips before calling this; the admin path did
    # not, which is why the boundary itself has to be exact.
    if not USER_NAME_CHARSET_RE.fullmatch(user_name.data):
        raise ValidationError(_l('User names can only contain letters, numbers, and underscores.'))


# Names nobody may register. `process_registration_form` held this as a local
# list and the OAuth signup path held nothing at all, which is how D1139
# happened: an account called `admin` was one Google sign-in away.
RESERVED_USER_NAMES = ('admin',)


def is_reserved_local_name(name: str) -> bool:
    """A name the site keeps on every domain for itself, for no user, community or feed: `microblogs`, each domain's
    microblogs community's (spec 2026-12-09-per-domain-microblogs-design.md PM7)."""
    return (name or '').strip().lower() == MICROBLOGS_COMMUNITY_NAME


def user_name_is_taken(user_name: str, site_domain_id: int | None) -> bool:
    """True when a LOCAL user, community or feed already answers to this name on the domain `site_domain_id` (None is
    the primary domain): all three names are unique per domain, and a name another domain holds takes nothing here.

    `RegistrationForm.validate_user_name` asks this question one query at a
    time. The OAuth signup path asked a narrower, CASE-SENSITIVE version of
    it (`User.user_name == local_part`), so `Person` and `person` ended up
    side by side while `find_user` lowers both sides and takes `.first()`
    (D1140). One function, so the two ends cannot drift apart again.
    """
    name = user_name.strip()
    if is_reserved_local_name(name):
        return True
    domain = domain_by_id(site_domain_id)
    if User.query.filter(local_named(User, name, domain)).first() is not None:
        return True
    if Community.query.filter(local_named(Community, name, domain)).first() is not None:
        return True
    return Feed.query.filter(local_named(Feed, name, domain)).first() is not None


def apply_feed_url_rules(self):
    # D1436: a feed's address pasted from the url bar starts with /f/, which is not part of its name
    if self.url.data.strip().lower().startswith('/f/'):
        self.url.data = self.url.data.strip()[3:]
    if '-' in self.url.data.strip():
        self.url.errors.append(_l('- cannot be in Url. Use _ instead?'))
        return False

    # D697: an admin editing someone else's feed sets owner_user_name; a private feed's suffix is its owner's
    owner_user_name = getattr(self, 'owner_user_name', current_user.user_name).lower()
    if not self.public.data and not '/' in self.url.data.strip():
        self.url.data = self.url.data.strip().lower() + '/' + owner_user_name
    elif self.public.data and '/' in self.url.data.strip():
        self.url.data = self.url.data.strip().split('/', 1)[0]
    else:
        self.url.data = self.url.data.strip().lower()

    # Allow alphanumeric characters and underscores (a-z, A-Z, 0-9, _)
    if self.public.data:
        regex = r'^[a-zA-Z0-9_]+$'
    else:
        # re.escape: user_name is DATA here, not pattern. Without it a name
        # carrying a regex metacharacter changes what the optional suffix
        # group matches -- 'a.b' made '/aXb' validate, letting that user
        # claim a private feed url in another user's namespace, and 'a(b'
        # raised re.error out of this function. This is the defence that
        # holds for names ALREADY in the database; USER_NAME_CHARSET_RE
        # above only governs names created from now on.
        regex = r'^[a-zA-Z0-9_]+(?:/' + re.escape(owner_user_name) + ')?$'
    if not re.match(regex, self.url.data):
        self.url.errors.append(_l('Feed urls can only contain letters, numbers, and underscores.'))
        return False

    # a feed name is unique on one domain: an edited feed's own (the route sets feed_domain), else the creator's home
    domain = getattr(self, 'feed_domain', None) or current_user.home_domain()
    try:
        self.feed_id
    except AttributeError:
        renamed = True
        feed = Feed.query.filter(local_named(Feed, self.url.data, domain)).first()
    else:
        own = db.session.get(Feed, self.feed_id)
        renamed = own is None or own.name.lower() != self.url.data.lower()   # a feed named so before it was kept
        feed = Feed.query.filter(local_named(Feed, self.url.data, domain)).filter(Feed.id != self.feed_id).first()
    if renamed and is_reserved_local_name(self.url.data):
        self.url.errors.append(_l('This name is reserved.'))
        return False
    if feed is not None:
        self.url.errors.append(_l('A Feed with this url already exists.'))
        return False
    return True


# notification destination user helper function to make sure the
# notification text is stored in the database using the language of the
# recipient, rather than the language of the originator
def get_recipient_language(user_id: int) -> str:
    lang_to_use = ''

    # look up the user in the db based on the id
    recipient = db.session.get(User, user_id)

    # if the user has language_id set, use that
    if recipient.language_id:
        lang = db.session.get(Language, recipient.language_id)
        lang_to_use = lang.code

    # else if the user has interface_language use that
    elif recipient.interface_language:
        lang_to_use = recipient.interface_language

    # else default to english
    else:
        lang_to_use = 'en'

    return lang_to_use


def safe_order_by(sort_param: str, model, allowed_fields: set):
    """
    Returns a SQLAlchemy order_by clause for a given model and sort parameter. Guards against SQL injection.

    Parameters:
        sort_param (str): The user-supplied sort string (e.g., 'name desc').
        model (db.Model): The SQLAlchemy model class to sort on.
        allowed_fields (set): A set of allowed field names (str) from the model.

    Returns:
        A SQLAlchemy order_by clause (asc/desc column expression).

    Example usage:
        sort_param = request.args.get('sort_by', 'post_reply_count desc')
        allowed_fields = {'name', 'created_at', 'post_reply_count'}

        communities = communities.order_by(
            safe_order_by(sort_param, Community, allowed_fields)
        )
    """
    parts = (sort_param or '').strip().split()
    field_name = parts[0] if parts else ''
    direction = parts[1].lower() if len(parts) > 1 else 'asc'

    if field_name in allowed_fields and hasattr(model, field_name):
        column = getattr(model, field_name)
        if direction == 'desc':
            return desc(column)
        else:
            return asc(column)
    else:
        # Return a default safe order if invalid input. This must not be
        # `next(iter(allowed_fields))`: a set has no order, and Python
        # randomizes string hashing per process, so that picked a different
        # column in every worker -- and raised AttributeError in the workers
        # where it picked a name the model does not have.
        for default_field in sorted(allowed_fields):
            if hasattr(model, default_field):
                return desc(getattr(model, default_field))
        return desc(model.id)



def render_from_tpl(tpl: str) -> str:
    """
    Replace tags in `template` like {% week %}, {%day%}, {% month %}, {%year%}
    with the corresponding values.
    """
    date = utcnow()

    # Words to replace
    replacements = {
        "week": f"{date.isocalendar()[1]:02d}",
        "day": f"{date.day:02d}",
        "month": f"{date.month:02d}",
        "year": str(date.year)
    }

    # Regex to find {%   word   %}, spaces will be ignored
    pattern = re.compile(r"\{\%\s*(week|day|month|year)\s*\%\}")

    # Substitute each match with its replacement
    def _sub(match):
        key = match.group(1)
        return replacements.get(key, match.group(0))

    return pattern.sub(_sub, tpl)


@lru_cache(maxsize=None)
def get_timezones():
    """
    returns an OrderedDict of timezones:
    {
       'Africa': [('Africa/Abidjan','Africa/Abidjan'), ...],
       'America': [('America/New_York','America/New_York'), ...],
       ...
    }
    """
    by_region = OrderedDict()
    for tz in sorted(available_timezones()):
        if '/' in tz:
            region, _ = tz.split('/', 1)
            if region in ['Arctic', 'Atlantic', 'Etc', 'Other']:
                continue
            by_region.setdefault(region, []).append((tz, tz))
    return by_region


@cache.memoize(timeout=6000)
def low_value_reposters() -> List[int]:
    result = db.session.execute(text('SELECT id FROM "user" WHERE bot = true or bot_override = true or reposter = true or reposter_override = true or suppress_crossposts = true')).scalars()
    return list(result)


def orjson_response(obj, status=200, headers=None):
    return Response(
        response=orjson.dumps(obj),
        status=status,
        headers=headers,
        mimetype="application/json"
    )


# The complement of the XML 1.0 (Fifth Edition) section 2.2 Char production:
#
#   Char ::= #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]
#
# A single search therefore finds any character XML cannot represent. Matching on
# code points rather than on byte patterns is what makes the check unbypassable:
# a forbidden code point has exactly one code point value however it was spelled.
# Lone surrogates are included because a Python str can hold them and XML cannot.
_XML_CHAR_RANGES = (
    (0x9, 0x9), (0xA, 0xA), (0xD, 0xD),
    (0x20, 0xD7FF), (0xE000, 0xFFFD), (0x10000, 0x10FFFF),
)
_XML_FORBIDDEN_CHAR_RE = re.compile(
    '[^' + ''.join(f'{chr(lo)}-{chr(hi)}' for lo, hi in _XML_CHAR_RANGES) + ']'
)


def is_valid_xml_utf8(pystring):
    """Check if a string is valid UTF-8 XML character data.

    Accepts str or bytes.

    bytes must decode as *strict* UTF-8. RFC 3629 section 3 forbids overlong
    forms, stray continuation bytes, truncated sequences, surrogate encodings and
    anything above U+10FFFF; none of them denotes a code point, so a decode
    failure is an outright rejection. Decoding strictly is also what closes the
    respelling bypass RFC 3629 section 10 describes: a forbidden code point
    re-encoded as a longer sequence decodes to the same code point and is caught
    by the same test as its shortest form.

    Every resulting code point must then satisfy the XML 1.0 5e section 2.2 Char
    production. A str is checked directly, without an encode/decode round trip,
    so a lone surrogate is reported invalid instead of being silently discarded.
    """
    if isinstance(pystring, bytes):
        try:
            pystring = pystring.decode('utf-8')
        except UnicodeDecodeError:
            return False

    return _XML_FORBIDDEN_CHAR_RE.search(pystring) is None


def archive_post(post_id: int, s3_connection):
    session = get_task_session()  # noqa: F811
    try:
        with patch_db_session(session):
            if current_app.debug:
                filename = f'post_{post_id}{gibberish(5)}.json'
            else:
                filename = f'post_{post_id}.json'
            post = session.get(Post, post_id)

            if post is None:
                return

            # D1335. Archiving moves the post's body and every reply INTO the
            # archive and removes them from the database, so a second run starts
            # from a post that has nothing left: it writes `body: null` and
            # `replies: []` over the archive the first run made, at the same
            # path, and the text is then gone from both places. Measured:
            #
            #   PROBE pi after one archive:    body='wwwwwwwwwwww' replies=1
            #   PROBE pj after a second archive: path_same=True body=None replies=0
            #
            # `archive_old_posts` selects `WHERE p.archived IS NULL`, so nothing
            # reaches here twice today. That is the caller's care, not this
            # function's, and the cost of being wrong about it is unrecoverable.
            if post.archived:
                return

            # Spec §3.4: an archive is a public file (under S3_PUBLIC_URL or app/static/media/archived), so a
            # local-only post, or a thread holding a local-only reply, stays in the database instead
            if post.local_only or session.query(PostReply.id).filter(PostReply.post_id == post.id,
                                                                     PostReply.local_only.is_(True)).first():
                return

            # Delete thumbnail and medium sized versions if post has an image
            if post.image_id is not None:

                image_file = session.get(File, post.image_id)
                if image_file:

                    # Delete thumbnail
                    if image_file.thumbnail_path:
                        if image_file.thumbnail_path.startswith('app/'):
                            # Local file deletion
                            try:
                                os.unlink(image_file.thumbnail_path)
                            except (OSError, FileNotFoundError):
                                pass
                        elif store_files_in_s3() and s3_key_from_url(image_file.thumbnail_path):
                            # S3 file deletion. `s3_key_from_url` is the one
                            # reading of what an S3 URL of ours is and which key
                            # it names; this used to be
                            # `.split(S3_PUBLIC_URL)[-1].lstrip('/')` behind a
                            # prefix test with no boundary (D1343).
                            try:
                                s3_connection.delete_object(
                                    Bucket=current_app.config['S3_BUCKET'],
                                    Key=s3_key_from_url(image_file.thumbnail_path))
                            except Exception:
                                pass
                        image_file.thumbnail_path = None

                    # Delete medium sized version (file_path)
                    if image_file.file_path:
                        if image_file.file_path.startswith('app/'):
                            # Local file deletion
                            try:
                                os.unlink(image_file.file_path)
                            except (OSError, FileNotFoundError):
                                pass
                        elif store_files_in_s3() and s3_key_from_url(image_file.file_path):
                            # S3 file deletion. `s3_key_from_url` is the one
                            # reading of what an S3 URL of ours is and which key
                            # it names; this used to be
                            # `.split(S3_PUBLIC_URL)[-1].lstrip('/')` behind a
                            # prefix test with no boundary (D1343).
                            try:
                                s3_connection.delete_object(
                                    Bucket=current_app.config['S3_BUCKET'],
                                    Key=s3_key_from_url(image_file.file_path))
                            except Exception:
                                pass
                        image_file.file_path = None

                session.commit()

            if post.reply_count == 0 and (post.body is None or len(post.body) < 200):  # don't save to json when the url of the json will be longer than the savings from removing the body
                return

            save_this = {}

            save_this['id'] = post.id
            save_this['version'] = 1
            save_this['body'] = post.body
            save_this['body_html'] = post.body_html
            save_this['replies'] = []
            post.body = None
            post.body_html = None
            if post.reply_count:
                from app.post.util import post_replies  # cycle: app.post.util imports from this module
                # Get replies sorted by 'hot' with scores preserved - keep hierarchical structure
                hot_replies = post_replies(post, 'hot', None, db_only=True)  # No viewer to get all replies

                # Serialization of hierarchical tree
                def serialize_tree(reply_tree):
                    result = []
                    for reply_dict in reply_tree:
                        comment = reply_dict['comment']
                        if comment.visibility not in (VISIBILITY_PUBLIC, VISIBILITY_UNLISTED):
                            # D18: an archive keeps the position of a non-public reply, never its content
                            result.append({
                                'id': int(comment.id),
                                'parent_id': int(comment.parent_id) if comment.parent_id else None,
                                'depth': int(comment.depth) if comment.depth else 0,
                                'post_id': int(comment.post_id),
                                'visibility': comment.visibility,
                                'path': list(comment.path) if comment.path else [],
                                'replies': serialize_tree(reply_dict['replies'])
                            })
                            continue
                        serialized = {
                            'id': int(comment.id) if comment.id else None,
                            'visibility': comment.visibility,
                            'local_only': bool(comment.local_only),
                            'body': str(comment.body) if comment.body else '',
                            'body_html': str(comment.body_html) if comment.body_html else '',
                            'posted_at': comment.posted_at.isoformat() if comment.posted_at else None,
                            'edited_at': comment.edited_at.isoformat() if comment.edited_at else None,
                            'score': int(comment.score) if comment.score else 0,
                            'ranking': float(comment.ranking) if comment.ranking else 0.0,
                            'parent_id': int(comment.parent_id) if comment.parent_id else None,
                            'distinguished': bool(comment.distinguished),
                            'deleted': bool(comment.deleted),
                            'deleted_by': int(comment.deleted_by) if comment.deleted_by else None,
                            'user_id': int(comment.user_id) if comment.user_id else None,
                            'depth': int(comment.depth) if comment.depth else 0,
                            'language_id': int(comment.language_id) if comment.language_id else None,
                            'replies_enabled': bool(comment.replies_enabled),
                            'community_id': int(comment.community_id) if comment.community_id else None,
                            'up_votes': int(comment.up_votes) if comment.up_votes else 0,
                            'down_votes': int(comment.down_votes) if comment.down_votes else 0,
                            'child_count': int(comment.child_count) if comment.child_count else 0,
                            'path': list(comment.path) if comment.path else [],
                            'answer': bool(comment.answer),
                            'author_name': str(comment.author.display_name()) if comment.author and comment.author.display_name() else 'Unknown',
                            'author_id': int(comment.author.id) if comment.author and comment.author.id else None,
                            'author_indexable': bool(comment.author.indexable) if comment.author else True,
                            'author_deleted': bool(comment.author.deleted) if comment.author else False,
                            'author_user_name': comment.author.user_name if comment.author else False,
                            # the domain a local author's name is on (C1): read back, the author links by it
                            'author_site_domain_id': comment.author.site_domain_id if comment.author else None,
                            'author_ap_id': comment.author.ap_id if comment.author else False,
                            'author_ap_profile_id': comment.author.ap_profile_id if comment.author else False,
                            'author_reputation': comment.author.reputation if comment.author else 0,
                            'author_created': comment.author.created.isoformat() if comment.author else None,
                            'author_ap_domain': comment.author.ap_domain if comment.author else '',
                            'author_bot': comment.author.bot if comment.author else False,
                            'author_banned': comment.author.banned if comment.author else False,
                            'replies': serialize_tree(reply_dict['replies'])
                        }
                        result.append(serialized)
                    return result

                save_this['replies'] = serialize_tree(hot_replies)

            if store_files_in_s3():
                # upload orjson(save_this) to a file in S3 named f'archived/{filename}'
                # save url to  new file into s3_url variable
                s3_key = f'archived/{filename}.gz'
                json_data = orjson.dumps(save_this)
                compressed_data = gzip.compress(json_data)

                s3_connection.put_object(
                    Bucket=current_app.config['S3_BUCKET'],
                    Key=s3_key,
                    Body=compressed_data,
                    ContentType='application/gzip',
                    ContentEncoding='gzip'
                )

                s3_url = f"https://{current_app.config['S3_PUBLIC_URL']}/{s3_key}"

                post.archived = s3_url
            else:
                ensure_directory_exists('app/static/media/archived')
                file_path = f'app/static/media/archived/{filename}'
                with gzip.open(file_path + '.gz', 'wb') as f:
                    f.write(orjson.dumps(save_this))
                post.archived = file_path + '.gz'

            session.commit()

            # Delete all post_replies associated with the post
            # First, get all reply IDs that have bookmarks by users other than the reply author
            bookmarked_reply_ids = set(
                session.execute(text('''
                    SELECT DISTINCT prb.post_reply_id
                    FROM post_reply_bookmark prb
                    JOIN post_reply pr ON prb.post_reply_id = pr.id
                    WHERE pr.post_id = :post_id
                '''), {'post_id': post.id}).scalars()
            )

            for reply in session.query(PostReply).filter(PostReply.post_id == post.id).order_by(desc(PostReply.created_at)):
                session.add(ArchivedPostReply(user_id=reply.user_id, post_id=post.id, post_reply_id=reply.id,
                                              created_at=reply.created_at))
                if reply.id not in bookmarked_reply_ids:
                    reply.delete_dependencies()
                    session.delete(reply)
                session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def user_in_restricted_country(user: User) -> bool:
    restricted_countries = get_setting('nsfw_country_restriction', '').split('\n')
    return user.ip_address_country and user.ip_address_country in [country_code.strip() for country_code in restricted_countries]


@cache.memoize(timeout=80600)
def libretranslate_string(text: str, source: str, target: str):
    try:
        lt = LibreTranslateAPI(current_app.config['TRANSLATE_ENDPOINT'], api_key=current_app.config['TRANSLATE_KEY'])
        return lt.translate(text, source=source, target=target)
    except httpx.HTTPStatusError as e:
        # LibreTranslate refusing a request (e.g. 400 for a language pair it has no model for) is its answer, not a
        # bug here: one line with its reason, no traceback.
        try:
            body = e.response.json()
        except ValueError:
            body = None
        reason = str((body.get('error') if isinstance(body, dict) else None) or e.response.text)[:200]
        current_app.logger.error(f'LibreTranslate {source}->{target} failed: HTTP {e.response.status_code}: {reason}')
        return ''
    except httpx.RequestError as e:
        current_app.logger.error(f'LibreTranslate {source}->{target} failed: {type(e).__name__}: {e}')
        return ''
    except Exception as e:
        current_app.logger.exception(str(e))
        return ''


IMAGE_METADATA_KEYS = ('exif', 'xmp', 'XML:com.adobe.xmp')


def save_image_without_metadata(img: Image.Image, fp, **kwargs) -> None:
    """img.save(fp, **kwargs) with no EXIF and no XMP in what is written.

    Every re-encode of an upload or of a peer's image saves through this. Pillow reads a file's EXIF and XMP into
    img.info, and they survive exif_transpose, convert and thumbnail. The pillow_avif writer copies both from
    img.info into the file it writes, so with MEDIA_IMAGE_FORMAT=AVIF the uploader's GPS position and camera make
    were published with the image, and so does pillow_heif's (the WebP, PNG and JPEG writers read them only from
    the save's own arguments). A malformed EXIF block made the AVIF writer raise 'Invalid Exif payload', or write
    an AVIF Pillow cannot reopen (tests/fuzz/corpus/upload_decode/avif_*_exif*).

    So both are dropped from img itself, the copy in img.info and any EXIF already parsed from it (getexif(), which
    pillow_heif falls back to), rather than overridden per save: the writers disagree on what an empty override
    means (pillow_heif refuses exif=b'', JpegImagePlugin refuses exif=None). img is the caller's re-encoded copy,
    which nothing reads metadata from afterwards."""
    for key in IMAGE_METADATA_KEYS:
        img.info.pop(key, None)
    img.getexif().clear()
    img.save(fp, **kwargs)


def to_srgb(im: Image.Image, assume="sRGB"):
    """ Convert a jpeg to sRGB, from other color profiles like CMYK. Test with testing_data/sample-wonky.profile.jpg.
     See https://civitai.com/articles/18193 for background and the source of this code. """
    srgb_cms = ImageCms.createProfile("sRGB")
    srgb_wrap = ImageCms.ImageCmsProfile(srgb_cms)

    # 1) source profile
    #
    # The ICC bytes come out of an uploaded or federated image, so they are
    # attacker-controlled and may be corrupt. littlecms refuses bytes it cannot
    # parse by raising OSError("cannot open profile from string") -- NOT
    # PyCMSError, and not AttributeError. This construction used to sit outside
    # the try below, so neither `except` arm could see that OSError and it
    # escaped to_srgb entirely, defeating the graceful fallback this function
    # exists to provide. Both routes into app/shared/post.py's upload path turn
    # an escaped exception into a RAW MESSAGE SHOWN TO THE USER: the web routes
    # flash `_('Your post was not accepted because %(reason)s', reason=str(ex))`
    # (app/community/routes.py:1083, app/post/routes.py:155/840/1077), and the
    # API's shared_error_handler falls through to
    # `{"code": 400, "message": str(e), "status": "Bad Request"}`
    # (app/api/alpha/__init__.py:113).
    #
    # A profile we cannot parse is treated exactly as no profile at all: the
    # `assume` profile is substituted and the conversion below proceeds
    # normally. PyCMSError is caught alongside OSError because ImageCms wraps
    # some failures in its own exception type, which is not an OSError
    # subclass; between them they cover every refusal this constructor makes.
    icc_bytes = im.info.get("icc_profile")
    src = None
    if icc_bytes:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
        except (OSError, ImageCms.PyCMSError):
            src = None
    if src is None:
        src = ImageCms.createProfile(assume)

    # 2) CMYK → RGB first
    if im.mode == "CMYK":
        im = im.convert("RGB")

    try:
        im = ImageCms.profileToProfile(
            im, src, srgb_cms,
            outputMode="RGB",
            renderingIntent=0,
            flags=ImageCms.Flags["BLACKPOINTCOMPENSATION"],
        )
        # keep an sRGB tag just in case
        im.info["icc_profile"] = srgb_wrap.tobytes()
    except ImageCms.PyCMSError:
        # Fallback: just convert without ICC
        im = im.convert("RGB")
    except AttributeError:  # pragma: no cover -- unreachable on the pinned Pillow.
        # Fallback, older versions of PIL have a different attribute name.
        # This arm exists for Pillow releases whose ImageCms module exposed
        # the BLACKPOINTCOMPENSATION flag as `ImageCms.FLAGS` rather than
        # `ImageCms.Flags`. The pinned version (Pillow 12.3.0, confirmed via
        # `hasattr`) has `Flags` and not `FLAGS`, so the `ImageCms.Flags[...]`
        # lookup in the try block above always succeeds, and every failure
        # profileToProfile can raise on this version surfaces as
        # ImageCms.PyCMSError (proven interactively: mismatched mode/profile
        # combinations, e.g. a LAB profile against an RGB image, raise
        # PyCMSError -- "cannot build transform" -- never AttributeError).
        # Reaching this branch would require downgrading Pillow, which is out
        # of scope for a test-only change. Note also that if this arm were
        # ever reached, its own fallback below still references the
        # nonexistent `ImageCms.FLAGS` and would itself raise AttributeError,
        # uncaught by the `except ImageCms.PyCMSError` two lines down -- a
        # latent bug in this dead code, reported rather than fixed here.
        try:
            im = ImageCms.profileToProfile(
                im, src, srgb_cms,
                outputMode="RGB",
                renderingIntent=0,
                flags=ImageCms.FLAGS["BLACKPOINTCOMPENSATION"],
            )
            # keep an sRGB tag just in case
            im.info["icc_profile"] = srgb_wrap.tobytes()
        except ImageCms.PyCMSError:
            pass

    return im


@cache.memoize(timeout=30)
def show_explore():
    return num_topics() > 0 or num_feeds() > 0


@cache.memoize(timeout=30)
def fediverse_domains():
    return [instance.domain for instance in db.session.query(Instance).filter(Instance.id.not_in(hosted_instance_ids())).all()
            if instance.online()]


def rewrite_href(url: str) -> str:
    if '/post/' in url or ('/c/' in url and '/p/' in url) or ('/m/' in url and '/t/' in url and '/comment/' not in url):
        post = Post.get_by_ap_id(url)
        if post:
            if post.slug:
                return post.slug
            else:
                return f'/post/{post.id}'
    elif '/comment/' in url:
        post_reply = PostReply.get_by_ap_id(url)
        if post_reply:
            return f'/comment/{post_reply.id}'
    elif ('/c/' in url and '/p/' not in url) or ('/m/' in url and '/t/' not in url):
        community = db.session.query(Community).filter(Community.ap_profile_id == url, Community.banned == False).first()
        if community and not community.is_local():
            url = f'/c/{community.link()}'
    else:
        # U-rewrite-href-post: a matched Post rewrites to its local url, like the post, reply and community rules
        post = Post.get_by_ap_id(url)
        if post:
            return post.slug if post.slug else f'/post/{post.id}'
        post_reply = PostReply.get_by_ap_id(url)
        if post_reply:
            return f'/comment/{post_reply.id}'

    return url


@cache.memoize(timeout=600)
def user_pronouns() -> defaultdict:
    result = defaultdict(str)
    pronouns = db.session.query(UserExtraField).filter(or_(func.lower(UserExtraField.label) == 'pronouns',
                                                           func.lower(UserExtraField.label) == 'species'))
    for pronoun in pronouns:
        if len(pronoun.text) <= 22:
            if '<' in pronoun.text and '>' in pronoun.text:
                result[pronoun.user_id] = html_to_text(pronoun.text)
            else:
                result[pronoun.user_id] = pronoun.text
    return result


def following_user_ids(user_id):
    if user_id == 0:
        return []
    stmt = (
        select(User.id)
        .join(UserFollower, UserFollower.remote_user_id == User.id)
        .where(
            User.banned == False,
            UserFollower.local_user_id == user_id,
            UserFollower.is_inward == False
        )
    )

    return db.session.execute(stmt).scalars().all()


SHORTHAND_HEX_COLOR_PATTERN = re.compile(r'#[0-9A-Fa-f]{3}')

# A CSS colour as '#' and three or six hex digits: the one rule a flair colour is held to, whether a local API client
# or a remote peer sent it, because both end up inside a style attribute.
HEX_COLOR_CODE = re.compile(r'#([a-fA-F0-9]{6}|[a-fA-F0-9]{3})')


def is_hex_color(value) -> bool:
    """True when `value` is a string that is a #hex colour in full. fullmatch rather than a `$` anchor, which also
    matches just before a final newline; anything else -- 'red; background: url(...)', a number, None -- is False."""
    return isinstance(value, str) and HEX_COLOR_CODE.fullmatch(value) is not None


def expand_hex_color(text: str) -> str:
    """Expand CSS three-digit shorthand: '#abc' -> '#aabbcc'. Case is preserved.

    Total on str input: anything that is not '#' followed by exactly three hex
    digits is returned UNCHANGED, and nothing is raised. The values reaching
    this function are CSS colours supplied by API clients
    (app/api/alpha/utils/community.py, lines 547, 553, 600 and 606), so raising
    would turn bad input into a 500. Two things that guard motivates:

    * it used to index text[1]..text[3] with no guard at all, so
      expand_hex_color('#ab') raised IndexError. Every call site happens to
      test `len(...) == 4` first, so that was unreachable -- but only by
      accident of the caller.
    * a length test is not a format test. 'abcd' is four characters, passed
      every one of those guards, and was silently expanded to '#bbccdd'. It is
      now stored as the client sent it rather than turned into a different
      colour.
    """
    if not SHORTHAND_HEX_COLOR_PATTERN.fullmatch(text):
        return text
    return "#" + text[1] * 2 + text[2] * 2 + text[3] * 2


def scale_gif(path, scale, new_path=None):
    # from https://stackoverflow.com/a/69850807
    gif = Image.open(path)
    if not new_path:
        new_path = path
    old_gif_information = {
        'loop': bool(gif.info.get('loop', 1)),
        'duration': gif.info.get('duration', 40),
        'background': gif.info.get('background', 223),
        'extension': gif.info.get('extension', (b'NETSCAPE2.0')),
        'transparency': gif.info.get('transparency', 223)
    }
    new_frames = get_new_frames(gif, scale)
    save_new_gif(new_frames, old_gif_information, new_path)


def get_new_frames(gif, scale):
    new_frames = []
    # Not every format Pillow opens has frames: a JPEG (which save_icon_file sends here under a .gif name) has no
    # n_frames at all, and is one frame.
    actual_frames = getattr(gif, 'n_frames', 1)
    for frame in range(actual_frames):
        gif.seek(frame)
        new_frame = Image.new('RGBA', gif.size)
        new_frame.paste(gif)
        new_frame.thumbnail(scale)
        new_frames.append(new_frame)
    return new_frames


def save_new_gif(new_frames, old_gif_information, new_path):
    new_frames[0].save(new_path,
                       save_all = True,
                       append_images = new_frames[1:],
                       duration = old_gif_information['duration'],
                       loop = old_gif_information['loop'],
                       background = old_gif_information['background'],
                       extension = old_gif_information['extension'] ,
                       transparency = old_gif_information['transparency'])


@cache.memoize(timeout=100)
def community_membership_private(user_id: int) -> List[int]:
    community_ids = db.session.execute(text("""SELECT c.id FROM "community" as c
                                                INNER JOIN community_member cm on c.id = cm.community_id
                                                WHERE c.private is true AND cm.user_id = :user_id AND cm.is_banned is false"""),
                                       {'user_id': user_id}).scalars()
    return list(community_ids)


def intlist_to_strlist(input: List[int]) -> List[str]:
    return [str(x) for x in input]


def human_filesize(size_bytes):
    """Convert bytes to human-readable string (e.g. 1.2 MB)."""
    if size_bytes == 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    i = 0
    while size_bytes >= 1024 and i < len(units) - 1:
        size_bytes /= 1024.0
        i += 1
    return f"{size_bytes:.1f} {units[i]}"


def compaction_level():
    compact_level = request.cookies.get('compact_level', None)
    if current_app.config['HTTP_PROTOCOL'] == 'mixed' and compact_level is None:
        compact_level = 'compact-min compact-max'
    return compact_level


def humanize_number(value):
    """Return an abbreviated, human-readable number (e.g. 1.2k instead of 1215)"""

    if not value:
        return "0"

    return format_compact_decimal(value, locale=g.locale)


def round_invisible_digits(value):
    """
    Ensure 1.0k Users always uses the 'many' plural form, but for smaller numbers
    like 123 Users, respect the usual language rules.
    """
    if value is None:
        return 0
    if format_compact_decimal(value, locale=g.locale) == str(value):
        return value
    return int(value / 1000) * 1000


def debug_checkpoint(name: str):
    """
    record a named debug checkpoint.
    returns (timestamp, delta_since_last_checkpoint)
    use in jinja like this: {{ dbg_checkpoint('some label') }}
    """
    now = time.time()
    if not hasattr(g, "_debug_checkpoints"):
        g._debug_checkpoints = []

    last_time = g._debug_checkpoints[-1][1] if g._debug_checkpoints else None
    delta = now - last_time if last_time else 0

    g._debug_checkpoints.append((name, now))
    return now, delta


@cache.memoize(timeout=60)
def get_site_as_dict() -> dict:
    # return the Site as a dict so that it can be serialized by flask-caching
    site = db.session.get(Site, 1)
    if site is None:
        # D911: no request can be served without a Site row, so make the default one rather than fail every page
        current_app.logger.warning('No Site row found; creating Site(id=1) with defaults')
        private_key, public_key = RsaKeys.generate_keypair()
        site = Site(id=1, private_key=private_key, public_key=public_key)
        db.session.add(site)
        db.session.commit()
    elif not site.public_key:
        # a row made by the branch above before it made keys has none, and nothing else fills them: the instance actor
        # would publish no key. A private key it has signed with is kept, and only its public half derived; a public
        # key already published is never replaced.
        current_app.logger.warning('Site(id=1) has no public key; filling it in')
        if site.private_key:
            site.public_key = RsaKeys.public_key_for(site.private_key)
        else:
            site.private_key, site.public_key = RsaKeys.generate_keypair()
        db.session.commit()
    exclude = ['private_key']
    return { c.name: getattr(site, c.name) for c in site.__table__.columns if c.name not in exclude}


def localize_datetime(inp, locale='en'):
    try:
        return pendulum.instance(inp).diff_for_humans(locale=locale)
    except ValueError:
        return pendulum.instance(inp).diff_for_humans(locale='en')


def show_reason_why_no_federation(instance_id):
    if instance_id in blocked_instances(current_user.get_id()):
        instance = db.session.get(Instance, instance_id)
        flash(_('You have blocked %(instance_name)s which hosts this community so none of your posts or comments will be sent there.',
                instance_name=instance.domain), 'warning')

    if instance_id in banned_instances(current_user.get_id()):
        instance = db.session.get(Instance, instance_id)
        flash(_('You have been banned from %(instance_name)s which hosts this community.',
                instance_name=instance.domain), 'warning')


def log_cron_task_to_db(task_name: str):
    """Log a cron task run to the cron_job_log table.

    Operates as an "upsert" to replace existing 'last_run' timestamp.
    Always opens a new db session.

    Args:
        task_name: The 'name' column in the database.
    """

    session = get_task_session()
    try:
        # Query for existing record
        cron_log = session.query(CronJobLog).filter_by(name=task_name).first()
        if cron_log:
            cron_log.last_run = utcnow()
        else:
            cron_log = CronJobLog(name=task_name, last_run=utcnow())
            session.add(cron_log)
        session.commit()
    except Exception as e:
        logger.error(f"error while saving cron logs to db: {e}")
        session.rollback()
    finally:
        session.close()


def display_back_button():
    ua = request.user_agent.string or ""
    if "iPhone" in ua or "iPad" in ua or "iPod" in ua:
        if is_local_link(request.referrer):   # a referrer on any storefront of this site
            return 'display_back_button'
        else:
            return ''
    else:
        return ''


@cache.memoize(timeout=300)
def is_invalid_get_request_uri(uri):
    if current_app.debug:
        return False

    try:
        f = furl(uri)
        if not f.host:
            return True

        if f.host.endswith(".local"):
            return True

        if f.scheme not in ("http", "https"):
            return True

        # D1358, and the half that mattered most. `furl(...).host` keeps the
        # BRACKETS of an IPv6 literal: for `https://[::1]/x` it is `'[::1]'`, so
        # `ipaddress.ip_address` raised ValueError, `getaddrinfo('[::1]', None)`
        # raised `gaierror [Errno -2] Name or service not known`, and the DNS
        # handler below FAILS OPEN -- so every IPv6 literal was allowed, `[::1]`
        # and `[fd00::1]` included, with no DNS control needed to get there.
        # Measured for all three of `[::1]`, `[fd00::1]` and
        # `[::ffff:127.0.0.1]`.
        host = f.host
        if host.startswith('[') and host.endswith(']'):
            host = host[1:-1]

        # check if host is an IP literal
        try:
            ip = ipaddress.ip_address(host)
            ips = [ip]
        except ValueError:
            # furl keeps a space, '|' or brace in a host, which httpx -- the client that makes the request --
            # percent-encodes ('a b.example' is fetched as 'a%20b.example'), so the name resolved below would not
            # be the name fetched. No hostname holds an ASCII character outside letters, digits, '-', '.' and '_'.
            if any(char.isascii() and not (char.isalnum() or char in '-._') for char in host):
                return True
            # otherwise, resolve hostname and check the IP(s) associated with that.
            # Resolution can fail transiently (a single flaky/overloaded nameserver,
            # packet loss, UDP rate-limiting). Don't let a momentary DNS blip mark a
            # valid peer invalid: on a resolution failure, fail open (return False)
            # rather than treating the URI as invalid.
            try:
                infos = socket.getaddrinfo(host, None)
            except (socket.gaierror, socket.timeout):
                return False

            ips = []
            for info in infos:
                sockaddr = info[4]
                ip_str = sockaddr[0]
                ips.append(ipaddress.ip_address(ip_str))

        # D1358. `not ip.is_global` alone let four kinds of address through, all of
        # which can reach this host or its neighbours. Measured with Python
        # 3.13.15's own `ipaddress`:
        #
        #   ::7f00:1             is_global=True   IPv4-compatible IPv6 (RFC 4291),
        #                                         127.0.0.1 in the low 32 bits
        #   ::ffff:0:127.0.0.1   is_global=True   the same, in the other spelling
        #   64:ff9b::7f00:1      is_global=True   the NAT64 well-known prefix
        #                                         (RFC 6052) embedding 127.0.0.1 --
        #                                         on a host behind a NAT64 gateway
        #                                         that is a route to loopback
        #   64:ff9b::a00:1       is_global=True   the same, embedding 10.0.0.1
        #   ff02::1              is_global=True   IPv6 all-nodes multicast
        #   224.0.0.1            is_global=True   IPv4 all-hosts multicast
        #
        # `is_reserved` covers the first four and `is_multicast` the last two, so
        # the three tests together need no prefix list to maintain. Checked against
        # 8.8.8.8, 1.1.1.1, 93.184.216.34, 2606:4700:4700::1111,
        # 2001:4860:4860::8888 and 2a00:1450:4001:827::200e, all still accepted.
        #
        # The request resolves the name again to connect, so a name that answers
        # differently the second time (DNS rebinding) would get past this check
        # alone; R162 pins the connection itself, in app/pinned_http.py, which
        # refuses the same addresses with this same predicate.
        if any(is_refused_address(ip) for ip in ips):
            return True

        return False

    except Exception:
        return True


MAX_SVG_SIZE = 10 * 1024 * 1024  # 10 MB


def refuse_svg_entity_declarations(svg_bytes: bytes) -> None:
    """Raise ValueError if an uploaded SVG declares an XML entity.

    Entity declarations are the actual threat in an SVG's DTD, and they are what
    the `<!DOCTYPE svg [<!ENTITY greater "x>y">]>` bypass exploited. A DOCTYPE
    that declares none -- the `<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" ...>`
    that Illustrator and Inkscape emit -- is accepted, because refusing it buys
    nothing: filter_svg never fetches an external DTD, never dereferences a SYSTEM
    or parameter entity, and an ELEMENT/ATTLIST/NOTATION declaration is inert
    (attribute defaults declared in an internal subset are not applied). All of
    that was established by execution against the installed py-svg-hush and is
    pinned by TestFilterSvgIsSafeWithoutPreStripping.

    ENCODING ASSUMPTION, and why UTF-16 is refused outright. The scan below reads
    ASCII bytes, so it is sound only over an ASCII-compatible encoding. Every
    encoding XML permits is ASCII-compatible except UTF-16 and UTF-32 -- the
    others have to be, because the XML declaration naming them must itself be
    readable -- and py-svg-hush accepts UTF-16 but not UTF-32. A UTF-16 document
    therefore carried `<!ENTITY` straight past this scan: the literal bytes
    simply are not present, and filter_svg went on to transcode the document and
    expand the entity. XML 1.0 section 4.3.3 requires a UTF-16 entity to begin
    with a byte order mark, and py-svg-hush refuses UTF-16 without one, so
    refusing FF FE / FE FF closes the whole of that surface.

    Refusing rather than decoding first is deliberate. Nothing in PieFed produces
    or expects a UTF-16 SVG; filter_svg's output is UTF-8 whatever it is given,
    so a UTF-16 upload was never stored as UTF-16 even when it was accepted; and
    decoding attacker-chosen bytes before scanning them would make this function
    correct only as long as its decode agreed with py-svg-hush's on every input,
    which is a much harder property to hold than "we do not accept UTF-16".

    The refusal is on the encoding, not on the content, so a harmless UTF-16 SVG
    is refused too. That is the cost, and it is why the guard is kept as narrow
    as it can be: a UTF-8 BOM is not a UTF-16 BOM, and a legacy 8-bit encoding
    such as ISO-8859-1 -- which filter_svg accepts and which spells `<!ENTITY`
    with exactly those bytes -- is not affected. Refusing everything that fails a
    UTF-8 decode would have caught ISO-8859-1 as well, for no gain.

    This refuses rather than strips. A regex hunting for a declaration's closing
    '>' is defeated by quoting -- XML 1.0 section 2.8 permits '>' inside a quoted
    EntityValue, so `<!ENTITY g "x>y">` ends a non-greedy `<\\!.*?>` match early
    and hands the parser a broken document -- and stripping also destroys valid
    comments and CDATA sections that contain '>'. Refusal can do neither.

    The scan is exact rather than a substring search. XML 1.0 section 2.4 forbids
    a literal '<' in character data and in attribute values, so in a well-formed
    document a raw '<!' can only begin a markup declaration, a comment or a CDATA
    section. Comments and CDATA sections are skipped by their terminators, '-->'
    and ']]>', neither of which can be quoted away the way a declaration's '>'
    can, so `<!-- <!ENTITY x "y"> -->` is correctly accepted. Any other '<!'
    advances by two rather than to its own '>', which is what lets a DOCTYPE's
    internal subset be scanned for the entity declarations it may contain.

    The ENTITY match is case-insensitive. XML is case-sensitive and only
    `<!ENTITY` is a real declaration, so this is deliberate slack in the
    refusing direction; the comment and CDATA terminators are matched exactly,
    because being lenient about those would mean skipping over bytes unexamined.

    An unterminated comment or CDATA section is refused: their contents cannot be
    skipped safely if the terminator is missing, and the document is not
    well-formed XML anyway.

    Nothing is modified -- this only inspects -- so no valid SVG can be damaged by
    it. Its false positives are all in the safe direction: the literal text
    '<!ENTITY' inside a processing instruction or inside a DOCTYPE's system
    literal is refused rather than accepted, and no real SVG contains one.
    """
    if svg_bytes[:2] in (b'\xff\xfe', b'\xfe\xff'):
        raise ValueError('SVG must not be UTF-16: this scan reads ASCII bytes')

    i = 0
    while True:
        i = svg_bytes.find(b'<!', i)
        if i == -1:
            return
        if svg_bytes.startswith(b'<!--', i):
            end = svg_bytes.find(b'-->', i + 4)
            if end == -1:
                raise ValueError('SVG contains an unterminated comment')
            i = end + 3
        elif svg_bytes.startswith(b'<![CDATA[', i):
            end = svg_bytes.find(b']]>', i + 9)
            if end == -1:
                raise ValueError('SVG contains an unterminated CDATA section')
            i = end + 3
        elif svg_bytes[i:i + 8].upper() == b'<!ENTITY':
            raise ValueError('SVG entity declarations are not allowed')
        else:
            i += 2


def sanitize_svg_bytes(svg_bytes: bytes) -> bytes:
    """Sanitize an SVG, or raise ValueError if it cannot be sanitized.

    Two refusals of our own -- oversize input and entity declarations -- and then
    py-svg-hush's filter_svg, which does the actual sanitizing. Nothing here
    rewrites the bytes before filter_svg sees them: byte-level pre-processing was
    what previously both corrupted valid documents and let hostile ones through.

    filter_svg is safe on its own against XXE: verified by execution against this
    exact version, a SYSTEM entity naming file:/// or http:// is never
    dereferenced (it expands to nothing) and an external DTD is never fetched.

    It is NOT safe on its own against entity expansion, and an earlier revision
    of this docstring wrongly said it refused nested entity references outright.
    It does not. What it has is an expansion BUDGET, measured against the
    installed version:

    * expanding one entity's value may trigger at most two further expansions,
      counted transitively. `<!ENTITY b "&a;&a;">` expands and
      `<!ENTITY b "&a;&a;&a;">` does not, which is what refuses classic billion
      laughs -- a fanout of ten blows the budget on the first nested entity, at
      depth 2 as much as at depth 9. Nesting itself is permitted.
    * references in element content are not subject to that budget at all. A
      single non-nested entity referenced many times amplifies freely until a
      TOTAL expansion budget of 256 MiB is reached: 255.990 MiB of expansion
      succeeds, 256.010 MiB is refused, and a 787 KB input is enough to get
      there. MAX_SVG_SIZE bounds the input, not the output.

    So refuse_svg_entity_declarations is NOT merely defence in depth against
    expansion -- it is the only thing standing between a 10 MB upload and a
    quarter-gigabyte allocation, which is why its encoding blind spot (UTF-16)
    was worth closing. It remains defence in depth against XXE, where filter_svg
    is safe by itself. All of the above is pinned by
    TestFilterSvgIsSafeWithoutPreStripping.
    """
    if len(svg_bytes) > MAX_SVG_SIZE:
        raise ValueError(f"SVG file too large: {len(svg_bytes)} bytes (max {MAX_SVG_SIZE})")

    refuse_svg_entity_declarations(svg_bytes)

    # Allow common image MIME types in data URLs
    keep_data_url_mime_types = {
        "image": ["jpeg", "png", "gif", "webp", "avif"],
    }

    return filter_svg(svg_bytes, keep_data_url_mime_types)


def discard_unsanitized_svg(filepath: str) -> None:
    """Destroy an SVG that could not be sanitized.

    Truncate first, then unlink: truncation is what actually destroys the
    payload, and it has already happened if the unlink then fails for a reason
    of its own (a read-only directory, say).

    Only a regular file is touched. A missing path or a directory is left alone
    rather than being created or removed, so sanitize_svg's failure cases stay
    side-effect-free apart from the one file it was asked to clean.
    """
    if not os.path.isfile(filepath):
        return
    try:
        with open(filepath, 'wb'):
            pass
        os.remove(filepath)
    except OSError as e:
        current_app.logger.error(f"Could not discard unsanitized SVG {filepath}: {e}")


def sanitize_svg(filepath: str) -> bool:
    """
    Sanitize an SVG file using py-svg-hush to remove potentially dangerous elements.
    Returns True if sanitization was successful, False otherwise.

    On failure the file is destroyed before returning. Sanitized bytes are only
    written when sanitizing succeeded, so without this a failure would leave the
    attacker's original bytes on disk -- and a caller that ignored the False
    return would go on to publish them. Failing this way makes the function safe
    regardless of what the caller does with the return value.

    The invariant, stated without a count so it cannot go stale: EVERY caller
    checks the return and rejects the upload on False, and the file is destroyed
    before False is returned, so a caller that forgets is still safe. Do not
    weaken either half -- the destruction is what makes a forgetful caller safe,
    and the check is what tells the user their upload was refused.
    """
    try:

        with open(filepath, 'rb') as f:
            svg_bytes = f.read()

        sanitized_svg = sanitize_svg_bytes(svg_bytes)

        if sanitized_svg != svg_bytes:
            with open(filepath, 'wb') as f:
                f.write(sanitized_svg)
        return True
    except Exception as e:
        current_app.logger.error(f"Error sanitizing SVG: {e}")
        discard_unsanitized_svg(filepath)
        return False


def requestor_domain():
    requesting_domain = ''
    if user_agent := str(request.user_agent):
        if '+' in user_agent:
            parts = user_agent.split('+')
            requesting_domain = parts[-1].replace(')', '')
            # url_host, not furl(...).host: the User-Agent is the visitor's to write, and a claim furl refuses
            # ('+https://[x') raised ValueError out of webfinger and every signed-fetch route. It names no domain.
            requesting_domain = url_host(requesting_domain)
    return requesting_domain


EMAIL_RE = re.compile(
    r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@'
    r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$'
)


def validate_email(value):
    return bool(EMAIL_RE.fullmatch(value.strip()))


def inspect_image_c2pa(data: bytes, mimetype: str) -> dict:
    import c2pa  # lazy: native c2pa library, loaded only when an upload is inspected
    result = {
        "c2pa": {
            "present": False,
            "ai_generated": False,
            "creator": None,
            "software": None,
        },
    }

    try:
        with c2pa.Context() as context:
            with c2pa.Reader(mimetype, io.BytesIO(data), context=context) as reader:

                result["c2pa"]["present"] = True

                manifest = reader.get_active_manifest()

                if manifest:
                    result["c2pa"]["creator"] = (
                        manifest.get("claim_generator")
                    )

                    # Inspect assertions
                    for assertion in manifest.get("assertions", []):
                        label = assertion.get("label", "")
                        value = assertion.get("data", {})

                        if label.startswith("c2pa.actions"):
                            for action in value.get("actions", []):
                                action_name = action.get("action")

                                if action_name in ["c2pa.created", "c2pa.placed"]:
                                    source = action.get("digitalSourceType", "")

                                    if "trainedAlgorithmicMedia" in source:
                                        result["c2pa"]["ai_generated"] = True

    except Exception:
        # No C2PA manifest, unsupported format, etc.
        pass
    return result

def get_event_start(post_id: int):
    post = db.session.get(Post, post_id)

    if post and post.is_event():
        if getattr(post.event, "start", False):
            return post.event.start

    return None


def roles_with(permission: str | None) -> str:
    """The roles that may reach a page, Admin first, for its footer. None: a page only Admin may reach."""
    admin = Role.admin()
    if permission is None:
        return admin.name if admin else ''
    roles = Role.query.join(RolePermission, Role.id == RolePermission.role_id).\
        filter(RolePermission.permission == permission).\
        order_by(Role.name)
    return ', '.join(([admin.name] if admin else []) + [role.name for role in roles.all() if not role.built_in])


def make_gallery_thumbnail(images, size=600):
    """Create a square composite thumbnail for an image gallery."""

    padding = 4

    count = len(images)

    if not count:
        return None

    # Single image: just make it square.
    if count == 1:
        return ImageOps.fit(images[0], (size, size))

    # Background and tile dimensions.
    result = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    tile_size = (size - padding) // 2

    # 2 images: side by side.
    if count == 2:
        positions = [
            (0, 0),
            (tile_size + padding, 0),
        ]
        dimensions = (tile_size, size)

    # 3+ images: 2x2 grid.
    else:
        positions = [
            (0, 0),
            (tile_size + padding, 0),
            (0, tile_size + padding),
            (tile_size + padding, tile_size + padding),
        ]
        dimensions = (tile_size, tile_size)

    for image, position in zip(images[:4], positions):
        tile = ImageOps.fit(image, dimensions)
        result.paste(tile, position)

    # Overlay count if there are more than four images.
    if count > 4:
        draw = ImageDraw.Draw(result, "RGBA")

        count_font = ImageFont.truetype("app/static/fonts/inter/InterVariable.ttf", size // 5)

        hidden_count = count - 4
        text = '+' + str(hidden_count)

        bbox = draw.textbbox((0, 0), text, font=count_font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]

        # Position in center of bottom-right tile
        tile_x = tile_size + padding
        tile_y = tile_size + padding
        x = tile_x + (tile_size - text_width) // 2
        y = tile_y + (tile_size - text_height) // 2 - bbox[1]

        # Dark semi-transparent overlay over entire fourth image
        overlay = Image.new("RGBA", (tile_size, tile_size), (0, 0, 0, 150))
        result.alpha_composite(overlay, dest=(tile_x, tile_y))

        # Grey glow / shadow.
        draw.text(
            (x + 3, y + 3),
            text,
            font=count_font,
            fill=(100, 100, 100, 220),
            stroke_width=3,
            stroke_fill=(100, 100, 100, 220),
        )

        # White foreground.
        draw.text(
            (x, y),
            text,
            font=count_font,
            fill="white",
            stroke_width=1,
            stroke_fill="white",
        )

    return result


def calculate_rss_cache_timeout(posts):
    """ Calculate cache timeout based on average time between posts. Used for RSS feeds. """

    if not posts:
        return 3600

    if len(posts) < 2:
        return 3600

    # Extract and sort creation timestamps
    timestamps = sorted([post.created_at for post in posts if post.created_at])

    if len(timestamps) < 2:
        return 3600

    total_seconds = 0
    for i in range(1, len(timestamps)):
        delta = timestamps[i] - timestamps[i-1]
        total_seconds += delta.total_seconds()

    average_seconds = total_seconds / (len(timestamps) - 1)
    timeout = max(int(average_seconds / 3), 600)

    return min(timeout, 21600)  # Between 10 minutes and 6 hours


def months_since(dt: datetime):
    """ How many months have passed since dt """

    now = datetime.now()
    return (now.year - dt.year) * 12 + now.month - dt.month


class TaskError(Exception):
    """Raised by app/shared/tasks/ when a task is given arguments it cannot act on.

    DEFINED AT THE END OF THIS FILE DELIBERATELY, not beside get_task_session
    and patch_db_session where it thematically belongs. The reason is
    STRUCTURAL and needs no count, and it is ANCHORED TO A COMMIT because the
    un-anchored form of it was falsified within one round -- see below.

    AS OF 2a63f063^, THE COMMIT THIS CLASS WAS APPENDED IN: this file's last
    line was :5798, and the highest app/utils.py line cited anywhere in the
    tracked tree was :5743. Appending below :5798 therefore could not move a
    single cited line, however many there were. Citations written AFTER the
    append -- including this class's own register entry, D315, which cites
    :5801 -- point INTO the appended region by construction and cannot be
    shifted by it either. So the placement is safe in both directions and the
    argument does not depend on a count. Inserting beside the task-session
    helpers at :3673 WOULD move every cited line above it, which is the
    placement this argument rules out. Do not "tidy" this upward without
    re-deriving those citations first.

    DO NOT RE-DERIVE THE MAXIMUM AT HEAD AND EXPECT :5743. At dce6eee2 the
    same sweep gives 323 occurrences, 136 at or after :3673, and a maximum of
    :5801 -- because the register entry for this very class cites it. That is
    not drift; it is the claim being changed by the commit that made it, and
    anchoring, not a better number, is the fix. Later commits will move it
    again for the same reason.

    THIS DOCSTRING FIRST GAVE THE REASON AS A BARE COUNT AND THE COUNT DID NOT
    REPRODUCE, which is why it is now stated structurally. It read "358
    `utils.py:NNN` citations in tracked files, 135 of them at or after :3673".
    Sweep definition, since it is what the derivations disagree about, and
    stated precisely because "count the endpoint" alone is AMBIGUOUS and the
    two readings give different answers. Occurrences of `app/utils.py:NNN` in
    tracked files, excluding the auto-generated `#: app/utils.py:NNN` source
    references in app/translations/**/*.po AND in
    app/translations/lt/LC_MESSAGES/messages.po.original, which that glob
    misses and which carries the same references. Then:

      - for the MAXIMUM, take the ENDPOINT of a range citation. A naive `:NNN`
        regex stops at the start and reports `app/utils.py:5736-5743`'s
        maximum as 5736, which is wrong: the citation reaches 5743.
      - for the AT-OR-AFTER :3673 test, take the START. Exactly one citation
        straddles that boundary -- `app/utils.py:3663-3673`, in D60's cell at
        findings.md:2799 -- so endpoint-counting there gives 136, not 135.

    NO SINGLE RULE APPLIED UNIFORMLY YIELDS BOTH 135 AND :5743: endpoints
    everywhere gives 136 and :5743, starts everywhere gives 135 and :5736. The
    split above is what reproduces the figures below, and it is not arbitrary
    -- a range is at-or-after a line when it BEGINS there, and it reaches a
    line when it ENDS there.

    Under that definition, AS OF 2a63f063^: 322 occurrences and 135 at or
    after :3673, so the 135 reproduces exactly -- 324 if only the *.po glob is
    excluded, 844 if the whole .po family is counted. The 358 is none of
    those, and a third reviewer's sweep gave 239 unique / ~330-346 occurrences
    / 105 at-or-after. Three derivations, three answers, and the .po family is
    the main reason they diverge. The counts are withdrawn rather than
    arbitrated, because the placement never depended on one; the structural
    argument is also the only form stable under the .po question, since that
    family's own highest cited line is :4484 and including it does not change
    the maximum.

    Introduced by sub-project 22 for app/shared/tasks/pages.py's
    `move_object`, which previously raised a bare `Exception`. `raise
    Exception(...)` is the established idiom across app/shared/ -- by `ast`,
    69 bare `raise Exception(...)` statements in 9 files, so this is the FIRST
    and ONLY narrow raise in the package, not "the first among eleven sites"
    as this docstring first said (that was the design's ten-site sample plus
    this one, and the design itself wrote "and more"). It is intended as the
    migration target for the rest; see the findings register for D315.
    """


def build_gallery_thumbnail(files: list[str], post, return_file_id=True):
    """A composite thumbnail of `files`, stored on `post`'s domain (federation_base) as its other images are."""
    pil_images = []
    for file in files:
        if file.startswith('http'):
            source_image_response = get_request(file)
            if source_image_response and source_image_response.status_code == 200:
                content_type = source_image_response.headers.get('content-type')
                if content_type:
                    if content_type.startswith('image') or (content_type == 'application/octet-stream' and file.endswith('.avif')):
                        source_image = source_image_response.content
                        source_image_response.close()

                        image = Image.open(io.BytesIO(source_image))
                        image = ImageOps.exif_transpose(image)
                        pil_images.append(image)
        else:
            pil_images.append(Image.open(file))

    thumbnail = make_gallery_thumbnail(pil_images, size=1200)

    if thumbnail:
        # Generate new filename
        new_filename = gibberish(15)
        if store_files_in_s3():
            directory = 'app/static/tmp'
        else:
            directory = 'app/static/media/posts/' + new_filename[0:2] + '/' + new_filename[2:4]
        ensure_directory_exists(directory)

        final_ext = '.webp'
        final_place = os.path.join(directory, new_filename + final_ext)

        thumbnail.save(final_place)

        url = f"{federation_base(post)}{served_path(final_place)}"

        # Move to S3 if configured
        if store_files_in_s3():
            session = boto3.session.Session()
            extra_args = {}
            if current_app.config.get('S3_STORAGE_CLASS'):
                extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
            if current_app.config.get('S3_PUBLIC_ACL'):
                extra_args['ACL'] = 'public-read'
            s3 = session.client(
                service_name='s3',
                region_name=current_app.config['S3_REGION'],
                endpoint_url=current_app.config['S3_ENDPOINT'],
                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
            )
            extra_args['ContentType'] = guess_mime_type(final_place)
            s3.upload_file(final_place, current_app.config['S3_BUCKET'], 'posts/' +
                           new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext,
                           ExtraArgs=extra_args)
            url = f"https://{current_app.config['S3_PUBLIC_URL']}/posts/" + \
                  new_filename[0:2] + '/' + new_filename[2:4] + '/' + new_filename + final_ext
            os.unlink(final_place)

        # Create File record
        if return_file_id:
            file = File(source_url=url)
            db.session.add(file)
            db.session.commit()

            return file.id
        else:
            return url
    else:
        return None


# Types on activitypub objects are strings, 99.9% of the time but theoretically they can be lists of strings,
# see https://www.w3.org/TR/activitystreams-vocabulary/#dfn-type
# Usage: activity_is_type(activity, 'Group') or activity_is_type(activity, ['Page', 'Note']) if checking for multiple types.
def activity_is_type(obj: dict, type_to_find: str | list | tuple | set) -> bool:
    if not isinstance(obj, dict):   # a peer's JSON value may be a list or a scalar where an object belongs
        return False
    obj_type = obj.get('type')

    # when obj['type'] is a string (most common case)
    if isinstance(obj_type, str):
        if isinstance(type_to_find, str):
            return obj_type == type_to_find
        elif isinstance(type_to_find, (list, tuple, set)):
            return obj_type in type_to_find

    # when it's a list
    elif isinstance(obj_type, (list, tuple, set)):
        if isinstance(type_to_find, str):
            return type_to_find in obj_type
        elif isinstance(type_to_find, (list, tuple, set)):
            # Not set(obj_type): a peer's list may hold a dict or a list, which are unhashable, and that was a TypeError
            return any(isinstance(one_type, str) and one_type in type_to_find for one_type in obj_type)

    return False


def get_notable_accounts():
    def username(url):
        parts = url.strip().split('/u/')
        return parts[-1].lower()
    try:
        return sorted([username(url) for url in file_get_contents('notable.txt').split('\n')])
    except OSError:   # no notable.txt
        return []


def blockquote_text(text: str) -> str:
    """Turns a block of text into a markdown-formatted blockquote."""
    return "\n".join(f"> {line.rstrip()}" for line in text.strip().splitlines())
