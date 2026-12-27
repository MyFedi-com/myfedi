"""Mastodon's streams: their names over WebSocket and SSE, what each asks of a token, and the WebSocket's subscribe and
unsubscribe messages. Plain data: nothing here needs the app."""
import json
from dataclasses import dataclass

@dataclass(frozen=True)
class Kind:
    """What a stream is: whether it needs a person's token (not nobody's, nor an app's own), the scope that token must
    cover, its parameter ('tag' or 'list'), and which of the timeline's posts it takes."""
    person: bool
    scope: str
    param: str | None = None
    local: bool = False
    remote: bool = False
    media: bool = False


STREAMS = {
    'user': Kind(True, 'read:statuses'),
    'user:notification': Kind(True, 'read:notifications'),
    'public': Kind(False, 'read:statuses'),
    'public:media': Kind(False, 'read:statuses', media=True),
    'public:local': Kind(False, 'read:statuses', local=True),
    'public:local:media': Kind(False, 'read:statuses', local=True, media=True),
    'public:remote': Kind(False, 'read:statuses', remote=True),
    'public:remote:media': Kind(False, 'read:statuses', remote=True, media=True),
    'hashtag': Kind(False, 'read:statuses', 'tag'),
    'hashtag:local': Kind(False, 'read:statuses', 'tag', local=True),
    'list': Kind(True, 'read:lists', 'list'),
    'direct': Kind(True, 'read:statuses'),
}

# The SSE operations (GET /api/v1/streaming/<path>), each a stream; `public`'s only_media picks its :media one
SSE_PATHS = {'user': 'user', 'user/notification': 'user:notification', 'public': 'public',
             'public/local': 'public:local', 'public/remote': 'public:remote', 'hashtag': 'hashtag',
             'hashtag/local': 'hashtag:local', 'list': 'list', 'direct': 'direct'}

MAX_TAG = 256  # Tag.name's length
MAX_LIST_ID = 2 ** 31 - 1


class Refused(Exception):
    """A stream that cannot be had: Mastodon's message and HTTP status."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message, self.status = message, status


@dataclass(frozen=True)
class Subscription:
    """One stream a connection asked for, with its parameter: the tag in lower case, or the list's id. Made by
    `subscription`, which checks both."""
    name: str
    param: str | None = None

    @property
    def kind(self) -> Kind:
        """What the stream is."""
        return STREAMS[self.name]

    @property
    def label(self) -> list[str]:
        """The `stream` a WebSocket message names: the stream, and its tag or list."""
        return [self.name] if self.param is None else [self.name, self.param]


def subscription(name, tag=None, list_id=None) -> Subscription:
    """The stream `name` with its parameter, or Refused as Mastodon refuses it."""
    if not isinstance(name, str) or name not in STREAMS:
        raise Refused('Unknown stream type', 400)
    kind = STREAMS[name]
    if kind.param == 'tag':
        value = tag.strip().lstrip('#').lower() if isinstance(tag, str) else ''
        if not value or len(value) > MAX_TAG:
            raise Refused('Missing tag name parameter', 400)
        return Subscription(name, value)
    if kind.param == 'list':
        value = str(list_id) if isinstance(list_id, (int, str)) and not isinstance(list_id, bool) else ''
        if not value.isdigit() or len(value) > 10 or not 0 < int(value) <= MAX_LIST_ID:
            raise Refused('Missing list name parameter', 400)
        return Subscription(name, str(int(value)))
    return Subscription(name)


def sse_subscription(path: str, args) -> Subscription:
    """The stream an SSE operation's path and query name; an unknown path is not found."""
    if path not in SSE_PATHS:
        raise Refused('Not found', 404)
    name = SSE_PATHS[path]
    if name == 'public' and str(args.get('only_media', '')).lower() in ('1', 'true'):
        name = 'public:media'
    return subscription(name, args.get('tag'), args.get('list'))


def parse_message(text) -> tuple[str, Subscription] | None:
    """A WebSocket message from the app: ('subscribe' or 'unsubscribe', the stream), None for one that asks neither
    (Mastodon passes over it), or Refused for a stream that cannot be had."""
    try:
        message = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get('type') not in ('subscribe', 'unsubscribe'):
        return None
    return message['type'], subscription(message.get('stream'), message.get('tag'), message.get('list'))
