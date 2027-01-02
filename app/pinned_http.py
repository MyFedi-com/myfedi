"""Outbound connections pinned to the address the SSRF guard checked. `is_invalid_get_request_uri` (app/utils.py) checks
a name's addresses before a request, but httpx resolves it again to connect and could be answered differently (DNS
rebinding). The network backend here resolves once, refuses the name if any address is one the guard refuses (not in
debug mode), and connects to an address it checked. The URL is untouched, so the Host header and TLS name stay.

Its TCP streams also enforce a fetch's wall-clock deadline (fetch_deadline) when one is set, which httpx's per-read
timeouts do not. This module imports nothing from app, so app/extensions.py can build the shared client with it.
"""
import ipaddress
import os
import socket
import threading
import time
from contextlib import contextmanager

import httpcore
import httpx
from flask import current_app, has_app_context


def parse_networks(value: str) -> tuple:
    """The networks a comma-separated CIDR list names. A malformed entry raises ValueError, so a typo in
    ALLOWED_PRIVATE_NETWORKS stops the process at import instead of silently admitting nothing.
    """
    return tuple(ipaddress.ip_network(part.strip(), strict=False) for part in value.split(',') if part.strip())


# Private networks this instance may fetch from anyway: set only by the interop harness (compose.interop.yaml), whose
# containers reach each other on a podman network. Leave it unset in production.
ALLOWED_PRIVATE_NETWORKS = parse_networks(os.environ.get('ALLOWED_PRIVATE_NETWORKS', ''))


def is_refused_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """An address this instance does not fetch from. `not ip.is_global` alone lets IPv4-compatible and NAT64 spellings
    of loopback and private addresses through (`is_reserved` covers them) and multicast (`is_multicast`). IPv6
    site-local (fec0::/10) is deprecated but still routed to a site's own hosts where configured, and ipaddress calls it
    global (`is_site_local`). An address inside ALLOWED_PRIVATE_NETWORKS is admitted.
    """
    if any(ip in network for network in ALLOWED_PRIVATE_NETWORKS):
        return False
    return not ip.is_global or ip.is_reserved or ip.is_multicast or getattr(ip, 'is_site_local', False)


_fetch = threading.local()


@contextmanager
def fetch_deadline(seconds: float):
    """Run the block under a wall-clock deadline `seconds` from now, enforced by every PinnedNetworkBackend stream
    this thread uses meanwhile (including a pooled connection opened earlier). Always cleared on the way out."""
    previous = getattr(_fetch, 'deadline', None)
    _fetch.deadline = time.monotonic() + seconds
    try:
        yield
    finally:
        _fetch.deadline = previous


def remaining_time() -> float | None:
    """Seconds left before this thread's fetch deadline, or None when no deadline is set."""
    deadline = getattr(_fetch, 'deadline', None)
    return None if deadline is None else deadline - time.monotonic()


def _clamped(timeout: float | None, refusal: type[Exception]) -> float | None:
    """`timeout`, cut to the time left before the fetch deadline; with no deadline set, `timeout` unchanged. Raises
    `refusal` once no time is left."""
    remaining = remaining_time()
    if remaining is None:
        return timeout
    if remaining <= 0:
        raise refusal('the deadline for this fetch has passed')
    return remaining if timeout is None else min(timeout, remaining)


class DeadlineStream(httpcore.NetworkStream):
    """A network stream whose every call is clamped to the fetch deadline (_clamped). start_tls wraps the TLS
    stream it returns too, or the reads after the handshake would escape the clamp."""

    def __init__(self, stream: httpcore.NetworkStream):
        self._stream = stream

    def read(self, max_bytes, timeout=None):
        """Read, for at most the time left."""
        return self._stream.read(max_bytes, timeout=_clamped(timeout, httpcore.ReadTimeout))

    def write(self, buffer, timeout=None):
        """Write, for at most the time left."""
        self._stream.write(buffer, timeout=_clamped(timeout, httpcore.WriteTimeout))

    def close(self):
        """Close the stream, deadline or not."""
        self._stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        """Upgrade to TLS in at most the time left, and wrap the TLS stream too."""
        try:
            timeout = _clamped(timeout, httpcore.ConnectTimeout)
        except httpcore.ConnectTimeout:
            # httpcore closes the plain stream only when the handshake itself fails
            self._stream.close()
            raise
        return DeadlineStream(self._stream.start_tls(ssl_context, server_hostname=server_hostname, timeout=timeout))

    def get_extra_info(self, info):
        """Whatever the wrapped stream says."""
        return self._stream.get_extra_info(info)


class PinnedNetworkBackend(httpcore.NetworkBackend):
    """Wraps httpcore's own backend, which still opens the socket and does TLS. Every client that fetches a URL a peer
    or member chose must use it, through `pinned_transport`.
    """

    def __init__(self, backend: httpcore.NetworkBackend):
        self._backend = backend

    def _refuses(self, address: str) -> bool:
        """Whether an address that a name resolved to is one not to connect to."""
        if has_app_context() and current_app.debug:
            return False
        try:
            return is_refused_address(ipaddress.ip_address(address))
        except ValueError:
            return True

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        """Resolve `host` once and connect to one of its addresses, trying each in turn. ConnectError when any address
        is refused, even if others are not. Debug mode checks none, as a developer's peers may be on their own network.
        """
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            raise httpcore.ConnectError(f'{host}: {e}')
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        for address in addresses:
            if self._refuses(address):
                raise httpcore.ConnectError(f'{host} resolves to {address}, which this instance does not fetch from')
        error = httpcore.ConnectError(f'{host}: no address')
        for address in addresses:
            try:
                return DeadlineStream(self._backend.connect_tcp(
                    address, port, timeout=_clamped(timeout, httpcore.ConnectTimeout), local_address=local_address,
                    socket_options=socket_options))
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        raise error

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        """Passed on: a socket path is no name to resolve."""
        return self._backend.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    def sleep(self, seconds):
        """Passed on to the wrapped backend."""
        self._backend.sleep(seconds)


class OperatorNetworkBackend(PinnedNetworkBackend):
    """For an address from the operator's own configuration, which may be private. It keeps the fetch deadline. Never for
    a URL or a name that a peer or member chose."""

    def _refuses(self, address):
        """Nothing: the operator chose it."""
        return False


def pinned_transport(**kwargs) -> httpx.HTTPTransport:
    """An httpx transport whose connections go through PinnedNetworkBackend. Through a
    proxy the connection is to the proxy, which resolves the name itself, so there is
    nothing here to pin and the transport is left as httpx built it."""
    transport = httpx.HTTPTransport(**kwargs)
    if type(transport._pool) is httpcore.ConnectionPool:
        transport._pool._network_backend = PinnedNetworkBackend(transport._pool._network_backend)
    return transport


def operator_transport(**kwargs) -> httpx.HTTPTransport:
    """An httpx transport to an address from the operator's own configuration (OperatorNetworkBackend), under
    fetch_deadline like the pinned one."""
    transport = httpx.HTTPTransport(**kwargs)
    transport._pool._network_backend = OperatorNetworkBackend(transport._pool._network_backend)
    return transport
