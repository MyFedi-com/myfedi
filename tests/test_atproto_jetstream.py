"""The Jetstream consumer (app/atproto/jetstream.py): which accounts it follows, its cursor, its frames and how it
reconnects. The socket tests run against a local websockets server, `FakeJetstream`.
"""
import asyncio
import json
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
import websockets

from app import db
from app.atproto import actors, imports, ingest, jetstream
from app.models import User, UserFollower
from app.tables.connections import AtprotoCursor, SocialConnection
from tests.atproto_fake import plc
from tests.factories import make_user
from tests.test_community_add_post import instance


def frame(seq, collection='app.bsky.feed.post', did='did:plc:abcdefghijklmnopqrstuvwx'):
    return json.dumps({'$type': 'message', 'payload': {
        '$type': 'network.bsky.jetstream.subscribeEvents#commit', 'did': did, 'collection': collection,
        'operation': 'create', 'rkey': f'r{seq}', 'record': {'text': 'x'}, 'seq': seq}})


class FakeJetstream:
    """A Jetstream v2 on 127.0.0.1: each socket gets `frames`, then stays open until the client closes it. `paths` keeps
    the URL each socket asked for. A cursor below `floor` is refused, as Jetstream refuses one older than it keeps.
    """

    def __init__(self, frames, floor=0):
        self.frames, self.paths, self.floor = frames, [], floor
        self.ready = threading.Event()

    async def _serve(self, socket):
        self.paths.append(socket.request.path)
        for message in self.frames:
            await socket.send(message)
        try:
            await socket.wait_closed()
        except Exception:   # a client that vanishes
            pass

    def _refuse(self, connection, request):
        cursor = parse_qs(urlsplit(request.path).query).get('cursor')
        if cursor and int(cursor[0]) < self.floor:
            self.paths.append(request.path)
            return connection.respond(400, json.dumps({'error': 'CursorTooOld', 'message': 'below lookback floor'}))
        return None

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    async def start(self):
        self.server = await websockets.serve(self._serve, '127.0.0.1', 0, subprotocols=['xrpc.v1.json'],
                                             process_request=self._refuse)
        self.port = self.server.sockets[0].getsockname()[1]


def an_actor(did):
    """A saved remote user standing for the ATProto account `did`."""
    user = User(user_name=did, ap_id=did, ap_profile_id=actors.profile_url(did), ap_public_url=actors.profile_url(did),
                ap_domain=actors.DOMAIN, instance_id=actors.instance().id)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def follows(app, db_session, monkeypatch):
    """A member who follows one account, waits on another, and has one connected identity and one hosted account still
    waiting for its DID. Returns the list of events handed to ingestion, which is stubbed, as are the catch-ups.
    """
    member = make_user(instance(), 'member', local=True)
    db.session.commit()
    followed = an_actor('did:plc:abcdefghijklmnopqrstuvwx')
    pending = an_actor('did:plc:bbbbbbbbbbbbbbbbbbbbbbbb')
    db.session.add_all([
        UserFollower(local_user_id=member.id, remote_user_id=followed.id, is_inward=False, is_accepted=True),
        UserFollower(local_user_id=member.id, remote_user_id=pending.id, is_inward=False, is_accepted=None),
        SocialConnection(user_id=member.id, service='bluesky', variant='hosted', remote_id='did:plc:cccccccccccccccccccccccc',
                         remote_name='member.example', sealed_tokens='x', is_identity=True),
        SocialConnection(user_id=member.id, service='bluesky', variant='hosted', remote_id='waiting:1',
                         remote_name='w', sealed_tokens='x', is_identity=False)])
    db.session.commit()
    taken = []
    monkeypatch.setattr(ingest, 'take', taken.append)
    monkeypatch.setattr(actors, 'followed', lambda *args: None)
    monkeypatch.setattr(imports, 'catch_up_later', lambda *args: None)
    return taken


def test_the_wanted_dids_are_the_followed_and_the_identities(follows):
    assert jetstream.wanted_dids() == ['did:plc:abcdefghijklmnopqrstuvwx', 'did:plc:cccccccccccccccccccccccc']


def test_shards_and_the_url(app, monkeypatch):
    monkeypatch.setattr(jetstream, 'SHARD', 2)
    assert jetstream.shards(['a', 'b', 'c']) == [['a', 'b'], ['c']]
    monkeypatch.setitem(app.config, 'ATPROTO_JETSTREAM_URL', 'wss://jetstream.example/subscribe')
    with app.app_context():
        url = jetstream.url_of(['did:a', 'did:b'], 42)
        plain = jetstream.url_of(['did:a'], None)
    query = parse_qs(urlsplit(url).query)
    assert url.startswith('wss://jetstream.example/subscribe?') and query['dids'] == ['did:a', 'did:b']
    assert query['collections'] == list(jetstream.COLLECTIONS) and query['cursor'] == ['42']
    assert 'cursor' not in parse_qs(urlsplit(plain).query)


def test_the_cursor_is_each_jetstreams_own(app, db_session, monkeypatch):
    """Another Jetstream numbers its events on its own, so a cursor saved for one means nothing to it."""
    assert jetstream.load_cursor() is None
    jetstream.save_cursor(10)
    jetstream.save_cursor(25)
    assert jetstream.load_cursor() == 25 and AtprotoCursor.query.count() == 1
    monkeypatch.setitem(app.config, 'ATPROTO_JETSTREAM_URL', 'wss://jetstream.us-west.example/subscribe')
    assert jetstream.load_cursor() is None


def test_what_a_frame_becomes(follows):
    assert jetstream.on_frame(frame(7)) == 7 and follows[-1]['rkey'] == 'r7'
    assert jetstream.on_frame(frame(8, collection='app.bsky.graph.list')) == 8 and len(follows) == 1
    identity = json.dumps({'$type': 'message', 'payload': {'$type': 'x#identity', 'did': plc('x'), 'seq': 'n'}})
    assert jetstream.on_frame(identity) is None and len(follows) == 2
    for odd in ('not json', None, '[]', json.dumps({'$type': 'info'}), json.dumps({'$type': 'message', 'payload': 3})):
        assert jetstream.on_frame(odd) is None
    assert len(follows) == 2


def run_against(server_frames, app, monkeypatch, recheck=0.2, wanted=None, change_after=None, cursor=None, floor=0,
                runs=1):
    """Run one Consumer against a FakeJetstream sending `server_frames` and return the server. After `change_after`
    looks at the wanted DIDs, they become `wanted`. `cursor` is saved first, for this server's URL, which refuses one
    below `floor`.
    """
    server = FakeJetstream(server_frames, floor)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(server.start())
    monkeypatch.setitem(app.config, 'ATPROTO_JETSTREAM_URL', f'ws://127.0.0.1:{server.port}/xrpc/sub')
    if cursor is not None:
        jetstream.save_cursor(cursor)
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        calls = []
        original = jetstream.wanted_dids

        def wanted_dids():
            calls.append(1)
            return wanted if wanted is not None and len(calls) > (change_after or 0) else original()
        monkeypatch.setattr(jetstream, 'wanted_dids', wanted_dids)
        jetstream.run_forever(runs=runs, recheck=recheck)
    finally:
        asyncio.run_coroutine_threadsafe(server.stop(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
    return server


def test_a_run_follows_its_filter_until_it_changes(follows, app, monkeypatch):
    monkeypatch.setattr(jetstream, 'SAVE_EVERY', 0)
    server = run_against([frame(6), frame(9), 'odd'], app, monkeypatch, wanted=[plc('new')], change_after=2,
                         cursor=5)
    query = parse_qs(urlsplit(server.paths[0]).query)
    assert query['dids'] == ['did:plc:abcdefghijklmnopqrstuvwx', 'did:plc:cccccccccccccccccccccccc']
    assert query['cursor'] == ['5'] and [event['rkey'] for event in follows] == ['r6', 'r9']
    assert jetstream.load_cursor() == 9


def test_several_shards_keep_the_least_cursor(follows, app, monkeypatch):
    """The next run resumes from one cursor, so it must be that of the shard furthest behind."""
    monkeypatch.setattr(jetstream, 'SHARD', 1)
    monkeypatch.setattr(jetstream, 'SAVE_EVERY', 3600)
    consumer = jetstream.Consumer(['a', 'b'], None)
    consumer.seen(0, 30)
    consumer.seen(1, 12)
    consumer.seen(1, None)
    consumer.save()
    assert jetstream.load_cursor() == 12
    jetstream.Consumer([], None).save()
    assert jetstream.load_cursor() == 12


def test_with_nothing_wanted_it_waits(app, db_session, monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(jetstream.asyncio, 'sleep', sleep)
    jetstream.run_forever(runs=1, recheck=7)
    monkeypatch.setitem(app.config, 'ATPROTO_JETSTREAM_RECHECK', 3)
    jetstream.run_forever(runs=1)
    assert slept == [7, 3]


def test_actors_that_join_the_filter_are_caught_up(follows, app, monkeypatch):
    """Whoever joins the filter after the first run has posts from before its socket opened, which are read once. An
    account with no user row here is passed over.
    """
    jetstream.save_cursor(5)
    caught = []
    monkeypatch.setattr(actors, 'followed', lambda user_id, actor_id, limit: caught.append((user_id, actor_id, limit)))

    async def sleep(seconds):
        pass
    monkeypatch.setattr(jetstream.asyncio, 'sleep', sleep)
    monkeypatch.setattr(jetstream, 'wanted_dids', lambda: [])
    assert asyncio.run(jetstream.run_once(0, None)) == [] and caught == []
    monkeypatch.setattr(jetstream, 'wanted_dids', lambda: ['did:plc:abcdefghijklmnopqrstuvwx', plc('new')])

    class Ran:
        def __init__(self, dids, cursor):
            pass

        async def run(self, recheck):
            pass
    monkeypatch.setattr(jetstream, 'Consumer', Ran)
    asyncio.run(jetstream.run_once(0, [plc('new')]))
    followed = User.query.filter_by(ap_profile_id=actors.profile_url('did:plc:abcdefghijklmnopqrstuvwx')).one()
    assert caught == [(None, followed.id, jetstream.CATCH_UP)]


def test_a_members_own_account_is_caught_up_only_where_it_brings_posts_in(follows, monkeypatch):
    """The identity in `follows` does not; two members may have connected the same account, which is read once."""
    caught = []
    monkeypatch.setattr(imports, 'catch_up_later', lambda did, limit: caught.append((did, limit)))
    identity = SocialConnection.query.filter_by(is_identity=True).one()
    jetstream.catch_up({identity.remote_id})
    assert caught == []
    identity.import_own = True
    other = make_user(instance(), 'other', local=True)
    db.session.commit()
    db.session.add(SocialConnection(user_id=other.id, service='bluesky', variant='oauth', remote_id=identity.remote_id,
                                    remote_name='o', sealed_tokens='x', import_own=True))
    db.session.commit()
    jetstream.catch_up({identity.remote_id, plc('new')})
    assert caught == [(identity.remote_id, jetstream.CATCH_UP)]


@pytest.mark.parametrize('previous', [None, ['did:plc:abcdefghijklmnopqrstuvwx', 'did:plc:cccccccccccccccccccccccc']])
def test_with_no_cursor_everyone_is_caught_up(follows, monkeypatch, previous):
    """The stream starts at the present then, after a restart as after a change of filter; a cursor replays the rest."""
    caught = []

    async def ran(self, recheck):
        pass
    monkeypatch.setattr(jetstream, 'catch_up', caught.append)
    monkeypatch.setattr(jetstream.Consumer, 'run', ran)
    asyncio.run(jetstream.run_once(0, previous))
    assert caught == [{'did:plc:abcdefghijklmnopqrstuvwx', 'did:plc:cccccccccccccccccccccccc'}]
    jetstream.save_cursor(5)
    asyncio.run(jetstream.run_once(0, previous))
    assert [did for dids in caught[1:] for did in dids] == []


def test_a_socket_that_fails_is_tried_again_after_a_wait(follows, app, monkeypatch):
    monkeypatch.setitem(app.config, 'ATPROTO_JETSTREAM_URL', 'ws://127.0.0.1:9/nothing-listens')
    waits = []
    monkeypatch.setattr(jetstream.time, 'sleep', waits.append)
    jetstream.run_forever(runs=2, recheck=0.1)
    assert waits == [1, 5]


def test_a_cursor_too_old_starts_at_the_present_and_catches_up(follows, app, monkeypatch):
    """After a long stop Jetstream no longer keeps the cursor's events, and would refuse it for ever."""
    caught = []
    monkeypatch.setattr(jetstream, 'catch_up', caught.append)
    monkeypatch.setattr(jetstream.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(jetstream, 'SAVE_EVERY', 0)
    server = run_against([frame(900)], app, monkeypatch, wanted=[plc('new')], change_after=2, cursor=5, floor=800, runs=2)
    asked = [parse_qs(urlsplit(path).query).get('cursor') for path in server.paths]
    assert asked == [['5'], None] and [event['rkey'] for event in follows] == ['r900']
    assert caught == [{'did:plc:abcdefghijklmnopqrstuvwx', 'did:plc:cccccccccccccccccccccccc'}]
    assert jetstream.load_cursor() == 900


@pytest.mark.parametrize('body', [None, b'', b'not json', b'[]', b'{"error": "InvalidRequest"}'])
def test_another_refusal_keeps_the_cursor(follows, app, monkeypatch, body):
    async def refused(self, recheck):
        raise websockets.InvalidStatus(websockets.Response(400, 'Bad Request', websockets.Headers(), body))
    monkeypatch.setattr(jetstream.Consumer, 'run', refused)
    monkeypatch.setattr(jetstream.time, 'sleep', lambda seconds: None)
    jetstream.save_cursor(5)
    jetstream.run_forever(runs=1, recheck=0.1)
    assert jetstream.load_cursor() == 5


def test_forgetting_no_cursor_is_no_error(app, db_session):
    jetstream.forget_cursor()
    assert jetstream.load_cursor() is None


def test_the_command(app, monkeypatch):
    ran = []
    monkeypatch.setattr(jetstream, 'run_forever', lambda: ran.append(1))
    jetstream.register_commands(app)  # the test app does not run pyfedi.py, which registers the commands
    result = app.test_cli_runner().invoke(args=['atproto-jetstream'])
    assert result.exit_code == 0 and ran == [1]
