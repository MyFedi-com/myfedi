"""The streaming process's transport, driven through the ASGI protocol itself. There is no real time (the clock is a
number the test moves, and the heartbeat is `hub.tick()`), no Redis (events are handed to the hub) and no threads
(PieFed's side is a stand-in run inline). Who may see what is in tests/test_mastodon_streaming_visibility.py.
"""
import asyncio
import json

import pytest

from app.mastodon.streaming import server
from app.mastodon.streaming.channels import Subscription
from app.mastodon.streaming.render import CLOSE, Denied, Message, Viewer
from app.mastodon.streaming.server import Connection, Settings, build_app

HOST = 'h.example'
STEP = 5   # seconds a test waits for a message before failing, never part of what it checks


class Stand:
    """PieFed's side. Tokens 'good' and 'twin' are person 7; 'other', 'third' and 'fourth' are persons 8 to 10. Every
    status event is an update on each timeline stream, and a notification goes to its person's user streams. Put a token
    id in `revoked` to make it unusable; `asked` records the render calls.
    """

    def __init__(self):
        self.viewers = {'good': Viewer(1, 7, 'read', HOST), 'twin': Viewer(3, 7, 'read', HOST),
                        'other': Viewer(2, 8, 'read', HOST), 'third': Viewer(4, 9, 'read', HOST),
                        'fourth': Viewer(5, 10, 'read', HOST)}
        self.revoked = set()
        self.asked = []

    def authenticate(self, host, token):
        if host != HOST:
            raise Denied('Misdirected Request', 421)
        if token is None:
            raise Denied('Missing access token', 401)
        if token not in self.viewers:
            raise Denied('Invalid access token', 401)
        return self.viewers[token]

    def admit(self, viewer, subscription):
        if subscription.name == 'list' and subscription.param == '9':
            raise Denied('Not authorized to stream this list', 401)
        if subscription.kind.person and viewer.user_id is None:
            raise Denied('Missing access token', 401)

    def render(self, event, targets):
        self.asked.append((event, targets))
        return [self._one(event, viewer, subscriptions) for viewer, subscriptions in targets]

    def _one(self, event, viewer, subscriptions):
        if viewer.token_id in self.revoked:
            return CLOSE
        if event['event'] == 'notification':
            return [Message(item.label, 'notification', '{"n":1}') for item in subscriptions
                    if item.name.startswith('user')]
        name = 'update' if event['event'] == 'status' else 'status.update'
        return [Message(item.label, name, json.dumps({'id': str(event['id'])}), str(event['id']))
                for item in subscriptions if item.name not in ('user:notification', 'direct')]

    def still_usable(self, viewers):
        return [viewer.token_id not in self.revoked for viewer in viewers]


async def inline(fn, *args):
    """Stands in for the thread pool: runs the blocking call at once."""
    return fn(*args)


class Clock:
    """A clock that moves only when the test changes `now`."""
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Peer:
    """One ASGI connection: what the app sends lands in `outbox`; `inbox` is what it receives."""

    def __init__(self, app, scope):
        self.inbox, self.outbox = asyncio.Queue(), asyncio.Queue()
        self.task = asyncio.create_task(app(scope, self.inbox.get, self.outbox.put))

    async def sent(self):
        return await asyncio.wait_for(self.outbox.get(), STEP)

    async def finished(self):
        await asyncio.wait_for(self.task, STEP)


def _scope(kind, path, query=b'', headers=(), subprotocols=()):
    scope = {'type': kind, 'path': path, 'raw_path': path.encode(), 'root_path': '', 'query_string': query,
             'headers': [(b'host', HOST.encode()), *headers], 'scheme': 'ws' if kind == 'websocket' else 'http',
             'server': ('testserver', 80), 'client': ('127.0.0.1', 1)}
    if kind == 'websocket':
        scope.update(subprotocols=list(subprotocols), extensions={'websocket.http.response': {}})
    else:
        scope.update(method='GET', http_version='1.1')
    return scope


async def _open_socket(app, query=b'access_token=good', **kwargs):
    """A WebSocket connection and the server's first answer: the accept, or the start of a refusal."""
    peer = Peer(app, _scope('websocket', '/api/v1/streaming', query, **kwargs))
    await peer.inbox.put({'type': 'websocket.connect'})
    return peer, await peer.sent()


async def _send(peer, message):
    await peer.inbox.put({'type': 'websocket.receive', 'text': json.dumps(message)})


async def _settle():
    """Let every task run until it waits on something only the test can give (no clock involved)."""
    for _ in range(20):
        await asyncio.sleep(0)


def _app(stand=None, settings=Settings(), clock=None, **kwargs):
    """The streaming app with a stand-in for each outside part. Its hub is at `app.state.hub`."""
    return build_app(stand or Stand(), settings, _nothing(), inline, clock=clock or Clock(), **kwargs)


async def _nothing():
    """An event feed that ends at once. The unreachable yield makes it an async generator."""
    return
    yield   # pragma: no cover


def run(coroutine):
    return asyncio.run(coroutine)


def _decoded(message):
    return json.loads(message['text'])


def test_a_socket_subscribes_and_is_sent_updates_in_mastodons_shape():
    async def scenario():
        app = _app()
        peer, accepted = await _open_socket(app)
        assert accepted == {'type': 'websocket.accept', 'subprotocol': None, 'headers': []}
        await _send(peer, {'type': 'subscribe', 'stream': 'hashtag', 'tag': '#Pie'})
        await _settle()
        await app.state.hub.dispatch({'event': 'status', 'kind': 'post', 'id': 5})
        assert _decoded(await peer.sent()) == {'stream': ['hashtag', 'pie'], 'event': 'update',
                                               'payload': '{"id": "5"}'}
        await app.state.hub.dispatch({'event': 'edit', 'kind': 'post', 'id': 5})
        assert _decoded(await peer.sent())['event'] == 'status.update'
        await _send(peer, {'type': 'subscribe', 'stream': 'user'})
        await _send(peer, {'type': 'unsubscribe', 'stream': 'user'})
        await _send(peer, {'type': 'unsubscribe', 'stream': 'hashtag', 'tag': 'pie'})
        await _settle()
        await app.state.hub.dispatch({'event': 'status', 'kind': 'post', 'id': 6})
        assert peer.outbox.empty()
        await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
        await peer.finished()
        assert app.state.hub.connections == set() and app.state.hub.by_user == {}
    run(scenario())


@pytest.mark.parametrize('where', ['header', 'lowercase-header', 'query', 'protocol'])
def test_the_token_comes_as_mastodon_takes_it(where):
    async def scenario():
        app = _app()
        if where == 'header':
            peer, accepted = await _open_socket(app, b'', headers=[(b'authorization', b'Bearer good')])
        elif where == 'lowercase-header':   # RFC 9110 §11.1: the scheme in any case
            peer, accepted = await _open_socket(app, b'', headers=[(b'authorization', b'bearer  good')])
        elif where == 'query':
            peer, accepted = await _open_socket(app, b'access_token=good')
        else:
            peer, accepted = await _open_socket(app, b'', subprotocols=['good'])
        assert accepted['type'] == 'websocket.accept'
        assert accepted['subprotocol'] == ('good' if where == 'protocol' else None)
        [connection] = app.state.hub.connections
        assert connection.viewer.user_id == 7
        await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
        await peer.finished()
    run(scenario())


@pytest.mark.parametrize('query, host, status, error', [
    (b'access_token=bad', HOST, 401, 'Invalid access token'),
    (b'access_token=good', 'elsewhere.example', 421, 'Misdirected Request'),
    (b'stream=user', HOST, 401, 'Missing access token'),
    (b'access_token=good&stream=nonsense', HOST, 400, 'Unknown stream type'),
    (b'access_token=good&stream=hashtag', HOST, 400, 'Missing tag name parameter'),
    (b'access_token=good&stream=list&list=9', HOST, 401, 'Not authorized to stream this list'),
])
def test_a_refused_handshake_is_answered_over_http(query, host, status, error):
    async def scenario():
        scope = _scope('websocket', '/api/v1/streaming', query)
        scope['headers'] = [(b'host', host.encode())]
        peer = Peer(_app(), scope)
        await peer.inbox.put({'type': 'websocket.connect'})
        start, body = await peer.sent(), await peer.sent()
        assert start['type'] == 'websocket.http.response.start' and start['status'] == status
        assert json.loads(body['body']) == {'error': error}
        await peer.finished()
    run(scenario())


def test_the_stream_parameter_subscribes_at_once_and_list_and_tag_label_the_messages():
    async def scenario():
        app = _app()
        peer, _accepted = await _open_socket(app, b'access_token=good&stream=list&list=12')
        await app.state.hub.dispatch({'event': 'status', 'kind': 'post', 'id': 1})
        assert _decoded(await peer.sent())['stream'] == ['list', '12']
        await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
        await peer.finished()
    run(scenario())


def test_a_refused_or_odd_message_is_answered_and_the_socket_stays():
    async def scenario():
        app = _app(settings=Settings(max_subscriptions=2))
        peer, _accepted = await _open_socket(app)
        for text in ('not json', '[]', '{"type": "ping"}'):
            await peer.inbox.put({'type': 'websocket.receive', 'text': text})
        await _send(peer, {'type': 'subscribe', 'stream': 'list', 'list': '9'})
        assert _decoded(await peer.sent()) == {'error': 'Not authorized to stream this list', 'status': 401}
        await _send(peer, {'type': 'subscribe', 'stream': 'nonsense'})
        assert _decoded(await peer.sent()) == {'error': 'Unknown stream type', 'status': 400}
        for stream in ('user', 'user', 'public', 'direct'):   # the second user is already held
            await _send(peer, {'type': 'subscribe', 'stream': stream})
        assert _decoded(await peer.sent()) == {'error': 'Too many subscriptions', 'status': 400}
        [connection] = app.state.hub.connections
        assert [item.name for item in connection.subscriptions] == ['user', 'public']
        await peer.inbox.put({'type': 'websocket.receive', 'bytes': b'\x00'})   # not text: the app is gone
        assert (await peer.sent()) == {'type': 'websocket.close', 'code': 1000, 'reason': ''}
        await peer.finished()
    run(scenario())


def test_a_delete_reaches_only_where_the_status_was_sent_and_only_once():
    async def scenario():
        app = _app()
        hub = app.state.hub
        shown, _a = await _open_socket(app, b'access_token=good&stream=public')
        unshown, _b = await _open_socket(app, b'access_token=other')
        await hub.dispatch({'event': 'status', 'kind': 'post', 'id': 4})
        await shown.sent()
        await hub.dispatch({'event': 'delete', 'status_id': '4'})
        assert _decoded(await shown.sent()) == {'stream': ['public'], 'event': 'delete', 'payload': '4'}
        await hub.dispatch({'event': 'delete', 'status_id': '4'})
        await _settle()
        assert shown.outbox.empty() and unshown.outbox.empty()
        for peer in (shown, unshown):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
    run(scenario())


def test_a_connection_remembers_a_bounded_number_of_statuses():
    connection = Connection(Viewer(None, None, '', HOST), True, Settings(remembered=2), 0)
    for number in ('1', '2', '1', '3'):
        connection.remember(number, ['public'])
    connection.remember('3', ['user'])
    assert list(connection.sent) == ['1', '3'] and connection.sent['3'] == [['public'], ['user']]


def test_a_slow_consumer_is_dropped_and_others_are_not_held_up():
    async def scenario():
        app = _app(settings=Settings(queue=2))
        hub = app.state.hub
        inbox, stuck = asyncio.Queue(), asyncio.Event()
        await inbox.put({'type': 'websocket.connect'})

        async def send(message):   # the network takes the first message and never the next
            if message['type'] == 'websocket.send':
                await stuck.wait()
        slow = asyncio.create_task(app(_scope('websocket', '/api/v1/streaming', b'access_token=good&stream=public'),
                                       inbox.get, send))
        fast, _b = await _open_socket(app, b'access_token=other&stream=public')
        await _settle()
        connection = next(item for item in hub.connections if item.viewer.user_id == 7)
        for number in (1, 2, 3, 4):   # the first is on the wire, two wait, the fourth finds no room
            await hub.dispatch({'event': 'status', 'kind': 'post', 'id': number})
            await _settle()
        assert connection.closed == server.CLOSE_SLOW and connection.queue.qsize() == 1
        connection.offer('after')   # nothing more is queued once closed, nor closed again
        connection.close(server.CLOSE_IDLE)
        assert connection.queue.qsize() == 1 and connection.closed == server.CLOSE_SLOW
        assert [_decoded(await fast.sent())['payload'] for _ in range(4)] == \
            ['{"id": "1"}', '{"id": "2"}', '{"id": "3"}', '{"id": "4"}']
        slow.cancel()
        await asyncio.gather(slow, return_exceptions=True)
        await fast.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
        await fast.finished()
    run(scenario())


def test_a_token_no_longer_usable_closes_its_socket():
    async def scenario():
        stand = Stand()
        app = _app(stand)
        peer, _a = await _open_socket(app, b'access_token=good&stream=public')
        stand.revoked.add(1)
        await app.state.hub.dispatch({'event': 'status', 'kind': 'post', 'id': 1})
        assert (await peer.sent()) == {'type': 'websocket.close', 'code': 1008, 'reason': ''}
        await peer.finished()
    run(scenario())


def test_connections_are_capped_per_person_and_in_all():
    async def scenario():
        app = _app(settings=Settings(max_per_user=1, max_connections=2))
        first, _a = await _open_socket(app)
        twin = Peer(app, _scope('websocket', '/api/v1/streaming', b'access_token=twin'))
        await twin.inbox.put({'type': 'websocket.connect'})
        refused = await twin.sent()
        assert refused['status'] == 429 and json.loads((await twin.sent())['body']) == \
            {'error': 'Too many connections for this account'}
        second, _b = await _open_socket(app, b'access_token=other')
        third = Peer(app, _scope('websocket', '/api/v1/streaming', b'access_token=third'))
        await third.inbox.put({'type': 'websocket.connect'})
        assert (await third.sent())['status'] == 503
        for peer in (first, second):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
        assert app.state.hub.connections == set()
    run(scenario())


def test_an_idle_socket_is_closed_and_a_subscribed_one_is_not():
    async def scenario():
        clock = Clock()
        app = _app(settings=Settings(idle_seconds=60, sweep_every=1000), clock=clock)
        idle, _a = await _open_socket(app)
        busy, _b = await _open_socket(app, b'access_token=other&stream=public')
        clock.now += 59
        await app.state.hub.tick()
        await _settle()
        assert idle.outbox.empty()
        clock.now += 1
        await app.state.hub.tick()
        assert (await idle.sent()) == {'type': 'websocket.close', 'code': 1000, 'reason': ''}
        await _settle()
        assert busy.outbox.empty()
        await _send(busy, {'type': 'unsubscribe', 'stream': 'public'})
        await _settle()
        clock.now += 60
        await app.state.hub.tick()
        assert (await busy.sent())['code'] == 1000
        await idle.finished()
        await busy.finished()
    run(scenario())


def test_the_sweep_closes_connections_whose_token_went_and_leaves_nobodys():
    async def scenario():
        stand = Stand()
        app = _app(stand, settings=Settings(sweep_every=2))
        hub = app.state.hub
        mine, _a = await _open_socket(app, b'access_token=good&stream=public')
        _theirs, _c = await _open_socket(app, b'access_token=other&stream=public')
        stand.revoked.add(1)
        await hub.tick()
        await _settle()
        assert mine.outbox.empty()   # the first beat checks no token
        await hub.tick()
        assert (await mine.sent())['code'] == 1008
        await mine.finished()
    run(scenario())


def test_events_go_only_to_connections_that_could_want_them():
    async def scenario():
        stand = Stand()
        app = _app(stand, settings=Settings(threads=2))
        hub = app.state.hub
        notified, _a = await _open_socket(app, b'access_token=good&stream=user:notification')
        direct, _b = await _open_socket(app, b'access_token=other&stream=direct')
        public, _c = await _open_socket(app, b'access_token=other&stream=public')
        await hub.dispatch({'event': 'notification', 'user_id': 8, 'id': 1})   # nobody's user stream is person 8's
        await hub.dispatch({'event': 'unknown'})
        assert stand.asked == []
        await hub.dispatch({'event': 'notification', 'user_id': 7, 'id': 1})
        assert _decoded(await notified.sent())['event'] == 'notification'
        await hub.dispatch({'event': 'chat', 'id': 3})
        assert [targets for _e, targets in stand.asked][-1] == [(stand.viewers['other'], (Subscription('direct'),))]
        await hub.dispatch({'event': 'status', 'kind': 'post', 'id': 2})
        assert _decoded(await public.sent())['event'] == 'update'
        for peer in (notified, direct, public):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
    run(scenario())


def test_a_viewer_split_across_threads_keeps_each_answer_with_its_connection():
    assert server._chunks([1, 2, 3, 4, 5], 2) == [[1, 2, 3], [4, 5]]
    assert server._chunks([1], 4) == [[1]]


def test_the_socket_going_away_while_sending_ends_quietly():
    async def scenario():
        app = _app()
        inbox, sent = asyncio.Queue(), []
        await inbox.put({'type': 'websocket.connect'})

        async def send(message):
            sent.append(message)
            if message['type'] == 'websocket.send':
                raise RuntimeError('the socket is closed')
        task = asyncio.create_task(app(_scope('websocket', '/api/v1/streaming', b'access_token=good&stream=public'),
                                       inbox.get, send))
        await _settle()
        await app.state.hub.dispatch({'event': 'status', 'kind': 'post', 'id': 1})
        await asyncio.wait_for(task, STEP)
        assert [message['type'] for message in sent] == ['websocket.accept', 'websocket.send']
        assert app.state.hub.connections == set()
    run(scenario())


async def _open_events(app, path, query=b'access_token=good'):
    """A server-sent events connection and the start of its answer."""
    peer = Peer(app, _scope('http', f'/api/v1/streaming/{path}', query))
    return peer, await peer.sent()


def test_server_sent_events_carry_updates_and_heartbeats():
    async def scenario():
        app = _app()
        hub = app.state.hub
        peer, start = await _open_events(app, 'public', b'access_token=good&only_media=true')
        assert start['status'] == 200 and (b'content-type', b'text/event-stream; charset=utf-8') in start['headers']
        assert (await peer.sent())['body'] == b':)\n\n'
        await hub.dispatch({'event': 'status', 'kind': 'post', 'id': 9})
        assert (await peer.sent())['body'] == b'event: update\ndata: {"id": "9"}\n\n'
        await hub.tick()
        assert (await peer.sent())['body'] == b':thump\n\n'
        await hub.dispatch({'event': 'delete', 'status_id': '9'})
        assert (await peer.sent())['body'] == b'event: delete\ndata: 9\n\n'
        [connection] = hub.connections
        assert [item.name for item in connection.subscriptions] == ['public:media']
        connection.close(server.CLOSE_SLOW)
        assert (await peer.sent()) == {'type': 'http.response.body', 'body': b'', 'more_body': False}
        await peer.inbox.put({'type': 'http.disconnect'})
        await peer.finished()
        assert hub.connections == set()
    run(scenario())


@pytest.mark.parametrize('path, query, status, error', [
    ('nonsense', b'', 404, 'Not found'),
    ('user', b'', 401, 'Missing access token'),
    ('user', b'access_token=bad', 401, 'Invalid access token'),
    ('hashtag/local', b'access_token=good', 400, 'Missing tag name parameter'),
    ('list', b'access_token=good&list=9', 401, 'Not authorized to stream this list'),
])
def test_a_refused_stream_is_answered_as_mastodon_answers(path, query, status, error):
    async def scenario():
        peer, start = await _open_events(_app(), path, query)
        assert start['status'] == status and json.loads((await peer.sent())['body']) == {'error': error}
        await peer.finished()
    run(scenario())


def test_server_sent_events_are_capped_too():
    async def scenario():
        app = _app(settings=Settings(max_per_user=1))
        first, _start = await _open_events(app, 'user')
        await first.sent()
        _second, refused = await _open_events(app, 'user/notification')
        assert refused['status'] == 429
        await first.inbox.put({'type': 'http.disconnect'})
        await first.finished()
    run(scenario())


def test_health_and_streaming_switched_off():
    async def scenario():
        on = Peer(_app(), _scope('http', '/api/v1/streaming/health'))
        assert (await on.sent())['status'] == 200 and (await on.sent())['body'] == b'OK'
        off = _app(enabled=False)
        for path in ('/api/v1/streaming/health', '/api/v1/streaming/public'):
            peer = Peer(off, _scope('http', path))
            assert (await peer.sent())['status'] == 404
        socket = Peer(off, _scope('websocket', '/api/v1/streaming', b'access_token=good'))
        await socket.inbox.put({'type': 'websocket.connect'})
        assert (await socket.sent())['status'] == 404
    run(scenario())


def test_the_feed_is_checked_in_order_and_a_failure_does_not_stop_it(caplog):
    async def scenario():
        stand, heard, gate, beats = Stand(), asyncio.Queue(), asyncio.Event(), asyncio.Queue()

        async def feed():
            await gate.wait()   # once the socket below is subscribed
            for raw in (b'not json', b'[1]', json.dumps({'event': 'status', 'kind': 'post', 'id': 1}).encode(),
                        json.dumps({'event': 'status', 'kind': 'post', 'id': 2}),
                        json.dumps({'event': 'status', 'kind': 'post', 'id': 3})):
                yield raw
            await asyncio.Event().wait()   # Redis stays connected

        async def sleep(seconds):
            assert seconds == 15
            await beats.get()

        original = stand.render

        def render(event, targets):
            if event['id'] == 2:
                raise RuntimeError('boom')
            heard.put_nowait(event['id'])
            return original(event, targets)
        stand.render = render
        app = build_app(stand, Settings(), feed(), inline, clock=Clock(), sleep=sleep)
        async with app.router.lifespan_context(app):
            peer, _a = await _open_socket(app, b'access_token=good&stream=public')
            gate.set()
            assert [await asyncio.wait_for(heard.get(), STEP) for _ in range(2)] == [1, 3]
            assert [_decoded(await peer.sent())['payload'] for _ in range(2)] == ['{"id": "1"}', '{"id": "3"}']
            app.state.hub.tick = _broken_tick
            await beats.put(None)
            await _settle()
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
        assert 'not JSON' in caplog.text and 'could not be sent' in caplog.text and 'heartbeat failed' in caplog.text
    run(scenario())


async def _broken_tick():
    """Replaces the hub's tick in the test of a heartbeat that fails."""
    raise RuntimeError('a broken beat')


def test_past_the_backlog_an_event_is_dropped_and_counted(caplog):
    async def scenario():
        hub = _app(settings=Settings(backlog=1)).state.hub
        hub.receive('{"event": "status", "id": 1}')
        hub.receive('{"event": "status", "id": 2}')
        assert hub.events.qsize() == 1 and hub.dropped == 1
    run(scenario())
    assert 'backlog is full' in caplog.text


def test_settings_come_from_the_config():
    config = {'STREAMING_MAX_PER_USER': 1, 'STREAMING_MAX_CONNECTIONS': 2, 'STREAMING_QUEUE': 3,
              'STREAMING_BACKLOG': 4, 'STREAMING_IDLE_SECONDS': 5, 'STREAMING_THREADS': 6,
              'STREAMING_MAX_PER_IP': 7, 'TRUSTED_CLIENT_IP_HEADER': 'CF-Connecting-IP',
              'STREAMING_TRUSTED_PROXIES': '10.0.0.0/8'}
    assert Settings.from_config(config) == Settings(max_per_user=1, max_connections=2, queue=3, backlog=4,
                                                    idle_seconds=5, threads=6, max_per_ip=7,
                                                    trusted_ip_header='CF-Connecting-IP',
                                                    trusted_proxies=server.trusted_networks('10.0.0.0/8'))


def test_a_sweep_with_no_connection_asks_nothing():
    async def scenario():
        stand = Stand()
        app = _app(stand, settings=Settings(sweep_every=1))
        stand.still_usable = None   # asking would fail
        await app.state.hub.tick()
    run(scenario())


def _from(address_header: bytes, value: bytes):
    return [(address_header, value)]


async def _try(app, token: bytes, headers=(), client=('127.0.0.1', 1)):
    """A WebSocket opened to the public stream from a chosen client address, and the server's first answer."""
    scope = _scope('websocket', '/api/v1/streaming', b'access_token=' + token + b'&stream=public', headers=headers)
    scope['client'] = client
    peer = Peer(app, scope)
    await peer.inbox.put({'type': 'websocket.connect'})
    return peer, await peer.sent()


def test_one_address_cannot_take_the_capacity_others_need():
    """Without the cap (STREAMING_MAX_PER_IP) one client could fill the process's total and leave every other account a
    503. The address is the last X-Forwarded-For entry, the one the proxy appended, as the web app's ProxyFix(x_for=1)
    reads it, so a forged first entry is not a new address.
    """
    async def scenario():
        app = _app(settings=Settings(max_per_ip=2, max_connections=3))
        a1, first = await _try(app, b'good', _from(b'x-forwarded-for', b'198.51.100.1, 203.0.113.5'))
        a2, second = await _try(app, b'other', _from(b'x-forwarded-for', b'198.51.100.2, 203.0.113.5'))
        a3, refused = await _try(app, b'third', _from(b'x-forwarded-for', b'198.51.100.3,203.0.113.5'))
        assert first['type'] == second['type'] == 'websocket.accept'
        assert refused['status'] == 429 and json.loads((await a3.sent())['body']) == \
            {'error': 'Too many connections from this address'}
        b1, elsewhere = await _try(app, b'third', _from(b'x-forwarded-for', b'203.0.113.77'))
        assert elsewhere['type'] == 'websocket.accept'
        for peer in (a1, a2, b1):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
        assert app.state.hub.by_ip == {}
    run(scenario())


def test_without_a_forwarded_header_the_peer_is_the_address_and_a_cdn_header_can_be_trusted():
    async def scenario():
        app = _app(settings=Settings(max_per_ip=1))
        p1, accepted = await _try(app, b'good', client=('192.0.2.1', 5))
        _p2, refused = await _try(app, b'other', client=('192.0.2.1', 6))
        assert accepted['type'] == 'websocket.accept' and refused['status'] == 429
        cdn = _app(settings=Settings(max_per_ip=1, trusted_ip_header='cf-connecting-ip'))
        c1, one = await _try(cdn, b'good', _from(b'cf-connecting-ip', b'198.51.100.8'))
        c2, two = await _try(cdn, b'other', [(b'cf-connecting-ip', b'198.51.100.9'),
                                              (b'x-forwarded-for', b'198.51.100.8')])
        assert one['type'] == two['type'] == 'websocket.accept'
        _c3, over = await _try(cdn, b'third', _from(b'cf-connecting-ip', b'198.51.100.8'))
        assert over['status'] == 429
        for peer in (p1, c1, c2):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
    run(scenario())


def test_a_forwarded_address_is_believed_only_from_a_trusted_proxy():
    """A client that reaches the streaming port itself could write the header and pick its own address, stepping round
    the cap. It is read only when the peer is a trusted proxy (STREAMING_TRUSTED_PROXIES, loopback by default).
    """
    async def scenario():
        app = _app(settings=Settings(max_per_ip=1))
        direct = ('192.0.2.50', 9)
        p1, first = await _try(app, b'good', _from(b'x-forwarded-for', b'198.51.100.1'), client=direct)
        _p2, second = await _try(app, b'other', _from(b'x-forwarded-for', b'198.51.100.2'), client=direct)
        assert first['type'] == 'websocket.accept' and second['status'] == 429   # one address: the peer's
        proxied, third = await _try(app, b'third', _from(b'x-forwarded-for', b'198.51.100.3'), client=('127.0.0.1', 4))
        assert third['type'] == 'websocket.accept'   # loopback is the proxy
        for peer in (p1, proxied):
            await peer.inbox.put({'type': 'websocket.disconnect', 'code': 1000})
            await peer.finished()
        assert app.state.hub.by_ip == {}
    run(scenario())


@pytest.mark.parametrize('header, peer, trusted, expected', [
    ('198.51.100.7, 10.1.2.3, 10.4.5.6', '10.9.9.9', ('10.0.0.0/8',), '198.51.100.7'),   # every proxy hop skipped
    ('198.51.100.7, 203.0.113.9, 10.4.5.6', '10.9.9.9', ('10.0.0.0/8',), '203.0.113.9'),  # the nearest untrusted hop
    ('10.1.1.1, 10.2.2.2', '10.9.9.9', ('10.0.0.0/8',), '10.1.1.1'),   # all proxies: the first
    ('not-an-address, 10.2.2.2', '10.9.9.9', ('10.0.0.0/8',), 'not-an-address'),
    (' , ', '127.0.0.1', ('127.0.0.1/32',), '127.0.0.1'),
    ('198.51.100.7', 'unix-socket', ('127.0.0.1/32',), 'unix-socket'),
    ('198.51.100.7', '::1', ('::1/128',), '198.51.100.7'),
])
def test_the_address_behind_a_chain_of_proxies(header, peer, trusted, expected):
    networks = server.trusted_networks(','.join(trusted))
    assert server.client_address({'x-forwarded-for': header}, (peer, 1), '', networks) == expected


def test_trusted_proxies_are_read_from_their_setting():
    assert [str(net) for net in server.trusted_networks(' 127.0.0.1 , ::1,10.0.0.0/8,,bogus')] == \
        ['127.0.0.1/32', '::1/128', '10.0.0.0/8']
    assert server.client_address({}, None, '', server.trusted_networks('127.0.0.1')) == ''


def test_server_sent_events_are_capped_per_address_too():
    async def scenario():
        app = _app(settings=Settings(max_per_ip=1))
        first, _start = await _open_events(app, 'user')
        await first.sent()
        _second, refused = await _open_events(app, 'public', b'access_token=other')
        assert refused['status'] == 429
        await first.inbox.put({'type': 'http.disconnect'})
        await first.finished()
    run(scenario())
