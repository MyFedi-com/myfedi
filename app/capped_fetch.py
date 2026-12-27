"""Outbound HTTP requests whose answer is read under a size cap and a deadline."""
from __future__ import annotations

import time
import zlib

import httpx
from flask import current_app

from app.constants import AP_FETCH_ACCEPT, AP_MEDIA_TYPE
from app.extensions import httpx_client
from app.pinned_http import fetch_deadline
from app.storefront import acting_domain, domain_authority, is_hosted_uri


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
