"""Basic usage statistics for the admin home page: how many anonymous visitors and how many signed-in users the instance
saw in the last 24 hours, and which browsers and apps the anonymous visitors used.

Users seen are counted from `user.last_seen` (`app.onion.stamp_activity`). Anonymous visitors are unique client
addresses that loaded a page signed out and did not sign in from there in the same window: |anonymous ∪ signed in| -
|signed in|. `record_visit` (an after_request hook) keeps, per UTC hour, Redis HyperLogLogs of both sets of addresses,
and per browser or app family (`agent_family`) one of addresses and a count of page views.

Most signed-out "visitors" are crawlers that rotate through proxy addresses, so more is counted beside them:

- **Ran the page's script.** A signed-out page loads app/static/js/usage_beacon.js, which POSTs to `/usage/script` at
  most once an hour per browser (`record_script_run`): most likely a person. One rule, `is_visit`, decides both whether
  a page carries the script and whether it counts as a visit.
- **Turned away by the bot challenge.** With `ANOOBIS` on (app/anoobis.py), the addresses served the challenge page,
  which is not a visit. Those that never solved it, |anonymous ∪ challenged| - |anonymous|, are what it stopped.
- **Followed the honeypot link.** `/honey` (app/main/routes.py `honey_pot`), hidden in pages and disallowed in
  robots.txt: crawlers, counted by `record_trap_hit` and never as page views.
- **Fediverse servers sent to the login page.** A server that asks, signed out, for a page needing an account is
  redirected, and its users see the login page in the link's preview. Counted by fediverse family and the Flask
  endpoint asked for (`LOGIN_REDIRECTS_KEY`), never the URL or the address.
- **Solved the bot challenge**, by the name the client gives itself (`solver`): a browser, or software that says it is
  software. Crawlers that say so are no visitors, so the other counts never show that one runs scripts and gets through.

HyperLogLogs, not sets: at most 12 KB each at a standard error of 0.81%, where sets of rotating addresses would fill the
cache Redis and push out the app's cache. `keep_window_warm` touches the window's keys so that Redis does not evict
them. The names kept an hour are capped (AGENTS_PER_HOUR, PAGES_PER_HOUR, LOGIN_REDIRECTS_PER_HOUR, SOLVERS_PER_HOUR)
and the rest count under OTHER, so a client inventing user agents cannot grow the keyspace.

A kind of page is its Flask endpoint; a CMS page, which the 404 handler serves (`mark_cms_page`), is CMS_PAGE, and a
page with no endpoint otherwise is NO_AGENT.

Privacy: no address is stored. Each is reduced to a keyed hash (HMAC-SHA256 with the app's SECRET_KEY, truncated to 128
bits), an IPv6 address to its /64 first, and only that hash goes into a HyperLogLog, which keeps no element at all.
Everything expires an hour after it leaves the window. An onion request has no address of its own and is not counted.

Not counted as visitors: crawlers that say so in their user agent (`app.utils.is_bot`), the uptime endpoints
(`NOT_PAGES`), and anything but a GET answered 200 with an HTML page. An error page says so itself (`mark_error_page`),
since its frame is rendered before its status is set.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import time
import warnings
from datetime import datetime, timedelta
from typing import NamedTuple
from urllib.parse import urlsplit

from flask import current_app, request, url_for
from flask_login import current_user
from redis import RedisError
from sqlalchemy import text
from ua_parser import parse as parse_user_agent

import app.extensions as app_pkg
from app.extensions import db
from app.clock import utcnow
# A module import, looked up when called: app.utils imports app.anoobis, which imports this module.
import app.utils as utils

WINDOW_HOURS = 24
ANON_KEY = 'usage:hll:anon:{hour}'
SIGNED_IN_KEY = 'usage:hll:signed-in:{hour}'
AGENT_KEY = 'usage:hll:agent:{hour}:{agent}'
VIEWS_KEY = 'usage:views:{hour}'   # a hash: family -> page views that hour
PAGES_KEY = 'usage:pages:{hour}'   # a hash: Flask endpoint (the kind of page, never its URL) -> page views that hour
AGENT_PAGES_KEY = 'usage:agent-pages:{hour}:{agent}'   # PAGES_KEY's counts for one family
SCRIPT_KEY = 'usage:hll:script:{hour}'
SCRIPT_AGENT_KEY = 'usage:hll:script-agent:{hour}:{agent}'
CHALLENGED_KEY = 'usage:hll:challenged:{hour}'
CHALLENGE_ENDPOINT = 'main.anoobis'
HONEYPOT_ENDPOINT = 'main.honey_pot'
# Per request, not on `g`: an app context, and so `g`, can outlive one request (a test client's requests share it)
ERROR_PAGE = 'pyfedi.usage.error_page'   # mark_error_page: this request's page is an error page
BEACON_SHOWN = 'pyfedi.usage.beacon_shown'   # usage_beacon: this request's page frame loaded the beacon
CMS_PAGE_SERVED = 'pyfedi.usage.cms_page'   # mark_cms_page: the 404 handler is serving a CMS page for this path
NOT_PAGES = ('main.health', 'main.health2')   # answered with an empty or one-word text/html body for uptime monitors
TRAP_KEY = 'usage:hll:trap:{hour}'   # addresses that followed the honeypot link
TRAP_HITS_KEY = 'usage:trap-hits:{hour}'   # a counter: honeypot requests that hour
# a hash: "<fediverse family>\t<endpoint>" -> that hour's signed-out requests from it redirected to the login page
LOGIN_REDIRECTS_KEY = 'usage:login-redirects:{hour}'
LOGIN_ENDPOINT = 'auth.login'
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
VERDICTS_KEY = 'usage:verdicts:{hour}'   # a hash: "class:<name>", "signal:<class>:<name>" or "event:passed" -> requests
VERDICT_CLASS_KEY = 'usage:hll:verdict:{hour}:{cls}'   # addresses given that class, or that solved the challenge
VERDICT_CLASSES = ('likely-human', 'likely-legitimate-bot', 'likely-malicious')   # app.anoobis.CLASSES
PASSED = 'passed'   # beside the classes: signed-out visitors who solved the challenge while a classifier was asked
VERDICT_ROWS = VERDICT_CLASSES + (PASSED,)
VERDICT_FIELDS_PER_HOUR = 60
SOLVES_KEY = 'usage:solves:{hour}'   # a hash: "<BOT or BROWSER>\t<name>" -> challenges solved that hour
SOLVER_KEY = 'usage:hll:solver:{hour}:{solver}'   # addresses, per field of SOLVES_KEY
BOT = 'bot'           # a solver that says it is software
BROWSER = 'browser'   # a solver that says it is a browser
SOLVER_KINDS = (BOT, BROWSER)
SOLVERS_PER_HOUR = 50
SOLVERS_SHOWN = 20   # of each kind
TTL_SECONDS = (WINDOW_HOURS + 1) * 3600   # a bucket outlives the window by an hour, so the window is always whole
DIGEST_BYTES = 16
AGENTS_PER_HOUR = 50
OTHER = 'Other'
NO_AGENT = '(none)'
CMS_PAGE = 'cms_page'   # a CMS page matches no route, so its request has no endpoint
AGENTS_SHOWN = 20
PAGES_PER_HOUR = 50
PAGES_SHOWN = 15
WARM_EVERY_SECONDS = 300
LOGIN_REDIRECTS_PER_HOUR = 50
LOGIN_REDIRECTS_SHOWN = 15

# Fediverse software fetching a page (a link preview, mostly) names itself, often inside another client's product token
# ("http.rb/5.1.1 (Mastodon/4.3.0; +https://example.com/)"), which ua-parser reads as no browser. Misskey's forks name
# themselves in place of Misskey.
FEDIVERSE = ('Mastodon', 'Misskey', 'Sharkey', 'Iceshrimp', 'Iceshrimp.NET', 'Firefish', 'Calckey', 'Catodon',
             'CherryPick', 'Foundkey', 'Cutiekey', 'Meisskey', 'Pleroma', 'Akkoma', 'Lemmy', 'PieFed', 'Mbin',
             'Friendica', 'Hubzilla', 'GoToSocial', 'Pixelfed', 'PeerTube', 'BookWyrm', 'WriteFreely')
FEDIVERSE_SUFFIX = ' (fediverse)'   # agent_family's mark on a family that is fediverse software
PRODUCT = re.compile(r'[A-Za-z][A-Za-z0-9._-]{0,39}')
AGENT_LENGTH = 80
# How software names itself in a user agent, which may otherwise be a browser's: "ExampleBot/1.0", or "(compatible;
# Example/1.0)". A bot's token is followed by a version, a separator or the end, never a space: "CUBOT X30" is a phone.
LINK = re.compile(r'(?:https?://|mailto:)[^\s;,()]*', re.IGNORECASE)
BOT_TOKEN = re.compile(r'\b[A-Za-z0-9._-]{0,40}(?:bot|crawler|spider|externalagent)[A-Za-z0-9_-]{0,20}(?=[/;,)]|$)',
                       re.IGNORECASE)
COMPATIBLE = re.compile(r'\(compatible;\s*(?!MSIE)([A-Za-z][A-Za-z0-9._-]{0,39})')

_last_warmed: float | None = None   # per process: when keep_window_warm last ran (time.monotonic); None: not yet


class AgentUsage(NamedTuple):
    """One browser or app family's row on the admin home page. The two counts of addresses are approximate."""
    agent: str
    addresses: int
    ran_script: int   # of those addresses, how many ran the page's script
    page_views: int
    pages: tuple[tuple[str, int], ...] = ()   # per kind of page, the most first


class SolverUsage(NamedTuple):
    """One browser's or bot's row among the solved challenges on the admin home page. `addresses` is approximate."""
    kind: str   # one of SOLVER_KINDS
    name: str
    solves: int
    addresses: int


class AnonymousUsage(NamedTuple):
    """What `anonymous_usage_24h` answers. Every count of addresses is approximate; `verdicts` and `verdict_addresses`
    stay empty without a classifier.
    """
    visitors: int
    ran_script: int   # visitors whose browser ran the page's script
    turned_away: int  # addresses served the bot challenge that got no page
    page_views: int
    hours: int        # how many of the window's hours had anything recorded
    agents: list[AgentUsage]   # the most page views first, at most AGENTS_SHOWN
    # requests per class and per signal, and addresses per class
    verdicts: dict[str, int] = {}
    verdict_addresses: dict[str, int] = {}
    # the kinds of page served (Flask endpoints), the most page views first, at most PAGES_SHOWN
    pages: list[tuple[str, int]] = []
    # the honeypot link: crawlers, counted apart from the visitors
    trap_hits: int = 0
    trap_addresses: int = 0
    # (family, endpoint asked for, requests), the most first, at most LOGIN_REDIRECTS_SHOWN
    login_redirects: list[tuple[str, str, int]] = []
    # solved challenges: bots then browsers, the most solves first, at most SOLVERS_SHOWN of each; and every solve per kind
    solvers: list[SolverUsage] = []
    solves: dict[str, int] = {}


def hour_bucket(now: datetime) -> str:
    """The UTC hour `now` is in, as the keys name it."""
    return now.strftime('%Y%m%d%H')


def window_buckets(now: datetime) -> list[str]:
    """The hour `now` is in and the 23 before it: the last 23 to 24 hours, depending on how far into the hour."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    return [hour_bucket(hour - timedelta(hours=offset)) for offset in range(WINDOW_HOURS)]


def address_digest(address: str) -> str | None:
    """The keyed hash counted for `address`; None for no address or one that does not parse."""
    try:
        parsed = ipaddress.ip_address(address.strip())
    except ValueError:
        return None
    if parsed.version == 6:
        if parsed.ipv4_mapped:
            parsed = parsed.ipv4_mapped
        else:
            parsed = ipaddress.ip_network(f'{parsed}/64', strict=False).network_address
    key = current_app.config['SECRET_KEY']
    key = key.encode() if isinstance(key, str) else key
    return hmac.new(key, parsed.packed, hashlib.sha256).hexdigest()[:DIGEST_BYTES * 2]


def agent_family(user_agent: str) -> str:
    """A browser or app family for `user_agent`, coarse enough to group by: the fediverse software named in it, else the
    browser, its major version and the operating system ("Chrome 131 / Windows"), else its first product token ("curl"),
    else OTHER; NO_AGENT for none."""
    user_agent = (user_agent or '').strip()
    if not user_agent:
        return NO_AGENT
    lowered = user_agent.lower()
    for software in FEDIVERSE:
        name = software.lower()
        # "Mastodon/4.3.0" anywhere, or first and followed by a space: "Friendica 'Yellow Archangel' 2024.12-1576; ..."
        if name + '/' in lowered or lowered.startswith(name + ' '):
            return software + FEDIVERSE_SUFFIX
    parsed = parse_user_agent(user_agent)
    browser, system = parsed.user_agent, parsed.os
    if browser is not None and browser.family != 'Other':
        family = browser.family + (f' {browser.major}' if browser.major else '')
        if system is not None and system.family != 'Other':
            family += f' / {system.family}'
        return family[:AGENT_LENGTH]
    product = PRODUCT.match(user_agent)
    return product.group(0) if product else OTHER


def solver(user_agent: str) -> tuple[str, str]:
    """Who a client that solved the challenge says it is: (BOT, its name) for one that names itself a bot, links to its
    operator or does not claim to be a browser, else (BROWSER, its `agent_family`). Ask it only for solved challenges:
    visitors are told from crawlers by `app.utils.is_bot`."""
    user_agent = (user_agent or '').strip()
    family = agent_family(user_agent)
    if family.endswith(FEDIVERSE_SUFFIX):
        return BOT, family
    unlinked = LINK.sub('', user_agent)
    token = BOT_TOKEN.search(unlinked)
    if token:
        return BOT, token.group(0)
    compatible = COMPATIBLE.search(unlinked)
    if compatible:
        return BOT, compatible.group(1)
    if unlinked != user_agent or not user_agent.startswith(('Mozilla/', 'Opera/')):
        return BOT, agent_family(unlinked)
    return BROWSER, family


def mark_error_page() -> None:
    """Say that this request's page is an error page, so not a visit. Call it before the page's frame renders, which is
    before its status is set, so that the frame leaves the usage beacon out (`is_visit`)."""
    request.environ[ERROR_PAGE] = True


def mark_cms_page() -> None:
    """The 404 handler is answering with a CMS page (or a members-only CMS page's way to the login page): the request
    matched no route, so `page_kind` names it CMS_PAGE in place of an endpoint."""
    request.environ[CMS_PAGE_SERVED] = True


def page_kind() -> str | None:
    """The kind of page this request asked for: its Flask endpoint, CMS_PAGE for a CMS page, or None."""
    if request.endpoint is None and request.environ.get(CMS_PAGE_SERVED):
        return CMS_PAGE
    return request.endpoint


def is_visit() -> bool:
    """Whether this request, answered with a page, counts as an anonymous visit: a signed-out GET for a page (not the
    bot challenge, the honeypot, an uptime check or an error page) from a client with an address that does not say it is
    a crawler, while Redis can count it. The page frames ask it (`usage_beacon`), and `record_visit` once the page is
    answered."""
    if not current_user.is_anonymous or request.method != 'GET':
        return False
    if request.endpoint in NOT_PAGES or request.endpoint in (CHALLENGE_ENDPOINT, HONEYPOT_ENDPOINT):
        return False
    if request.environ.get(ERROR_PAGE) or app_pkg.redis_client is None:
        return False
    if utils.is_bot(request.user_agent.string or ''):
        return False
    return address_digest(app_pkg.get_ip_address()) is not None


class BeaconOnErrorPage(UserWarning):
    """A page carried the usage beacon and answered other than 200: its view sets an error status after rendering
    its frame, and must call `mark_error_page` first, or the beacon counts a script run its visit did not."""


def usage_beacon() -> bool:
    """The page frames' question: whether to load the usage beacon (`is_visit`). A frame that loads it is noted, so
    `record_visit` can check the page was answered 200."""
    shown = is_visit()
    if shown:
        request.environ[BEACON_SHOWN] = True
    return shown


def counts_as_page_view(response) -> bool:
    """A visit (`is_visit`) answered 200 with an HTML page."""
    return response.status_code == 200 and response.mimetype == 'text/html' and is_visit()


def challenge_served(response) -> bool:
    """Whether this request was answered with the bot challenge page."""
    return request.endpoint == CHALLENGE_ENDPOINT and request.method == 'GET' and response.status_code == 200


def sent_to_login(response) -> bool:
    """Whether this GET or HEAD was answered with a redirect to the login page."""
    if request.method not in ('GET', 'HEAD') or response.status_code not in REDIRECT_STATUSES:
        return False
    return urlsplit(response.location or '').path == url_for(LOGIN_ENDPOINT)


def record_visit(response):
    """after_request: note the client's address as signed in; or, signed out, as served the bot challenge, or for an
    HTML page as anonymous with its browser or app family, or, for fediverse software, a redirect to the login page. A
    Redis failure is logged. Warns BeaconOnErrorPage when a page carried the beacon and was not answered 200."""
    if request.environ.get(BEACON_SHOWN) and response.status_code != 200:
        warnings.warn(f'{request.endpoint} answered {response.status_code} with the usage beacon: call '
                      f'usage_stats.mark_error_page() before rendering it', BeaconOnErrorPage, stacklevel=2)
    redis = app_pkg.redis_client
    if redis is None:
        return response
    signed_in = current_user.is_authenticated
    if not signed_in and request.endpoint == HONEYPOT_ENDPOINT:
        return response   # honey_pot counts its own hits (record_trap_hit): a crawler's, not a visitor's page
    if not signed_in and sent_to_login(response):
        agent = agent_family(request.user_agent.string)
        if agent.endswith(FEDIVERSE_SUFFIX):
            try:
                record_login_redirect(redis, hour_bucket(utcnow()), agent, page_kind())
            except RedisError as e:
                current_app.logger.warning(f'usage stats: could not record a redirect to the login page: {e}')
        return response
    challenged = not signed_in and challenge_served(response)
    if not signed_in and not challenged and not counts_as_page_view(response):
        return response
    digest = address_digest(app_pkg.get_ip_address())
    if digest is None:
        return response
    now = utcnow()
    hour = hour_bucket(now)
    try:
        if signed_in:
            pipe = redis.pipeline(transaction=False)
            pipe.pfadd(SIGNED_IN_KEY.format(hour=hour), digest)
            pipe.expire(SIGNED_IN_KEY.format(hour=hour), TTL_SECONDS)
            pipe.execute()
        elif challenged:
            pipe = redis.pipeline(transaction=False)
            pipe.pfadd(CHALLENGED_KEY.format(hour=hour), digest)
            pipe.expire(CHALLENGED_KEY.format(hour=hour), TTL_SECONDS)
            pipe.execute()
        else:
            record_page_view(redis, hour, digest, agent_family(request.user_agent.string), page_kind())
        keep_window_warm(redis, now)
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not record a visit: {e}')
    return response


def record_page_view(redis, hour: str, digest: str, agent: str, endpoint: str | None = None) -> None:
    """Count one anonymous page view: its address, its family and its kind of page. Past an hour's caps a new family or
    kind counts under OTHER. Raises RedisError.
    """
    views = VIEWS_KEY.format(hour=hour)
    pages = PAGES_KEY.format(hour=hour)
    page = endpoint or NO_AGENT
    pipe = redis.pipeline(transaction=False)
    pipe.hexists(views, agent)
    pipe.hlen(views)
    pipe.hexists(pages, page)
    pipe.hlen(pages)
    known, families, page_known, kinds = pipe.execute()
    if not known and families >= AGENTS_PER_HOUR:
        agent = OTHER   # two requests may both take the last place: the cap is approximate, and that is enough
    if not page_known and kinds >= PAGES_PER_HOUR:
        page = OTHER
    agent_pages = AGENT_PAGES_KEY.format(hour=hour, agent=agent)
    keys = (ANON_KEY.format(hour=hour), AGENT_KEY.format(hour=hour, agent=agent), views, pages, agent_pages)
    pipe = redis.pipeline(transaction=False)
    pipe.pfadd(keys[0], digest)
    pipe.pfadd(keys[1], digest)
    pipe.hincrby(views, agent, 1)
    pipe.hincrby(pages, page, 1)
    pipe.hincrby(agent_pages, page, 1)
    for key in keys:
        pipe.expire(key, TTL_SECONDS)
    pipe.execute()


def record_login_redirect(redis, hour: str, agent: str, endpoint: str | None) -> None:
    """Count one redirect to the login page for fediverse software `agent` that asked for `endpoint`."""
    key = LOGIN_REDIRECTS_KEY.format(hour=hour)
    field = f'{agent}\t{endpoint or NO_AGENT}'
    pipe = redis.pipeline(transaction=False)
    pipe.hexists(key, field)
    pipe.hlen(key)
    known, pairs = pipe.execute()
    if not known and pairs >= LOGIN_REDIRECTS_PER_HOUR:
        field = f'{agent}\t{OTHER}'   # approximate, as record_page_view's caps
    pipe = redis.pipeline(transaction=False)
    pipe.hincrby(key, field, 1)
    pipe.expire(key, TTL_SECONDS)
    pipe.execute()


def record_script_run() -> None:
    """`/usage/script`: a signed-out browser ran the page's script. Counted under its family, or OTHER when that family
    has no page views kept this hour. A Redis failure is logged."""
    redis = app_pkg.redis_client
    if redis is None or current_user.is_authenticated:
        return
    digest = address_digest(app_pkg.get_ip_address())
    if digest is None:
        return
    hour = hour_bucket(utcnow())
    agent = agent_family(request.user_agent.string)
    try:
        if not redis.hexists(VIEWS_KEY.format(hour=hour), agent):
            agent = OTHER
        keys = (SCRIPT_KEY.format(hour=hour), SCRIPT_AGENT_KEY.format(hour=hour, agent=agent))
        pipe = redis.pipeline(transaction=False)
        for key in keys:
            pipe.pfadd(key, digest)
            pipe.expire(key, TTL_SECONDS)
        pipe.execute()
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not record a script run: {e}')


def record_trap_hit() -> None:
    """`/honey`: a signed-out client followed the honeypot link. Counted apart from the anonymous visitors, with its
    address. A Redis failure is logged."""
    redis = app_pkg.redis_client
    if redis is None:
        return
    digest = address_digest(app_pkg.get_ip_address())
    if digest is None:
        return
    hour = hour_bucket(utcnow())
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.pfadd(TRAP_KEY.format(hour=hour), digest)
        pipe.incr(TRAP_HITS_KEY.format(hour=hour))
        for key in (TRAP_KEY.format(hour=hour), TRAP_HITS_KEY.format(hour=hour)):
            pipe.expire(key, TTL_SECONDS)
        pipe.execute()
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not record a honeypot hit: {e}')


def record_verdict(verdict) -> None:
    """Count a classifier's verdict on a signed-out request (app/anoobis.py): the request under its class and under each
    signal within that class, and its address under its class. At most VERDICT_FIELDS_PER_HOUR names an hour are kept. A
    Redis failure is logged."""
    if verdict.cls not in VERDICT_CLASSES:
        return
    _record_verdict_fields([f'class:{verdict.cls}'] + [f'signal:{verdict.cls}:{signal}' for signal in verdict.signals], verdict.cls,
                           'a verdict')


def record_challenge_passed() -> None:
    """A signed-out visitor solved the challenge while a classifier is configured: count it, and its address, beside the
    classes, and under the name it gives itself. The classifier's likely-human means only "not identified"; whoever
    solves it runs scripts, as people's browsers and some crawlers do."""
    _record_verdict_fields([f'event:{PASSED}'], PASSED, 'a solved challenge')
    _record_solver()


def _record_solver() -> None:
    """Count this request's solved challenge and its address under its `solver`. Past SOLVERS_PER_HOUR names a new one
    counts under OTHER of its kind. A Redis failure is logged."""
    redis = app_pkg.redis_client
    if redis is None:
        return
    hour = hour_bucket(utcnow())
    solves = SOLVES_KEY.format(hour=hour)
    kind, name = solver(request.user_agent.string)
    field = f'{kind}\t{name}'
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.hexists(solves, field)
        pipe.hlen(solves)
        known, names = pipe.execute()
        if not known and names >= SOLVERS_PER_HOUR:
            field = f'{kind}\t{OTHER}'   # approximate, as record_page_view's caps
        pipe = redis.pipeline(transaction=False)
        pipe.hincrby(solves, field, 1)
        pipe.expire(solves, TTL_SECONDS)
        digest = address_digest(app_pkg.get_ip_address())
        if digest is not None:
            key = SOLVER_KEY.format(hour=hour, solver=field)
            pipe.pfadd(key, digest)
            pipe.expire(key, TTL_SECONDS)
        pipe.execute()
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not record who solved a challenge: {e}')


def _record_verdict_fields(fields: list[str], row: str, what: str) -> None:
    """Count `fields` for this request, and its address under `row`. `what` names it in the log when Redis fails."""
    redis = app_pkg.redis_client
    if redis is None:
        return
    hour = hour_bucket(utcnow())
    views = VERDICTS_KEY.format(hour=hour)
    try:
        known = redis.hlen(views)
        pipe = redis.pipeline(transaction=False)
        for field in fields[:max(1, VERDICT_FIELDS_PER_HOUR - known)]:
            pipe.hincrby(views, field, 1)
        pipe.expire(views, TTL_SECONDS)
        digest = address_digest(app_pkg.get_ip_address())
        if digest is not None:
            key = VERDICT_CLASS_KEY.format(hour=hour, cls=row)
            pipe.pfadd(key, digest)
            pipe.expire(key, TTL_SECONDS)
        pipe.execute()
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not record {what}: {e}')


def keep_window_warm(redis, now: datetime) -> None:
    """Touch every key of the window, at most every WARM_EVERY_SECONDS in this process, so a full cache evicts the
    app's idle entries before the window's older hours, which nothing reads or writes until the admin home asks."""
    global _last_warmed
    # None for "never", not 0.0: time.monotonic() counts from boot, which may be moments ago
    started = time.monotonic()
    if _last_warmed is not None and started - _last_warmed < WARM_EVERY_SECONDS:
        return
    _last_warmed = started
    buckets = window_buckets(now)
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hkeys(VIEWS_KEY.format(hour=bucket))
    hourly_agents = pipe.execute()
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hkeys(SOLVES_KEY.format(hour=bucket))
    keys = []
    for bucket, solvers in zip(buckets, pipe.execute()):
        keys.append(SOLVES_KEY.format(hour=bucket))
        keys += [SOLVER_KEY.format(hour=bucket, solver=_text(field)) for field in solvers]
    for bucket, agents in zip(buckets, hourly_agents):
        keys += [ANON_KEY.format(hour=bucket), SIGNED_IN_KEY.format(hour=bucket), VIEWS_KEY.format(hour=bucket),
                 SCRIPT_KEY.format(hour=bucket), CHALLENGED_KEY.format(hour=bucket)]
        keys += [VERDICTS_KEY.format(hour=bucket), PAGES_KEY.format(hour=bucket)]
        keys += [TRAP_KEY.format(hour=bucket), TRAP_HITS_KEY.format(hour=bucket)]
        keys.append(LOGIN_REDIRECTS_KEY.format(hour=bucket))
        keys += [VERDICT_CLASS_KEY.format(hour=bucket, cls=cls) for cls in VERDICT_ROWS]
        keys += [AGENT_KEY.format(hour=bucket, agent=agent) for agent in agents]
        keys += [SCRIPT_AGENT_KEY.format(hour=bucket, agent=agent) for agent in agents]
        keys += [AGENT_PAGES_KEY.format(hour=bucket, agent=agent) for agent in agents]
    redis.touch(*keys)


def anonymous_usage_24h(now: datetime | None = None) -> AnonymousUsage | None:
    """The window's anonymous visitors, page views and families, or None when Redis cannot say."""
    redis = app_pkg.redis_client
    if redis is None:
        return None
    buckets = window_buckets(now or utcnow())
    anon = [ANON_KEY.format(hour=bucket) for bucket in buckets]
    signed_in = [SIGNED_IN_KEY.format(hour=bucket) for bucket in buckets]
    script = [SCRIPT_KEY.format(hour=bucket) for bucket in buckets]
    challenged = [CHALLENGED_KEY.format(hour=bucket) for bucket in buckets]
    trap = [TRAP_KEY.format(hour=bucket) for bucket in buckets]
    trap_hits = [TRAP_HITS_KEY.format(hour=bucket) for bucket in buckets]
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.pfcount(*anon, *signed_in)
        pipe.pfcount(*signed_in)
        pipe.pfcount(*script, *signed_in)
        pipe.pfcount(*challenged, *anon)
        pipe.pfcount(*anon)
        pipe.exists(*anon)
        pipe.pfcount(*trap)
        pipe.mget(trap_hits)
        for bucket in buckets:
            pipe.hgetall(VIEWS_KEY.format(hour=bucket))
        either, signed, script_or_signed, challenged_or_anon, anonymous, hours, trap_addresses, hourly_trap_hits, \
            *hourly_views = pipe.execute()
        views: dict[str, int] = {}
        for hour_views in hourly_views:
            for agent, count in hour_views.items():
                agent = agent.decode() if isinstance(agent, bytes) else agent
                views[agent] = views.get(agent, 0) + int(count)
        shown = sorted(views, key=lambda agent: (-views[agent], agent))[:AGENTS_SHOWN]
        pipe = redis.pipeline(transaction=False)
        for agent in shown:
            pipe.pfcount(*[AGENT_KEY.format(hour=bucket, agent=agent) for bucket in buckets])
            pipe.pfcount(*[SCRIPT_AGENT_KEY.format(hour=bucket, agent=agent) for bucket in buckets])
        counts = pipe.execute()
        kinds = _agent_pages(redis, buckets, shown)
        agents = [AgentUsage(agent, counts[2 * i], counts[2 * i + 1], views[agent], kinds[agent])
                  for i, agent in enumerate(shown)]
        verdicts, verdict_addresses = _verdicts(redis, buckets)
        pages = _pages(redis, buckets)
        login_redirects = _login_redirects(redis, buckets)
        solvers, solves = _solvers(redis, buckets)
    except RedisError as e:
        current_app.logger.warning(f'usage stats: could not count anonymous visitors: {e}')
        return None
    return AnonymousUsage(max(0, either - signed), max(0, script_or_signed - signed),
                          max(0, challenged_or_anon - anonymous), sum(views.values()), hours, agents,
                          verdicts, verdict_addresses, pages,
                          sum(int(hits) for hits in hourly_trap_hits if hits is not None), trap_addresses,
                          login_redirects, solvers, solves)


def _text(name: bytes | str) -> str:
    """A name read from Redis, whose client may or may not decode its answers."""
    return name.decode() if isinstance(name, bytes) else name


def _summed(hours) -> list[tuple[str, int]]:
    """Hourly hashes of kind of page -> page views, summed over the window, the most first."""
    counts: dict[str, int] = {}
    for hour in hours:
        for page, count in hour.items():
            page = page.decode() if isinstance(page, bytes) else page
            counts[page] = counts.get(page, 0) + int(count)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _pages(redis, buckets: list[str]) -> list[tuple[str, int]]:
    """The window's page views per kind of page (Flask endpoint), the most first, at most PAGES_SHOWN."""
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hgetall(PAGES_KEY.format(hour=bucket))
    return _summed(pipe.execute())[:PAGES_SHOWN]


def _login_redirects(redis, buckets: list[str]) -> list[tuple[str, str, int]]:
    """The window's redirects to the login page per fediverse family and endpoint asked for, the most first, at most
    LOGIN_REDIRECTS_SHOWN."""
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hgetall(LOGIN_REDIRECTS_KEY.format(hour=bucket))
    return [(*field.split('\t', 1), count) for field, count in _summed(pipe.execute())[:LOGIN_REDIRECTS_SHOWN]]


def _solvers(redis, buckets: list[str]) -> tuple[list[SolverUsage], dict[str, int]]:
    """The window's solved challenges by who solved them, bots then browsers, the most first, at most SOLVERS_SHOWN of
    each; and every solve per kind, those not listed included."""
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hgetall(SOLVES_KEY.format(hour=bucket))
    counts = _summed(pipe.execute())
    shown, totals = [], {}
    for kind in SOLVER_KINDS:
        of_kind = [(field, count) for field, count in counts if field.startswith(f'{kind}\t')]
        if of_kind:
            totals[kind] = sum(count for _field, count in of_kind)
            shown += of_kind[:SOLVERS_SHOWN]
    pipe = redis.pipeline(transaction=False)
    for field, _count in shown:
        pipe.pfcount(*[SOLVER_KEY.format(hour=bucket, solver=field) for bucket in buckets])
    addresses = pipe.execute()
    return [SolverUsage(*field.split('\t', 1), count, seen) for (field, count), seen in zip(shown, addresses)], totals


def _agent_pages(redis, buckets: list[str], agents: list[str]) -> dict[str, tuple[tuple[str, int], ...]]:
    """The window's page views per kind of page for each of `agents`, the most first. Bounded already: at most
    PAGES_PER_HOUR kinds and OTHER an hour."""
    pipe = redis.pipeline(transaction=False)
    for agent in agents:
        for bucket in buckets:
            pipe.hgetall(AGENT_PAGES_KEY.format(hour=bucket, agent=agent))
    hours = pipe.execute()
    return {agent: tuple(_summed(hours[i * len(buckets):(i + 1) * len(buckets)])) for i, agent in enumerate(agents)}


def _verdicts(redis, buckets: list[str]) -> tuple[dict[str, int], dict[str, int]]:
    """The window's verdict counts (field -> requests) and addresses per class and for solved challenges. The classes
    and solved challenges come most first, each class followed by its own signals, most first; any other field comes
    last."""
    pipe = redis.pipeline(transaction=False)
    for bucket in buckets:
        pipe.hgetall(VERDICTS_KEY.format(hour=bucket))
    for cls in VERDICT_ROWS:
        pipe.pfcount(*[VERDICT_CLASS_KEY.format(hour=bucket, cls=cls) for bucket in buckets])
    *hourly, = pipe.execute()
    counts: dict[str, int] = {}
    for hour in hourly[:len(buckets)]:
        for field, count in hour.items():
            field = field.decode() if isinstance(field, bytes) else field
            counts[field] = counts.get(field, 0) + int(count)
    by_count = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ordered: dict[str, int] = {}
    for field, count in by_count:
        kind, _sep, name = field.partition(':')
        if kind == 'signal':
            continue
        ordered[field] = count
        ordered.update((signal, n) for signal, n in by_count if signal.startswith(f'signal:{name}:'))
    ordered.update((field, n) for field, n in by_count if field not in ordered)
    addresses = {cls: count for cls, count in zip(VERDICT_ROWS, hourly[len(buckets):]) if count}
    return ordered, addresses


def users_seen_24h() -> int:
    """Local accounts, on every domain this instance hosts, that were active in the last 24 hours."""
    return db.session.execute(text(
        'SELECT COUNT(*) FROM "user" WHERE last_seen >= :since AND ap_id IS NULL '
        'AND banned IS FALSE AND deleted IS FALSE'),
        {'since': utcnow() - timedelta(hours=WINDOW_HOURS)}).scalar()
