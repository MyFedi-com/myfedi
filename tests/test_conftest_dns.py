"""tests/conftest.py answers for the names .test, .example and .invalid itself, at once, as a resolver would. They are
reserved and nothing may answer for them, but code that resolves a host must not wait on the resolver of the machine
running the tests, which can take many seconds to say no.
"""
import socket

import pytest


@pytest.mark.parametrize('host', ['remote.test', 'shop.example', 'nowhere.invalid', 'UPPER.TEST.', b'bytes.test'])
def test_a_reserved_name_is_not_known_without_asking_the_resolver(monkeypatch, host):
    asked = []   # not a time limit: a busy machine can take any time to run this
    monkeypatch.setitem(socket.getaddrinfo.__globals__, '_RESOLVER_GETADDRINFO', lambda *args, **kwargs: asked.append(args))
    with pytest.raises(socket.gaierror) as refused:
        socket.getaddrinfo(host, 443)
    assert refused.value.errno == socket.EAI_NONAME
    assert asked == []


def test_other_names_go_to_the_resolver():
    assert socket.getaddrinfo('127.0.0.1', 80)[0][4][0] == '127.0.0.1'
    assert socket.getaddrinfo('localhost', 80)
