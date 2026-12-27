"""Shared fixture: a mock that answers and records every outbound HTTP request, for tests of what leaves the server."""
import socket

import httpx
import pytest
import respx

from tests.test_local_only_outbound import _getaddrinfo_without_the_network


@pytest.fixture
def local_only_outbound_wire(monkeypatch):
    """Every outbound HTTP request, answered 202. `wire.calls` is what left the server."""
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)
    with respx.mock(assert_all_called=False) as router:
        yield router.route().mock(return_value=httpx.Response(202))
