"""Property checks for what a Mastodon app sends the streaming server (app/mastodon/streaming/channels.py).

Refused is the one exception allowed out. No database and no network.
"""
from app.mastodon.streaming.channels import MAX_LIST_ID, SSE_PATHS, STREAMS, Refused, Subscription, parse_message, \
    sse_subscription
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.signatures import _fields, _text

MAX_INPUT = 4096


def _well_formed(subscription: Subscription) -> None:
    """Assert a subscription's parameter is of the kind its stream takes."""
    kind = STREAMS[subscription.name]
    if kind.param == 'tag':
        assert subscription.param and subscription.param == subscription.param.lower(), subscription
    elif kind.param == 'list':
        assert 0 < int(subscription.param) <= MAX_LIST_ID, subscription
    else:
        assert subscription.param is None, subscription


def check_streaming_message(data: bytes) -> None:
    """A WebSocket message is ignored, refused, or gives one well-formed subscription."""
    try:
        answer = parse_message(_text(data[:MAX_INPUT]))
    except Refused as refused:
        assert refused.status == 400
        return
    if answer is not None:
        action, subscription = answer
        assert action in ('subscribe', 'unsubscribe')
        _well_formed(subscription)


def check_streaming_sse(data: bytes) -> None:
    """An SSE path and its query give one well-formed subscription, or are refused with a 400 or 404."""
    path, tag, list_id, media = (_text(field) for field in _fields(data[:MAX_INPUT], 4))
    try:
        subscription = sse_subscription(path, {'tag': tag, 'list': list_id, 'only_media': media})
    except Refused as refused:
        assert refused.status in (400, 404)
        return
    assert subscription.name in set(SSE_PATHS.values()) | {'public:media'}
    _well_formed(subscription)


TARGETS = [
    Target(name='streaming_message', check=check_streaming_message, surface='streaming', budget_ms=None,
           needs_app=False),
    Target(name='streaming_sse', check=check_streaming_sse, surface='streaming', budget_ms=None, needs_app=False),
]
