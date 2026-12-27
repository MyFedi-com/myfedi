"""The domains this site answers on (spec 2026-10-17 §3.1).

`SERVER_NAME` stays the canonical federation domain. With an empty `site_domain` table it is the one
implicit default, so installs that never ran the migration's seed still work.
"""
from __future__ import annotations

import hashlib
import ipaddress
import math
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from typing import NamedTuple
from urllib.parse import urlsplit, urlunsplit

import httpx
from flask import Response, current_app, g, has_request_context, request
from flask.globals import request_ctx
from flask_login import current_user
from sqlakeyset import InvalidPage
from sqlalchemy import and_, case, desc, func, or_, select, tuple_
from sqlakeyset.results import unserialize_bookmark
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import cache, db, shaped_memo_name
from app.onion import onion_proxy_address
# The module, not the name: app.models imports this module for File's media URLs, so whichever of the two is
# imported first finds the other mid-import (import cycle: models)
import app.models as models
import app.domain_config as domain_config


class DomainInfo(NamedTuple):
    domain: str
    scheme: str
    federates: bool
    is_primary: bool
    is_onion: bool
    id: int | None   # the site_domain row; None only for the synthesised default
    instance_id: int   # the domain's instance row; PRIMARY_INSTANCE_ID for the primary (spec 2026-10-19 §3.1)
    # Its own, never another domain's (OWN_COLUMNS). Who may register and who may read are its configuration's
    # `registration_mode` and `private_instance` (app.domain_config), which a sister inherits.
    paid_membership: bool = False   # its members pay a subscription (paid membership plan M1)
    registration_offer_id: int | None = None
    lapse_grace_days: int = 7
    paid_since: datetime | None = None   # accounts made before it never lapse (plan M2)
    referral_codes: bool = True   # whether a valid referral code opens signup where it is not open to the public (RC11a)
    # The default domain: its configuration is the row with no domain, every other domain's blank setting (spec
    # 2026-12-05-default-domain-design.md, DD2). The primary unless the admin chose another.
    is_default: bool = False


# Made by `flask init-db` as the local instance, row 1 is the primary domain's. Each other domain has a row of its own.
PRIMARY_INSTANCE_ID = 1


# Referral-code registration (app/referral.py): signup needs a referral code, so it is closed to the public
REFERRAL_MODE = 'ReferralCode'

def registration_mode_of(storefront: DomainInfo) -> str:
    """Who may register on `storefront` (spec 2026-11-20-multitenant-domain-config MT6): its `registration_mode`, a
    sister's blank one being the default domain's."""
    return domain_config.effective(storefront)['registration_mode']


def public_registration_open(storefront: DomainInfo) -> bool:
    """Whether anyone may sign up on `storefront` for free, by any way in: unless its members pay (paid membership,
    plan M1, M5) or its registration mode is 'Closed'. Its mode then applies as well (an application, a referral
    code). A closed domain's accounts are made by the admin add-user form alone, and a paid one's by /register, which
    leads to the provider."""
    return not paid_registration(storefront) and registration_mode_of(storefront) != 'Closed'


def signup_open_to(storefront: DomainInfo, referral_codes: bool) -> bool:
    """Whether `storefront` takes sign-ups at all, given whether the site is in referral-code mode: open to the public,
    or closed but opened by a valid code (spec 2026-10-31 RC11), which each domain may refuse (RC11a)."""
    return public_registration_open(storefront) or (referral_codes and storefront.referral_codes)


def paid_registration(storefront: DomainInfo) -> bool:
    """Whether signing up on `storefront` costs a first fee (M10): its members pay (`paid_membership`, its own, never
    inherited). Only `/register` knows this: to every other way of making an account a paid domain is simply closed
    (plan S9). Who may register otherwise is its registration mode, which may close it while its members go on
    paying."""
    return storefront.paid_membership


def registration_mode_on(storefront: DomainInfo, site=None) -> str:
    """`storefront`'s registration mode as it offers it to clients: 'Closed' where public sign-up is not open
    (`public_registration_open`). Referral-code mode is offered as 'RequireApplication' (spec 2026-10-31 RC6):
    clients that know only Lemmy's three modes then show the question field the code is typed into. `site` is unused:
    the mode is the domain's own (MT6)."""
    mode = registration_mode_of(storefront)
    referral_codes = mode == REFERRAL_MODE
    # A paid domain in referral-code mode still admits a referral code (paid membership plan M4), which is all a
    # client can send
    if not public_registration_open(storefront) and not (paid_registration(storefront) and referral_codes):
        return 'Closed'
    return 'RequireApplication' if referral_codes else mode


def open_registrations(storefront: DomainInfo, site=None) -> bool:
    """nodeinfo's `openRegistrations`: false when closed and in referral-code mode, which is closed to the public."""
    return registration_mode_of(storefront) != REFERRAL_MODE and registration_mode_on(storefront) != 'Closed'


def nodeinfo_open_registrations(storefront: DomainInfo) -> bool:
    """NodeInfo's `openRegistrations`, what server directories show: whether anyone may sign up on `storefront` on the
    web, paying where its members pay. False when its registration mode is closed, or by referral code on a domain that
    is free to join, where only a code admits; on a paid one a visitor without a code pays instead (paid membership
    plan M4). A paid domain is open here where `open_registrations` (the Mastodon API's, which a client acts on) calls
    it closed: a client cannot take the first fee, but a visitor to `/register` can pay it (owner ruling 2026-12-21)."""
    mode = registration_mode_of(storefront)
    return mode != 'Closed' and (mode != REFERRAL_MODE or paid_registration(storefront))


_NOT_IN_AUTHORITY = frozenset('@/\\?#')


def _bare_host(authority: str) -> str:
    """The host of an authority (`host`, `host:port`, `[v6]:port`), lower-cased, brackets and trailing dot stripped;
    '' when it names none. A bare IPv6 literal (`::1`, as `site_domain.domain` holds it) is its own host."""
    authority = authority.strip()
    # urlsplit would read `x@host` as userinfo and drop a tab or newline from it: a value with either, a path or
    # query delimiter, or any other whitespace or control character is not an authority this site can be named by
    if any(c in _NOT_IN_AUTHORITY or c.isspace() or not c.isprintable() for c in authority):
        return ''
    if authority.count(':') > 1 and not authority.startswith('['):
        authority = f'[{authority}]'
    try:
        return (urlsplit(f'//{authority}').hostname or '').rstrip('.')
    except ValueError:   # an unbalanced IPv6 bracket
        return ''


def normalise_host(host: str) -> str:
    """Lower-case, port stripped, trailing dot stripped, IPv6 brackets stripped. The form `site_domain.domain` holds."""
    return _bare_host(host)


def is_local_server_name(server_name: str) -> bool:
    """Whether `server_name` (`host[:port]`, as SERVER_NAME) names no public domain: localhost, a name under
    .localhost, or an IP address. ActivityPub URLs built on one are refused by every peer."""
    host = normalise_host(server_name)
    if host == 'localhost' or host.endswith('.localhost'):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _authority(storefront) -> str:
    """`host[:port]` for building URLs on `storefront`. It comes from configuration only, never from the request:
    the Host header's port would let a client put its own port into absolute URLs. SERVER_NAME's host uses
    SERVER_NAME verbatim (a dev install on 127.0.0.1:5000 keeps its port); any other registered domain is its bare
    host."""
    server_name = current_app.config.get('SERVER_NAME') or ''
    if storefront.domain == _bare_host(server_name):
        return server_name
    return f'[{storefront.domain}]' if ':' in storefront.domain else storefront.domain


def _synthesised_primary() -> DomainInfo:
    protocol = current_app.config['HTTP_PROTOCOL']
    scheme = 'https' if protocol in ('https', 'mixed') else protocol
    domain = normalise_host(current_app.config['SERVER_NAME'])
    return DomainInfo(domain, scheme, True, True, domain.endswith('.onion'), None, PRIMARY_INSTANCE_ID, is_default=True)


@cache.memoize(timeout=300, make_name=shaped_memo_name)
def domain_rows() -> tuple[DomainInfo, ...]:
    # One statement of plain columns: each row with its own configuration columns, the default domain's being the row
    # with no domain (app.domain_config). Only the columns DomainInfo holds, not two whole configuration rows.
    domain, config = models.SiteDomain, models.DomainConfig   # not aliased: an alias proxies all its columns per call
    names = tuple(models.OWN_COLUMNS)
    # Site row 1's choice in the same statement: the chosen row, else (NULL) the primary
    chosen = select(models.Site.default_domain_id).where(models.Site.id == 1).scalar_subquery()
    is_default = func.coalesce(domain.id == chosen, domain.is_primary)
    rows = db.session.query(
        domain.domain, domain.scheme, domain.federates, domain.is_primary, domain.is_onion, domain.id,
        domain.instance_id, is_default.label('is_default'), *(getattr(config, name) for name in names)) \
        .outerjoin(config, or_(and_(is_default, config.site_domain_id.is_(None)),
                               and_(~is_default, config.site_domain_id == domain.id))) \
        .order_by(domain.id).all()
    if not rows:
        return (_synthesised_primary(),)

    def info(row):
        own = {name: models.OWN_COLUMNS[name] if value is None else value
               for name, value in zip(names, row[8:])}
        return DomainInfo(row.domain, row.scheme, row.federates, row.is_primary, row.is_onion, row.id,
                          row.instance_id, own['paid_membership'], own['registration_offer_id'],
                          own['lapse_grace_days'], own['paid_since'], own['referral_codes'], row.is_default)
    return tuple(info(row) for row in rows)


def clear_domain_cache() -> None:
    cache.delete_memoized(domain_rows)
    domain_config.clear()
    _hosted_destinations.cache_clear()


def domain_for_host(host: str) -> DomainInfo | None:
    """The row serving `host`, or None. SERVER_NAME's host is always served: when no row names it (a seed made under
    another SERVER_NAME, or SERVER_NAME changed since) it is the synthesised default, so the canonical site and its
    inbox never answer 421. `check_primary_domain` logs that mismatch at startup."""
    wanted = normalise_host(host)
    found = next((row for row in domain_rows() if normalise_host(row.domain) == wanted), None)
    if found is None and wanted == _synthesised_primary().domain:
        return _synthesised_primary()
    return found


def primary_domain() -> DomainInfo:
    return next((row for row in domain_rows() if row.is_primary), _synthesised_primary())


def default_domain() -> DomainInfo:
    """The default domain: the one whose configuration every other domain's blank setting is (spec
    2026-12-05-default-domain-design.md). The primary domain unless the admin chose another."""
    return next((row for row in domain_rows() if row.is_default), primary_domain())


def domain_by_id(site_domain_id: int | None) -> DomainInfo:
    """The row with this id; the primary domain for None or an id no row has (a row since removed)."""
    return next((row for row in domain_rows() if row.id == site_domain_id), None) or primary_domain()


def instance_id_of(domain: DomainInfo) -> int:
    """The instance row `domain`'s accounts, communities and content belong to."""
    return domain.instance_id


def hosted_instance_ids() -> frozenset[int]:
    """Every hosted domain's instance row: content on any of them is stored here, whichever storefront shows it.
    Read from `domain_rows`, so `clear_domain_cache` clears it too."""
    return frozenset(instance_id_of(row) for row in domain_rows())


# What a post (or community) on the current domain's own instance row, or on a sister domain's, adds to its hot
# ranking, and the tier it takes in a list's last sort key. One unit of `Post.ranking` is about 12.5 hours or a
# tenfold score (owner ruling, plan C2 task 7).
OWN_DOMAIN_BOOST = 1.0
SISTER_DOMAIN_BOOST = 0.5
KEYSET_SLACK = 1e-9   # a rounding margin on a keyset cursor translated by a tier's boost
# How deep a hot feed is read in the boosted order: the web feed's window. Past it a list by page number falls back
# to the plain order (owner ruling, plan C2 final wave): an OFFSET walk past it cannot read every tier that deep.
BOOST_WINDOW = 1000


def sister_instance_ids() -> frozenset[int]:
    """The other hosted domains' instance rows: every hosted row but the current storefront's."""
    return hosted_instance_ids() - {current_instance_id()}


def domain_tiers() -> list[tuple[float, tuple[int, ...] | None]]:
    """The boost tiers of a hot feed as (boost, instance rows): the remote rows at 0 (instance rows None: every row
    but a hosted one), then the current domain's own at OWN_DOMAIN_BOOST, then the sister domains' at
    SISTER_DOMAIN_BOOST when there are any. Every row is in exactly one, which is how `boosted_top_sql` and
    `tiered_post_ids` bound the rows they read; the boost a row is ranked by is `domain_boost_sql`'s."""
    tiers = [(0.0, None), (OWN_DOMAIN_BOOST, (current_instance_id(),))]
    if sisters := sister_instance_ids():
        tiers.append((SISTER_DOMAIN_BOOST, tuple(sorted(sisters))))
    return tiers


def domain_boost_sql(alias: str, column: str = 'instance_id') -> tuple[str, dict]:
    """A raw SQL number for rows of the table aliased `alias`: OWN_DOMAIN_BOOST for those on the current domain's
    instance row, SISTER_DOMAIN_BOOST for a sister domain's, else 0 (a NULL instance too). With no sisters the
    sister arm is left out, as an empty `IN ()` is not valid SQL. Returns the expression and the parameters to bind;
    `domain_boost_expr` is its twin for a SQLAlchemy query."""
    sql = f'CASE WHEN {alias}.{column} = :own_instance THEN {OWN_DOMAIN_BOOST} '
    params = {'own_instance': current_instance_id()}
    if sisters := sister_instance_ids():
        sql += f'WHEN {alias}.{column} IN :sister_instances THEN {SISTER_DOMAIN_BOOST} '
        params['sister_instances'] = tuple(sorted(sisters))
    return sql + 'ELSE 0 END', params


def boosted_top_sql(columns: str, outer_columns: str, from_where: str, rank: str, tail: tuple[str, ...], limit: int,
                    lead: tuple[str, ...] = ()) -> tuple[str, dict]:
    """The first `limit` posts of `from_where` (which ends in its WHERE clause, over `post` as p) in the order
    `lead DESC, p.<rank> + boost DESC, tail DESC`, the boost being `domain_boost_sql`'s. Returns the SQL and the
    parameters to bind (the caller binds its own as well). `columns` is what each row selects and `outer_columns` what
    the answer returns of them.

    Ordering the whole table by `ranking + CASE ...` scores every row; ordering it by `ranking` walks
    ix_post_feed_hot and stops. So this reads each tier's first `limit` rows by plain `ranking`, in the order the index
    holds them, and sorts only that union (at most three times `limit`) by the boosted value. It returns what the
    naive boosted order would. A boost is never negative, so a post's boosted value is at least its ranking. A post
    that is outside the first `limit` of its tier by ranking has `limit` posts of that tier above it, ranked above it
    boosted as well, since the boost is a constant within a tier: so it is outside the first `limit` of the union, and
    so of everything. Each row is in one tier (the first arm is the remote rows), so the first `limit` of the union
    by the boosted value is the first `limit` of all rows by it.
    Each arm keeps the WHERE clause, so `deleted = false AND status > 0` still selects the partial index."""
    boost, params = domain_boost_sql('t', 'tier_instance_id')
    params['tier_limit'] = limit
    params['hosted_instances'] = tuple(sorted(hosted_instance_ids()))
    ordered = tuple(dict.fromkeys((*lead, rank, *tail)))
    select = f'SELECT {columns}, p.instance_id AS tier_instance_id, ' + ', '.join(f'p.{c} AS tier_{c}' for c in ordered)
    order = ', '.join(f'p.{c} DESC' for c in (*lead, rank, *tail))
    conditions = [' AND (p.instance_id IS NULL OR p.instance_id NOT IN :hosted_instances)',
                  ' AND p.instance_id = :own_instance']
    if 'sister_instances' in params:
        conditions.append(' AND p.instance_id IN :sister_instances')
    arms = [f'({select} {from_where}{condition} ORDER BY {order} LIMIT :tier_limit)' for condition in conditions]
    outer_order = ', '.join([*(f't.tier_{c} DESC' for c in lead), f't.tier_{rank} + {boost} DESC',
                             *(f't.tier_{c} DESC' for c in tail)])
    sql = f'SELECT {outer_columns} FROM ({" UNION ALL ".join(arms)}) AS t ORDER BY {outer_order} LIMIT :tier_limit'
    return sql, params


def tiered_post_ids(posts, rank, tail: tuple, limit: int, place: tuple | None = None, lead: tuple = ()) -> list[int]:
    """The ids `boosted_top_sql` selects, for a ORM query: the first `limit` rows of `posts` (filtered, and ordered by
    any sticky columns already) in the order `lead, rank + boost, tail, id`, found tier by tier by plain `rank`.
    `place` is a keyset cursor's forward place (sqlakeyset's: the value of every order column of the page's query, in
    that order) and `lead` the columns that come before the boosted value in it. Each tier reads on from the cursor
    in two cuts. The index range is `(lead, rank) <= (the cursor's lead, its rank - boost)`, widened a hair so that a
    float's rounding cannot drop a row: a row value, so that a row below the cursor on a lead column is in it whatever
    its rank (the index orders by the lead columns first, so it is still a range of it). The exact cut is
    `(lead, rank + boost, tail, id) < place`, which is what keeps the rows that tie the cursor on its rank apart, by
    the keys after it. The argument for why this is the naive order's first `limit` is `boosted_top_sql`'s."""
    ids = set()
    for boost, instance_ids in domain_tiers():
        arm = posts.filter(or_(models.Post.instance_id.is_(None),
                               models.Post.instance_id.not_in(hosted_instance_ids()))) \
            if instance_ids is None else posts.filter(models.Post.instance_id.in_(instance_ids))
        if place is not None:
            bound = place[len(lead)] - boost + KEYSET_SLACK
            arm = arm.filter(tuple_(*lead, rank) <= tuple_(*place[:len(lead)], bound) if lead else rank <= bound,
                             tuple_(*lead, rank + boost, *tail, models.Post.id) < tuple_(*place))
        arm = arm.order_by(desc(rank), *(desc(c) for c in tail), desc(models.Post.id))
        ids.update(row.id for row in arm.with_entities(models.Post.id).limit(limit))   # the ids only, not whole posts
    return list(ids)


def unboosted_order_by(rank, tail: tuple) -> list:
    """`boosted_order_by` without the boost: `rank`, then `tail`, then the id. The order of a page past BOOST_WINDOW,
    which the index reads straight to its OFFSET."""
    return [desc(rank), *(desc(c) for c in tail), desc(models.Post.id)]


def boosted_order_by(rank, tail: tuple, by_id: bool = True) -> list:
    """The ORDER BY of a hot or scaled feed on a SQLAlchemy query: `rank + boost`, then `tail`, then the id (which a
    keyset page needs, and a page of ids does not)."""
    return [desc(rank + domain_boost_expr(models.Post.instance_id)), *(desc(c) for c in tail),
            *([desc(models.Post.id)] if by_id else [])]


def check_place(place: tuple, columns: tuple) -> None:
    """Raise InvalidPage unless the keyset cursor `place` has one value of the right type for each of `columns` (the
    order columns of the page's query, in order): a number for a number, a timestamp for a timestamp. A cursor this
    server never handed out would otherwise reach the database as a comparison of mismatched types. A number for a
    float column must be a finite one a float holds: a huge int would overflow in Python or in Postgres, and NaN or
    infinity is no place a page ever ends at."""
    if len(place) != len(columns):
        raise InvalidPage('a cursor of another shape')
    for value, column in zip(place, columns):
        wanted = column.type.python_type
        if wanted is float:
            wanted = (int, float)
        if not isinstance(value, wanted) or (isinstance(value, bool) and wanted is not bool):
            raise InvalidPage('a cursor of other types')
        if wanted == (int, float) and not finite(value):
            raise InvalidPage('a cursor number no float holds')


def finite(number: int | float) -> bool:
    """Whether `number` is a finite float, or an int one converts to."""
    try:
        return math.isfinite(float(number))
    except OverflowError:
        return False


def boosted_posts(posts, rank, tail: tuple, limit: int, bookmark=None, lead: tuple = ()):
    """`posts` (a Post query, filtered and ordered by any sticky columns already) in the order of `boosted_order_by`,
    and cut to the rows `tiered_post_ids` finds: `limit` is how many rows the caller will show, one more than which
    is read to tell whether there is a next page. `bookmark` is the keyset cursor the caller will page by; a bookmark
    that pages backwards is not cut, and a malformed one is left to the caller's own keyset page to refuse. A cursor
    that parses but whose values are of the wrong shape or types raises InvalidPage, as the caller refuses a bad one."""
    place = None
    if bookmark:
        try:
            place, backwards = unserialize_bookmark(bookmark)
        except (ValueError, TypeError):
            return posts.order_by(*boosted_order_by(rank, tail))
        if place is not None:
            check_place(place, (*lead, rank, *tail, models.Post.id))
        if backwards:
            return posts.order_by(*boosted_order_by(rank, tail))
    ids = tiered_post_ids(posts, rank, tail, limit + 1, place, lead)
    return posts.filter(models.Post.id.in_(ids)).order_by(*boosted_order_by(rank, tail))


def domain_boost_expr(column):
    """`domain_boost_sql` for a SQLAlchemy query, `column` being the table's `instance_id`."""
    arms = [(column == current_instance_id(), OWN_DOMAIN_BOOST)]
    if sisters := sister_instance_ids():
        arms.append((column.in_(sorted(sisters)), SISTER_DOMAIN_BOOST))
    return case(*arms, else_=0)


def hidden_instance_ids() -> frozenset[int]:
    """The instance rows this storefront does not show: each local-only (`federates=False`) domain's, but for the
    storefront's own. Off its own domain an onion's row is never listed or shown, so nothing links it to the clearnet
    (owner ruling, plan C2 task 6). Outside a request the storefront is the primary, so they are all hidden. For a
    query: `Instance.id.not_in(hidden_instance_ids())`."""
    here = current_instance_id()
    return frozenset(instance_id_of(row) for row in domain_rows() if not row.federates and instance_id_of(row) != here)


def normalised_host(name: str) -> str:
    """A host name as `hidden_host_names` compares it: lower-case, without trailing dots or a leading `www.`."""
    return name.lower().rstrip('.').removeprefix('www.')


def hidden_host_names() -> frozenset[str]:
    """The host names of the domains whose instance rows `hidden_instance_ids` hides, normalised: a link to one is
    not listed or shown off its own storefront either."""
    here = current_instance_id()
    return frozenset(normalised_host(row.domain) for row in domain_rows()
                     if not row.federates and instance_id_of(row) != here)


def host_hidden_here(name: str) -> bool:
    """Whether a link host `name` (a `Domain` row's) names a hidden domain: the host itself, or any name under it,
    since Tor ignores the subdomains of an onion address. Written in any case and with a trailing dot alike."""
    host = normalised_host(name)
    return any(host == hidden or host.endswith('.' + hidden) for hidden in hidden_host_names())


def host_not_hidden_clause(column):
    """`host_hidden_here` negated, as a filter on a column of host names (`Domain.name`); None when nothing is
    hidden, so a caller adds no condition at all."""
    hidden = hidden_host_names()
    if not hidden:
        return None
    name = func.lower(func.rtrim(func.coalesce(column, ''), '.'))
    escaped = (h.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') for h in sorted(hidden))
    return and_(*(~or_(name == host, name.like('%.' + pattern, escape='\\'))
                  for host, pattern in zip(sorted(hidden), escaped)))


def instance_visible_here(instance_id: int) -> bool:
    """Whether the current storefront shows the instance row `instance_id`: any row but another local-only domain's."""
    return instance_id not in hidden_instance_ids()


def on_domain(domain: DomainInfo, model=None):
    """A filter for the local rows of `model` (users by default) that belong to `domain`: its own, and on the default
    domain the ones no domain was stamped on."""
    column = (model or models.User).site_domain_id
    if domain.is_primary:
        return or_(column == domain.id, column.is_(None))
    return column == domain.id


ON_DOMAIN_PARAM = 'storefront_site_domain_id'


def on_domain_sql(domain: DomainInfo, alias: str = 'c') -> str:
    """`on_domain` for raw SQL over a community (or user) table aliased `alias`; the caller binds
    `ON_DOMAIN_PARAM` to `domain.id`. It does not say the row is local: a remote row has no domain either, so the
    primary domain's NULL arm matches it. Put the local test beside it. The synthesised default's id is None: its
    `= NULL` arm matches nothing and the NULL arm takes the unstamped rows."""
    column = f'{alias}.site_domain_id'
    if not domain.is_primary:
        return f'{column} = :{ON_DOMAIN_PARAM}'
    return f'({column} = :{ON_DOMAIN_PARAM} OR {column} IS NULL)'


def local_feed_domains() -> tuple[DomainInfo, ...]:
    """The domains whose own communities and people the request's "this server" feeds (Local) list: the storefront
    alone, or, when its `local_feed_all_domains` is on, every hosted domain shown here as well. Another local-only
    domain is never one (`hidden_instance_ids`): off its own domain it is invisible. The storefront comes first."""
    here = current_storefront()
    if not domain_config.here('local_feed_all_domains'):
        return (here,)
    hidden = hidden_instance_ids()
    return (here, *(row for row in domain_rows() if row.id != here.id and instance_id_of(row) not in hidden))


def local_feed_instance_ids() -> tuple[int, ...]:
    """The instance rows of `local_feed_domains`, sorted: the posts their people wrote carry one of them."""
    return tuple(sorted({instance_id_of(row) for row in local_feed_domains()}))


def on_local_feed_domains(model=None):
    """`on_domain` over every one of `local_feed_domains`: a filter for the local rows of `model` (users by default)
    that a "this server" feed lists. Like `on_domain`, it does not say the row is local: put the local test beside it."""
    return or_(*(on_domain(row, model) for row in local_feed_domains()))


def local_feed_sql(alias: str = 'c') -> str:
    """`on_local_feed_domains` for raw SQL over a community (or user) table aliased `alias`, as `on_domain_sql` is
    `on_domain`'s. Nothing to bind: the ids are this server's own integers. It does not say the row is local either."""
    domains = local_feed_domains()
    column = f'{alias}.site_domain_id'
    ids = sorted({row.id for row in domains if row.id is not None})
    arms = [f'{column} IN ({", ".join(str(int(i)) for i in ids)})'] if ids else []
    if any(row.is_primary for row in domains):
        arms.append(f'{column} IS NULL')   # the primary domain's unstamped rows, as on_domain_sql has them
    return f'({" OR ".join(arms)})'


def local_feed_instances_sql(alias: str = 'c') -> str:
    """Raw SQL: the row aliased `alias` is on one of `local_feed_instance_ids`."""
    return f'{alias}.instance_id IN ({", ".join(str(int(i)) for i in local_feed_instance_ids())})'


def domain_base_url(info: DomainInfo) -> str:
    """The origin that identifies accounts and communities owned by `info`, for ActivityPub URLs stored at creation.
    The primary domain is SERVER_URL itself, so its identity stays byte-for-byte what it was before storefronts."""
    if info.is_primary:
        return current_app.config['SERVER_URL']
    return f'{info.scheme}://{_authority(info)}'


def federating_base(info: DomainInfo) -> str:
    """The origin anything of `info`'s is named on where it is stored or federated: `domain_base_url(info)` for a
    domain that federates, the primary domain's (SERVER_URL) for a local-only one. The onion's host is never stored:
    a page shows the stored URL on whichever host serves it (C1 I4, C2), as it did before plan C3."""
    return domain_base_url(info if info.federates or info.is_primary else primary_domain())


def domain_authority(info: DomainInfo) -> str:
    """`host[:port]` that names `info`'s owned rows as `ap_domain`; SERVER_NAME verbatim for the primary domain."""
    return current_app.config['SERVER_NAME'] if info.is_primary else _authority(info)


# The port a URL of each scheme names when it names none. A URL is ours only over http or https: a scheme-relative
# reference, javascript:, gopher: and the rest name no ActivityPub object.
_DEFAULT_PORTS = {'http': ':80', 'https': ':443'}


def _comparable(scheme: str, authority: str) -> str:
    """`authority` lower-cased, with the scheme's default port and a trailing dot on the host dropped, as
    `storefront.is_local_host` ignores them. Any other port stays: `host:8443` is not `host`."""
    authority = authority.lower()
    host, port = authority, ''
    if ':' in authority and not authority.endswith(']'):   # host:port; a bracketed IPv6 literal with no port ends in ]
        host, _, port = authority.rpartition(':')
        port = f':{port}'
    if port == _DEFAULT_PORTS[scheme]:
        port = ''
    return host.rstrip('.') + port


def domain_of_url(url: str | None) -> DomainInfo | None:
    """The hosted domain an http(s) `url` names, else None: its authority is that domain's, ignoring case, a trailing
    dot and the scheme's default port (as `storefront.is_local_host` does). Not a prefix or suffix match:
    shop.example.evil and evil.shop.example are not shop.example, and neither is a URL with userinfo, another port,
    or another scheme (a scheme-relative `//shop.example/` too). The primary domain's authority is SERVER_NAME
    verbatim, its port included.

    Any hosted domain, a local-only one too (the onion). A caller deciding federation, an inbound "is this object
    ours" or an outbound id or signature, uses `federating_domain_of_url` or checks `.federates` itself."""
    try:
        parts = urlsplit(url or '')
    except ValueError:   # an unbalanced IPv6 bracket
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.netloc or '@' in parts.netloc:
        return None
    authority = _comparable(scheme, parts.netloc)
    return next((row for row in domain_rows() if _comparable(scheme, domain_authority(row)) == authority), None)


def _destination(url: str) -> tuple[str, int | None] | None:
    """The (host, port) httpx connects to for an http(s) `url`, as httpx itself parses it: userinfo dropped, an IDN
    host in punycode, lower case, no trailing dot, and None for the scheme's default port. None when httpx would send
    nothing (another scheme, no host, a URL it refuses)."""
    try:
        target = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):   # a bad IDN label, an unbalanced bracket
        return None
    host = target.raw_host.decode('ascii', 'replace').rstrip('.').lower()
    if target.scheme not in _DEFAULT_PORTS or not host:
        return None
    return host, target.port


def is_hosted_uri(uri: str | None) -> bool:
    """Whether a request to `uri` would reach this server: the host httpx connects to is one we host, any SiteDomain
    row (local-only too) or SERVER_NAME. Nothing is posted to, or fetched over ActivityPub from, such a URI (plan C4):
    the activity or object is ours already.

    The egress test, so it asks where the request goes, not what the URL names: unlike `domain_of_url`, userinfo
    (`https://x@shop.example/`) does not hide our host, and an IDN domain matches in either spelling. A port matches a
    domain whose authority names that port; a domain naming none is every default port (80 or 443). A value that is
    not a string (a peer's malformed field) names nothing of ours: the caller's own validation refuses it."""
    destination = _destination(uri) if isinstance(uri, str) else None
    if destination is None:
        return False
    host, port = destination
    default = _synthesised_primary()   # SERVER_NAME is always ours, as in domain_for_host
    for ours_host, ours_port in _hosted_destinations((*domain_rows(), default), domain_authority(default)):
        if ours_host == host and (port == ours_port or (ours_port is None and port in (80, 443))):
            return True
    return False


def is_hosted_server(server: str | None) -> bool:
    """Whether a server named as `host[:port]` (a netloc, or a handle's domain) is ours to the allowlist and ban list:
    the one rule those gates use (plan C4). Ours by both tests: `is_local_host` reads the authority as named, so
    userinfo or a path, query or fragment character is never ours, and `is_hosted_uri` adds the egress port rule, so
    a domain naming no port is ours with none, 80 or 443 and an explicit port only with itself. A port none of our
    domains names is not ours: the lists govern it as any remote server, so a handle cannot pick a port of our host."""
    return is_local_host(server) and is_hosted_uri(f'https://{server}')


@lru_cache(maxsize=8)
def _hosted_destinations(rows: tuple[DomainInfo, ...], default_authority: str) -> tuple[tuple[str, int | None], ...]:
    """`_destination` of each hosted domain in `rows`, SERVER_NAME's among them, parsed once per set of rows and
    default authority (`domain_authority` gives SERVER_NAME for the primary domain, so it is in the key): the key is
    the rows themselves, so a changed row is a new entry, never a stale answer. clear_domain_cache clears it with
    domain_rows."""
    found = (_destination(f'{row.scheme}://{domain_authority(row)}') for row in rows)
    return tuple(destination for destination in found if destination is not None)


def federating_domain_of_url(url: str | None) -> DomainInfo | None:
    """`domain_of_url`'s domain when it federates, else None. What federation code asks: a local-only domain's URL is
    never an object a peer may name, nor one we send."""
    found = domain_of_url(url)
    return found if found is not None and found.federates else None


def is_federating_url(url) -> bool:
    """Whether `url` names something a federating domain of ours serves: the inbound "is it ours" test (plan C3).
    `federating_domain_of_url`'s domain, over that domain's own scheme (SERVER_URL's for the default): an object of
    ours is named on its domain's base URL, so `http://shop.example/...` is not ours when shop.example is https. Every
    federating domain's URL is, a local-only domain's (the onion) never is, nor is a lookalike host or any value that
    is not an http(s) URL string. (`domain_of_url` itself takes either scheme: a link pasted over http is still to
    one of our domains.)"""
    if not isinstance(url, str):
        return False
    domain = federating_domain_of_url(url)
    return domain is not None and urlsplit(url).scheme.lower() == urlsplit(domain_base_url(domain)).scheme


def is_registered_host(host: str) -> bool:
    return domain_for_host(host) is not None


def is_local_host(host: str | None) -> bool:
    """Whether `host` names this site: SERVER_NAME (the canonical host, ours even before a site_domain row names it)
    or any registered domain. Case, a port and a trailing dot are ignored.

    The one answer to "is this domain ours" (spec §3.4): a link pasted from the onion is as local as one from the
    clearnet. The canonical host is compared first, so the common case reads no rows."""
    bare = _bare_host(host or '')
    return bool(bare) and (bare == _bare_host(current_app.config.get('SERVER_NAME') or '') or is_registered_host(bare))


def is_served_name(name: str | None) -> bool:
    """Whether `name` is, exactly and ignoring case only, a name this site answers on: SERVER_NAME as configured
    (its port included) or a registered domain. Stricter than `is_local_host`, which also takes a port or a trailing
    dot: for an identifier a peer resolves, such as a WebFinger acct: domain, as before the storefronts."""
    name = (name or '').lower()
    return bool(name) and (name == (current_app.config.get('SERVER_NAME') or '').lower() or
                           (name == normalise_host(name) and is_registered_host(name)))


def _link_host(url) -> str:
    """The bare host of absolute (or scheme-relative) `url`, '' when it names none. The host is urlsplit's, after
    any userinfo. A browser reads `\\` as `/`, so a URL with a backslash has no host we can name."""
    if not isinstance(url, str) or '\\' in url:
        return ''
    try:
        return _bare_host(urlsplit(url).hostname or '')
    except ValueError:
        return ''


def is_local_link(url) -> bool:
    """Whether absolute (or scheme-relative) `url` points at this site: `is_local_host` of its host (`_link_host`).
    A URL with a backslash is not local."""
    return is_local_host(_link_host(url))


def check_primary_domain() -> None:
    """Log an error when the primary row is not SERVER_NAME, and a warning when an onion domain is registered while
    `ONION_PROXY_IP` is unset (or not one address): no request is then treated as onion, so onion visitors are
    banned, limited and recorded as the one shared tor address. Quiet when the table does not exist yet
    (CLI commands and `flask db upgrade` run this before the migration has made it)."""
    try:
        default = primary_domain()
    except SQLAlchemyError:
        db.session.rollback()
        return
    if not any(row.is_primary for row in domain_rows()):
        current_app.logger.error('site_domain has rows but none is the primary; using SERVER_NAME')
    elif normalise_host(default.domain) != normalise_host(current_app.config['SERVER_NAME']):
        current_app.logger.error('site_domain default %s does not match SERVER_NAME %s',
                                 default.domain, current_app.config['SERVER_NAME'])
    if onion_proxy_address() is None and any(row.is_onion for row in domain_rows()):
        current_app.logger.warning('an onion domain is registered but ONION_PROXY_IP is unset or not one address; '
                                   'no request will be treated as onion')


def current_storefront() -> DomainInfo:
    """The storefront this request was addressed to; the primary one outside a request."""
    return g.storefront if has_request_context() and 'storefront' in g else primary_domain()


def current_instance_id() -> int:
    """The instance row of the storefront this request was addressed to; the primary's (row 1) outside a request."""
    return instance_id_of(current_storefront())


# The domain an `acting_for` block makes instance-level requests as, else None
_acting: ContextVar[DomainInfo | None] = ContextVar('storefront_acting_domain', default=None)


# Where `act_in_this_request` keeps the API caller's domain: the request's environ, which ends with the request (g is
# the app context's, and outlives a request pushed inside an app context a test or a worker holds)
_ACTING_ENVIRON = 'piefed.acting_domain'


def acting_domain() -> DomainInfo:
    """The federating domain an instance-level request (an unsigned fetch's User-Agent, a fetch signed by an instance
    actor) is made as, plan C3:
    - the one an `acting_for` block names (a Celery task's run is one: app.celery_acting, the domain that queued it);
    - else, in a request, the home domain of the local account acting in it (the API caller `authorise_api_user`
      accepted, or the signed-in user), as a fetch a shop account caused is the shop's;
    - else the domain the request came in on, as an inbox POST to a sister domain is that domain's to answer;
    - else the primary domain, for relays, housekeeping and anything no account or domain caused.
    A local-only domain (the onion) makes no request another server sees named by it, so it and its accounts act as
    the primary domain, as before C3.

    Known edge (re-review N2): the storefront step reads `g.storefront`, which `home_storefront(user)` and
    `primary_storefront()` re-pin for their block, so an anonymous request's fetch or task published inside such a
    block (mail to one account) acts as the pinned domain, not the one the request came in on. No fetch is made in
    those blocks today; one that is should run in an `acting_for` block."""
    domain = _acting.get()
    if domain is None and has_request_context():
        domain = request.environ.get(_ACTING_ENVIRON) or _signed_in_domain() or current_storefront()
    return domain if domain is not None and domain.federates else primary_domain()


def act_in_this_request(domain: DomainInfo) -> None:
    """Make the rest of this request act as `domain` (`acting_domain`): an API caller's home domain."""
    request.environ[_ACTING_ENVIRON] = domain


def _signed_in_domain() -> DomainInfo | None:
    if not getattr(current_user, 'is_authenticated', False) or not current_user.is_local():
        return None
    return current_user.home_domain()


@contextmanager
def acting_for(domain: DomainInfo):
    """Make the block's instance-level requests as `domain` (the primary domain when it does not federate), whoever
    is signed in: a relay's or the discovery credits' fetches are the primary domain's even when a sister domain's
    admin asked for them."""
    token = _acting.set(domain if domain.federates else primary_domain())
    try:
        yield
    finally:
        _acting.reset(token)


@contextmanager
def acting_as_primary():
    """`acting_for(primary_domain())`; usable as a decorator, `@acting_as_primary()`."""
    with acting_for(primary_domain()):
        yield


def path_name(name: str, site_domain_id: int | None) -> str:
    """How the local `name` on the domain with this `site_domain_id` (None: the primary's) is written in a path: bare
    on the current storefront, else `name@domain`. The common case reads no domain row."""
    current = current_storefront()
    if site_domain_id == current.id or (site_domain_id is None and current.is_primary):
        return name
    domain = domain_by_id(site_domain_id)
    return name if domain == current else f'{name}@{domain.domain}'


def stored_path_name(name: str, site_domain_id: int | None) -> str:
    """How the local `name` on the domain with this `site_domain_id` (None: the primary's) is written in stored data
    that later renders as a path (a notification's or report's targets): bare on the primary domain, else
    `name@domain`, whichever storefront writes it. A name stored before C1 is bare, and means the primary domain."""
    domain = domain_by_id(site_domain_id)
    return name if domain.is_primary else f'{name}@{domain.domain}'


def link_host(domain: DomainInfo) -> str:
    """`host[:port]` that names `domain` in a handle (`name@host`): SERVER_NAME for the primary domain, else its host."""
    return _authority(domain)


def storefront_url() -> str:
    """Origin of the current storefront. Use for links a visitor follows, never for federation identity."""
    storefront = current_storefront()
    return f'{storefront.scheme}://{_authority(storefront)}'


def site_page_base() -> str:
    """Origin of the canonical link of the site's own pages, the ones every domain serves alike (home, About, the
    community and topic listings, CMS pages): the default domain's, whichever domain serves the page, so search
    engines index one copy instead of one per domain. A post, community or profile is named on the domain that owns
    it instead, by its own URL. An onion storefront names itself: its pages name only onion URLs (rewrite_links)."""
    if current_storefront().is_onion:
        return storefront_url()
    default = default_domain()
    return f'{default.scheme}://{_authority(default)}'


def serves_site_pages() -> bool:
    """Whether the site's own pages are canonical on the current storefront (site_page_base), and so belong in its
    sitemap: on the default domain and the onion."""
    return site_page_base() == storefront_url()


def storefront_host() -> str:
    """`host[:port]` of the current storefront, for naming this site in text a visitor reads."""
    return _authority(current_storefront())


def storefront_cache_key() -> str:
    """`key_prefix` for an `@cache.cached` presentation view (spec §3.4a). Flask-Caching's default key is the path
    alone, so a page cached on one storefront, and the storefront URLs in it, would be served on every other. The
    discovery documents (NodeInfo, host-meta, the site documents) are keyed by it too: each federating domain's names
    that domain (plan C3)."""
    return f'view/{current_storefront().domain}{request.path}'


def storefront_query_cache_key(*_view_args, **_view_kwargs) -> str:
    """`make_cache_key` for an `@cache.cached` presentation view that reads its query string: `storefront_cache_key`
    plus a hash of the arguments, in any order. Flask-Caching's `query_string=True` ignores `key_prefix`, so a view
    keyed by its query string names its storefront through this instead. The view's own arguments are in the path."""
    pairs = str(tuple(sorted(request.args.items(multi=True)))).encode()
    return f'{storefront_cache_key()}?{hashlib.md5(pairs, usedforsecurity=False).hexdigest()}'


def storefront_memo_name(fname: str) -> str:
    """`make_name` for an `@cache.memoize` function whose result holds storefront URLs: one entry per storefront.
    `cache.delete_memoized(f)` with no arguments still clears every storefront's entry, because the version it
    bumps is keyed by `fname`; with arguments it would clear only the current storefront's."""
    return f'{fname}@{_memo_domain.get() or current_storefront().domain}'


_memo_domain: ContextVar[str | None] = ContextVar('storefront_memo_domain', default=None)


def delete_memoized_everywhere(fn, *args, **kwargs) -> None:
    """`cache.delete_memoized(fn, *args, **kwargs)` on every storefront: each registered domain and the primary.
    For a `storefront_memo_name` function called with arguments, the plain call deletes only the entry the current
    storefront keyed, and every other storefront went on serving the stale one. Only these arguments' entries go."""
    for domain in sorted({row.domain for row in domain_rows()} | {primary_domain().domain}):
        token = _memo_domain.set(domain)
        try:
            cache.delete_memoized(fn, *args, **kwargs)
        finally:
            _memo_domain.reset(token)


def _moved_to(url, base: str):
    """`url` on origin `base` when it points at this site (any registered host); any other URL, or a value that is
    not a string, unchanged."""
    if not is_local_link(url):
        return url
    parts = urlsplit(url)
    origin = urlsplit(base)
    return urlunsplit((origin.scheme, origin.netloc, parts.path, parts.query, parts.fragment))


def storefront_link(url):
    """`url` moved onto the current storefront when it points at this site. For stored links shown where no HTML
    rewrite reaches (RSS)."""
    return _moved_to(url, storefront_url())


def canonical_link(url):
    """`url` moved onto the canonical origin when it points at this site: what a URL a client read on any storefront
    becomes before it is stored or federated."""
    return _moved_to(url, canonical_url())


def link_on(url, base: str):
    """`url` moved onto origin `base` (a hosted domain's `domain_base_url`) when it points at this site: a local file
    named on the domain that stores or federates it (plan C3), as every host serves the same files.
    `canonical_link` is this for the primary domain."""
    return _moved_to(url, base)


_UPLOAD_PATH = '/static/media/'   # the served media tree: every file of ours a URL names


def is_upload_link(url) -> bool:
    """Whether `url` names a file of ours: a link to one of our hosts into the served media tree."""
    return is_local_link(url) and urlsplit(url).path.startswith(_UPLOAD_PATH)


def stored_link(url, upload_base: str):
    """`url`, a link pasted into something stored and federated, as it is stored (plan C3): a file of ours on
    `upload_base`, the federating domain that names it (every host serves the same files); a link to a local-only host
    of ours (the onion) on the primary domain's base, as that host is never stored; any other link, a federating
    domain's of ours too, as typed: it names that domain's object, which another of our domains does not serve (the
    404 rule). A value that is not a link of ours comes back unchanged."""
    if not is_local_link(url):
        return url
    if is_upload_link(url):
        return _moved_to(url, upload_base)
    if federating_domain_of_url(url) is None:
        return _moved_to(url, canonical_url())
    return url


def canonical_url() -> str:
    """The federation origin. It never varies with the request host."""
    return current_app.config['SERVER_URL']


def _origin(storefront) -> str:
    return f'{storefront.scheme}://{_authority(storefront)}'


def adopt_host_storefront() -> None:
    """For a response made before `resolve_storefront` ran (a limit Flask-Limiter checks in its own before_request,
    registered first): `g.storefront` from the Host header, so the after_request hooks treat it as the request's
    domain's, the onion's policy and rewriting included. An unregistered host stays unresolved: it is the primary
    domain's, as it was."""
    if 'storefront' not in g:
        storefront = domain_for_host(request.host)
        if storefront is not None:
            g.storefront = storefront


HEALTH_ENDPOINTS = frozenset({'main.health', 'main.health2'})   # probes name localhost or an internal hostname


def _bind(storefront) -> None:
    """Point this request's URL building (`url_for(_external=True)`) at `storefront`."""
    request_ctx.url_adapter = current_app.url_map.bind(_authority(storefront), script_name=request.script_root,
                                                       url_scheme=storefront.scheme)


@contextmanager
def _pinned(storefront):
    """Render under `storefront` for the duration of the block, whatever the request's Host was; the request's own
    storefront and URL adapter come back afterwards. `storefront_memo_name` reads `g.storefront`, so a memoized
    function called in the block keys its entry by the pinned domain."""
    had_storefront, before = 'storefront' in g, g.get('storefront')
    adapter = request_ctx.url_adapter
    try:   # the pin itself inside: a binding that fails is undone too
        g.storefront = storefront
        _bind(storefront)
        yield
    finally:
        request_ctx.url_adapter = adapter
        if had_storefront:
            g.storefront = before
        else:
            del g.storefront


@contextmanager
def primary_storefront():
    """Render under the primary storefront for the duration of the block, whatever the request's Host was.

    For mail with no single recipient account: one message to several admins, or to an address that has no account
    (an invite, an applicant's contact address). Mail to one account uses `home_storefront`. Ruling I1 of the
    storefront ledger, that third-party mail always names the primary domain, is replaced by recipient home
    domains (per-domain identity spec §3.2). Outside a request the primary storefront is already in effect."""
    if not has_request_context():
        yield
        return
    with _pinned(primary_domain()):
        yield


@contextmanager
def home_storefront(user):
    """Render under `user`'s home domain for the duration of the block, for mail or any message sent to that one
    account: an onion account's links name the onion, a clearnet account's its own domain even when an onion
    request triggered the send. Outside a request (a cron job) a request context for the domain is pushed, so
    `url_for(_external=True)` names it there too."""
    with domain_storefront(user.home_domain()):
        yield


@contextmanager
def domain_storefront(domain: DomainInfo):
    """Render under `domain` for the duration of the block, as `home_storefront` does for an account's home domain:
    for mail an admin chose to send from one domain (admin messaging MS6)."""
    if has_request_context():
        with _pinned(domain):
            yield
        return
    with current_app.test_request_context(base_url=_origin(domain)), _pinned(domain):
        yield


def resolve_storefront() -> Response | None:
    """First `before_request`: set `g.storefront` from the Host header, or refuse an unregistered host with 421.

    Flask 3.1 builds the request's URL adapter with SERVER_NAME as the server name, so a request on another
    registered host still routes (3.1 no longer restricts requests to SERVER_NAME) but `url_for(_external=True)`
    would name SERVER_NAME. The adapter is rebound to the storefront's own domain and scheme, so external URLs
    follow the host. SERVER_NAME itself is untouched."""
    storefront = domain_for_host(request.host)
    if storefront is None and request.endpoint in HEALTH_ENDPOINTS:
        storefront = primary_domain()   # health checks are exempt from the 421
    if storefront is None:
        return Response('Misdirected Request: this host is not served here.\n', status=421, mimetype='text/plain')
    g.storefront = storefront
    _bind(storefront)
    return None


