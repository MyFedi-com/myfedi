"""Inbound quote posts: the local row a post or comment quotes, and whether the viewer sees it as a card or as a plain
link.

Lookups are cached per request in `g.quote_targets`. `prime_quotes`, a before_render_template receiver, fills the cache
for every quoting row in a template's context with one query per table, so a feed of quoting posts does not look each
one up. What `_shows_card` needs of the viewer and of the site's bans is cached per request too (`g.quote_viewer`,
`g.quote_banned_instances`), so a page of cards does not repeat those lookups per card.
"""
import re
from collections import defaultdict

from flask import g, has_request_context
from flask_login import current_user
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.constants import POST_STATUS_PUBLISHED
from app.federation_urls import federating_domain_of_url, object_base
from app.models import BannedInstances, Instance, Post, PostReply, QuoteAuthorization
from app.storefront import domain_base_url
from app.utils import blocked_communities, blocked_or_banned_instances, blocked_users, communities_banned_from, \
    community_membership_private, \
    shorten_string, user_in_restricted_country
from app.visibility import can_view, is_open

_LOCAL_PATH = re.compile(r'/(post|comment)/(\d+)')


def resolve_quotes(ids: set[str]) -> dict:
    """Quoted id -> local Post or PostReply, for those of `ids` this instance has (by ap_id, or a /post/<id> or
    /comment/<id> URL of the federating domain that owns the row).
    """
    if not ids:
        return {}
    found = {p.ap_id: p for p in db.session.query(Post).filter(Post.ap_id.in_(ids))}
    rest = ids - found.keys()
    if rest:
        found.update({r.ap_id: r for r in db.session.query(PostReply).options(selectinload(PostReply.post))
                      .filter(PostReply.ap_id.in_(rest))})
    for quoted_id in ids - found.keys():
        domain = federating_domain_of_url(quoted_id)
        prefix = domain_base_url(domain) if domain is not None else None
        match = _LOCAL_PATH.fullmatch(quoted_id[len(prefix):]) if prefix and quoted_id.startswith(prefix) else None
        if match:
            row = db.session.get(Post if match.group(1) == 'post' else PostReply, int(match.group(2)))
            if row is not None and object_base(row) == prefix:   # not another of our domains' row
                found[quoted_id] = row
    return found


def _cache() -> dict:
    """This request's {quoted id: row or None}. Celery workers and CLI loops keep one app context for life, so only a
    request gets a cache (g dies with it).
    """
    if not has_request_context():
        return {}
    if 'quote_targets' not in g:
        g.quote_targets = {}
    return g.quote_targets


def _per_request(name: str, key, compute):
    """compute(), kept in g[name][key] for the rest of the request; outside a request it is computed every time."""
    if not has_request_context():
        return compute()
    if name not in g:
        setattr(g, name, {})
    store = getattr(g, name)
    if key not in store:
        store[key] = compute()
    return store[key]


def _viewer(uid: int) -> dict:
    """The viewer's blocks and bans, as sets."""
    return _per_request('quote_viewer', uid, lambda: {
        'blocked_communities': set(blocked_communities(uid)), 'banned_from': set(communities_banned_from(uid)),
        'blocked_users': set(blocked_users(uid)), 'blocked_instances': set(blocked_or_banned_instances(uid))})


def _site_banned_instances() -> set:
    """Ids of the instances whose domain the site has banned, in one query."""
    return _per_request('quote_banned_instances', None, lambda: set(db.session.scalars(
        db.select(Instance.id).join(BannedInstances, BannedInstances.domain == Instance.domain))))


def _quoting_rows(context: dict) -> list:
    """The posts and comments in a template's context that quote something, looked for in its lists, dicts, comment
    trees and paginations.
    """
    rows, stack, seen = [], list(context.values()), set()
    while stack:
        value = stack.pop()
        if isinstance(value, (Post, PostReply)):
            if value.quote_ap_id:
                rows.append(value)
        elif isinstance(value, (list, tuple, dict)) or isinstance(getattr(value, 'items', None), list):
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, dict):
                if 'comment' in value:  # a comment-tree node: {'comment': row, 'replies': [...]}
                    stack.append(value['comment'])
                    stack.extend(value.get('replies') or [])
                elif type(value) in (dict, defaultdict):  # not a subclass, such as config or session
                    stack.extend(value.values())
            elif isinstance(value, (list, tuple)):
                stack.extend(value)
            else:  # a Pagination: its rows are already loaded
                stack.extend(value.items)
    return rows


def prime_quotes(sender, template, context, **extra):
    """The before_render_template receiver: look up everything the context's rows quote, at once."""
    cache = _cache()
    missing = {row.quote_ap_id for row in _quoting_rows(context)} - cache.keys()
    if missing:
        found = resolve_quotes(missing)
        cache.update({quoted_id: found.get(quoted_id) for quoted_id in missing})


def quote_target(item):
    """The local row `item` quotes, or None. It may be one the viewer must not see: ask `quote_state`."""
    cache = _cache()
    if item.quote_ap_id not in cache:
        cache[item.quote_ap_id] = resolve_quotes({item.quote_ap_id}).get(item.quote_ap_id)
    return cache[item.quote_ap_id]


def _shows_card(item, q, user) -> bool:
    """Whether `user` may see `q` as a card inside `item`: only what they could open on its own page, and nothing by an
    author or in a community they block or this site bans. The checks follow show_post's.
    """
    uid = int(user.get_id() or 0)
    post = q if isinstance(q, Post) else q.post
    if q.deleted or post.deleted:
        return False
    viewer = _viewer(uid)
    community = q.community
    if community is None or community.is_gone() or community.banned or community.id in viewer['blocked_communities'] \
            or community.id in viewer['banned_from']:
        return False
    if community.private and community.id not in _per_request(  # show_post: 403 otherwise
            'quote_private_member', uid, lambda: set(community_membership_private(uid))):
        return False
    if not can_view(q, uid or None) or not can_view(post, uid or None):  # a comment is only as visible as its post
        return False
    if q.user_id in viewer['blocked_users'] or q.instance_id in viewer['blocked_instances']:
        return False
    if q.instance_id in _site_banned_instances():
        return False
    if post.status < POST_STATUS_PUBLISHED and uid != post.user_id:  # refuse_unpublished_post: the author's alone
        return False
    for flag in ('nsfw', 'nsfl'):  # only a signed-in viewer set to Show sees a sensitive card
        if getattr(post, flag) and (not uid or getattr(user, 'hide_' + flag) != 0 or user_in_restricted_country(user)):
            return False
    if q.author.is_local() and not is_open(q):  # our own object needs our approval
        column = {'post_id': q.id} if isinstance(q, Post) else {'post_reply_id': q.id}
        if db.session.query(QuoteAuthorization.id).filter_by(quoting_uri=item.ap_id, **column).first() is None:
            return False
    return True


def quote_state(item, user=None) -> dict | None:
    """How `item`'s quote shows to `user` (default: the request's viewer): None when it quotes nothing."""
    if not getattr(item, 'quote_ap_id', None):
        return None
    user = current_user if user is None else user
    q = quote_target(item)
    if q is None or not _shows_card(item, q, user):
        return {'kind': 'line', 'url': item.quote_ap_id, 'target': None, 'href': None, 'author': None,
                'community': None, 'text': None, 'posted_at': None}
    is_post = isinstance(q, Post)
    # A content warning hides the body on the object's own page, so the card shows the warning in its place.
    return {'kind': 'card', 'url': item.quote_ap_id, 'target': q,
            'href': f'/post/{q.id}' if is_post else f'/post/{q.post_id}#comment_{q.id}',
            'author': q.author, 'community': q.community,
            'text': (q.title if is_post and q.title else shorten_string(q.content_warning or q.body or '', 200)),
            'posted_at': q.posted_at}
