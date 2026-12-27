"""The bot challenge for signed-out visitors (`ANOOBIS`): before any page (app/anoobis_gate.py, which also lists what is
not a page for a browser), a signed-out browser proves some work once, and gets a signed cookie that lets it through for
PASS_MAX_AGE. Views that carry `check_anoobis` are guarded whatever the gate says.

It sorts out crawlers that rotate through proxy addresses, which per-address rate limits never see: they run no script
and keep no cookies. A solved challenge can be presented again while fresh, and a pass cookie copied.

The work is the onion forms' proof-of-work (`app.onion_guard.verify_pow`, app/static/js/onion_pow.js's `solve`): a nonce
for which `sha256(f"{salt}:{nonce}")` starts with `bits` zero bits.

- `/anoobis` serves a challenge `{salt, bits}`, signed under CHALLENGE_SALT and good for CHALLENGE_MAX_AGE seconds. The
  server chooses `bits` by the user agent (`difficulty`).
- `/anoobis/pass` checks the solution and sets COOKIE to a token signed under PASS_SALT, which `passed` checks.

Not challenged: signed-in members, onion visitors (Tor Browser's safer modes turn scripts off), and the user agents in
ALLOWED_AGENTS, which are easy to fake: those that do get the page, as without the challenge.

**An optional classifier** (`ANOOBIS_CLASSIFIER_URL`, docs/anoobis-classifier.md) replaces ALLOWED_AGENTS with a verdict
per request: `likely-legitimate-bot` gets the page, `likely-human` the challenge, and `likely-malicious` is redirected
to `ANOOBIS_TARPIT_URL` when one is set, else challenged. It is told when the challenge is served, when it is solved,
when a hidden link (the challenge page's `/anoobis/more` or the site's `/honey`, disallowed in robots.txt) is followed,
and when robots.txt is served to a signed-out client. When it cannot be reached in CLASSIFIER_TIMEOUT, ALLOWED_AGENTS
decides.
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
    'Mastodon', 'Friendica', 'PieFed', 'Lemmy', 'Misskey', 'Sharkey', 'Iceshrimp', 'Firefish', 'Calckey', 'Catodon',
    'CherryPick', 'Foundkey', 'Cutiekey', 'Meisskey', 'Pleroma', 'Akkoma', 'GoToSocial', 'Mbin', 'Pixelfed', 'PeerTube', 'Hubzilla', 'Bridgy', 'Synapse', 'Bluesky',
    'Googlebot', 'GoogleOther', 'bingbot', 'Kagibot', 'DuckDuckBot', 'Applebot',
    'FlipboardProxy', 'Discordbot', 'Slackbot', 'TelegramBot', 'WhatsApp', 'Twitterbot', 'facebookexternalhit',
    'LinkedInBot', 'Iframely',
)


class Challenge(NamedTuple):
    """One challenge as the page needs it: the signed `token` to send back, and the `salt` and `bits` to work on, which
    the token also holds, so the browser cannot make its own easier.
    """
    token: str
    salt: str
    bits: int


def _now() -> float:
    """The clock every age in this module is measured on, in one place so a test can move it."""
    return time.time()


class _ClockSigner(TimestampSigner):
    """Token timestamps on `_now`, so a test that moves it moves token ages too."""

    def get_timestamp(self) -> int:
        return int(_now())


def _serializer(salt: str) -> URLSafeTimedSerializer:
    """The signer for one kind of token. A `salt` per kind keeps one kind from passing as another."""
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
    """How much work a digest shows: the zero bits before its first set bit."""
    return len(digest) * 8 - int.from_bytes(digest, 'big').bit_length()


def difficulty() -> int:
    """The bits asked of this request's browser: ANOOBIS_DIFFICULTY_MOBILE for a phone, else _DESKTOP, in 0..MAX_BITS."""
    key = 'ANOOBIS_DIFFICULTY_MOBILE' if MOBILE.search(request.user_agent.string or '') else 'ANOOBIS_DIFFICULTY_DESKTOP'
    return min(max(int(current_app.config[key]), 0), MAX_BITS)


def issue_challenge() -> Challenge:
    """A fresh challenge for this request's browser, for the challenge page. Nothing is stored: `verify` reads it back
    from the signed token.
    """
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
    """The value of the pass cookie, set once a challenge is solved. It names nobody; only its signature and age count.
    """
    return _serializer(PASS_SALT).dumps(1)


def passed() -> bool:
    """Whether this request carries a pass cookie signed here within PASS_MAX_AGE."""
    return _load(PASS_SALT, request.cookies.get(COOKIE), PASS_MAX_AGE) == 1


def allowed_agent(user_agent: str) -> bool:
    """Whether the user agent names software in ALLOWED_AGENTS. Asked only when no classifier gives a verdict, as
    anybody can send such a name.
    """
    return any(name in user_agent for name in ALLOWED_AGENTS)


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
# Open to every client, and what password guessers and account scanners ask for: here the classifier may name any
# signal.
SIGN_IN = frozenset({'auth.login', 'auth.register'})


def ancient_elsewhere() -> bool:
    """Whether this request, which `decision` is not asked about (signing in, the about page, the APIs, federation ...),
    goes to the tarpit: the classifier's `/v1/ancient` says its browser is one no person still runs. If so it is counted
    as a malicious verdict.

    Asked only with a classifier and a tarpit, of a signed-out client with no pass and no token whose user agent names a
    browser (`Mozilla/`). On the sign-in and sign-up pages (`SIGN_IN`) it is asked of every user agent, and any signal
    in the answer counts. Any failure lets the request through."""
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
    """A classifier's answer about one request: `cls`, one of CLASSES, and the `signals` it gave as reasons."""
    cls: str
    signals: tuple[str, ...]


def classifier_configured() -> bool:
    """Whether this site has a classifier. Without one ALLOWED_AGENTS decides and nothing is reported."""
    return bool(current_app.config.get('ANOOBIS_CLASSIFIER_URL'))


def tarpit_url() -> str:
    """Where likely-malicious clients are redirected, or '' when this site has no tarpit."""
    return current_app.config.get('ANOOBIS_TARPIT_URL') or ''


def _http() -> httpx.Client:
    """This process's one client for the classifier, made at first use so its connections are reused. It follows no
    redirect, as the request carries a token.
    """
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(timeout=CLASSIFIER_TIMEOUT, follow_redirects=False)
        return _client


CLASSIFIER_HEADERS = {'sec_fetch_mode': 'Sec-Fetch-Mode', 'sec_ch_ua': 'Sec-CH-UA', 'accept_language': 'Accept-Language',
                      'sec_fetch_site': 'Sec-Fetch-Site', 'sec_fetch_dest': 'Sec-Fetch-Dest',
                      'sec_ch_ua_platform': 'Sec-CH-UA-Platform', 'sec_ch_ua_mobile': 'Sec-CH-UA-Mobile',
                      'accept': 'Accept', 'accept_encoding': 'Accept-Encoding'}
MAX_USER_AGENT = 1024   # longer values are cut, so the body stays well under the classifier's limit
MAX_HEADER = 512


def _payload() -> dict:
    """What the classifier is told about this request (docs/anoobis-classifier.md): its address, headers, and whether
    robots.txt disallows it.
    """
    headers = request.headers
    payload = {'address': get_ip_address(), 'user_agent': (request.user_agent.string or '')[:MAX_USER_AGENT]}
    payload.update({field: headers.get(header, '')[:MAX_HEADER] for field, header in CLASSIFIER_HEADERS.items()})
    payload['secure'] = cookie_secure(current_app.config.get('SESSION_COOKIE_SECURE'))
    payload['disallowed'] = robots_disallowed(request.user_agent.string or '', request.path)
    payload['sign_in'] = request.endpoint in SIGN_IN
    return payload


def ask_classifier(action: str) -> dict | None:
    """POST this request's details to the classifier's /v1/<action>; its JSON object, or None when it is not configured,
    not reachable within CLASSIFIER_TIMEOUT, or answers anything but a 200 with an object. A failure is logged at most
    every LOG_EVERY_SECONDS."""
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
    """The classifier's verdict on this request, or None when there is no usable answer, so the caller falls back."""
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
    """The hidden link's token: signed, for this client, good for CHALLENGE_MAX_AGE. A copy of the link shared elsewhere
    traps nobody else: it is a 404 for them."""
    return _serializer(TRAP_SALT).dumps(_client_tag())


def trap_token_valid(token) -> bool:
    """Whether `token` is a fresh hidden link served to this same client."""
    return _load(TRAP_SALT, token, CHALLENGE_MAX_AGE) == _client_tag()


def note_robots():
    """robots.txt was served to a signed-out client."""
    if classifier_configured():
        ask_classifier('robots')


ROBOTS_CACHE_SECONDS = 300
# storefront domain -> (expires, parsed groups), for this process: each domain's robots.txt allows its own members'
# profiles
_robots: dict[str, tuple[float, list]] = {}


def robots_text() -> str:
    """This storefront's robots.txt: what `/robots.txt` serves, and what `robots_disallowed` holds clients to."""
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
    """Whether a robots.txt path pattern (`*` anywhere, `$` at the end) matches the start of `path` (RFC 9309)."""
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
    """A signed-out client followed the site's honeypot link (`/honey`, hidden in pages and disallowed in robots.txt);
    whether to send it to the tarpit. The classifier is told as for the challenge page's hidden link.

    False, and not told, when no classifier is configured or a person's browser may have been made to ask: a visitor
    with a pass, a request another site's page caused (Sec-Fetch-Site cross-site or same-site), or a link on this site
    the user clicked (same-origin with Sec-Fetch-User ?1; the hidden one cannot be clicked)."""
    if not classifier_configured() or passed():
        return False
    headers = request.headers
    site = headers.get('Sec-Fetch-Site')
    if site in ('cross-site', 'same-site'):
        return False
    if site == 'same-origin' and headers.get('Sec-Fetch-User') == '?1':
        return False
    return note_trap()
