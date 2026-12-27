"""How the streaming process is put together: the factory uvicorn calls, the Redis feed and the thread pool."""
import asyncio
import threading

from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.applications import Starlette

from app.mastodon.streaming import asgi
from app.mastodon.streaming.publish import CHANNEL
from app.mastodon.streaming.render import Renderer


class _PubSub:
    """A Redis subscription that yields its messages, then fails with `then`."""
    def __init__(self, messages, then):
        self.messages, self.then, self.channels = messages, then, []

    async def subscribe(self, channel):
        self.channels.append(channel)

    async def listen(self):
        for message in self.messages:
            yield message
        raise self.then


class _Client:
    """A Redis client whose pubsub() is the one given."""
    def __init__(self, pubsub):
        self._pubsub = pubsub

    def pubsub(self):
        return self._pubsub


def test_the_feed_yields_each_message_and_reconnects_after_a_loss():
    first = _PubSub([{'type': 'subscribe', 'data': 1}, {'type': 'message', 'data': b'{"a":1}'}],
                    RedisConnectionError('gone'))
    second = _PubSub([{'type': 'message', 'data': b'{"b":2}'}], OSError('reset'))
    clients = iter([_Client(first), _Client(second)])
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)

    async def scenario():
        feed = asgi.redis_feed(lambda: next(clients), sleep)
        got = [await feed.__anext__(), await feed.__anext__()]
        await feed.aclose()
        return got
    assert asyncio.run(scenario()) == [b'{"a":1}', b'{"b":2}']
    assert pauses == [asgi.RECONNECT_SECONDS] and first.channels == [CHANNEL] == second.channels


def test_blocking_work_runs_off_the_event_loop():
    blocking = asgi.thread_pool(2)

    async def scenario():
        return await blocking(lambda value: (value, threading.current_thread().name), 4)
    value, thread = asyncio.run(scenario())
    assert value == 4 and thread.startswith('streaming')


def test_the_factory_builds_the_app_from_the_flask_apps_config(app, monkeypatch):
    monkeypatch.setitem(app.config, 'STREAMING_URL', 'wss://{domain}')
    monkeypatch.setattr(asgi, 'create_app', lambda: app)
    built = asgi.create()
    assert isinstance(built, Starlette) and isinstance(built.state.hub.renderer, Renderer)
    assert built.state.hub.settings.threads == app.config['STREAMING_THREADS']
