"""Outbound HTTP requests whose answer is read under a size cap and a deadline, so that no peer can fill this server's
memory or hold a worker. app.utils builds its public request helpers on these, for code to call; connected services
have calls of their own (app.connections.http). `_capped_request` is the general one; `_read_capped` reads a body only
when it is not compressed.
"""
from __future__ import annotations

import time
import zlib

import httpx
from flask import current_app

from app.constants import AP_FETCH_ACCEPT, AP_MEDIA_TYPE
from app.extensions import httpx_client
from app.pinned_http import fetch_deadline
from app.storefront import acting_domain, domain_authority, is_hosted_uri


# What an outbound GET reads under unless its caller passes more, so an endless or trickled body cannot pin the worker.
FETCH_MAX_BYTES = 1024 * 1024
FETCH_MAX_SECONDS = 15

# 421 Misdirected Request, what a fetch of our own domain answers: every caller treats it as a failed fetch, and none as
# deleted, retryable or needing a signature.
HOSTED_FETCH_STATUS = 421

PAGE_MAX_BYTES = 5 * 1024 * 1024                # an HTML page; one page of a remote directory or community list
MEDIA_MAX_BYTES = 10 * 1024 * 1024              # an image, an RSS feed, an archived post
MEDIA_MAX_SECONDS = 30

# A peer's image our resizer copies. Bigger than MEDIA_MAX_BYTES, as an image we cannot copy is one a feed would load
# from the peer at full size; REMOTE_THUMBNAIL_PIXEL_CAP bounds the decoding.
REMOTE_IMAGE_MAX_BYTES = 40 * 1024 * 1024

# A list of domains runs to 1.5 MB in practice.
DOMAIN_LIST_MAX_BYTES = 8 * 1024 * 1024
DOMAIN_LIST_MAX_SECONDS = 30
LEMMYVERSE_MAX_BYTES = 32 * 1024 * 1024         # data.lemmyverse.net's community.full.json (4.8 MB)
LEMMYVERSE_MAX_SECONDS = 120

# The headers that describe the body on the wire. _capped_request's Response holds the decoded bytes, so with these
# kept httpx would decode them a second time or check a stale length.
_WIRE_HEADERS = ('content-encoding', 'content-length', 'transfer-encoding')


class ResponseTooLarge(httpx.HTTPError):
    """A response body over the byte cap, or not complete by the wall-clock deadline. get_request never retries it."""


class UnreadableEncoding(ResponseTooLarge):
    """A body in a Content-Encoding not decoded within the cap: anything but gzip or deflate, or stacked encodings.
    Likewise never retried."""


# The most one decompression step may output, so a bomb is refused having inflated at most the cap plus one step.
_DECODE_STEP = 64 * 1024


class _Inflater:
    """A zlib decompressor for a gzip or deflate body. HTTP's deflate is zlib-wrapped (RFC 9110 section 8.4.1.2), but
    some servers send raw deflate, and the first bytes cannot always say which. So deflate is read as zlib-wrapped first
    and, on a zlib.error before any output, again as raw deflate from the bytes seen so far, as httpx's DeflateDecoder
    does."""

    def __init__(self, encoding: str):
        gzipped = encoding in ('gzip', 'x-gzip')
        self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if gzipped else zlib.MAX_WBITS)
        self._seen = None if gzipped else bytearray()   # input so far, while the raw fallback is still open

    def decompress(self, data: bytes, max_length: int) -> bytes:
        """At most `max_length` bytes of output from `data`, as zlib's own `decompress`, with the raw fallback above."""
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
        """What the decompressor still holds, once all input is in."""
        return self._decoder.flush()

    @property
    def unconsumed_tail(self) -> bytes:
        """Input left unread because `max_length` was reached: feed it back in."""
        return self._decoder.unconsumed_tail

    @property
    def unused_data(self) -> bytes:
        """Input found after the end of the stream, which no honest body has."""
        return self._decoder.unused_data

    @property
    def eof(self) -> bool:
        """Whether the compressed stream has ended."""
        return self._decoder.eof


class RequestNotSendable(httpx.HTTPError):
    """httpx refused the request itself (InvalidURL, ValueError or StreamError, none an httpx.HTTPError), normalised so
    callers need only one handler. get_request does not retry it."""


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
        # The raw bytes count too: a compressed body can carry data that inflates to nothing (empty deflate blocks).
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
            while data and not decoder.eof:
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
        body.extend(decoder.flush())
        if len(body) > max_bytes:
            raise ResponseTooLarge(f'{uri} sent a body over the cap of {max_bytes} bytes')
    if time.monotonic() > deadline:
        raise ResponseTooLarge(f'{uri} took longer than {max_seconds} seconds')
    return bytes(body)


def _capped_request(method: str, uri, *, params=None, headers=None, content=None, data=None, json=None, timeout=10,
                    max_bytes: int = FETCH_MAX_BYTES, max_seconds: float = FETCH_MAX_SECONDS,
                    keep_status: bool = False) -> httpx.Response:
    """Send `method` to `uri` (with `content`, form `data` or `json`) through the pinned client and return an
    httpx.Response with the peer's status, its headers (less _WIRE_HEADERS) and the decoded body.

    At most max_bytes of body are read, raw and decoded, within max_seconds over the whole exchange; `timeout` is per
    read. Only gzip and deflate are offered, and inflated here in capped steps (_read_capped_body). The deadline also
    bounds every connect, read and write (fetch_deadline, app/pinned_http.py), but not DNS resolution, a blocking
    lookup.

    Raises only httpx.HTTPError subclasses: ResponseTooLarge over the cap or past the deadline, UnreadableEncoding,
    httpx.DecodingError for a corrupt compressed body, RequestNotSendable when httpx refuses the request, and httpx's
    own transport errors.

    The caller does the SSRF check, the User-Agent and any retry. A redirect is never followed: it could reach an
    address the caller's check would refuse.

    keep_status is for a request that does something, such as delivering an activity: once a status line is back the
    request was delivered, so a body that breaks a cap or is corrupt is dropped, not raised, or the request would be
    sent again. No status line by the deadline still raises the transport's own timeout."""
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
    """The User-Agent a request this server makes names itself by: `domain`'s, else the `acting_domain`'s, so a request
    an account on a sister domain caused never names the primary domain.
    """
    return f'PieFed/{current_app.config["VERSION"]}; +https://{domain_authority(domain or acting_domain())}'


# The discovery documents a server answers about itself: asked of a peer, never of our own host, whatever the Accept
_DISCOVERY_PATHS = ('/.well-known/webfinger', '/.well-known/host-meta', '/.well-known/nodeinfo',
                    '/.well-known/x-nodeinfo2', '/nodeinfo/')


def _refused_hosted_fetch(uri, headers) -> bool:
    """Whether `uri` is on one of our own domains (`is_hosted_uri`) and is federation: an Accept naming activity+json or
    ld+json, or a discovery document (_DISCOVERY_PATHS). Those are ours already and never fetched over HTTP; logged at
    INFO. Any other GET of ours, such as an image, goes out.

    The path is compared as our routes read it: percent-decoded and with dot segments resolved.
    """
    accept = ' '.join(str(value) for name, value in (headers or {}).items() if str(name).lower() == 'accept')
    try:   # the path as our routes read it: httpx's, percent-decoded and with dot segments resolved
        path = httpx.URL(uri).path.lower() if isinstance(uri, str) else ''
    except (httpx.InvalidURL, ValueError):   # left to get_request's own validation, which raises httpx.HTTPError
        path = ''
    # The raw string too: a handle's server goes into https://{server}/.well-known/webfinger as given, and one holding
    # '#', '?', '/' or '\\' moves that path out of the one httpx reads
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
    web page. Such a fetch is sent once more for that one type, unless it is signed: the signature covers Accept."""
    sent = {str(name).lower(): value for name, value in (headers or {}).items()}
    if status != 200 or sent.get('accept') != AP_FETCH_ACCEPT or 'signature' in sent or 'signature-input' in sent:
        return None
    if (content_type or '').partition(';')[0].strip().lower() != 'text/html':
        return None
    return {**{name: value for name, value in headers.items() if str(name).lower() != 'accept'}, 'Accept': AP_MEDIA_TYPE}


def _read_capped(uri, max_bytes: int, headers: dict, max_seconds: float,
                 deadline: float) -> tuple[int, bytes | None, str | None]:
    """One GET for get_request_capped: (status_code, body, the answer's Content-Type), with body None when it is over
    max_bytes, not identity-encoded, or complete only after the deadline."""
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
            if time.monotonic() > deadline:
                return status, None, content_type
            return status, bytes(body), content_type
    except (httpx.InvalidURL, ValueError, httpx.StreamError) as error:
        raise httpx.HTTPError(f"HTTPError: {str(error)}") from None
