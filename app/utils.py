from __future__ import annotations

import base64
import bisect
import copy
import hashlib
from html import escape as html_escape
import io
import logging
import mimetypes
import random
import time
import urllib
import warnings
from collections import defaultdict, OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, date, timezone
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
from bs4.element import PreformattedString
from babel.numbers import format_compact_decimal
import meteorjson as orjson

from app.keyword_filters import AnywhereKeyword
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
from app.pinned_http import is_refused_address
from app.rsa_keys import RsaKeys
from app.model_helpers import boost_cache_entries, guess_mime_type, has_unsafe_url_scheme, html_to_text, \
    humanize_number, mastodon_extra_field_link, recently_downvoted_post_replies, recently_downvoted_posts, \
    recently_upvoted_post_replies, recently_upvoted_posts, wilson_confidence_lower_bound
from app.feed_domains import feeds_on_domain_clause
from app.local_only import hidden_here, hidden_here_clause, shown_here, switched_off, switched_off_clause, \
    unlisted_sql, without_local_only_actors, without_switched_off
from app import plain_names  # its names are read at call time, as it imports this module too
from app.visibility import OPEN_VISIBILITIES, listable_sql
from app.constants import *
import re
from PIL import ExifTags, Image, ImageOps, ImageCms, ImageDraw, ImageFont
from py_svg_hush import filter_svg

from captcha import audio as captcha_audio
from captcha.audio import AudioCaptcha
from captcha.image import ImageCaptcha

from app.complimentary import grant_to_new_account
from app.email_address import normalised_ip
from app.preview_cookies import ENVIRON as PREVIEW_ENVIRON  # no imports of its own: safe at the top
from app.models import blocked_instances, blocked_users, blocklist_membership, rss_token_user
from app.models import SETTING_COLUMNS, emoji_filter_patterns, CronJobLog, Settings, default_config, Domain, Instance, \
    BannedInstances, User, Community, DomainBlock, IpBan, IP_BAN_FROM_BAN, Site, Post, utcnow, Filter, \
    CommunityMember, InstanceBlock, CommunityBan, Topic, Language, File, ModLog, CommunityBlock, Feed, FeedMember, \
    CommunityFlair, CommunityInvitation, CommunityJoinRequest, Notification, UserNote, PostReply, PostReplyBookmark, AllowedInstances, \
    InstanceBan, Tag, Emoji, UserExtraField, RevokedToken, CommunityFavorite, UserFollower, CommunityFlairBlock, Role, \
    RolePermission, ServerViewMember
from app.tables.email_blocks import user_email_refused
from app.tables.member_sites import site_role_ids
from app.media_paths import served_path
from app.models import federation_base
from app.local_names import local_named
from app.storefront import ON_DOMAIN_PARAM, DomainInfo, current_storefront, primary_domain, default_domain, \
    domain_base_url, act_in_this_request, acting_as_primary, boosted_order_by, boosted_top_sql, domain_by_id, \
    hosted_instance_ids, is_local_host, is_local_link, on_domain, storefront_host, storefront_url
from app.storefront_links import URL_STRIPPED_BY_BROWSERS, canonicalise_links, canonicalise_text, storefront_html
from app import theme_code
from app import ui
import app.domain_config as domain_config
from app.custom_themes import THEME_PREVIEW, custom_identifier, custom_theme_here, custom_theme_id, custom_themes_for, \
    is_shipped, manages_themes, theme_counts, theme_version
from collections import Counter
from flask import has_request_context
import app.extensions as app_pkg
from app import permissions
from app.capped_fetch import DOMAIN_LIST_MAX_BYTES, DOMAIN_LIST_MAX_SECONDS, FETCH_MAX_BYTES, FETCH_MAX_SECONDS, \
    HOSTED_FETCH_STATUS, MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS, PAGE_MAX_BYTES, RequestNotSendable, ResponseTooLarge, \
    _capped_get, _read_capped, _refused_hosted_fetch, _single_type_headers, user_agent
from app.url_checks import UNSAFE_SRC_SCHEMES, canonical_host, domain_name_from_url, url_host
from app.markdown_limits import limit_quote_depth, neutralise_quadratic_markdown
from app.svg_guard import MAX_SVG_SIZE, discard_unsanitized_svg, refuse_svg_entity_declarations
from app.followed_sql import FOLLOWED_AUTHOR_PUBLIC_SQL, FOLLOWED_AUTHOR_SQL, FOLLOWED_BOOSTER_PUBLIC_SQL, \
    FOLLOWED_BOOSTER_SQL, FOLLOWED_TAG_PUBLIC_SQL, FOLLOWED_TAG_SQL, GALLERY_SQL, JOINED_SERVER_SQL, MICROBLOG_SQL
from app.user_names import is_reserved_local_name
from app.media_ranges import accepted_media_ranges
from app.emoji_html import replace_emoji

logger = logging.getLogger(__name__)

# Flask's render_template function, with support for themes added
def render_template(template_name: str, skip_protocol_replacement: bool = False, **context) -> Response:
    # on a private instance a page's RSS link carries the member's token, which is what opens the feed
    if isinstance(context.get('rss_feed'), str) and login_required_here() and current_user.is_authenticated:
        context['rss_feed'] += f"?token={ensure_rss_token(current_user)}"
    def render():
        if ui.is_modern():  # its own template, else the classic one in its shell
            return ui.render_modern(template_name, context)
        override = theme_code.override_for(template_name)  # a custom theme's own template first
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
    """The ActivityPub id an HTML page about `actor` (a User, Community or Feed) advertises as its alternate: a local
    actor's public_url(), a remote one's ap_profile_id (ap_public_url may be an HTML page). None when it is not a clean
    URL, since a remote server chose it and it goes into a Link header."""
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
    # When the newest post or comment arrived, for use in ETags; '0' until the first one. Read only: an onion page view
    # must write nothing to the main redis.
    return app_pkg.redis_client.get('site_last_active') or '0'


# The etagc characters (RFC 9110 section 8.8.3) that quote() would otherwise escape.
_ETAGC_SAFE = "!#$&'()*+,-./:;<=>?@[]^_`{|}~"


def etag_opaque(value) -> str:
    """The opaque part of the entity-tag for `value` (a view's state string): anything but etagc characters is
    percent-encoded, so request text in it cannot break the header."""
    return quote(str(value), safe=_ETAGC_SAFE)


def quoted_etag(value) -> str:
    """The ETag header value for `value`: a strong entity-tag, quoted as RFC 9110 section 8.8.3 requires."""
    return f'"{etag_opaque(value)}"'


def request_etag_matches(etag) -> bool:
    """Whether the request's If-None-Match matches the current state `etag` (unquoted, as views build it): a list,
    compared weakly, where `*` matches anything (RFC 9110 section 13.1.2). An unquoted validator matches its value."""
    if 'If-None-Match' not in request.headers:
        return False
    return request.if_none_match.contains_weak(etag_opaque(etag))


def return_304(etag, content_type=None):
    """A 304 for the current state `etag`: anonymous visitors get its ETag, quoted."""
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


# GET a uri: at most max_bytes of body within max_seconds (_capped_get), or ResponseTooLarge. One attempt, so no
# request or inbox path can wait; only a housekeeping Celery task passes retry=True, which sleeps 3-10 s and tries once
# more with a doubled timeout. An ActivityPub GET answered with a web page is sent once more, for one type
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
        # Never retried: a second try doubles what a hostile body costs, and an unsendable request stays unsendable.
        raise
    except httpx.ReadError as connection_error:
        if not retry:
            raise
        try:  # retry, this time with a longer timeout
            sleep(random.randint(3, 10))
            response = fetch(timeout * 2)
        except Exception as e:
            current_app.logger.info(f"{uri} {connection_error}")
            # httpx.ReadError, not httpx_client.ReadError: the client instance has no such attribute.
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
    """GET with get_request's guards, streaming the body: returns (status_code, body), with body None when it is over
    max_bytes or complete only after the deadline (max_seconds of wall clock). The body is read identity-encoded, so a
    compressed one cannot expand past the cap.
    Raises httpx.HTTPError, including httpx.TimeoutException past the deadline, which also bounds every connect, read
    and write (fetch_deadline). DNS resolution is a blocking lookup the deadline does not interrupt.
    No retry, except that an ActivityPub GET answered with a web page is sent once more, for one type
    (_single_type_headers), under the same deadline; if that fails the page is the answer."""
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
    """A local `microblogs` community (find_microblogging_community; one per domain), marked by kind: the only place a
    local user may publish a followers-only post. A remote community does not count."""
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
    """Whether registration asks for a captcha: yes until an admin turns it off."""
    return bool(get_setting('captcha_enabled', True))


CAPTCHA_KINDS = ('image', 'proof')


def registration_check() -> str | None:
    """Which check the registration form asks for: 'image', the transcription captcha with its audio, or 'proof', the
    onion forms' proof-of-work (app/onion_guard.py) with its no-JavaScript wait; None while `captcha_enabled` is off.
    The app API asks for the image either way: an app cannot solve a form's puzzle."""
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
    """How many images a local album post may hold: the domain's `max_album_images`, held to
    1..MAX_ALBUM_IMAGES_CEILING, else MAX_ALBUM_IMAGES_DEFAULT."""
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
    """A stable stand-in for a datetime (or any value) in an ETag: `hash()` is salted per process, so each worker
    would compute a different ETag for the same state."""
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
        # A post's url may be None, and urlparse(None) does not raise: it returns bytes, which fail later.
        return False
    # An extension on the path proves nothing for a scheme like `javascript:`, whose whole text is the path. A
    # blocklist, not an http(s) allowlist: process_upload's scheme-less `app/static/media/...` paths must pass.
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
        # See is_image_url: a post's url may be None.
        return False
    try:
        parsed_url = urlparse(url)
    except ValueError:
        return False
    # As in is_image_url: a `javascript:` url's path is the attacker's to choose.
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

    # A substring test, so it needs the scheme check: `javascript:videos/watch` would match without it.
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
        # httpx.InvalidURL is not an httpx.HTTPError; httpx raises it while building the request.
        return ''


allowed_tags = ['p', 'strong', 'a', 'ul', 'ol', 'li', 'em', 'blockquote', 'cite', 'br', 'h1', 'h2', 'h3', 'h4', 'h5',
                'h6', 'pre', 'div', 'video', 'source',
                'code', 'img', 'details', 'summary', 'table', 'tr', 'td', 'th', 'tbody', 'thead', 'hr', 'span', 'small',
                'sub', 'sup',
                's', 'tg-spoiler', 'ruby', 'rt', 'rp', 'input']


# One run for the host and the rest: every host character is also a rest-of-url character, so matching them as two
# groups makes a failed match backtrack through every split.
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
# Where _LINK_RE fails at a start, it fails at every later start in the same run of url characters, so the second
# alternative (no group) consumes the rest of the run: retrying each position is quadratic.
_LINK_SCAN_RE = re.compile(_LINK_RE.pattern + r"|" + _LINK_HEAD, re.X)


class _LinkPattern:
    """LINK_PATTERN: the auto-link pattern, as markdown2's link-patterns extra and escape_non_html_angle_brackets
    use it. Not a re.Pattern: .match is _LINK_RE's, and .finditer gives _LINK_RE's matches, scanning linearly."""
    pattern = _LINK_RE.pattern

    @staticmethod
    def match(text: str):
        """As re.Pattern.match, for a link at the start of `text`."""
        return _LINK_RE.match(text)

    @staticmethod
    def finditer(text: str):
        """As re.Pattern.finditer, without the runs of url characters that hold no link."""
        return (match for match in _LINK_SCAN_RE.finditer(text) if match.group(1) is not None)


LINK_PATTERN = _LinkPattern()

PERSON_PATTERN = re.compile(r"(?<![\/])@([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")
# Not after '<' either: the '!' of '<!--' or '<!DOCTYPE' opens markup.
COMMUNITY_PATTERN = re.compile(r"(?<![\/<])!([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")
FEED_PATTERN = re.compile(r"(?<![\/])~([a-zA-Z0-9_.-]*)@([a-zA-Z0-9_.-]*)\b")


def sub_skipping(pattern: re.Pattern, replacement: str, text: str) -> str:
    """pattern.sub(replacement, text) for a pattern whose last alternative has no groups: a match of that alternative
    is put back unchanged.

    That alternative keeps a lazy pattern linear. Python's re retries at every position, so a line of unclosed openers
    costs the square of its length; where one failure means every later start up to some point fails too, the last
    alternative consumes up to that point."""
    return pattern.sub(lambda match: match.group(0) if match.lastindex is None else match.expand(replacement), text)


# {base|ruby}, the ruby markup allowlist_html renders. Possessive classes, and a last alternative that skips the rest
# of a line where one start failed (every later start on it fails too), keep it linear (see sub_skipping).
_RUBY_RE = re.compile(r'\{(.[^|\n]*+)\|(.[^}\n]*+)\}|\{[^\n]*')


@lru_cache(maxsize=None)
def _embedded_media_re(extension: str) -> re.Pattern:
    """Matches <img ... src="https://....EXT" ... />, with the source as its group. Atomic groups, and a last
    alternative that skips the line where one start failed, keep it linear (see sub_skipping)."""
    return re.compile(r'<img (?>.*?src="(?=https://))(https://(?>.*?\.' + extension + r'(?=")))".*?/>|<img [^\n]*')


# An image hotlinked from fandom's static host. A start that fails fails for the whole line, so the last alternative
# skips it (see sub_skipping).
_FANDOM_HOTLINK_RE = re.compile(r'<img alt="(.*?)" loading="lazy" src="https://static.wikia.nocookie.net|<img alt="[^\n]*')


# An anchor with no text whose href is not a same-page one. No part of it may hold a '<', so a start that fails stops
# at the next tag: a line of '<a href="' stays linear.
_EMPTY_ANCHOR_RE = re.compile(r'(<a href="((?!#)[^"<>]*+)"[^<>]*+>)</a>')


# Lemmy's '::: spoiler title' block left in HTML. The title ends at the first newline or </p>. If no closing ':::'
# follows one start, none follows a later one, so the last alternative takes the rest of the text (see sub_skipping).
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

    # `emoji` when the caller gives one (remote content: its author's instance's), else every one we know (local
    # content)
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
        # '</>' names no tag: it is escaped as text, like '<>'.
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
    # A browser ends '<![CDATA[' at the first '>', this parser at ']]>': what one reads as text the other reads as tags
    for hidden in soup.find_all(string=lambda string: isinstance(string, PreformattedString)):
        hidden.extract()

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
            # `src` is scheme-checked like `href` below, but `data:` is allowed: a data: image is harmless, a data: link
            # is not (UNSAFE_SRC_SCHEMES).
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
                    # The scheme test comes first, so a hostile href never reaches rewrite_href; it normalises as a
                    # browser does, which furl does not (" javascript:", "java<LF>script:").
                    if has_unsafe_url_scheme(tag['href']):
                        tag['href'] = ''
                    elif url_host(tag['href']) in instance_domains:
                        # url_host, not furl(...).host, which raises ValueError on a host it cannot parse.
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
    # none is given); test_env reads no domains, like fediverse_domains above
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
        # '</>' and '< >' name no tag: escaped as text.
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
    asterisks and U `width` underscores, in linear time: once an opening delimiter has no closing one, no later one of
    its kind has either, so that kind is not looked for again."""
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


# An <img ...> tag, up to the first '>' after it, in any case and across lines, as the HTML parser reads it. The last
# alternative takes the rest of the text where no '>' follows (see sub_skipping).
_IMG_TAG_RE = re.compile(r"(<img[\s\S]+?>)|<img[\s\S]*", re.IGNORECASE)


def escape_img(raw_html: str) -> str:
    """Prevents embedding images for places where an image would break formatting."""

    raw_html = sub_skipping(_IMG_TAG_RE, r"<code><image placeholder></code>", raw_html)

    return raw_html


# [!c@host](url), [@u@host](url) or [~f@host](url). Where one start fails, every later one on the line does too, so the
# last alternative skips the line (see sub_skipping).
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
    """(start, end, alt, link) for each ![alt](link), left to right: the matches of !\\[(.*?)\\]\\((\\S*?)\\), in linear
    time. From a '![', the match ends at the first '](' on its line whose word (its run of non-space characters) holds a
    ')'. A word without one is skipped whole, and a '![' that finds nothing ends the search on its line."""
    matches, position, length = [], 0, len(text)
    # The candidates only move right, so the word end found for one serves every later one before it.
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


# >!spoiler!<. Where one start fails, every later one on the line does too, except a '>!' that ends the line, whose
# optional space can be the newline itself; so the last alternative skips to the line's end or such a '>!'.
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
        # Plain text only: a Comment, CDATA or doctype subclasses NavigableString, and rewriting one as a str would make
        # it visible.
        if type(following_text) is not NavigableString:
            following_text = None

        num_left_paren = target_url.count("(")
        num_right_paren = target_url.count(")")

        # The ')' moves into or out of the end of the link's last text node: setting link.string would drop the elements
        # inside the link.
        if following_text and following_text.startswith(")"):
            if num_left_paren - num_right_paren == 1:
                # Link dropped the trailing paren, add it back and remove it from trailing text
                link['href'] = link['href'] + ")"
                following_text.replace_with(following_text[1:])
                link.append(")")
        elif target_url.endswith(")"):
            if num_right_paren - num_left_paren == 1:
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


# markdown2 reads several constructs in quadratic time or worse, and remote markdown has no length cap on ingest. So
# markdown_to_html rewrites such a construct, when a text holds enough of it to be slow, into numeric character
# references markdown2 does not read as markup, and renders at most MARKDOWN_RENDER_CAP characters. The trigger levels
# sit far above any ordinary text; a text over one loses that construct's markup and keeps its characters. What is left
# is linear, up to about 40 microseconds a character, hence a cap below the local form's 50,000.

# The most characters of one text markdown_to_html renders; the rest is dropped and '…' put in its place.
MARKDOWN_RENDER_CAP = 25_000
# markdown2's link-patterns extra searches the whole text again for every bare URL it links. It is given only as many
# as keep those searches under this many characters in all; the rest stay text.
MARKDOWN_AUTOLINK_SCAN_LIMIT = 10_000_000


class _MarkdownAutolinks:
    """LINK_PATTERN as markdown2's link-patterns extra is given it, one per markdown_to_html call: the same matches,
    but no more once the extra's searches of the text, over all its calls (one per block), would pass
    MARKDOWN_AUTOLINK_SCAN_LIMIT characters. A URL in a link's [text] or (url), or in triple quotes, costs no search."""
    pattern = _LINK_RE.pattern

    def __init__(self):
        self.remaining = MARKDOWN_AUTOLINK_SCAN_LIMIT

    def finditer(self, text: str):
        """LINK_PATTERN's matches, less the bare URLs over the scan limit. Called by markdown2."""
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
            # markdown2 recurses once per nesting level, so a few hundred nested '>' exhaust the stack. Nothing renders.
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
    """Markdown a person wrote, as it is stored and federated: soft breaks made hard, and links to a local-only host of
    this site moved onto `link_base`, its federating owner's base, or the canonical origin when none is given."""
    re_breaks = re.compile(r'(\S)(\r\n)')
    lemmy_markdown = re_breaks.sub(r'\1  \2', piefed_markdown)
    return canonicalise_text(lemmy_markdown, link_base)


def markdown_to_text(markdown_text) -> str:
    if not markdown_text or markdown_text == '':
        return ''
    return markdown_text.replace("# ", '')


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
    # Keyed lowercase, as allowlist_html looks tokens up; remote emoji keep their instance's spelling in the table. The
    # last row wins a token several instances have: ours, then the lowest instance id, which our Emoji tags name.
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


def name_emoji(user) -> Markup:
    """Jinja filter: `user`'s display name, escaped, with a remote user's own instance's custom emoji drawn (the
    ones its actor's tags taught us). A local user's name is only escaped."""
    name = str(markup_escape(user.display_name() or ""))
    if user.is_local() or not user.instance_id:
        return Markup(name)
    return Markup(replace_emoji(name, instance_emoji(user.instance_id)))


def _text_with_whole_links(tag) -> str:
    """`tag`'s text, words apart, each link's text in one piece: Mastodon and Loops mark a hashtag up as
    `#<span>tag</span>` and a mention as `@<span>bob</span>`, which a separator would split into `# tag`."""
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
    # one space per run: get_text's separator doubles the space before a link, and a title has no newlines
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
    """`html` without the "RE: <link>" a quote's sender adds for software that cannot show quotes: Mastodon's
    `quote-inline` element, or a final `RE: <a href=quote_id>`, its own paragraph or the last one's tail (Misskey).
    Nothing else the author wrote is removed."""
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
    """The href of the first link in a microblog post's body that is the post's own link, or None: not on the author's
    host (`exclude`), not the quoted post (`skip`), and not a mention or hashtag, which is a link in the post's
    `tag` list (`tagged`) or one whose text starts with @ or #."""
    soup = BeautifulSoup(html, "html.parser")

    for link in soup.find_all("a"):
        try:
            host = furl(link.get("href")).host
        except ValueError:  # an href furl cannot parse (an unbalanced IPv6 bracket) names no page to link to
            continue
        if link.get("href") in tagged or link.get_text().strip().startswith(('@', '#')):
            continue
        if link.get("href") != skip and host != exclude:  # skip is the quoted id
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
                # `.text` decodes entities, so escaped markup in the body comes back as live markup: sanitise again
                return allowlist_html(f'<p>{second_paragraph.text}</p>')
        return allowlist_html(f'<p>{first_para.text}</p>')
    else:
        return ''


def community_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first, so the placeholder is not read as more of the host of a handle right before it.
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

    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


def feed_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first, so the placeholder is not read as more of the host of a handle right before it.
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

    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


def person_link_to_href(link: str, server_name_override: str | None = None) -> str:
    origin = f'https://{server_name_override}' if server_name_override else storefront_url()

    # A NUL first, so the placeholder is not read as more of the host of a handle right before it.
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

    link = pop_code(code_snippets=tag_snippets, text=link, placeholder=tag_placeholder)
    link = pop_link(link_snippets=link_snippets, text=link, placeholder=link_placeholder)

    # Bring back the <code> portions
    link = pop_code(code_snippets=code_snippets, text=link, placeholder=code_placeholder)

    return link


# <code>...</code>, the leftmost <code> to the first </code> after it. Where none follows, the last alternative takes
# the rest of the text (see sub_skipping).
_CODE_HTML_RE = re.compile(r'(<code>[\s\S]*?</code>)|<code>[\s\S]*')
# <a href=...</a>, the same shape and the same skip.
_LINK_HTML_RE = re.compile(r'(<a href=[\s\S]*?</a>)|<a href=[\s\S]*')
# Any <code> or <a> element, whatever its attributes, for the actor-link filters: a peer's <a class="mention" href=...>
# or <code class="language-x"> reaches them, and the two patterns before these match only markdown2's own output.
_ANY_CODE_HTML_RE = re.compile(r'(<code\b[^>]*>[\s\S]*?</code>)|<code\b[\s\S]*')
_ANY_LINK_HTML_RE = re.compile(r'(<a\b[^>]*>[\s\S]*?</a>)|<a\b[\s\S]*')
# Any tag, for the actor-link filters, which never rewrite inside one. allowlist_html writes '<' and '>' in an attribute
# value as entities, so a tag holds neither.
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

    # Closed <code> elements: markdown passes inline HTML through, so a <code> block is left alone as a fence is.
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
    """Every '{placeholder}{i}$' in `text` replaced by snippets[i], in one pass over the text. A snippet can hold
    another's placeholder (stash_code_md lifts inline code after fenced blocks), so a restored snippet is restored in
    turn. An index no snippet has is left as it is."""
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
                candidate_lines = []   # they belong to the footnote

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


def domain_from_url(url: str, create=True) -> Domain:
    find_this = domain_name_from_url(url)
    if find_this is None:
        return None
    # A NUL in the host makes this query raise the driver's ValueError, which must reach the caller.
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


def link_refused(url: str) -> bool:
    """Whether no post may link to `url`, for its domain (domain_refused). Nothing is stored for a domain not seen yet."""
    name = domain_name_from_url(url)
    if name is None:
        return False
    return domain_refused(db.session.query(Domain).filter_by(name=name).first() or Domain(name=name))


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
    """A posting warning sanitised for `|safe` rendering (a moderator may format it) and cut to its String(512) column.
    Every writer calls this, forms and ActivityPub alike. The cut comes last, as escaping can lengthen it."""
    return allowlist_html(html)[:512]


def community_link_markup(community) -> Markup:
    """A safe `<a>` to a community, for the flash messages that need markup. `Markup.format` escapes the title and the
    name, which a remote community's server chose."""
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
    """Take one off `User.unread_notifications` for each id in `user_ids`, never below 0. A duplicate id counts each
    time, which an `IN` list would not do."""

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
    """The one moderation gate: a moderator (owners included), or a holder of `permission`, an action split out of
    'moderate all communities'. Deleting or restoring a whole community is narrower: its owner and admins."""
    return community.is_moderator(user) or user_access(permission, user.id, on=community)


def may_choose_answer(post_reply, user) -> bool:
    """Whether `user` may choose `post_reply` as its question's answer, or take that back: the question's author or a
    moderator, not the reply's author. The website, the API and the inbox ask it."""
    return post_reply.post.user_id == user.id or can_moderate(post_reply.community, user)


def can_moderate_at_all(community, user) -> bool:
    """Whether `user` may take any of the moderation actions here, so may reach content they could not otherwise view in
    order to act on it."""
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


@cache.memoize(timeout=86400)
def communities_banned_from(user_id: int) -> List[int]:
    if user_id == 0:
        return []
    community_bans = db.session.query(CommunityBan).filter(CommunityBan.user_id == user_id).all()
    instance_bans = db.session.query(Community).join(InstanceBan, Community.instance_id == InstanceBan.instance_id).\
        filter(InstanceBan.user_id == user_id).all()
    return [cb.community_id for cb in community_bans] + [cb.id for cb in instance_bans]


def user_banned_from_community(user_id: int, community_id: int) -> bool:
    """Whether this user is banned from this community, by a community ban or a ban from its whole instance.
    `communities_banned_from` is cached for a day, so the CommunityBan and InstanceBan rows are read as well."""
    if community_id in communities_banned_from(user_id):
        return True
    if db.session.query(CommunityBan).filter_by(user_id=user_id, community_id=community_id).first() is not None:
        return True
    return db.session.query(InstanceBan).join(Community, Community.instance_id == InstanceBan.instance_id).filter(
        InstanceBan.user_id == user_id, Community.id == community_id).first() is not None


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
def blocked_phrases() -> List[str]:
    site = db.session.get(Site, 1)
    # No Site row until `flask init-db`, though posts can already be delivered.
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


def holds_blocked_phrase(texts) -> bool:
    """Whether any of `texts` holds a phrase the instance discards incoming content for. A None or '' holds none."""
    phrases = blocked_phrases()
    return any(phrase in text for text in texts if text for phrase in phrases)


def blocked_referrers() -> List[str]:
    """The referrers the domain the request is on declines registration from (its `auto_decline_referrers`, one per
    line). Not memoised here: each domain's configuration is (app.domain_config)."""
    referrers = domain_config.here('auto_decline_referrers')
    return [referrer for referrer in referrers.split('\n') if referrer != ''] if referrers else []


def block_honey_pot():
    # Return 403 for any IP address that has visited /honey/* too many times. See honey_pot()
    # Every onion visitor shares the tor container's address, so none is banned by it; honey_pot ends the session
    # instead.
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
    """Create a directory (absolute or relative) and its parents if missing; log a warning when it is not writable."""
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
        return None
    try:
        parsed_url = urlparse(url)
    except ValueError:
        return None
    path = parsed_url.path.split('?')[0]  # Strip off anything after '?'
    try:
        mime_type, _ = mimetypes.guess_type(path)
    except ValueError:
        # guess_type urlparses the path too, and a path like '//[x/a.png' has a malformed netloc of its own.
        return None
    return mime_type


def is_activitypub_request():
    """Whether the Accept header asks for ActivityPub: it lists application/activity+json or application/ld+json with
    a q-value above 0. A wildcard does not count."""
    return any(media_type in AP_MEDIA_TYPES and quality > 0
               for media_type, _params, quality in accepted_media_ranges(request.headers.get('Accept', '')))


def validation_required(func):
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if current_user.verified or not domain_config.checks_addresses(current_user.home_domain()):
            return func(*args, **kwargs)
        else:
            return redirect(url_for('auth.validation_required'))

    return decorated_view


def approval_required(func):
    """For a view only an accepted account may use. An account has no key until it is accepted, and its home domain says
    whether an admin has to: asked of the domain the request is on, another domain would be a way round it."""
    @wraps(func)
    def decorated_view(*args, **kwargs):
        if current_user.private_key is None and \
                domain_config.effective(current_user.home_domain())['registration_mode'] in ('RequireApplication', 'Closed'):
            return redirect(url_for('auth.please_wait'))
        return func(*args, **kwargs)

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
    """Whether this storefront requires login to browse: its `private_instance`, a sister's blank one being the default
    domain's, as the request's `g.site` has it. What app.login_gate and each decorator below ask."""
    return g.site.private_instance is not False


def login_redirect():
    """To the login page, and back again afterwards: to the page asked for, or for a POST to the page it came from.
    Built from request.args, not request.full_path: reading the args answers 400 to a query that is not UTF-8."""
    if request.method in ('GET', 'HEAD'):
        query = urlencode(list(request.args.items(multi=True)))
        next_url = f'{request.path}?{query}' if query else request.path
    else:
        next_url = referrer()
    return redirect(url_for('auth.login', next=next_url))


def login_required_if_private_instance(func):
    return login_required_if_private_instance_unless(None)(func)


def login_required_if_private_instance_unless(opens):
    """`login_required_if_private_instance`, except that a logged-out reader is also let through when `opens`, called
    with the view's arguments, is true: a member can make their profile on a members-only domain public
    (app.profile_search). The content warning still comes first. None opens nothing."""
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if is_activitypub_request():
                return func(*args, **kwargs)
            if current_app.config['CONTENT_WARNING'] and request.cookies.get('warned') is None:
                return redirect(url_for('main.content_warning', next=request.path))   # a preview too: it shows nothing
            if current_user.is_authenticated or not login_required_here():
                return func(*args, **kwargs)
            if request.environ.get(PREVIEW_ENVIRON) is not None:  # a customizer's signed preview, as nobody
                return func(*args, **kwargs)
            if opens is not None and opens(*args, **kwargs):
                return func(*args, **kwargs)
            return login_redirect()

        return decorated_view
    return decorator


def refuse_if_private_instance(func):
    """404 an RSS view while the instance is private, unless the request carries a member's `?token=`
    (`rss_token_user`): a feed reader has no session and cannot follow a login redirect.

    List it directly under `@bp.route`, outside `@cache.cached`: inside, a response cached while the instance was public
    would be replayed after it went private. Routes a person opens in a browser use
    `login_required_if_private_instance`."""

    @wraps(func)
    def decorated_view(*args, **kwargs):
        if login_required_here() and rss_token_user() is None:  # a member's RSS token opens the feed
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


def as_rss_reader(func):
    """Run an RSS view as the account its `?token=` names (rss_token_user), else as an anonymous reader, never as the
    session's user. Listed under `@cache.cached`, whose key holds the token and not the session: one member's blocks
    and memberships must not be replayed to every reader of the URL.

    Works through flask-login's `g._login_user`; the session's user is put back after the view."""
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
    """An alpha API view that refuses a caller with no valid token while the instance is private.

    The same rule as app.login_gate's for every /api/ path, held at the view wherever it is reached from.
    login_required_here() makes an inheriting sister storefront count."""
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
    and the route must filter its list with `app.admin.scope.scope_for(permission)` (checked by
    tests/test_rbac_lint.py)."""
    def decorator(func):
        @wraps(func)
        def decorated_view(*args, **kwargs):
            if user_access(permission, current_user.get_id(), anywhere=True):
                return func(*args, **kwargs)
            return redirect(url_for('auth.permission_denied'))

        return decorated_view

    return decorator


def admin_required(func):
    """For the pages only the built-in Admin (and user 1) may reach: roles and grants."""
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
                    # No CSRFProtect is registered to turn the ValidationError into a response, and a stale token is a
                    # request error.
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


# The admin-configurable redirect policy: which hosts is_safe_redirect_target accepts besides this server. No row, or
# any value but these four, means SAME_ORIGIN: it fails closed.
REDIRECT_POLICY_SETTING = 'redirect_policy'
REDIRECT_POLICY_SAME_ORIGIN = 'same_origin'
REDIRECT_POLICY_TRUSTED_SERVERS = 'trusted_servers'
REDIRECT_POLICY_FEDERATED_SERVERS = 'federated_servers'
REDIRECT_POLICY_ALL_REFERRERS = 'all_referrers'


@cache.memoize(timeout=150)
def instance_redirect_allowed(host: str, trusted_only: bool) -> bool:
    """Whether `host` is a federated instance a redirect may point at; with `trusted_only`, one marked `trusted`.

    Refused in both modes: a banned instance, even a trusted one, and one gone forever, whose lapsed domain anyone may
    have registered since. A dormant one is accepted: that is a transient delivery state. Memoized, as it runs on every
    "go back" and `?next=`."""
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
    """Whether `url` can be handed to `redirect()` under the site's policy: the one origin check, for every redirect
    target a user can influence.

    Accepted: relative URLs, and absolute http(s) URLs whose host is this site's (SERVER_NAME or a registered storefront
    domain, `app.storefront.is_local_host`) or one the `redirect_policy` setting allows:

      same_origin        this server only (the default)
      trusted_servers    plus instances marked `trusted`
      federated_servers  plus every instance we federate with
      all_referrers      any host: an open redirect by choice

    Refused under every policy: protocol-relative URLs, a backslash standing in for a slash of the authority, other
    schemes, control characters, and anything `urlparse` refuses. The policy only widens which hosts pass.

    The host compared is `urlparse(...).hostname`, never a substring, so `https://<our host>@evil.example/` is
    evil.example. The port and the choice of http or https are ignored: either way the visitor lands on that host.
    A host that is not local may need the database, so call this in an app context."""
    if not isinstance(url, str):
        return False
    candidate = url.strip().translate(URL_STRIPPED_BY_BROWSERS)
    if not candidate:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7f for char in candidate):
        return False
    # Browsers read a backslash as a slash (WHATWG URL), so `/\evil.example` leaves the site though urlparse calls it
    # relative.
    candidate = candidate.replace('\\', '/')
    try:
        parsed = urlparse(candidate)
        host = parsed.hostname
        parsed.port  # raises ValueError on a port that is not a number in range
    except ValueError:
        return False

    if not parsed.scheme and not parsed.netloc:
        # urlparse reports '///evil.example' as a relative path, but a browser reads the leading slashes as an
        # authority.
        return not candidate.startswith('//')

    if parsed.scheme.lower() not in ('http', 'https'):
        return False

    if not host:
        return False

    # The policy decides on `host` only: the authority without its userinfo, which is where the browser goes.

    host = host.lower()

    if is_local_host(host):
        # Our own hosts pass under every policy, without reading the setting.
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
    """`candidate` if it is safe to redirect to (is_safe_redirect_target), otherwise `default`. For one target taken out
    of the request, such as `?next=`; `referrer()` picks from several. `candidate` may be None or not a string.

    A caller whose default is expensive or has a side effect calls `is_safe_redirect_target` directly."""
    if candidate and is_safe_redirect_target(candidate):
        return candidate
    return default


# sends the user back to where they came from
def back(default_url):
    # Get the referrer from the request headers
    referrer = request.referrer

    # Not to the URL being requested, which would loop, and not off this site by an unchecked Referer.
    if referrer and referrer != request.url and is_safe_redirect_target(referrer):
        return redirect(referrer)

    return redirect(default_url)


# format a datetime in a way that is used in ActivityPub
def ap_datetime(date_time: datetime) -> str:
    """An RFC 3339 UTC time for ActivityPub. A naive datetime is taken as UTC, as utcnow's is; an aware one is
    converted."""
    if date_time.utcoffset() is not None:   # None for a naive datetime
        date_time = date_time.astimezone(timezone.utc).replace(tzinfo=None)
    return date_time.isoformat() + '+00:00'


class MultiCheckboxField(SelectMultipleField):
    widget = ListWidget(prefix_label=False)
    option_widget = CheckboxInput()


# As Flask-Limiter's key function reads it, so rate limits and IP bans bucket a request alike. See app.get_ip_address
# for what is trusted and why.
ip_address = get_ip_address

# What fail2ban may be handed: only these characters, so the value cannot carry a second log line or field.
LOGGABLE_IP_RE = re.compile(r'[0-9a-fA-F:.]+')


def loggable_client(client: str | None = None) -> str:
    """What a fail2ban line may say about the caller: the address, or `invalid` for anything outside [0-9a-fA-F:.].
    `client` is the peer address when there is no HTTP request to read one from (NNTP)."""
    client = ip_address() if client is None else client
    return client if client and LOGGABLE_IP_RE.fullmatch(client) else 'invalid'


def fetched_by_hand() -> bool:
    """False for a request a web page made (an <img>, a form, a fetch); true for a typed URL, or a client that sends no
    Sec-Fetch-Site (scanners and bots). Logging page-made requests for fail2ban would let any web page get its
    visitors' addresses banned."""
    return request.headers.get('Sec-Fetch-Site', 'none') == 'none'


def opened_as_a_page() -> bool:
    """False for an address that a page loads as a picture, a frame or a script's fetch; true for one opened in a tab,
    by a link, a mail or a typed address. For a GET that must write when a member follows it, where a picture in
    somebody's post could name the same address. A browser that sends no Sec-Fetch-Dest (an old one, or over plain
    HTTP) is known only by asking for a picture."""
    return request.headers.get('Sec-Fetch-Dest', 'document') == 'document' \
        and not request.headers.get('Accept', '').startswith('image/')


def log_login_failure(client: str | None = None):
    """One WARNING line for a failed credential check, `auth: login failed ip=<ip>`, which fail2ban on the host matches.
    `client` is as in loggable_client. The line never holds the user name or email.

    Call it only when credentials were wrong: a bad password, an unknown name, a failed LDAP bind or NNTP check.
    Refusing an account that authenticated correctly (banned, unverified, a declined country) is not one.

    An onion request writes no line: all share the proxy's address, so no ban could act on one, and the line would only
    record that the onion was used."""
    if not is_onion_request():
        current_app.logger.warning('auth: login failed ip=%s', loggable_client(client))


def log_register_attempt():
    """One WARNING line per registration POST, valid or not: `auth: register attempt ip=<ip>`, for fail2ban."""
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
    """Ban `raw_ip` because a member was banned, and commit: a new row, or the row already there for that address (in
    any spelling) made the ban's, so the blocklists may not lift it (app.shared.sign_up_blocks). Every ban that bans
    an address comes through here."""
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
    # Fail closed: an empty host comes from an actor id or inbox URL urlparse refused, which the peer chose.
    if host is None or host == '':
        return False
    host = inbox_domain(host)
    instance = db.session.query(AllowedInstances).filter_by(domain=host.strip()).first()
    return instance is not None


@cache.memoize(timeout=150)
def instance_banned(domain: str) -> bool:
    session = get_task_session()  # noqa: F811
    try:
        # Fail closed, as instance_allowed does. An Instance row with no domain therefore receives no deliveries, which
        # is deliberate: we do not federate with an unknown identity.
        if domain is None or domain == '':
            return True
        domain = inbox_domain(domain.strip())
        banned = session.query(BannedInstances).filter_by(domain=domain).first()
        if banned is not None:
            return True

        # Mastodon sometimes bans with a * in the domain name, meaning "any letter", e.g. "cum.**mp" Escape first, then
        # reinstate the wildcard: a bare '.' would match any character, and a stray metacharacter would not compile,
        # which stops all federation.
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


def can_downvote(user, community: Community, communities_banned_from_list=None, incoming: bool = False) -> bool:
    """Whether `user` may downvote in `community`. A peer's downvote (`incoming`) is stored when any domain counts
    downvotes; a local user's is the request's domain's to allow."""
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


def may_take_back_vote(user, vote, content) -> bool:
    """Whether `user` may undo `vote`, theirs on the post or reply `content` (None: nothing to undo, so yes). A
    'reversal' names no permission of its own, so it takes the one that would cast that vote: a voter the community
    banned may not withdraw or rewrite it."""
    if vote is None:
        return True
    if vote.effect > 0:
        return can_upvote(user, content.community)
    return vote.effect == 0 or can_downvote(user, content.community)


def invitation_needed(user, community: Community) -> bool:
    """Whether `user` must be invited before joining `community` and has not been. Ask it wherever someone joins of
    their own accord. Only a private community has a joining process, and an admin of all communities joins freely."""
    if not community.private or (community.invitations or 0) <= INVITE_APPLY:
        return False
    if user_access('administer all communities', user.id, on=community):
        return False
    return db.session.query(CommunityInvitation).filter_by(community_id=community.id, user_id=user.id).first() is None


def owns_podcast_twin(user, community: Community) -> bool:
    """Whether `user` is a Castopod podcast and `community` its Community twin (same ap_profile_id). The permission
    checks let it into its own twin, even a private or restricted one. Inline because app.discovery.podcast imports this
    module."""
    return community.user_id == user.id and not user.is_local() and bool(user.ap_profile_id) and \
        community.ap_profile_id == user.ap_profile_id


def can_create_post(user, content: Community) -> bool:
    if content is None:
        return False

    if user is None or content is None or user.banned:
        return False

    if user.ban_posts and not user.is_local():
        return False

    # also exempt from the new-account cap below: its backfill brings up to 50 episodes at once
    is_podcast_owner = owns_podcast_twin(user, content)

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

    if content.banned or content.is_gone():  # a Group deleted on its home server is read-only
        return False

    if user.is_rss_bot() or content.is_moderator(user) or user_access('administer all communities', user.id, on=content):
        return True

    if content.restricted_to_mods and not is_podcast_owner:
        return False

    if content.local_only and not user.is_local():
        return False

    # Private communities are invite-only: only members may post. Moderators and admins have returned already.
    if content.private and not is_podcast_owner and content.id not in community_membership_private(user.id):
        return False

    if content.id in communities_banned_from(user.id):
        return False

    if content.instance_id in banned_instances(user.id):
        return False

    return True


def can_create_post_reply(user, content: Community) -> bool:
    """Whether `user` may comment in the community `content`, or vote in its polls. Asked for every comment and poll
    vote, from the site, the APIs, other servers and backfill, before anything is stored. Unlike can_create_post it has
    no limit for new accounts and ignores `restricted_to_mods`."""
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

    if content.banned or content.is_gone():  # a Group deleted on its home server is read-only
        return False

    if content.is_moderator(user) or user_access('administer all communities', user.id, on=content):
        return True

    if content.local_only and not user.is_local():
        return False

    # Members only, as in can_create_post: an outsider can still name a post here, by its address
    if content.private and not owns_podcast_twin(user, content) and \
            content.id not in community_membership_private(user.id):
        return False

    if content.id in communities_banned_from(user.id):
        return False

    if content.instance_id in banned_instances(user.id):
        return False

    return True


def upload_access_allows(setting: str, user: User | None = None) -> bool:
    """Whether an upload switch, the setting named `setting`, lets `user` (default: current_user) upload. Its values are
    'no', 'user 1', 'admins' and 'users'."""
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
    # A peer chooses `body`, and null is allowed.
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
    # A peer chooses `body`, as in reply_is_just_link_to_gif_reaction.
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
    """Reduce an ActivityPub URL, or a bare domain, to a canonical lower-case hostname with no port; '' for a URL
    urlparse refuses or that has no host. A bare domain keeps its surrounding whitespace: callers strip it."""
    inbox = inbox.lower()
    if 'https://' in inbox or 'http://' in inbox:
        try:
            # 'https:///x' parses, with a hostname of None
            inbox = urlparse(inbox).hostname or ''
        except ValueError:
            # A peer chooses its inbox URL. '' and not None: the callers use the result as a string.
            return ''
    # 'evil.com.' and 'evil.com' are one host to DNS, and [0:0::1] and [::1] one address: without one spelling a banned
    # instance could evade its ban.
    return canonical_host(inbox.rstrip('.'))


def awaken_dormant_instance(instance):
    """Call before sending to an instance, which may be dormant: starts its wait (failures ** 4 seconds) if none is set,
    or wakes it once the wait is over, so that this send is tried. Marks it gone forever when that wait ends more than
    five days ahead.

    `start_trying_again` is the time the wait ends and means nothing once awake, so waking clears it: a stale value
    would wake the next dormancy at once and make maintenance mark the instance gone forever."""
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


def _filters_in_force(user_id: int, place) -> dict:
    """The person's filters for `place` (one of Filter's place columns) that have not ended: each title to its keywords
    in lower case, with those of every filter that hides completely under '-1', which the templates leave out of the
    page. A keyword held both ways matches anywhere."""
    result = defaultdict(set)
    for row in Filter.query.filter(Filter.user_id == user_id, place == True,
                                   or_(Filter.expire_after > date.today(), Filter.expire_after == None)):
        found = result[row.title if row.hide_type == 0 else '-1']
        keywords = [keyword.lower() for keyword in row.keyword_list()]
        anywhere = {keyword for keyword in keywords if isinstance(keyword, AnywhereKeyword)}
        found.update(keywords)
        found.difference_update(anywhere)
        found.update(anywhere)
    return result


@cache.memoize(timeout=300)
def user_filters_home(user_id):
    """The person's filters for their home feed, as _filters_in_force gives them. Forget it when a filter changes."""
    return _filters_in_force(user_id, Filter.filter_home)


@cache.memoize(timeout=300)
def user_filters_posts(user_id):
    """The person's filters for posts in communities, as _filters_in_force gives them. Forget it when one changes."""
    return _filters_in_force(user_id, Filter.filter_posts)


@cache.memoize(timeout=300)
def user_filters_replies(user_id):
    """The person's filters for comments, as _filters_in_force gives them. Forget it when one changes."""
    return _filters_in_force(user_id, Filter.filter_replies)


def reply_filter_keyword(post_reply) -> str | None:
    """The keyword of the viewer's reply filters that `post_reply` matches, or None.

    post/_post_reply_teaser.html renders a match as a collapsed 'Filtered: <keyword>' stub, even for a 'hide completely'
    filter; admin and moderation views pass no_content_filter."""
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
    """The instance ids of the server views (/c/microblogs@<host>) a user joined. Deleted from the cache on join and
    leave."""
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
    # only real moderator rows: community.user_id without one is not added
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
    # Only the unread ones: each id returned takes one off an admin's count.
    unread_notification_users = db.session.scalars(
        update(Notification)
            .where(Notification.notif_type == NOTIF_REGISTRATION, Notification.author_id == user.id,
                   Notification.read == False)  # noqa: E712
            .values({Notification.read: True})
            .returning(Notification.user_id)
    ).all()
    decrement_unread_counts(unread_notification_users)

    grant_to_new_account(user)  # complimentary membership, for one that holds no subscription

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

    # A topic whose parent row is gone is shown at the top: parent_id is a plain Integer, so it can dangle.
    return [topic for topic in topics_dict.values()
            if topic['topic'].parent_id is None or topic['topic'].parent_id not in topics_dict]


# feeds, in a tree
def feed_readable_by(feed: Feed, user_id) -> bool:
    """Whether the account `user_id` (None for an anonymous reader) may see what is inside `feed`: the one rule for
    every caller that takes a feed id from the request. `user_id` is passed in because an API caller has no
    current_user."""
    if feed is None:
        return False
    if hidden_here(feed, bool(user_id)):  # an onion feed is unreadable off the onion, as one nobody holds
        return False
    return feed_open_to(feed, user_id)


def feed_open_to(feed: Feed, user_id) -> bool:
    """`feed_readable_by` without the storefront's part: whether `feed` is public, or `user_id` owns it or is a member
    (`subscribed()` is negative, so truthy, for a pending or banned one). For a reader with no storefront, such as a
    task."""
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
    """`user_id`'s feeds as a tree; with `domain`, only the ones on that domain. Never one this storefront hides
    (`hidden_here`). The reader is the owner, so only the storefront's part of the rule is asked."""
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
    """The public feeds as a tree; with `domain`, its feeds and the remote ones. Without the feeds this storefront hides
    from its reader (`signed_in` as in `hidden_here`). With `signed_in=False` that is `federating_feed_clause`, the list
    other servers may read."""
    feeds = Feed.query.filter(Feed.public == True).filter(not_(hidden_here_clause(Feed, signed_in)),
                                                          not_(switched_off_clause(Feed)))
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


# The extensions a remote thumbnail may be written under: those we accept from our own users
# (app/community/util.py:allowed_extensions) except '.heif', plus '.bmp' and '.tiff'. Anything else becomes '.img'.
allowed_thumbnail_extensions = ('.gif', '.jpg', '.jpeg', '.png', '.webp', '.heic',
                                '.mpo', '.avif', '.svg', '.bmp', '.tiff')


class OverRemoteThumbnailCap(ValueError):
    """A peer's image is too large to make a thumbnail of: an expected refusal, which a caller can tell from a fault. Raised
    by refuse_over_remote_thumbnail_cap. A ValueError, so code that catches those still does."""


def refuse_over_remote_thumbnail_cap(img: Image.Image) -> None:
    """Raise OverRemoteThumbnailCap for an image a peer served that is larger than REMOTE_THUMBNAIL_PIXEL_CAP, counting its width x
    height once per frame. Call it before anything decodes: it needs only the headers."""
    pixels = img.width * img.height * getattr(img, 'n_frames', 1)
    if pixels > REMOTE_THUMBNAIL_PIXEL_CAP:
        raise OverRemoteThumbnailCap(f'{pixels} pixels is over the remote thumbnail cap of {REMOTE_THUMBNAIL_PIXEL_CAP}')


def url_to_thumbnail_file(filename) -> File:
    if is_invalid_get_request_uri(filename):
        return None
    try:
        timeout = 15 if 'washingtonpost.com' in filename else 5  # Washington Post is really slow for some reason
        response = _capped_get(filename, timeout=timeout, max_bytes=MEDIA_MAX_BYTES, max_seconds=MEDIA_MAX_SECONDS)
    except:
        return None

    if response.status_code == 200:
        # A media type is case-insensitive (RFC 9110 section 8.3.1), and both tests that follow must see
        # 'image/SVG+XML'.
        content_type = response.headers.get('content-type')
        if content_type:
            content_type = content_type.lower()
        if content_type and content_type.startswith('image'):
            # sanitize_svg_bytes raises ValueError on input it will not sanitize; such a thumbnail is dropped like one
            # that could not be fetched, as edit_post does not catch the error.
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
                    # The peer chooses the content type, and the file is written where this instance serves it:
                    # 'image/html' must not become '.html', which is stored XSS. Pillow reads the content, so '.img'
                    # still works.
                    subtype = content_type.split('/')[-1].strip().lower()
                    file_extension = '.jpg' if subtype == 'jpeg' else '.' + subtype
                    if file_extension not in allowed_thumbnail_extensions:
                        file_extension = '.img'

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
            # The resize may move temp_file_path to a new extension, leaving this file named by no column.
            original_file_path = temp_file_path

            with open(temp_file_path, 'wb') as f:
                f.write(response_content)
            response.close()

            if file_extension != ".svg":
                # Use environment variables to determine URL thumbnail

                medium_image_format = current_app.config['MEDIA_IMAGE_MEDIUM_FORMAT']
                medium_image_quality = current_app.config['MEDIA_IMAGE_MEDIUM_QUALITY']

                final_ext = file_extension.lower()

                # A thumbnail that cannot be processed, or is over REMOTE_THUMBNAIL_PIXEL_CAP, is dropped and its
                # download deleted: the peer chose those bytes, and this instance would serve them.
                try:
                    with Image.open(temp_file_path) as img:
                        refuse_over_remote_thumbnail_cap(img)
                        img = upright(img)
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

                # Drop the peer's original bytes, unless that file is itself the thumbnail.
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
                        thumbnail_written_by_us=True,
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
    """The theme a page is shown in: a theme being previewed, else the user's own, else `domain_default_theme`. A custom
    theme (`custom:<id>`) counts only on the domain that owns it; a user's pick of one is passed over elsewhere and kept
    for its own domain."""
    domain = current_storefront()
    previewed = theme_preview(domain)
    if previewed is not None:
        return previewed
    if current_user.is_authenticated and current_user.theme and \
            (custom_theme_id(current_user.theme) is None or theme_counts(current_user.theme, domain)):
        return current_user.theme
    return domain_default_theme(domain)


def domain_default_theme(domain) -> str:
    """The theme `domain`'s pages default to: its own default theme, else the default domain's, the first that counts
    there (one no longer shipped does not); else piefed, which has no theme directory."""
    themes = (domain_config.effective(each)['default_theme'] or '' for each in (domain, default_domain()))
    return next((theme for theme in themes if theme_counts(theme, domain)), 'piefed')


def theme_preview(domain) -> str | None:
    """The theme the logged-in theme holder is previewing on `domain`, or None. A preview of a theme that no longer
    counts here, or by someone who no longer manages the domain's themes, is ended."""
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
    """The scripts.js a page loads: the custom theme in effect's own, else its base theme's, else None. Never both."""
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
    """What a theme picker for something on domain `domain_id` offers: `theme_list()`, then that domain's custom themes.
    A retired one only when it is `current`, the saved value, so a form saved unchanged keeps it."""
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
        return url
    try:
        parsed_url = urlparse(url)
    except ValueError:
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
        return url, url
    try:
        parsed_url = urlparse(url)
    except ValueError:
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
                        # Not JSON (JSONDecodeError or UnicodeDecodeError, both ValueErrors), or JSON that is not an
                        # object.
                        response.close()
            except httpx.HTTPError:
                # every transport failure: get_request normalises them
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
    """Whether an actor name contains a word the admin has blocked. A blank line in the setting is skipped: '' is in
    every name."""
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
            # a blank line would match every bio
            if not blocked_word:
                continue
            if user.about_html and blocked_word in user.about_html.lower():
                return True
    return False


MODERATION_NOTICE_ACTIONS = frozenset({'delete_post', 'restore_post', 'lock_post', 'unlock_post', 'edit_post_labels',
                                       'delete_post_reply', 'restore_post_reply', 'lock_post_reply',
                                       'unlock_post_reply'})


def _publishes_modlog(site_domain_id: int | None) -> bool:
    """Whether a modlog entry about domain `site_domain_id` may be public: that domain's own `public_modlog`, and the
    default domain's for one about no domain of ours. Never the setting of the domain the moderator happens to be on,
    since a public entry is read on every domain."""
    domain = default_domain() if site_domain_id is None else domain_by_id(site_domain_id)
    return bool(domain_config.effective(domain)['public_modlog'])


def add_to_modlog(action: str, actor: User, target_user: User = None, reason: str = '',
                  community: Community = None, post: Post = None, reply: PostReply = None,
                  link: str = '', link_text: str = '', site_domain_id: int | None = None, public: bool = True,
                  remove_data: bool | None = None):
    """Add an entry to the moderation log, commit, and tell a local author when the action is one they are told of
    (MODERATION_NOTICE_ACTIONS). `site_domain_id` is the domain a scoped grant acted under. `public` False keeps the
    entry out of a public modlog whatever the setting (a private community's theme). Raises on an unknown action."""
    if action not in ModLog.action_map.keys():
        raise Exception('Invalid action: ' + action)
    if actor.is_instance_admin() or user_access('view modlog', actor.id, on=community or target_user):
        action_type = 'admin'
    else:
        action_type = 'mod'
    community_id = community.id if community else None
    target_user_id = target_user.id if target_user else None
    if site_domain_id is None and (community or target_user):  # the domain the action was about
        site_domain_id = permissions.home_domain_id(community or target_user)
    # The modlog can be public, so content only some viewers may see is not named by its title or body.
    if any(obj is not None and (obj.visibility or 'public') not in OPEN_VISIBILITIES
           for obj in (post, reply, reply.post if reply else None)):
        link_text = 'followers-only content'  # the target user is kept; readers who are not admins never see it
    post_id = post.id if post else None
    reply_id = reply.id if reply else None
    reason = shorten_string(reason, 512)
    public = public and _publishes_modlog(site_domain_id) and action not in ModLog.admin_only_actions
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
    """Tell a local author that a moderator or admin acted on their content, without saying who. A remote author is told
    by their own server, from the activity sent there."""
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
    """A change to someone else's labels goes in the modlog and tells a local author. The reason says what changed, and
    stays in English as the modlog's other records do."""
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
    app.oauth_server.protect.require_oauth). Passed to the shared functions as their `auth`, in place of a bearer JWT;
    only server code makes one, after its own check."""
    __slots__ = ('user',)

    def __init__(self, user: User):
        self.user = user


class ApiAuthError(Exception):
    """A bearer token is missing, malformed, revoked, expired or no longer usable (account unverified, banned, deleted
    or awaiting approval). The API error handler maps this to HTTP 401 so apps know to sign in again."""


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
        # InvalidTokenError covers every way a token can be bad, expiry included; InvalidKeyError stays outside it, as
        # it means this server's SECRET_KEY is unusable. The reason is only logged: telling the caller would help an
        # attacker.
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
        if user.access_has_lapsed():  # renewing is the web page's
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
@acting_as_primary()  # instance-level: the primary domain's, whoever queued it
def download_defeds_worker(defederation_subscription_id: int, domain: str, replace: bool = False):
    session = get_task_session()  # noqa: F811
    try:
        # Every host in canonical_host's spelling, the one instance_banned compares: a list's '[0:0::1]' is '::1'.
        allowed_instances = {canonical_host(instance.domain) for instance in session.query(AllowedInstances).all()}
        defederation_list = retrieve_defederation_list(domain)
        if defederation_list is None:
            # Not fetched is not empty: the subscription's existing bans stay.
            current_app.logger.warning(f'Could not download the defederation list from {domain}')
            return
        # The periodic sync replaces the subscription's bans, in the transaction that adds the new ones.
        if replace:
            session.query(BannedInstances).filter(
                BannedInstances.subscription_id == defederation_subscription_id).delete()
        # BannedInstances.domain is not unique, and a list can name a domain twice.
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
        # Another instance's answer: check its shape before reading it.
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
    """Return a remote instance's software name, lowercased, from its nodeinfo 2.0/2.1, or from NodeInfo2
    (/.well-known/x-nodeinfo2) when it advertises neither: Castopod 1.13.5 serves only that.

    Raises when neither names the software. `timeout`, in seconds, caps the whole read (every request together, no
    retry); None keeps get_request's own timeouts."""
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
    """Whether a nodeinfo 2.x `href` is https on remote_url's own host: a host may not make this server fetch a URL on
    another host."""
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
    """Where to send the user next: the first of `?next=`, the posted `referrer` field and the Referer header that is
    safe to redirect to (is_safe_redirect_target; all three are user-controlled), else `default`, else the home page."""
    for candidate in (request.args.get('next'), request.form.get('referrer'), request.referrer):
        if candidate and is_safe_redirect_target(candidate):
            return candidate
    if default:
        return default
    return url_for('main.index')


NOISE = bytes(value % 4 + 126 for value in range(256))   # what the library's create_noise makes: 126 to 129


def captcha_noise(length: int, level: int = 4) -> bytearray:
    """The audio captcha's background noise, from one read of the system's random bytes: the library's own makes a
    system call per sample, which takes minutes beside a few busy threads."""
    return bytearray(os.urandom(length).translate(NOISE))


captcha_audio.create_noise = captcha_noise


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
    # GETDEL is atomic, so two concurrent callers cannot both use one captcha.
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


def get_deduped_post_ids(result_id: str, community_ids: List[int], sort: str, hashtag: str = '', include_following=False, community_sql: str = None, newer_than=None,
                         show_local_only: bool | None = None, public_only: bool = False, include_galleries=False,
                         include_microblogs=False) -> List[int]:
    """The ids of a feed's posts, in order, for the current reader; cached per reader under `result_id`.

    `public_only` (the RSS views): only publicly listable content, whoever reads it, since a feed's ?token= is a bearer
    secret. `include_galleries` (the Media tab) adds GALLERY_SQL's image posts; `include_microblogs` (the sidebar's live
    feed box) adds MICROBLOG_SQL's microblogs."""
    joined_servers = include_following and current_user.is_authenticated and joined_server_views(current_user.id)
    followed_tags = include_following and current_user.is_authenticated and current_user.home_followed_tags
    if not community_sql and (community_ids is None or len(community_ids) == 0):
        if not joined_servers and not followed_tags:
            return []
        community_ids = [0]     # no community matches id 0: the joined server views and followed tags are the sources
    # result_id is the client's, and the cached ids are filtered for one viewer on one domain and not checked again: so
    # the key holds both, and the same key governs the read here and the write at the end.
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

    # The inner parentheses keep caller-supplied community_sql from binding looser than the AND
    sources = [f'(({community_disjunct}) AND {listable_sql("p")})']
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

    # Private communities are invite-only access control (Community.private), so the restriction applies to every viewer
    # and membership only widens it: an empty list means no exceptions, not no filter. `public_only` is never widened,
    # as people paste a feed's ?token= into third-party readers.
    if not public_only and current_user.is_authenticated and \
            (private_community_ids := community_membership_private(current_user.id)):
        post_id_where.append('(c.private is false OR c.id IN :private_community_ids) ')
        params['private_community_ids'] = tuple(private_community_ids)
    else:
        post_id_where.append('c.private is false ')

    # Local-only posts are for logged-in readers only, and only on their own domain; an RSS view passes its token's
    # answer instead. Never empty: a post hidden from the whole site is hidden everywhere
    post_id_where.append(f"NOT {unlisted_sql('p', Post, show_local_only)} ")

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
            if hidden_here(post) or switched_off(post):  # for logged-in readers only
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
            # Hidden here: another domain's local-only post
            if hidden_here(post) or switched_off(post):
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

    # On the dates, not the datetimes: target_date is midnight, so a start_date with a time of day would lose a day.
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
        # The endpoint's answer is checked for shape: a hash we cannot obtain is no hash, not an exception.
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
                if not isinstance(quality, (int, float)):
                    return None
                if quality >= 70:
                    pdq_hash = result.get('pdq_hash_binary', '')
                    # Stripped, as hash_matches_blocked_image compares it exactly.
                    return pdq_hash.strip() if isinstance(pdq_hash, str) else None
            elif response.status_code == 429 and retries_left > 0:
                sleep(random.uniform(1, 3))
                return fetch_hash(retries_left - 1)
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

    # Only 0s and 1s, which makes the SQL built from the string below safe. `fullmatch`, not `match`: `$` also matches
    # before a trailing newline, which Postgres refuses.
    if not BINARY_RE.fullmatch(hash):
        current_app.logger.warning(f"Invalid binary hash: {hash}")
        return False

    sql = f"""SELECT id FROM blocked_image WHERE length(replace((hash # B'{hash}')::text, '0', '')) < 15;"""
    blocked_images = db.session.execute(text(sql)).scalars().first()
    return blocked_images is not None


def posts_with_blocked_images() -> List[int]:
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
    """The accounts told of something `permission` deals with: the admins, its instance-wide holders and its holders on
    `on`'s domain (app.permissions.recipient_ids)."""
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
    """The communities whose reports and content this user deals with: None (every one) for an instance-wide holder of
    `permission`; otherwise those they moderate and, under a grant on some domains, those homed there."""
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
    """The reported posts behind the sidebar's report count."""
    return _reported('post', user_id)


def reported_post_replies(user_id: int | None) -> List[int]:
    """The reply twin of `reported_posts`."""
    return _reported('post_reply', user_id)


def post_destination_sections():
    """The main menu's communities (communities_menu.html), as _community_picker.html's sections: favorites,
    moderating and joined. Every one is also in possible_communities(), which main.add_post checks a pick against."""
    user_id = current_user.get_id()
    favorites = Community.query.filter(Community.id.in_(favorite_communities(user_id))).order_by(Community.title).all()
    favorites, moderating, joined = plain_names.plain_communities(  # none hidden here; one per name if plain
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
    joined = shown_here(joined_communities(current_user.get_id()))  # none hidden here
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
    # Private communities are invite-only, so they are not disclosed to anyone who is not a member: one unconditional
    # filter, widened by membership. The form field is client-supplied; can_create_post is the authorisation check.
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
    """Tells `user_id`'s open pages that their unread count changed. Not the count itself: it depends on the storefront
    the page is on, so the page asks for its own (/notifications/unread_count)."""
    publish_sse_event(f"notifications:{user_id}", json.dumps({'notifs_changed': True}))


@event.listens_for(User.unread_notifications, 'set')
def on_unread_notifications_set(target, value, oldvalue, initiator):
    """Publish the change once its transaction commits, so the page's fetch of the count reads the new one.
    An account in no session is announced at once."""
    if value != oldvalue and current_app.config['NOTIF_SERVER']:
        session = object_session(target)
        if session is None:
            _publish_notifs_changed(target.id)
        else:
            session.info.setdefault(_NOTIFS_CHANGED, {})[id(target)] = target


@event.listens_for(Session, 'after_commit')
def publish_changed_notification_counts(session):
    """One event per account whose count the committed transaction changed. Nothing on a savepoint's release: the events
    wait for the outermost commit. An account never written has no row to announce."""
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
    """A rolled-back change is never announced. A savepoint's rollback leaves the outer transaction's events alone."""
    if previous_transaction.parent is None:
        session.info.pop(_NOTIFS_CHANGED, None)


def publish_sse_event(key, value):
    r = get_redis_connection()
    r.publish(key, value)


def apply_feed_url_rules(self):
    # a feed's address pasted from the url bar starts with /f/, which is not part of its name
    if self.url.data.strip().lower().startswith('/f/'):
        self.url.data = self.url.data.strip()[3:]
    if '-' in self.url.data.strip():
        self.url.errors.append(_l('- cannot be in Url. Use _ instead?'))
        return False

    # an admin editing someone else's feed sets owner_user_name; a private feed's suffix is its owner's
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
        # Escaped: a user name already in the database may hold a regex metacharacter, and 'a.b' would match '/aXb',
        # another user's namespace.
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
        # Sorted: a set's order differs between processes, so each worker would pick a different column.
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


# The complement of the XML 1.0 (Fifth Edition) section 2.2 Char production, so one search finds any character XML
# cannot represent, lone surrogates included.
_XML_CHAR_RANGES = (
    (0x9, 0x9), (0xA, 0xA), (0xD, 0xD),
    (0x20, 0xD7FF), (0xE000, 0xFFFD), (0x10000, 0x10FFFF),
)
_XML_FORBIDDEN_CHAR_RE = re.compile(
    '[^' + ''.join(f'{chr(lo)}-{chr(hi)}' for lo, hi in _XML_CHAR_RANGES) + ']'
)


def is_valid_xml_utf8(pystring):
    """Whether a str or bytes holds only characters XML 1.0 (5th ed., section 2.2 Char) allows.

    bytes must decode as strict UTF-8, which refuses overlong forms (RFC 3629 section 10). A str is checked as it is, so
    a lone surrogate makes it invalid."""
    if isinstance(pystring, bytes):
        try:
            pystring = pystring.decode('utf-8')
        except UnicodeDecodeError:
            return False

    return _XML_FORBIDDEN_CHAR_RE.search(pystring) is None


def user_in_restricted_country(user: User) -> bool:
    restricted_countries = get_setting('nsfw_country_restriction', '').split('\n')
    return user.ip_address_country and user.ip_address_country in [country_code.strip() for country_code in restricted_countries]


@cache.memoize(timeout=80600)
def libretranslate_string(text: str, source: str, target: str):
    try:
        lt = LibreTranslateAPI(current_app.config['TRANSLATE_ENDPOINT'], api_key=current_app.config['TRANSLATE_KEY'])
        return lt.translate(text, source=source, target=target)
    except httpx.HTTPStatusError as e:
        # LibreTranslate refusing a request (e.g. a language pair it has no model for) is its answer: one line, no
        # traceback.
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
    """img.save(fp, **kwargs) with no EXIF and no XMP in what is written: they can hold the uploader's GPS position.
    Every re-encode of an upload or of a peer's image saves through this.

    Pillow keeps both in img.info through every transform, and the AVIF and HEIF writers copy them from there. They are
    dropped from img itself, not overridden per save, because the writers disagree on what an empty override means."""
    for key in IMAGE_METADATA_KEYS:
        img.info.pop(key, None)
    img.getexif().clear()
    img.save(fp, **kwargs)


def upright(img: Image.Image) -> Image.Image:
    """`img` turned as its EXIF says, for every upload and peer's image that is re-encoded: in place of
    ImageOps.exif_transpose, which raises on EXIF it cannot read or write back, though the picture is good. That EXIF is
    dropped, all but a readable orientation; without one the picture is taken to be upright. Pixels that cannot be
    decoded still raise."""
    img.load()
    try:
        return ImageOps.exif_transpose(img)
    except Exception:
        try:
            orientation = img.getexif().get(ExifTags.Base.Orientation)
        except Exception:
            orientation = None
        for key in (*IMAGE_METADATA_KEYS, 'Raw profile type exif'):
            img.info.pop(key, None)
        if orientation in range(2, 9):
            readable = Image.Exif()
            readable[ExifTags.Base.Orientation] = orientation
            img.info['exif'] = readable.tobytes()
        return ImageOps.exif_transpose(img)


def to_srgb(im: Image.Image, assume="sRGB"):
    """ Convert a jpeg to sRGB, from other color profiles like CMYK. Test with testing_data/sample-wonky.profile.jpg.
     See https://civitai.com/articles/18193 for background and the source of this code. """
    srgb_cms = ImageCms.createProfile("sRGB")
    srgb_wrap = ImageCms.ImageCmsProfile(srgb_cms)

    # 1) source profile
    # An uploaded or federated image's ICC bytes may be corrupt: ImageCms raises OSError or its own PyCMSError, and the
    # image is then converted as if it had no profile.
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
        # a matched Post rewrites to its local url, like the post, reply and community rules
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

# A CSS colour as '#' and three or six hex digits: the one rule for a flair colour, from an API client or a peer,
# because it ends up inside a style attribute.
HEX_COLOR_CODE = re.compile(r'#([a-fA-F0-9]{6}|[a-fA-F0-9]{3})')


def is_hex_color(value) -> bool:
    """Whether `value` is a string that is a #hex colour in full. fullmatch, as `$` also matches before a final
    newline."""
    return isinstance(value, str) and HEX_COLOR_CODE.fullmatch(value) is not None


def expand_hex_color(text: str) -> str:
    """Expand CSS three-digit shorthand, keeping the case: '#abc' -> '#aabbcc'. Anything else is returned unchanged: the
    value is an API client's."""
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
    # A JPEG (which save_icon_file sends here under a .gif name) has no n_frames: it is one frame.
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
        # no request can be served without a Site row, so make the default one rather than fail every page
        current_app.logger.warning('No Site row found; creating Site(id=1) with defaults')
        private_key, public_key = RsaKeys.generate_keypair()
        site = Site(id=1, private_key=private_key, public_key=public_key)
        db.session.add(site)
        db.session.commit()
    elif not site.public_key:
        # A row with no public key would leave the instance actor without one. A private key it has signed with is kept,
        # and its public half derived.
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

        # furl keeps an IPv6 literal's brackets, which ip_address and getaddrinfo refuse.
        host = f.host
        if host.startswith('[') and host.endswith(']'):
            host = host[1:-1]

        # check if host is an IP literal
        try:
            ip = ipaddress.ip_address(host)
            ips = [ip]
        except ValueError:
            # httpx percent-encodes a space, '|' or brace that furl keeps in a host, so the name resolved here would not
            # be the name fetched. No hostname holds them.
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

        # is_refused_address covers more than `not is_global`, which lets IPv4-compatible, NAT64 and multicast addresses
        # through. The request resolves the name again, so app/pinned_http.py applies the same test to the connection
        # itself, against DNS rebinding.
        if any(is_refused_address(ip) for ip in ips):
            return True

        return False

    except Exception:
        return True


def sanitize_svg_bytes(svg_bytes: bytes) -> bytes:
    """Sanitize an SVG, or raise ValueError if it cannot be sanitized: it is over MAX_SVG_SIZE, declares entities, or
    filter_svg refuses it.

    The entity refusal is needed: filter_svg never dereferences an external entity, but it lets a small input expand to
    256 MiB. Never rewrite the bytes before filter_svg sees them."""
    if len(svg_bytes) > MAX_SVG_SIZE:
        raise ValueError(f"SVG file too large: {len(svg_bytes)} bytes (max {MAX_SVG_SIZE})")

    refuse_svg_entity_declarations(svg_bytes)

    # Allow common image MIME types in data URLs
    keep_data_url_mime_types = {
        "image": ["jpeg", "png", "gif", "webp", "avif"],
    }

    return filter_svg(svg_bytes, keep_data_url_mime_types)


def sanitize_svg(filepath: str) -> bool:
    """
    Sanitize an SVG file using py-svg-hush to remove potentially dangerous elements.
    Returns True if sanitization was successful, False otherwise.

    On failure the file is destroyed first, so a caller that ignores the False cannot publish the attacker's bytes.
    Callers must still check it, to tell the user the upload was refused.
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
            # url_host, not furl(...).host, which raises ValueError on a host it refuses: the visitor writes the
            # User-Agent.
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
    """The roles that may reach a page, Admin first, for its footer. None: a page only Admin may reach. Member sites'
    roles are left out: their names would tell one site's owner of the others."""
    admin = Role.admin()
    if permission is None:
        return admin.name if admin else ''
    roles = Role.query.join(RolePermission, Role.id == RolePermission.role_id).\
        filter(RolePermission.permission == permission, Role.id.not_in(site_role_ids())).\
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
    """Raised by app/shared/tasks/ when a task is given arguments it cannot act on."""


def build_gallery_thumbnail(files: list[str], post, return_file_id=True):
    """A composite thumbnail of `files`, stored on `post`'s domain (federation_base) as its other images are. A picture
    that is missing or damaged is left out; with none left there is no thumbnail, and the answer is None."""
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

                        try:
                            image = Image.open(io.BytesIO(source_image))
                            pil_images.append(upright(image))
                        except Exception as e:
                            current_app.logger.info(f'Leaving {file} out of a gallery thumbnail: {e}')
        else:
            try:
                image = Image.open(file)
                image.load()
                pil_images.append(image)
            except Exception as e:
                current_app.logger.info(f'Leaving {file} out of a gallery thumbnail: {e}')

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
            # Not set(obj_type): a peer's list may hold a dict or a list, which are unhashable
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
