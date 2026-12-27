"""The streaming process's ASGI app: Mastodon's WebSocket at /api/v1/streaming and its server-sent events at
/api/v1/streaming/<stream>, fed by Redis.

One event loop holds every connection; what it must ask PieFed is `render.Renderer`'s synchronous code, run through
`blocking` (the thread pool in production). Every queue is bounded: a consumer that falls behind is dropped, an event
past the intake is dropped and logged, and the subscriptions of a connection and the connections of a person, a client
address and the process are limited. The clock, the feed, the sleeping and the thread pool are passed in for tests."""
import asyncio
import ipaddress
import json
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass

from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.bearer import bearer_credentials
from app.mastodon.streaming.channels import Refused, parse_message, sse_subscription, subscription
from app.mastodon.streaming.render import CLOSE, Denied

logger = logging.getLogger(__name__)

HEARTBEAT = object()
ENDED = object()
CLOSE_IDLE, CLOSE_TOKEN, CLOSE_SLOW = 1000, 1008, 1013
TIMELINE_EVENTS = ('status', 'edit')


def trusted_networks(text: str) -> tuple:
    """The networks a comma-separated list of addresses and CIDR ranges names; an entry that is neither is skipped."""
    networks = []
    for entry in (part.strip() for part in text.split(',')):
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(networks)


LOOPBACK = trusted_networks('127.0.0.1,::1')


@dataclass(frozen=True)
class Settings:
    """The streaming process's limits, made from the app's configuration by `from_config`. `remembered` is how many sent
    statuses a connection keeps, to pass on their deletion."""
    max_per_user: int = 8
    max_connections: int = 2000
    queue: int = 100
    backlog: int = 1000
    idle_seconds: float = 300
    heartbeat_seconds: float = 15
    sweep_every: int = 4  # heartbeats between checks of every connection's token
    max_subscriptions: int = 32
    remembered: int = 1000
    threads: int = 4
    max_per_ip: int = 16
    trusted_ip_header: str = ''  # a CDN's single-address header; X-Forwarded-For when empty
    trusted_proxies: tuple = LOOPBACK  # the peers whose forwarded header is believed

    @classmethod
    def from_config(cls, config) -> 'Settings':
        """The limits the app's configuration sets."""
        return cls(max_per_user=config['STREAMING_MAX_PER_USER'], max_connections=config['STREAMING_MAX_CONNECTIONS'],
                   queue=config['STREAMING_QUEUE'], backlog=config['STREAMING_BACKLOG'],
                   idle_seconds=config['STREAMING_IDLE_SECONDS'], threads=config['STREAMING_THREADS'],
                   max_per_ip=config['STREAMING_MAX_PER_IP'],
                   trusted_ip_header=config.get('TRUSTED_CLIENT_IP_HEADER') or '',
                   trusted_proxies=trusted_networks(config['STREAMING_TRUSTED_PROXIES']))


class Connection:
    """One open WebSocket or SSE response: its viewer, its subscriptions, and the queue its handler sends from. The
    queue also carries HEARTBEAT (SSE's `:thump`) and ENDED, which stops the handler. `sent` maps each status sent to
    the labels of the streams it went out on, so its deletion goes to the same ones."""
    def __init__(self, viewer, websocket: bool, settings: Settings, now: float, address: str = ''):
        self.viewer, self.websocket, self.settings, self.address = viewer, websocket, settings, address
        self.queue = asyncio.Queue(settings.queue)
        self.subscriptions = {}
        self.sent = OrderedDict()
        self.closed = None
        self.idle_since = now

    def offer(self, item) -> None:
        """Queue `item`; a consumer whose queue is full is too slow and is dropped."""
        if self.closed is not None:
            return
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            self.close(CLOSE_SLOW)

    def close(self, code: int) -> None:
        """Ends the connection with a close code; only the first call counts."""
        if self.closed is not None:
            return
        self.closed = code
        while not self.queue.empty():  # nothing queued is sent now: make room for the end
            self.queue.get_nowait()
        self.queue.put_nowait(ENDED)

    def remember(self, status_id: str, label: list) -> None:
        """Notes that a status was sent on a stream, forgetting the oldest past the limit."""
        self.sent.setdefault(status_id, [])
        if label not in self.sent[status_id]:
            self.sent[status_id].append(label)
        self.sent.move_to_end(status_id)
        while len(self.sent) > self.settings.remembered:
            self.sent.popitem(last=False)


def _wanted(connection: Connection, event: dict) -> bool:
    """Whether `event` could be for `connection` at all, before PieFed is asked."""
    names = {item.name for item in connection.subscriptions}
    kind = event.get('event')
    if kind in TIMELINE_EVENTS:
        return bool(names - {'user:notification', 'direct'})
    if kind == 'notification':
        return connection.viewer.user_id == event.get('user_id') and bool(names & {'user', 'user:notification'})
    if kind == 'chat':
        return 'direct' in names
    return False


def _chunks(items: list, parts: int) -> list[list]:
    """The items in at most `parts` runs of about one size."""
    size = -(-len(items) // max(parts, 1))
    return [items[start:start + size] for start in range(0, len(items), size)]


class Hub:
    """Every connection, the events waiting to be checked, and the heartbeat."""

    def __init__(self, renderer, blocking, settings: Settings, clock=time.monotonic):
        self.renderer, self.blocking, self.settings, self.clock = renderer, blocking, settings, clock
        self.connections: set[Connection] = set()
        self.by_user: dict[int, set] = {}
        self.by_ip: dict[str, set] = {}
        self.events = asyncio.Queue(settings.backlog)
        self.ticks = 0
        self.dropped = 0

    def admit(self, connection: Connection) -> tuple[str, int] | None:
        """Hold `connection`, or say why not (Mastodon's refusal and status)."""
        if len(self.by_ip.get(connection.address, ())) >= self.settings.max_per_ip:
            return 'Too many connections from this address', 429
        if len(self.connections) >= self.settings.max_connections:
            return 'Too many connections', 503
        user_id = connection.viewer.user_id
        if len(self.by_user.get(user_id, ())) >= self.settings.max_per_user:
            return 'Too many connections for this account', 429
        self.connections.add(connection)
        self.by_ip.setdefault(connection.address, set()).add(connection)
        self.by_user.setdefault(user_id, set()).add(connection)
        return None

    def remove(self, connection: Connection) -> None:
        """Forget an admitted connection (once: its handler's `finally`)."""
        self.connections.discard(connection)
        for index, key in ((self.by_ip, connection.address), (self.by_user, connection.viewer.user_id)):
            index[key].discard(connection)
            if not index[key]:
                del index[key]

    def receive(self, raw) -> None:
        """One message off the feed, queued to be checked; malformed or past the backlog, dropped."""
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning('a streaming event that is not JSON was dropped')
            return
        if not isinstance(event, dict):
            return
        try:
            self.events.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1
            logger.warning('the streaming backlog is full: an event was dropped (%d so far)', self.dropped)

    async def dispatch(self, event: dict) -> None:
        """Sends one event to every connection that may have it. The connections are shared out among the pool's
        threads."""
        if event.get('event') == 'delete':
            self._delete(str(event.get('status_id', '')))
            return
        connections = [item for item in self.connections if item.closed is None and _wanted(item, event)]
        if not connections:
            return
        targets = [(item.viewer, tuple(item.subscriptions)) for item in connections]
        pairs = list(zip(connections, targets))
        parts = _chunks(pairs, self.settings.threads)
        answers = await asyncio.gather(*(self.blocking(self.renderer.render, event, [target for _c, target in part])
                                         for part in parts))
        for part, outcomes in zip(parts, answers):
            for (connection, _target), outcome in zip(part, outcomes):
                self._deliver(connection, outcome)

    def _deliver(self, connection: Connection, outcome) -> None:
        """Queues what the renderer answered for one connection."""
        if outcome is CLOSE:
            connection.close(CLOSE_TOKEN)
            return
        for message in outcome:
            if message.status_id is not None:
                connection.remember(message.status_id, message.stream)
            connection.offer(message)

    def _delete(self, status_id: str) -> None:
        """Passes a deletion on to the streams the status was sent on. Nobody else learns of it."""
        for connection in list(self.connections):
            labels = connection.sent.pop(status_id, None)
            for label in labels or ():
                connection.offer(Deleted(label, status_id))

    async def run_dispatcher(self) -> None:
        """Dispatches the queued events one at a time, for as long as the process lives."""
        while True:
            event = await self.events.get()
            try:
                await self.dispatch(event)
            except Exception:  # one event that fails must not stop the next
                logger.exception('a streaming event could not be sent')

    async def tick(self) -> None:
        """A heartbeat: SSE's `:thump`, an idle WebSocket closed, and every few beats each token checked again."""
        now, self.ticks = self.clock(), self.ticks + 1
        for connection in list(self.connections):
            if not connection.websocket:
                connection.offer(HEARTBEAT)
            elif not connection.subscriptions and now - connection.idle_since >= self.settings.idle_seconds:
                connection.close(CLOSE_IDLE)
        if self.ticks % self.settings.sweep_every:
            return
        held = [item for item in self.connections if item.closed is None]
        if held:
            usable = await self.blocking(self.renderer.still_usable, [item.viewer for item in held])
            for connection, still in zip(held, usable):
                if not still:
                    connection.close(CLOSE_TOKEN)


@dataclass(frozen=True)
class Deleted:
    """The message that a status is gone. It has the shape of render.Message, with the status's id as its payload."""
    stream: list
    status_id: str
    event: str = 'delete'

    @property
    def payload(self) -> str:
        """The status's id, as Mastodon sends it."""
        return self.status_id


def ws_text(message) -> str:
    """A message as the WebSocket sends it."""
    return json.dumps({'stream': message.stream, 'event': message.event, 'payload': message.payload})


def sse_text(item) -> str:
    """A queue item as a server-sent event."""
    if item is HEARTBEAT:
        return ':thump\n\n'
    return f'event: {item.event}\ndata: {item.payload}\n\n'


def _token_of(headers, query, protocols: list[str] | None = None) -> str | None:
    """The access token, where Mastodon takes it from: the Authorization header, `access_token`, or (a WebSocket's)
    Sec-WebSocket-Protocol."""
    credentials = bearer_credentials(headers.get('authorization'))
    if credentials is not None:
        return credentials
    if query.get('access_token'):
        return query['access_token']
    return protocols[0] if protocols else None


def _is_trusted(address: str, trusted: tuple) -> bool:
    """Whether the address is in one of the networks."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(parsed in network for network in trusted)


def client_address(headers, client, trusted_header: str, trusted: tuple) -> str:
    """The client's address for the per-address cap. The peer's own, unless the peer is a trusted proxy: then the
    configured header (TRUSTED_CLIENT_IP_HEADER, a CDN's single address, its last entry as app.get_ip_address reads
    it), else X-Forwarded-For's right-most entry that is not itself a trusted proxy (every hop appends; entries left
    of the first untrusted one are the client's to write)."""
    peer = client[0] if client else ''
    if not _is_trusted(peer, trusted):
        return peer
    if trusted_header:
        value = headers.get(trusted_header, '')
        return value.rsplit(',', 1)[-1].strip() or peer
    hops = [hop.strip() for hop in headers.get('x-forwarded-for', '').split(',') if hop.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, trusted):
            return hop
    return hops[0] if hops else peer


def _error(message: str, status: int) -> JSONResponse:
    """Mastodon's JSON error."""
    return JSONResponse({'error': message}, status_code=status)


def build_app(renderer, settings: Settings, feed, blocking, enabled: bool = True, clock=time.monotonic,
              sleep=asyncio.sleep) -> Starlette:
    """The ASGI app. `feed` is an async iterator of raw events (Redis in production), `blocking(fn, *args)` runs
    PieFed's synchronous code (the thread pool), `sleep` paces the heartbeat."""
    hub = Hub(renderer, blocking, settings, clock)

    async def consume():
        async for raw in feed:
            hub.receive(raw)

    async def beat():
        while True:
            await sleep(settings.heartbeat_seconds)
            try:
                await hub.tick()
            except Exception:
                logger.exception('the streaming heartbeat failed')

    @asynccontextmanager
    async def lifespan(_app):
        tasks = [asyncio.create_task(job()) for job in (consume, hub.run_dispatcher, beat)] if enabled else []
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def health(request):
        return PlainTextResponse('OK') if enabled else _error('Not found', 404)

    async def opened(host: str, token: str | None, wanted):
        """The viewer and, for `wanted` (a Subscription or None), their admission; Denied or Refused as refused."""
        viewer = await blocking(renderer.authenticate, host, token)
        if wanted is not None:
            await blocking(renderer.admit, viewer, wanted)
        return viewer

    async def events(request):
        if not enabled:
            return _error('Not found', 404)
        try:
            wanted = sse_subscription(request.path_params['path'], request.query_params)
            viewer = await opened(request.headers.get('host', ''), _token_of(request.headers, request.query_params),
                                  wanted)
        except (Refused, Denied) as refused:
            return _error(refused.message, refused.status)
        connection = Connection(viewer, False, settings, clock(),
                                client_address(request.headers, request.scope.get('client'), settings.trusted_ip_header,
                                               settings.trusted_proxies))
        connection.subscriptions[wanted] = None
        if (refusal := hub.admit(connection)) is not None:
            return _error(*refusal)
        return StreamingResponse(_sse(connection), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    async def _sse(connection: Connection):
        try:
            yield ':)\n\n'
            while (item := await connection.queue.get()) is not ENDED:
                yield sse_text(item)
        finally:
            hub.remove(connection)

    async def socket(websocket: WebSocket):
        if not enabled:
            await websocket.send_denial_response(_error('Not found', 404))
            return
        protocols = list(websocket.scope.get('subprotocols') or [])
        query = websocket.query_params
        try:
            wanted = subscription(query['stream'], query.get('tag'), query.get('list')) if query.get('stream') else None
            viewer = await opened(websocket.headers.get('host', ''), _token_of(websocket.headers, query, protocols),
                                  wanted)
        except (Refused, Denied) as refused:
            await websocket.send_denial_response(_error(refused.message, refused.status))
            return
        connection = Connection(viewer, True, settings, clock(),
                                client_address(websocket.headers, websocket.scope.get('client'),
                                               settings.trusted_ip_header, settings.trusted_proxies))
        if wanted is not None:
            connection.subscriptions[wanted] = None
        if (refusal := hub.admit(connection)) is not None:
            await websocket.send_denial_response(_error(*refusal))
            return
        await websocket.accept(subprotocol=protocols[0] if protocols else None)
        try:
            await _serve(websocket, connection)
        finally:
            hub.remove(connection)

    async def _serve(websocket: WebSocket, connection: Connection):
        reader = asyncio.create_task(_read(websocket, connection))
        try:
            while (item := await connection.queue.get()) is not ENDED:
                await websocket.send_text(item if isinstance(item, str) else ws_text(item))
            await websocket.close(connection.closed)
        except (WebSocketDisconnect, RuntimeError):
            pass  # the app went away while a message was on its way
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def _read(websocket: WebSocket, connection: Connection):
        try:
            while True:
                await _handle(connection, await websocket.receive_text())
        except (WebSocketDisconnect, RuntimeError, KeyError):
            connection.close(CLOSE_IDLE)

    async def _handle(connection: Connection, text: str):
        try:
            parsed = parse_message(text)
            if parsed is None:
                return
            action, wanted = parsed
            if action == 'unsubscribe':
                connection.subscriptions.pop(wanted, None)
                if not connection.subscriptions:
                    connection.idle_since = clock()
                return
            if wanted in connection.subscriptions:
                return
            if len(connection.subscriptions) >= settings.max_subscriptions:
                raise Refused('Too many subscriptions', 400)
            await blocking(renderer.admit, connection.viewer, wanted)
            connection.subscriptions[wanted] = None
        except (Refused, Denied) as refused:
            connection.offer(json.dumps({'error': refused.message, 'status': refused.status}))

    app = Starlette(routes=[Route('/api/v1/streaming/health', health),
                            Route('/api/v1/streaming/{path:path}', events),
                            WebSocketRoute('/api/v1/streaming', socket)], lifespan=lifespan)
    app.state.hub = hub
    return app
