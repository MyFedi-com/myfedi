"""The streaming process:

    uvicorn --factory app.mastodon.streaming.asgi:create --host 0.0.0.0 --port 4000 \\
        --ws-ping-interval 20 --ws-ping-timeout 20 --ws-max-size 4096

builds the Flask app (for its configuration, models and the REST reads), a thread pool of STREAMING_THREADS for their
synchronous code, and the Redis feed, and hands them to `server.build_app`. With STREAMING_URL empty every route
answers 404 and Redis is not read."""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app import create_app
from app.mastodon.streaming.publish import CHANNEL
from app.mastodon.streaming.render import Renderer
from app.mastodon.streaming.server import Settings, build_app

logger = logging.getLogger(__name__)
RECONNECT_SECONDS = 5


async def redis_feed(connect, sleep=asyncio.sleep):
    """Every message on CHANNEL, for as long as the process lives: a lost connection is made again after a pause
    (events published meanwhile are missed, as by an app that was offline; it catches up over REST)."""
    while True:
        try:
            client = connect()
            pubsub = client.pubsub()
            await pubsub.subscribe(CHANNEL)
            async for message in pubsub.listen():
                if message.get('type') == 'message':
                    yield message['data']
        except (RedisError, OSError) as error:
            logger.warning('the streaming feed lost Redis (%s): connecting again', error)
        await sleep(RECONNECT_SECONDS)


def thread_pool(threads: int):
    """`blocking(fn, *args)`: `fn` run in a pool of `threads`, so the event loop never waits on the database."""
    executor = ThreadPoolExecutor(max_workers=threads, thread_name_prefix='streaming')

    async def blocking(fn, *args):
        return await asyncio.get_running_loop().run_in_executor(executor, fn, *args)
    return blocking


def create(flask_app=None):
    """The ASGI app, wired as the file header says. uvicorn calls it as a factory; a test passes its own Flask app."""
    flask_app = flask_app or create_app()
    config = flask_app.config
    settings = Settings.from_config(config)
    url = config['CACHE_REDIS_URL']
    return build_app(Renderer(flask_app), settings, redis_feed(lambda: aioredis.from_url(url)),
                     thread_pool(settings.threads), enabled=bool(config['STREAMING_URL']))
