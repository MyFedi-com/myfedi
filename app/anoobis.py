"""The bot challenge for signed-out visitors (`ANOOBIS`): before any page (app/anoobis_gate.py, which also lists
what is not a page for a browser: federation, APIs, feeds, signing in), a signed-out browser proves some work once,
and gets a signed cookie that lets it through for PASS_MAX_AGE. Views that carry `check_anoobis` are guarded
whatever the gate says.

Crawlers that rotate through proxy addresses ask for each page from a new address with no cookies, so per-address
rate limits never see them, and they run no script. Each of their requests gets the challenge page instead of the
page they asked for, which costs the server a small template.

The work is the onion forms' proof-of-work (`app.onion_guard.verify_pow`, solved by app/static/js/onion_pow.js's
`solve`): find a nonce for which `sha256(f"{salt}:{nonce}")` starts with `bits` zero bits. Here:

- `/anoobis` serves a challenge `{salt, bits}`, signed with the app's SECRET_KEY under CHALLENGE_SALT and good for
  CHALLENGE_MAX_AGE seconds. `bits` is ANOOBIS_DIFFICULTY_MOBILE for a phone's user agent, else
  ANOOBIS_DIFFICULTY_DESKTOP; the server chooses, so a client cannot ask for the easy one by saying it is a phone
  (it can by sending a phone's user agent, which is the price of not making phones work for minutes).
- `/anoobis/pass` checks the solution and sets COOKIE to a token signed under PASS_SALT, which `passed` checks on
  every guarded page. Until this module, the page set `anoobis3=ok` itself and the guard only asked whether the
  cookie existed, so the work proved nothing and any client could skip it.

A solved challenge can be presented more than once while it is fresh, and a pass cookie can be copied to other
clients: the challenge sorts out clients that run no script and keep no cookies, which is what these crawlers are.

Not challenged: signed-in members, onion visitors (Tor Browser's safer modes turn scripts off, and every onion
visitor shares one address anyway), and the user agents in ALLOWED_AGENTS: fediverse servers fetching a link
preview, search engines and chat apps' previews. A user agent is easy to fake; those that fake one of these get the
page, as without the challenge.

**An optional classifier** (`ANOOBIS_CLASSIFIER_URL`, docs/anoobis-classifier.md) replaces ALLOWED_AGENTS with a
verdict per request: `likely-legitimate-bot` gets the page (a search engine from its published address ranges, say),
`likely-human` the challenge, and `likely-malicious` is redirected to `ANOOBIS_TARPIT_URL` when one is set (an
endless maze served by other software), else challenged. The classifier is told when the challenge is served, when
it is solved, when the challenge page's hidden link (`/anoobis/more`, disallowed in robots.txt) is followed, and when
robots.txt is served to a signed-out client, so it can keep a list of clients that never solve it or that read
robots.txt and then ask for what it disallows (each verdict says whether robots.txt disallows the requested path for
the client's user agent, `robots_disallowed`). When it cannot be reached in CLASSIFIER_TIMEOUT, ALLOWED_AGENTS
decides, as without it.
"""
from __future__ import annotations

import re
import threading
import time
from hashlib import sha256
from secrets import token_hex
from typing import NamedTuple

import httpx
from flask import current_app, render_template, request
from flask_login import current_user
from itsdangerous import BadData, TimestampSigner, URLSafeTimedSerializer

from app.extensions import get_ip_address
from app.cookies import cookie_secure
# A module import, looked up when called: usage_stats imports app.utils, which imports this module.
import app.usage_stats as usage_stats
from app.onion import is_onion_request
from app.profile_search import listed_profile_names
from app.storefront import current_storefront

COOKIE = 'anoobis3'
CHALLENGE_SALT = 'anoobis-challenge'
PASS_SALT = 'anoobis-pass'
TRAP_SALT = 'anoobis-trap'
CHALLENGE_MAX_AGE = 600
PASS_MAX_AGE = 30 * 24 * 3600
MAX_BITS = 24          # about 16 million hashes on average, as app.onion_guard.MAX_POW_DIFFICULTY
NONCE_PATTERN = re.compile(r'[0-9A-Za-z]{1,32}')
MAX_TOKEN_LENGTH = 512
MOBILE = re.compile(r'Mobi|Android|iPhone|iPad|iPod|Windows Phone')
ALLOWED_AGENTS = (
    # fediverse software fetching a link preview
    'Mastodon', 'Friendica', 'PieFed', 'Lemmy', 'Misskey', 'Sharkey', 'Iceshrimp', 'Firefish', 'Calckey', 'Catodon',
    'CherryPick', 'Foundkey', 'Cutiekey', 'Meisskey', 'Pleroma', 'Akkoma', 'GoToSocial', 'Mbin', 'Pixelfed', 'PeerTube', 'Hubzilla', 'Bridgy', 'Synapse', 'Bluesky',
    # search engines
    'Googlebot', 'GoogleOther', 'bingbot', 'Kagibot', 'DuckDuckBot', 'Applebot',
    # link previews in chat and social apps
    'FlipboardProxy', 'Discordbot', 'Slackbot', 'TelegramBot', 'WhatsApp', 'Twitterbot', 'facebookexternalhit',
    'LinkedInBot', 'Iframely',
)


class Challenge(NamedTuple):
    token: str
    salt: str
    bits: int


def _now() -> float:
    return time.time()


class _ClockSigner(TimestampSigner):
    """Token timestamps on `_now`, so a test that moves it moves token ages too."""

    def get_timestamp(self) -> int:
        return int(_now())


def _serializer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=salt, signer=_ClockSigner)


def _load(salt: str, token, max_age: int):
    """The signed body of `token`, or None for anything not signed here under `salt` within `max_age`."""
    if not isinstance(token, str) or len(token) > MAX_TOKEN_LENGTH:
        return None
    try:
        return _serializer(salt).loads(token, max_age=max_age)
    except BadData:
        return None


def leading_zero_bits(digest: bytes) -> int:
    return len(digest) * 8 - int.from_bytes(digest, 'big').bit_length()


def difficulty() -> int:
    """The bits asked of this request's browser: ANOOBIS_DIFFICULTY_MOBILE for a phone, else _DESKTOP, in 0..MAX_BITS."""
    key = 'ANOOBIS_DIFFICULTY_MOBILE' if MOBILE.search(request.user_agent.string or '') else 'ANOOBIS_DIFFICULTY_DESKTOP'
    return min(max(int(current_app.config[key]), 0), MAX_BITS)


def issue_challenge() -> Challenge:
    salt, bits = token_hex(16), difficulty()
    return Challenge(_serializer(CHALLENGE_SALT).dumps({'salt': salt, 'bits': bits}), salt, bits)


def verify(token, nonce) -> bool:
    """Whether `nonce` solves `token`: signed here, at most CHALLENGE_MAX_AGE old, no easier than this browser would be
    asked now, and `sha256(f"{salt}:{nonce}")` with at least its bits of leading zeros."""
    body = _load(CHALLENGE_SALT, token, CHALLENGE_MAX_AGE)
    if not isinstance(nonce, str) or not NONCE_PATTERN.fullmatch(nonce):
        return False
    if not (isinstance(body, dict) and isinstance(body.get('salt'), str) and type(body.get('bits')) is int):
        return False
    salt, bits = body['salt'], body['bits']
    return bits >= difficulty() and leading_zero_bits(sha256(f'{salt}:{nonce}'.encode()).digest()) >= bits


def pass_token() -> str:
    return _serializer(PASS_SALT).dumps(1)


def passed() -> bool:
    """Whether this request carries a pass cookie signed here within PASS_MAX_AGE."""
    return _load(PASS_SALT, request.cookies.get(COOKIE), PASS_MAX_AGE) == 1


def allowed_agent(user_agent: str) -> bool:
    return any(name in user_agent for name in ALLOWED_AGENTS)


# --- what a guarded page does -----------------------------------------------------------------------------------------

PAGE = 'page'
CHALLENGE = 'challenge'
TARPIT = 'tarpit'


def decision() -> str:
    """PAGE, CHALLENGE or TARPIT for this request to a guarded page."""
    if not current_app.config['ANOOBIS'] or not current_user.is_anonymous:
        return PAGE
    if is_onion_request() or passed():
        return PAGE
    verdict = classifier_verdict() if classifier_configured() else None
    if verdict is None:
        return PAGE if allowed_agent(request.user_agent.string or '') else CHALLENGE
    usage_stats.record_verdict(verdict)
    if verdict.cls == LEGIT:
        return PAGE
    if verdict.cls == MALICIOUS and tarpit_url():
        return TARPIT
    return CHALLENGE


ANCIENT = 'ancient-browser'   # the classifier's signal for a browser too far out of date to be anyone's
# Open to every client, and what password guessers and account scanners ask for: here the classifier may name any signal
SIGN_IN = frozenset({'auth.login', 'auth.register'})


def ancient_elsewhere() -> bool:
    """Whether this request, which `decision` is not asked about (a page the challenge leaves open, such as signing in,
    the about page, the APIs and federation, or any request but a GET or HEAD), comes from an ancient browser: one the
    classifier's `/v1/ancient` says no person still runs, which goes to the tarpit there too. Asked only with a
    classifier and a tarpit, of a signed-out client with no pass and no token whose user agent names a browser
    (`Mozilla/`), so other servers and apps, which name themselves, cost no call. On the sign-in and sign-up pages
    (`SIGN_IN`) it is asked of every user agent, and any signal it answers with sends the client to the tarpit, not
    only an ancient browser's. Any failure lets the request through, as a classifier's absence does. A request sent
    to the tarpit is counted as a verdict with those signals."""
    if not (classifier_configured() and tarpit_url()):
        return False
    if is_onion_request() or passed() or request.headers.get('Authorization'):
        return False
    sign_in = request.endpoint in SIGN_IN
    if not sign_in and not (request.user_agent.string or '').startswith('Mozilla/'):
        return False
    answer = ask_classifier('ancient')
    if answer is None:
        return False
    if answer.get('ancient') is True:
        signals = (ANCIENT,)
    else:
        signals = clean_signals(answer.get('signals')) if sign_in else ()
    if not signals:
        return False
    usage_stats.record_verdict(Verdict(MALICIOUS, signals))
    return True


def challenge_needed() -> bool:
    """Whether this request is sent somewhere other than the page it asked for."""
    return decision() != PAGE


# --- the optional classifier (docs/anoobis-classifier.md) -------------------------------------------------------------

HUMAN = 'likely-human'
LEGIT = 'likely-legitimate-bot'
MALICIOUS = 'likely-malicious'
CLASSES = (HUMAN, LEGIT, MALICIOUS)
SIGNAL = re.compile(r'[a-z][a-z-]{0,39}')
MAX_SIGNALS = 8
CLASSIFIER_TIMEOUT = 0.25   # seconds; a slower answer counts as none
LOG_EVERY_SECONDS = 60

_client: httpx.Client | None = None
_client_lock = threading.Lock()
_last_logged: float | None = None


class Verdict(NamedTuple):
    cls: str
    signals: tuple[str, ...]


def classifier_configured() -> bool:
    return bool(current_app.config.get('ANOOBIS_CLASSIFIER_URL'))


def tarpit_url() -> str:
    return current_app.config.get('ANOOBIS_TARPIT_URL') or ''


def _http() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(timeout=CLASSIFIER_TIMEOUT, follow_redirects=False)
        return _client


# The request headers sent to the classifier (docs/anoobis-classifier.md): field -> header. The last six are for its
# header consistency checks, which only count for now.
CLASSIFIER_HEADERS = {'sec_fetch_mode': 'Sec-Fetch-Mode', 'sec_ch_ua': 'Sec-CH-UA', 'accept_language': 'Accept-Language',
                      'sec_fetch_site': 'Sec-Fetch-Site', 'sec_fetch_dest': 'Sec-Fetch-Dest',
                      'sec_ch_ua_platform': 'Sec-CH-UA-Platform', 'sec_ch_ua_mobile': 'Sec-CH-UA-Mobile',
                      'accept': 'Accept', 'accept_encoding': 'Accept-Encoding'}
MAX_USER_AGENT = 1024   # longer values are cut, so the body stays well under the classifier's limit
MAX_HEADER = 512


def _payload() -> dict:
    headers = request.headers
    payload = {'address': get_ip_address(), 'user_agent': (request.user_agent.string or '')[:MAX_USER_AGENT]}
    payload.update({field: headers.get(header, '')[:MAX_HEADER] for field, header in CLASSIFIER_HEADERS.items()})
    payload['secure'] = cookie_secure(current_app.config.get('SESSION_COOKIE_SECURE'))
    payload['disallowed'] = robots_disallowed(request.user_agent.string or '', request.path)
    payload['sign_in'] = request.endpoint in SIGN_IN
    return payload


def ask_classifier(action: str) -> dict | None:
    """POST this request's details to the classifier's /v1/<action>; its JSON object, or None when it is not
    configured, not reachable within CLASSIFIER_TIMEOUT, or answers anything but a 200 with an object. A failure is
    logged at most every LOG_EVERY_SECONDS, so an outage does not flood the log."""
    global _last_logged
    base = current_app.config.get('ANOOBIS_CLASSIFIER_URL')
    if not base:
        return None
    try:
        response = _http().post(f'{base.rstrip("/")}/v1/{action}', json=_payload(), headers={
            'Authorization': f'Bearer {current_app.config.get("ANOOBIS_CLASSIFIER_TOKEN") or ""}'})
        answer = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        answer, problem = None, type(e).__name__
    else:
        problem = None if isinstance(answer, dict) else f'status {response.status_code}'
    if problem is None and isinstance(answer, dict):
        return answer
    now = _now()
    if _last_logged is None or now - _last_logged >= LOG_EVERY_SECONDS:
        _last_logged = now
        current_app.logger.warning(f'anoobis classifier /v1/{action}: {problem}')
    return None


def clean_signals(signals) -> tuple[str, ...]:
    """The well-formed signal names in a classifier's answer, at most MAX_SIGNALS; none when it is not a list."""
    if not isinstance(signals, list):
        return ()
    return tuple(signal for signal in signals if isinstance(signal, str) and SIGNAL.fullmatch(signal))[:MAX_SIGNALS]


def classifier_verdict() -> Verdict | None:
    answer = ask_classifier('verdict')
    if answer is None or answer.get('class') not in CLASSES or not isinstance(answer.get('signals'), list):
        return None
    return Verdict(answer['class'], clean_signals(answer['signals']))


def note_challenged():
    """The challenge page was served to a signed-out visitor."""
    if classifier_configured():
        ask_classifier('challenged')


def note_passed():
    """A signed-out visitor solved the challenge: the classifier is told, and the admin home counts it."""
    if classifier_configured():
        ask_classifier('passed')
        usage_stats.record_challenge_passed()


def _client_tag() -> str:
    """This client, as the keyed hash of its address with its user agent: what binds a trap link to the client the
    challenge page was served to."""
    material = f'{usage_stats.address_digest(get_ip_address()) or ""}|{request.user_agent.string or ""}'
    return sha256(material.encode()).hexdigest()[:32]


def trap_token() -> str:
    """The hidden link's token: signed, for this client, good for CHALLENGE_MAX_AGE. A copy of the link shared
    elsewhere (posted to the fediverse, say) does nothing for anyone else: fetching it is a 404, not a listing."""
    return _serializer(TRAP_SALT).dumps(_client_tag())


def trap_token_valid(token) -> bool:
    return _load(TRAP_SALT, token, CHALLENGE_MAX_AGE) == _client_tag()


def note_robots():
    """robots.txt was served to a signed-out client."""
    if classifier_configured():
        ask_classifier('robots')


# --- robots.txt --------------------------------------------------------------------------------------------------------

ROBOTS_CACHE_SECONDS = 300
# storefront domain -> (expires, parsed groups), for this process: each domain's robots.txt allows its own members'
# profiles (app/profile_search.py), so one domain's copy never answers for another
_robots: dict[str, tuple[float, list]] = {}


def robots_text() -> str:
    return render_template('robots.txt', use_rsl=not current_app.config['ALLOW_AI_CRAWLERS'], tarpit=tarpit_url(),
                           profile_names=listed_profile_names())


def parse_robots(text: str) -> list[tuple[tuple[str, ...], list[tuple[bool, str]]]]:
    """robots.txt's groups: (user agent tokens, lower case; [(allowed, path pattern)]). Consecutive User-agent lines
    share a group; any other line ends the list of agents, so the next User-agent starts a new group (RFC 9309)."""
    groups: list[tuple[tuple[str, ...], list[tuple[bool, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] | None = None
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        field, sep, value = line.partition(':')
        if not sep:
            continue
        field, value = field.strip().lower(), value.strip()
        if field == 'user-agent':
            if rules is not None:
                groups.append((tuple(agents), rules))
                agents, rules = [], None
            agents.append(value.lower())
        elif agents:
            if rules is None:
                rules = []
            if field in ('allow', 'disallow') and value:
                rules.append((field == 'allow', value))
    if agents:
        groups.append((tuple(agents), rules or []))
    return groups


def _pattern_matches(pattern: str, path: str) -> bool:
    anchored = pattern.endswith('$')
    regex = '.*'.join(re.escape(part) for part in pattern.rstrip('$').split('*'))
    return re.match(regex + ('$' if anchored else ''), path) is not None


def disallowed_by(groups, user_agent: str, path: str) -> bool:
    """Whether `groups` disallow `path` for `user_agent`: the groups whose token is the longest found in the user
    agent, else the `*` groups; then the longest matching rule wins, Allow on a tie (RFC 9309)."""
    agent = user_agent.lower()
    best, chosen = 0, []
    for tokens, rules in groups:
        length = max((len(token) for token in tokens if token != '*' and token in agent), default=0)
        if length > best:
            best, chosen = length, list(rules)
        elif length and length == best:
            chosen += rules
    if not best:
        chosen = [rule for tokens, rules in groups if '*' in tokens for rule in rules]
    matches = [(len(pattern), allowed) for allowed, pattern in chosen if _pattern_matches(pattern, path)]
    return bool(matches) and not max(matches)[1]


def robots_disallowed(user_agent: str, path: str) -> bool:
    """Whether this site's robots.txt disallows `path` for `user_agent`; parsed at most every ROBOTS_CACHE_SECONDS."""
    domain = current_storefront().domain
    now = _now()
    cached = _robots.get(domain)
    if cached is None or now >= cached[0]:
        cached = _robots[domain] = (now + ROBOTS_CACHE_SECONDS, parse_robots(robots_text()))
    return disallowed_by(cached[1], user_agent, path)


def note_trap() -> bool:
    """The hidden link was followed; whether to send the client to the tarpit. A verified crawler is not (the
    classifier answers listed: false); with no answer, the client is a crawler that ignored robots.txt anyway."""
    answer = ask_classifier('trap')
    return answer is None or answer.get('listed') is True


def note_honeypot() -> bool:
    """A signed-out client followed the site's honeypot link (`/honey`, hidden in pages and disallowed in
    robots.txt); whether to send it to the tarpit. The classifier is told as for the challenge page's hidden link, on
    the first visit: crawler fleets fetch it once per address, so the honeypot's own ban, after three visits, never
    comes. Not told, and not trapped, whenever a person's browser may have been made to ask: no classifier
    configured; a visitor with a pass (never asked about anyway, as `/anoobis/more` sends them home); a request
    another site's page caused (Sec-Fetch-Site cross-site or same-site: a link, an iframe, a script or a redirect
    there, which would otherwise get the visitor listed); or a link on this site that the user clicked (same-origin
    with Sec-Fetch-User ?1: a `/honey` link in a post; the hidden one cannot be clicked). What is left is what
    crawlers send: no fetch headers, or a navigation from no page at all (a list of URLs).
    """
    if not classifier_configured() or passed():
        return False
    headers = request.headers
    site = headers.get('Sec-Fetch-Site')
    if site in ('cross-site', 'same-site'):
        return False
    if site == 'same-origin' and headers.get('Sec-Fetch-User') == '?1':
        return False
    return note_trap()
