"""ATProto accounts coming and going (app/atproto/lifecycle.py), and posts members write on Bluesky
(app/atproto/imports.py).

tests/atproto_fake.py plays the PLC directory and the PDS: the author's Bluesky account is hosted there, and bob is
another account there.
"""
import importlib.util
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app import db
from app.clock import utcnow
from app.atproto import actors, identity, imports, ingest, jetstream, lifecycle
from app.connections import bluesky_hosted as hosted, dispatch
from app.connections.tokens import REAUTH, seal_tokens
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK
from app.shared.post import purge_post
from app.models import Notification, Post, PostReply, User, UserFollower
from app.tables.connections import AtprotoActorPost, AtprotoOwnPost, AtprotoRecord, SocialConnection, SocialCrosspost
from tests.atproto_fake import plc
from tests.factories import make_site
from tests.shared_fixtures.atproto import a_hosted, a_microblog

POST = 'app.bsky.feed.post'


def note(text='hello from bluesky', **fields):
    return {'$type': POST, 'text': text, 'createdAt': '2026-11-20T10:00:00.000Z', **fields}


@pytest.fixture
def world(inbound, monkeypatch):
    """The `inbound` world, with a hosted Bluesky account that is the author's identity and brings their posts in."""
    make_site()  # make_post reads the site
    monkeypatch.setattr(identity, 'LOCK', f'test:{uuid.uuid4().hex}:identity:')
    monkeypatch.setattr(imports, 'LOCK', f'test:{uuid.uuid4().hex}:import:')
    inbound.identity = a_hosted(inbound, inbound.author, is_identity=True, import_own=True)
    inbound.me = inbound.identity.remote_id
    return inbound


def told(world) -> list[str]:
    """The titles of the author's notifications about their Bluesky account."""
    return [row.title for row in Notification.query.filter_by(user_id=world.author.id, subtype='bluesky_account')]


def test_an_inactive_account_is_hidden_until_it_comes_back(world):
    """Hiding and restoring must leave every counter as it was, and must not bring back a post its author had deleted.
    """
    root = world.pds.put(world.bob, POST, '3kroot', note('the root'))
    made = ingest.post(world.bob, '3kroot', world.pds.records[root])
    first = ingest.post(world.bob, '3kr1', note('one', reply={'parent': {'uri': root}}))
    second = ingest.post(world.bob, '3kr2', note('two', reply={'parent': {'uri': f'at://{world.bob}/{POST}/3kr1'}}))
    gone = ingest.post(world.bob, '3kgone', note('deleted by bob'))
    ingest.delete(world.bob, POST, '3kgone')
    bob = actors.actor_for(world.bob, fetch_new=False)
    community = made.community
    counts = lambda: (db.session.get(Post, made.id).reply_count, community.post_count, community.post_reply_count,  # noqa: E731
                      db.session.get(PostReply, first.id).child_count, bob.post_count, bob.post_reply_count)
    made.reply_count, community.post_count, community.post_reply_count = 2, 5, 5  # counters as a live site has them
    db.session.get(PostReply, first.id).child_count, bob.post_count, bob.post_reply_count = 1, 3, 3
    db.session.commit()
    db.session.expire_all()
    before = counts()
    ingest.handle({'did': world.bob, '$type': 'network.bsky.jetstream.subscribeEvents#account', 'active': False,
                   'status': 'takendown'})
    db.session.expire_all()
    assert all(db.session.get(model, item.id).deleted for model, item in ((Post, made), (PostReply, first),
                                                                          (PostReply, second)))
    assert counts() == (before[0] - 2, before[1] - 1, before[2] - 2, before[3] - 1, before[4] - 1, before[5] - 2)
    ingest.handle({'did': world.bob, 'kind': 'account', 'account': {'active': True}})
    db.session.expire_all()
    assert not any(db.session.get(model, item.id).deleted for model, item in ((Post, made), (PostReply, first),
                                                                              (PostReply, second)))
    assert counts() == before and db.session.get(Post, gone.id).deleted


def test_bans_made_while_an_account_was_inactive_stand(world):
    """An account that comes back must not undo a ban made meanwhile, by the community or by the site."""
    from app.models import CommunityBan
    kept = ingest.post(world.bob, '3kk', note('in the microblogs'))
    bob = actors.actor_for(world.bob, fetch_new=False)
    lifecycle.account(world.bob, False, 'deactivated')
    db.session.add(CommunityBan(user_id=bob.id, community_id=kept.community_id, banned_by=world.author.id))
    db.session.commit()
    lifecycle.account(world.bob, True, None)
    db.session.expire_all()
    assert db.session.get(Post, kept.id).deleted
    CommunityBan.query.delete()
    bob.banned = True
    db.session.commit()
    lifecycle.account(world.bob, True, None)
    db.session.expire_all()
    assert db.session.get(Post, kept.id).deleted


def test_a_deleted_account_goes(world, monkeypatch):
    purged = []
    monkeypatch.setattr(lifecycle, 'purge_remote_user_then_delete', purged.append)
    bob = actors.actor_for(world.bob)
    lifecycle.account(world.bob, False, 'deleted')
    assert purged == [bob.id]
    bob.deleted = True
    db.session.commit()
    lifecycle.account(world.bob, False, 'deleted')
    lifecycle.account(plc('nobody'), False, 'takendown')
    lifecycle.account(world.bob, 'odd', None)
    assert purged == [bob.id]


def test_an_identity_event_reads_the_account_again(world):
    bob = actors.actor_for(world.bob)
    world.pds.accounts[world.bob]['handle'] = 'robert.bsky.example'
    lifecycle.identity(world.bob)
    assert bob.ap_id == 'robert.bsky.example'
    lifecycle.identity(plc('nobody'))


def test_a_hosted_account_suspended_and_restored(world, monkeypatch):
    """Only a suspension by Bluesky is told and undone. An account deactivated from here, or by the member, is left as
    it is.
    """
    caught = []
    monkeypatch.setattr(identity, 'caught_up', caught.append)
    lifecycle.account(world.me, False, 'takendown')
    assert world.identity.slot_state == hosted.SUSPENDED and identity.identity_of(world.author.id) is None
    lifecycle.account(world.me, False, 'deactivated')
    lifecycle.account(world.me, True, None)
    assert world.identity.slot_state == hosted.ACTIVE and caught == [world.author.id]
    lifecycle.account(world.me, True, None)
    world.identity.slot_state = hosted.DEACTIVATED
    db.session.commit()
    lifecycle.account(world.me, False, 'suspended')
    assert world.identity.slot_state == hosted.DEACTIVATED
    assert len(told(world)) == 2 and caught == [world.author.id]


def test_an_own_account_suspended_and_restored(world, monkeypatch):
    """A connection whose own tokens ended is mended by connecting again, not by Bluesky saying it is active."""
    caught = []
    monkeypatch.setattr(identity, 'caught_up', caught.append)
    own = SocialConnection(user_id=world.author.id, service='bluesky', variant='oauth',
                           remote_id='did:plc:oooooooooooooooooooooooo', remote_name='me.bsky.example',
                           sealed_tokens=seal_tokens({}))
    db.session.add(own)
    db.session.commit()
    lifecycle.account(own.remote_id, False, 'suspended')
    assert (own.state, own.last_error) == (REAUTH, 'Bluesky: account suspended')
    lifecycle.account(own.remote_id, True, None)
    assert (own.state, own.last_error) == ('ok', None) and caught == [world.author.id]
    own.state, own.last_error = REAUTH, 'HTTP 401'
    db.session.commit()
    lifecycle.account(own.remote_id, True, None)
    assert own.state == REAUTH


def test_an_own_account_deleted_on_bluesky(world):
    """A hosted account that is being deleted from here keeps its connection: the daily task that deletes it needs the
    row.
    """
    own = SocialConnection(user_id=world.author.id, service='bluesky', variant='oauth',
                           remote_id='did:plc:oooooooooooooooooooooooo', remote_name='me.bsky.example',
                           sealed_tokens=seal_tokens({}))
    db.session.add(own)
    db.session.commit()
    lifecycle.account(own.remote_id, False, 'deleted')
    assert SocialConnection.query.filter_by(remote_id=own.remote_id).first() is None
    world.identity.slot_state = hosted.DELETING
    db.session.commit()
    lifecycle.account(world.me, False, 'deleted')
    assert db.session.get(SocialConnection, world.identity.id) is not None
    world.identity.slot_state = hosted.ACTIVE
    db.session.commit()
    identity_id = world.identity.id
    lifecycle.account(world.me, False, 'deleted')
    assert db.session.get(SocialConnection, identity_id) is None and len(told(world)) == 2


def test_a_hosted_account_that_moved_away(world):
    world.pds.accounts[world.me]['handle'] = 'me.elsewhere.example'
    world.pds.router.route(path='/.well-known/atproto-did').respond(404)
    world.pds.servers[world.me] = 'https://elsewhere.example'
    ingest.handle({'did': world.me, 'kind': 'identity'})
    assert world.identity.slot_state == hosted.MOVED and world.identity.remote_name == 'me.elsewhere.example'
    assert identity.identity_of(world.author.id) is None and len(told(world)) == 1
    lifecycle.identity(world.me)
    assert len(told(world)) == 1


def test_a_handle_that_does_not_resolve_back_is_not_taken(world):
    world.pds.accounts[world.me]['handle'] = 'spoofed.example'
    world.pds.fail['com.atproto.identity.resolveHandle'] = httpx.Response(400, json={'error': 'InvalidRequest'})
    name = world.identity.remote_name
    lifecycle.identity(world.me)
    assert world.identity.remote_name == name and world.identity.slot_state == hosted.ACTIVE


def test_a_moved_account_is_connected_again_as_the_identity(world, monkeypatch):
    from app.connections import Account, bluesky
    world.identity.slot_state = hosted.MOVED
    db.session.commit()
    page = world.client.get('/user/settings/connections').data.decode()
    assert 'Moved to another server' in page and 'Connect it again' in page
    monkeypatch.setattr(bluesky.SERVICE, 'authorize_url',
                        lambda variant, state, redirect_uri, pending, hint='': f'https://x.example/a?state={state}')
    monkeypatch.setattr(bluesky.SERVICE, 'finish', lambda variant, args, redirect_uri, pending: [Account(
        remote_id=world.me, remote_name='me.elsewhere.example', variant='oauth', identity=True,
        tokens={'did': world.me})])
    monkeypatch.setattr(identity, 'caught_up', lambda user_id: None)
    response = world.client.post('/user/settings/connections/bluesky/connect',
                                 data={'csrf_token': world.token, 'identity': '1', 'hint': world.me})
    state = response.location.split('state=')[1]
    world.client.get(f'/user/settings/connections/bluesky/callback?state={state}&code=c')
    db.session.expire_all()
    connection = db.session.get(SocialConnection, world.identity.id)
    assert (connection.variant, connection.slot_state, connection.is_identity) == ('oauth', None, True)


def test_badges_and_the_import_switch(world):
    world.identity.slot_state = hosted.SUSPENDED
    db.session.commit()
    page = world.client.get('/user/settings/connections').data.decode()
    assert 'Suspended by Bluesky' in page and 'Stop bringing in posts I write on Bluesky' in page
    world.client.post(f'/user/settings/connections/{world.identity.id}/import-own',
                      data={'csrf_token': world.token, 'import_own': '0'})
    db.session.expire_all()
    connection = db.session.get(SocialConnection, world.identity.id)
    assert (connection.import_own, connection.import_since) == (False, None)
    before = utcnow()
    since = []
    for _press in range(2):
        world.client.post(f'/user/settings/connections/{world.identity.id}/import-own',
                          data={'csrf_token': world.token, 'import_own': '1'})
        db.session.expire_all()
        since.append(db.session.get(SocialConnection, world.identity.id).import_since)
    assert connection.import_own is True and before <= since[0] == since[1]
    other = SocialConnection(user_id=world.author.id, service='fake', remote_id='x', remote_name='x',
                             sealed_tokens=seal_tokens({}))
    db.session.add(other)
    db.session.commit()
    assert world.client.post(f'/user/settings/connections/{other.id}/import-own',
                             data={'csrf_token': world.token, 'import_own': '1'}).status_code == 404


def test_a_post_written_on_bluesky_becomes_the_members(world):
    """The post is brought in once, belongs to the member and not to a remote actor made for the DID, and a deletion on
    Bluesky is not sent back there.
    """
    record = note('written in a Bluesky app, long enough to be a title', langs=['en'])
    uri = world.pds.put(world.me, POST, '3kapp', record)
    made = ingest.handle({'did': world.me, 'collection': POST, 'operation': 'create', 'rkey': '3kapp',
                          'record': record}) or Post.query.filter_by(user_id=world.author.id).one()
    assert made.user_id == world.author.id and made.community_id == world.microblogs.id and not made.local_only
    assert made.body.startswith('written in a Bluesky app') and made.language.code == 'en'
    copy = SocialCrosspost.query.filter_by(post_id=made.id).one()
    assert (copy.remote_id, copy.state, copy.progress) == (uri, 'sent', {'imported': True})
    assert ingest.post(world.me, '3kapp', record) is None
    assert User.query.filter_by(ap_profile_id=actors.profile_url(world.me)).first() is None
    ingest.handle({'did': world.me, 'collection': POST, 'operation': 'delete', 'rkey': '3kapp'})
    db.session.expire_all()
    assert db.session.get(Post, made.id).deleted and copy.state == 'deleted'
    assert 'com.atproto.repo.deleteRecord' not in world.pds.calls
    assert imports.deleted(world.me, '3kapp')


def test_what_is_not_brought_in(world):
    """Replies, the echo of a copy or reply sent from here, and posts of a member who turned the import off or is
    banned.
    """
    assert imports.imported(world.me, '3kr', note('a reply', reply={'parent': {'uri': 'at://x/y/z'}})) is None
    own = a_microblog(world)
    db.session.add(SocialCrosspost(post_id=own.id, connection_id=world.identity.id, service='bluesky',
                                   state='sending', progress={'rkey': '3kmaking'}))
    db.session.add(AtprotoRecord(uri=f'at://{world.me}/{POST}/3kreply', did=world.me, collection=POST,
                                 rkey='3kreply', direction='out', connection_id=world.identity.id))
    db.session.commit()
    assert imports.imported(world.me, '3kmaking', note()) is None
    assert imports.imported(world.me, '3kreply', note()) is None
    world.identity.import_own = False
    db.session.commit()
    assert imports.imported(world.me, '3kno', note()) is None
    world.identity.import_own = True
    world.author.banned = True
    db.session.commit()
    assert imports.imported(world.me, '3kban', note()) is None
    assert not imports.deleted(world.me, '3knothing') and not imports.deleted(world.me, '3kmaking')


def test_a_post_make_post_refuses_is_not_brought_in(world, monkeypatch):
    monkeypatch.setattr(imports, 'make_post', lambda *args, **kwargs: (_ for _ in ()).throw(Exception('limited')))
    assert imports.imported(world.me, '3kx', note()) is None


def test_a_members_post_is_filed_in_their_home_domains_microblogs(world, monkeypatch):
    """A site can serve several domains, each with its own microblogs community."""
    asked = []
    real = imports.find_microblogging_community

    def recording(domain=None):
        asked.append(domain)
        return real(domain)

    monkeypatch.setattr(imports, 'find_microblogging_community', recording)
    made = imports.imported(world.me, '3kx', note())
    assert made is not None and asked == [world.author.home_domain()]
    assert made.community_id == real(world.author.home_domain()).id


def test_the_shape_of_what_is_brought_in(world):
    image = lambda link: {'image': {'ref': {'$link': link}}, 'alt': f'alt {link}'}  # noqa: E731
    kind, fields, album = imports.shape(world.me, note(embed={'$type': 'app.bsky.embed.images',
                                                              'images': [image('a'), image('b'), 'odd']}))
    assert kind == POST_TYPE_GALLERY and [picture['alt_text'] for picture in album] == ['alt a', 'alt b']
    kind, fields, album = imports.shape(world.me, note(labels={'values': [{'val': 'porn'}]}, embed={
        '$type': 'app.bsky.embed.recordWithMedia', 'media': {'$type': 'app.bsky.embed.images',
                                                             'images': [image('c')]}}))
    assert kind == POST_TYPE_IMAGE and fields['image_alt_text'] == 'alt c' and 'cid=c' in fields['url']
    assert fields['nsfw'] and album is None
    kind, fields, _album = imports.shape(world.me, note(embed={'$type': 'app.bsky.embed.external',
                                                               'external': {'uri': 'https://news.example/a'}}))
    assert kind == POST_TYPE_LINK and fields['url'] == 'https://news.example/a'
    for odd in ({'$type': 'app.bsky.embed.external', 'external': {'uri': 'javascript:x'}},
                {'$type': 'app.bsky.embed.recordWithMedia'}, 'odd'):
        assert imports.shape(world.me, note(embed=odd))[0] == POST_TYPE_ARTICLE
    assert imports.shape(world.me, note(langs=['zz-unknown']))[1]['language_id'] is None
    assert imports.shape(world.me, note(text=None))[1]['body'] == ''


@pytest.mark.usefixtures('private_static_tree')  # the picture is stored, so keep it in a scratch tree
def test_a_post_with_a_picture_is_brought_in(world):
    """The second post shows that one with no picture still comes in after it."""
    record = note('a picture from my phone', embed={'$type': 'app.bsky.embed.images', 'images': [
        {'image': {'ref': {'$link': 'bafkpic'}}, 'alt': 'a sunset'}]})
    made = imports.imported(world.me, '3kpic', record)
    assert made is not None and made.url and 'bafkpic' in made.url
    assert imports.imported(world.me, '3kmore', note('and another')) is not None


def test_the_stream_follows_accounts_that_bring_posts_in_and_none_while_the_network_is_blocked(world):
    bob = actors.actor_for(world.bob)
    db.session.add(UserFollower(local_user_id=world.author.id, remote_user_id=bob.id, is_inward=False,
                                is_accepted=True))
    own = SocialConnection(user_id=world.author.id, service='bluesky', variant='oauth', import_own=True,
                           remote_id='did:plc:oooooooooooooooooooooooo', remote_name='o', sealed_tokens='x')
    db.session.add(own)
    db.session.commit()
    assert jetstream.wanted_dids() == sorted([world.bob, world.me, own.remote_id])
    actors.instance().defederated = True
    db.session.commit()
    assert jetstream.wanted_dids() == sorted([world.me, own.remote_id])


def test_a_blocked_network_takes_no_identity_records(world):
    actors.instance().defederated = True
    db.session.commit()
    assert identity.sync(world.author.id, 'follow', actors.actor_for(world.bob, fetch_new=True).id) is None


@pytest.fixture
def missed(world):
    """`world`, its import switched on at noon on 2026-11-20. `missed.wrote(rkey, hour)` puts a post written that day in
    the account's repo, as if the stream had been down.
    """
    world.identity.import_since = datetime(2026, 11, 20, 12)
    db.session.commit()

    def wrote(rkey, hour, **fields):
        return world.pds.put(world.me, POST, rkey, note(rkey, **{'createdAt': f'2026-11-20T{hour:02}:00:00.000Z',
                                                               **fields}))
    world.wrote = wrote
    return world


def brought_in(world) -> list[str]:
    """The text of the author's posts here, in the order they were made."""
    return [post.body for post in Post.query.filter_by(user_id=world.author.id).order_by(Post.id)]


def test_a_catch_up_brings_in_what_was_written_since_the_import_was_switched_on(missed):
    """Once each, oldest first. Nothing older, no reply, nothing PieFed sent there and nothing without a believable
    date.
    """
    missed.wrote('3k1', 11)
    missed.wrote('3k2', 12)
    missed.wrote('3' * 65, 13)
    missed.wrote('3k3', 14, createdAt='2026-11-20T15:00:00+01:00')
    missed.wrote('3k4', 15, reply={'parent': {'uri': 'at://x/y/z'}})
    copy = missed.wrote('3k5', 16)
    for rkey, date in (('3k6', None), ('3k7', 'yesterday'), ('3k8', '2026-11-20T16:00:00'),
                       ('3k9', (utcnow() + timedelta(days=1)).isoformat() + 'Z'), ('3ka', '0001-01-01T00:00:00+05:00')):
        missed.wrote(rkey, 0, createdAt=date)
    own = a_microblog(missed)
    own.body = 'sent from here'
    db.session.add(SocialCrosspost(post_id=own.id, connection_id=missed.identity.id, service='bluesky', state='sent',
                                   remote_id=copy))
    db.session.commit()
    assert imports.catch_up(missed.me, 10) == 2
    assert brought_in(missed) == ['sent from here', '3k2', '3k3']
    assert imports.catch_up(missed.me, 10) == 0


def test_a_catch_up_takes_the_latest_and_replies_do_not_use_it_up(missed):
    for number in range(1, 5):
        missed.wrote(f'3k{number}', 12 + number)
        missed.wrote(f'3kr{number}', 12 + number, reply={'parent': {'uri': 'at://x/y/z'}})
    assert imports.catch_up(missed.me, 2) == 2 and brought_in(missed) == ['3k3', '3k4']


def test_a_catch_up_passes_over_odd_records(missed):
    missed.pds.fail['com.atproto.repo.listRecords'] = httpx.Response(200, json={'records': [
        'odd', {'uri': 3, 'value': note()}, {'uri': f'at://{missed.me}/{POST}/3k', 'value': 'odd'}]})
    assert imports.catch_up(missed.me, 10) == 0
    missed.pds.fail['com.atproto.repo.listRecords'] = httpx.Response(200, json={})
    assert imports.catch_up(missed.me, 10) == 0


def test_no_catch_up_without_the_import_or_its_date(missed):
    missed.wrote('3k1', 13)
    missed.identity.import_since = None
    db.session.commit()
    assert imports.catch_up(missed.me, 10) == 0
    missed.identity.import_own, missed.identity.import_since = False, datetime(2026, 11, 20)
    db.session.commit()
    assert imports.catch_up(missed.me, 10) == 0
    assert 'com.atproto.repo.listRecords' not in missed.pds.calls and brought_in(missed) == []


@pytest.mark.parametrize('brought', [True, False])
def test_a_purged_post_does_not_come_back(missed, brought):
    """Bluesky may refuse the delete, and the purge takes the copy's row: whether the post was brought in from there or
    sent there from here, a catch-up must not publish again what was removed.
    """
    if brought:
        missed.wrote('3k1', 13)
        assert imports.catch_up(missed.me, 10) == 1
        post = Post.query.filter_by(user_id=missed.author.id).one()
    else:
        post = a_microblog(missed)
        db.session.add(SocialCrosspost(post_id=post.id, connection_id=missed.identity.id, service='bluesky',
                                       state='queued', next_attempt_at=utcnow()))
        db.session.commit()
        dispatch.run(SocialCrosspost.query.one().id)
    copy = SocialCrosspost.query.one()
    uri = copy.remote_id
    assert copy.state == 'sent' and uri in missed.pds.records
    missed.pds.fail['com.atproto.repo.deleteRecord'] = httpx.Response(400, json={'error': 'InvalidRequest'})
    post.deleted = True
    dispatch.post_gone(post)
    purge_post(post)
    assert SocialCrosspost.query.count() == 0 and uri in missed.pds.records
    assert imports.catch_up(missed.me, 10) == 0 and brought_in(missed) == []


def test_the_keys_go_with_the_connection(missed):
    missed.wrote('3k1', 13)
    imports.catch_up(missed.me, 10)
    assert AtprotoOwnPost.query.count() == 1
    db.session.delete(missed.identity)
    db.session.commit()
    assert AtprotoOwnPost.query.count() == 0


def test_a_post_another_worker_is_bringing_in_is_left_to_it(world):
    """The stream and a catch-up can carry the same post at once, and a member's post must not be published twice."""
    import app.extensions as app_pkg
    other = app_pkg.redis_client.lock(f'{imports.LOCK}at://{world.me}/{POST}/3kboth', timeout=30)
    assert other.acquire(blocking=False)
    assert imports.imported(world.me, '3kboth', note()) is None and brought_in(world) == []
    other.release()
    assert imports.imported(world.me, '3kboth', note()) is not None
    assert imports.imported(world.me, '3kboth', note()) is None


def test_a_lock_that_ran_out_is_no_error(world, monkeypatch):
    import app.extensions as app_pkg
    monkeypatch.setattr(imports, 'made_here',
                        lambda did, rkey: app_pkg.redis_client.delete(f'{imports.LOCK}at://{did}/{POST}/{rkey}'))
    assert imports.imported(world.me, '3klate', note()) is None


def test_the_catch_up_task(missed, monkeypatch):
    missed.wrote('3k1', 13)
    missed.pds.fail['com.atproto.repo.listRecords'] = httpx.Response(502)
    imports.catch_up_task(missed.me, 10)  # logged, not raised
    assert brought_in(missed) == []
    imports.catch_up_task(missed.me, 10)
    db.session.expire_all()
    assert brought_in(missed) == ['3k1']
    ran = []
    monkeypatch.setattr(imports.catch_up_task, 'delay', lambda *args: ran.append(('later', *args)))
    imports.catch_up_later(missed.me, 10)
    monkeypatch.setattr(missed.app, 'debug', True)
    monkeypatch.setattr(imports.catch_up_task, 'run', lambda *args: ran.append(('now', *args)))
    imports.catch_up_later(missed.me, 10)
    assert ran == [('later', missed.me, 10), ('now', missed.me, 10)]


@pytest.mark.serial  # it alters a table every worker reads, so run_tests.sh runs it alone
def test_the_migration_counts_an_existing_import_from_the_upgrade(world):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).resolve().parent.parent / 'migrations/versions/b8f3d6a2e9c4_social_connection_import_since.py'
    spec = importlib.util.spec_from_file_location('import_since_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    off = SocialConnection(user_id=world.author.id, service='bluesky', variant='oauth', remote_id=plc('off'),
                           remote_name='off', sealed_tokens='x')
    db.session.add(off)
    db.session.commit()
    ingest.post(world.bob, '3kold', note())
    bob_id = AtprotoActorPost.query.one().user_id
    on_id, off_id, before = world.identity.id, off.id, utcnow()
    db.session.close()  # no lock of this session's on the table the migration alters
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'import_since' not in {found['name'] for found in
                                          db.inspect(connection).get_columns('social_connection')}
            assert not db.inspect(connection).has_table('atproto_own_post')
            migration.upgrade()
        assert db.inspect(connection).has_table('atproto_own_post')
        assert connection.execute(db.text('SELECT user_id, rkey FROM atproto_actor_post')).all() == [(bob_id, '3kold')]
        since = dict(connection.execute(db.text('SELECT id, import_since FROM social_connection')).all())
        assert since[off_id] is None and abs(since[on_id] - before) < timedelta(minutes=1)
        connection.rollback()
