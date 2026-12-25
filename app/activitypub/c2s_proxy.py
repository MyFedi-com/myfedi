"""C2S stage 26 (spec docs/superpowers/specs/2026-12-25-c2s-links-design.md): the owner's `proxyUrl` (L1-L4, L7),
which opens what an address names, held here or fetched from its own server, as this server shows it to the owner."""
from __future__ import annotations

from urllib.parse import urlsplit

from flask import current_app, g, jsonify, request
from flask_limiter import RateLimitExceeded

from app.activitypub import actor_lookup as activitypub_actor
from app.activitypub import c2s
from app.activitypub.util import find_liked_object, find_actor_or_create, resolve_remote_post_from_search
from app.errors.handlers import _retry_after
from app.extensions import limiter
from app.federation_urls import local_object_for_url
from app.local_only import hidden_here
from app.mastodon.readable import readable
from app.models import Community, Post, PostReply, User
from app.oauth_server.protect import insufficient_scope
from app.oauth_scopes import covers
from app.storefront import is_hosted_uri

SCOPE = 'read:statuses'
MAX_ADDRESS = 2048
LIMIT = '30/minute'   # the Owner, 2026-12-25 (§4.4)


def _refusal(error: str, status: int, **headers):
    response = jsonify({'error': error})
    response.headers.update(headers)
    return response, status


def address_refused(value: str) -> bool:
    """Whether `value` is not an address L2 takes: `https`, a host, no credentials, port 443 if any, no fragment, at
    most MAX_ADDRESS characters (L3, L4)."""
    if len(value) > MAX_ADDRESS:
        return True
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return True
    return (parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.password is not None
            or port not in (None, 443) or bool(parts.fragment) or '#' in value)


def proxy_refused(owner: User):
    """None when this POST is the owner's (require_oauth has checked the token) with `read:statuses`, else L4's
    refusal."""
    if owner.id != g.oauth_user.id:
        return _refusal('This is not your proxyUrl', 403)
    if not covers(g.oauth_token.scope, SCOPE):
        return insufficient_scope(SCOPE)
    return None


def requested_address() -> str | None:
    """The one `id` of a form body (L2), or None."""
    if request.mimetype != 'application/x-www-form-urlencoded':
        return None
    ids = request.form.getlist('id')
    if len(ids) != 1 or address_refused(ids[0]):
        return None
    return ids[0]


def limited(owner: User):
    """L4's 429 when the owner has made LIMIT's requests this minute, else None (the request counted)."""
    try:
        with limiter.limit(LIMIT, key_func=lambda: f'c2s-proxy:{owner.id}'):
            return None
    except RateLimitExceeded as error:
        seconds = _retry_after(error)
        return _refusal('Too many requests', 429, **({'Retry-After': str(seconds)} if seconds else {}))


def _shown(row, owner: User):
    """`row` when the owner's reads would show it to them (L3), else None."""
    if isinstance(row, (Post, PostReply)):
        return row if readable(row, owner.id) else None
    if isinstance(row, User):
        return None if row.deleted or row.banned or hidden_here(row, True) else row
    if isinstance(row, Community):
        return c2s.visible_communities(owner).filter(Community.id == row.id).first()
    return None   # a feed, or nothing


def _held(url: str):
    """What this server holds under `url` (L2): a post or comment by its id, else a person or community; False for
    a person or community it holds as banned or deleted, which is never fetched again."""
    return find_liked_object(url) or activitypub_actor.find_actor_by_url(url)


def _fetched(url: str):
    """What `url` names on its own server (L2), fetched once as a post or comment, else as an actor: one attempt each,
    no sleep, through the guarded fetch."""
    post = resolve_remote_post_from_search(url)
    if post is not None:
        return find_liked_object(url) or post   # a comment's own row, now held, rather than its post
    return find_actor_or_create(url)


def resolved(owner: User, url: str):
    """The post, comment, person or community `url` names, as the owner may see it (L2, L3), or None. One of this
    server's own addresses is read from the database and never fetched."""
    if is_hosted_uri(url):
        found = local_object_for_url(url)
    elif not activitypub_actor.validate_remote_actor(url):   # a banned server, or one not allowed: nothing, unfetched
        found = None
    else:
        found = _held(url)
        if found is None:
            found = _fetched(url)
    shown = _shown(found, owner)
    current_app.logger.info('c2s proxy: account %s %s', owner.id, type(shown).__name__ if shown else 'not found')   # L7
    return shown
