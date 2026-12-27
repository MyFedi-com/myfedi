"""Mastodon's stream names, their parameters and the WebSocket messages an app sends."""
import pytest

from app.mastodon.streaming.channels import SSE_PATHS, STREAMS, Refused, Subscription, parse_message, \
    sse_subscription, subscription


def test_every_sse_operation_is_a_stream():
    assert set(SSE_PATHS.values()) <= set(STREAMS) and len(SSE_PATHS) == 9   # with health, Mastodon's ten


@pytest.mark.parametrize('name, tag, list_id, expected', [
    ('user', None, None, Subscription('user')),
    ('hashtag', '#PieFed ', None, Subscription('hashtag', 'piefed')),
    ('list', None, '0042', Subscription('list', '42')),
    ('list', None, 7, Subscription('list', '7')),
])
def test_a_stream_and_its_parameter(name, tag, list_id, expected):
    assert subscription(name, tag, list_id) == expected
    assert expected.label == ([name] if expected.param is None else [name, expected.param])


@pytest.mark.parametrize('name, tag, list_id, message', [
    (None, None, None, 'Unknown stream type'), ('public:nonsense', None, None, 'Unknown stream type'),
    ('hashtag', None, None, 'Missing tag name parameter'), ('hashtag', '#', None, 'Missing tag name parameter'),
    ('hashtag', 'x' * 257, None, 'Missing tag name parameter'), ('hashtag', 5, None, 'Missing tag name parameter'),
    ('list', None, None, 'Missing list name parameter'), ('list', None, True, 'Missing list name parameter'),
    ('list', None, 'x', 'Missing list name parameter'), ('list', None, '0', 'Missing list name parameter'),
    ('list', None, str(2 ** 31), 'Missing list name parameter'), ('list', None, '1' * 11, 'Missing list name parameter'),
])
def test_what_is_refused(name, tag, list_id, message):
    with pytest.raises(Refused) as refused:
        subscription(name, tag, list_id)
    assert (refused.value.message, refused.value.status) == (message, 400)


def test_sse_paths():
    assert sse_subscription('public', {'only_media': 'true'}) == Subscription('public:media')
    assert sse_subscription('public/local', {'only_media': 'true'}) == Subscription('public:local')
    assert sse_subscription('hashtag/local', {'tag': 'x'}) == Subscription('hashtag:local', 'x')
    with pytest.raises(Refused) as refused:
        sse_subscription('health/more', {})
    assert refused.value.status == 404


@pytest.mark.parametrize('text, expected', [
    ('{"type": "subscribe", "stream": "user"}', ('subscribe', Subscription('user'))),
    ('{"type": "unsubscribe", "stream": "list", "list": "3"}', ('unsubscribe', Subscription('list', '3'))),
    ('{"type": "ping"}', None), ('[]', None), ('nope', None), (None, None),
])
def test_websocket_messages(text, expected):
    assert parse_message(text) == expected
