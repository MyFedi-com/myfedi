"""v1.9.3's Blocklist actors in the inbox (app/activitypub/routes.py), in actor lookup (app/activitypub/actor_lookup.py)
and in actor refresh (app/activitypub/actor.py).

A remote account Follows one of our blocklists to subscribe its instance to the changes, and Undoes the Follow to stop.
A remote blocklist Accepts or Rejects our members' Follows and Announces an Add or Remove when its accounts change, and
its owner Deletes it.
"""
from types import SimpleNamespace

import pytest

import app.activitypub.actor as ap_actor
import app.shared.blocklist as shared_blocklist
from app import db
from app.activitypub.actor import schedule_actor_refresh
from app.activitypub.actor_lookup import find_actor_by_url
from app.models import ActivityPubLog, Blocklist, BlocklistItem, BlocklistJoinRequest, BlocklistMember, User, \
    UserBlock, utcnow
from tests.factories import a_keypair, inbox_activity, make_instance, make_site, make_user
from tests.test_inbox_dispatch_follow import record_sends
from tests.test_inbox_dispatch_preamble import dispatch

LOCAL = 'https://test.piefed.local'
PEER = 'peer.example'


@pytest.fixture
def world(app, db_session, monkeypatch):
    """`mylist`, one of our lists, and `theirs`, a peer's list owned by `rem`. `bob` is a local member, and `sends`
    records what is sent.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'burnseat', local=True)
    peer = make_instance(PEER, software='piefed')
    peer.inbox = f'https://{PEER}/inbox'
    w = SimpleNamespace(local=local, peer=peer, sends=record_sends(monkeypatch))
    w.owner = make_user(local, 'owner', local=True, with_keys=True)
    w.bob = make_user(local, 'bob', local=True, with_keys=True)
    w.rem = make_user(peer, 'rem')               # a remote subscriber, and the remote list's owner
    w.troll = make_user(peer, 'troll')
    w.spammer = make_user(peer, 'spammer')
    for user in (w.owner, w.bob):
        user.ap_profile_id = user.ap_public_url = f'{LOCAL}/u/{user.user_name}'   # as a real local account has
    for user in (w.rem, w.troll, w.spammer):
        user.ap_fetched_at = utcnow()            # no actor refresh fetch inline
    private_key, public_key = a_keypair()
    w.mylist = Blocklist(user_id=w.owner.id, title='Mine', machine_name='mylist', ap_profile_id=f'{LOCAL}/b/mylist',
                         ap_public_url=f'{LOCAL}/b/mylist', ap_inbox_url=f'{LOCAL}/b/mylist/inbox',
                         ap_followers_url=f'{LOCAL}/b/mylist/followers',
                         ap_following_url=f'{LOCAL}/b/mylist/following', ap_domain='test.piefed.local',
                         private_key=private_key, public_key=public_key, instance_id=local.id,
                         subscriptions_count=1)
    base = f'https://{PEER}/b/theirs'
    w.theirs = Blocklist(user_id=w.rem.id, title='Theirs', machine_name='theirs', ap_id=f'theirs@{PEER}',
                         ap_profile_id=base, ap_public_url=base, ap_inbox_url=f'{base}/inbox',
                         ap_following_url=f'{base}/following', ap_domain=PEER, instance_id=peer.id,
                         subscriptions_count=1, ap_fetched_at=utcnow())
    db.session.add_all([w.mylist, w.theirs])
    db.session.commit()
    db.session.add(BlocklistMember(user_id=w.owner.id, blocklist_id=w.mylist.id, is_owner=True))
    db.session.commit()
    return w


def stored(blocklist):
    db.session.expire_all()   # the dispatcher wrote through a session of its own
    return db.session.get(Blocklist, blocklist.id)


def last_log():
    return ActivityPubLog.query.order_by(ActivityPubLog.id.desc()).first()


def logged(result, message=None):
    """Assert the result and message of the last inbox log entry."""
    log = last_log()
    assert log is not None
    assert (log.result, log.exception_message) == (result, message), (log.result, log.exception_message)


def blocks_of(user) -> set:
    return {b.blocked_id for b in UserBlock.query.filter_by(blocker_id=user.id)}


def test_a_remote_follow_subscribes_and_is_accepted(world):
    activity = inbox_activity(world.rem, activity_type='Follow', object_uri=world.mylist.ap_profile_id)
    dispatch(activity)
    logged('success')
    member = BlocklistMember.query.filter_by(user_id=world.rem.id, blocklist_id=world.mylist.id).one()
    assert member.is_owner is False
    assert stored(world.mylist).subscriptions_count == 2
    ((inbox, accept, key_id),) = world.sends
    assert inbox == world.rem.ap_inbox_url
    assert accept['type'] == 'Accept' and accept['actor'] == world.mylist.public_url()
    assert accept['object']['id'] == activity['id']
    assert key_id == f'{world.mylist.public_url()}#main-key'
    assert BlocklistJoinRequest.query.count() == 0   # nothing pending: we are the list's origin


def test_a_repeated_follow_is_accepted_again_without_a_second_membership(world):
    dispatch(inbox_activity(world.rem, activity_type='Follow', object_uri=world.mylist.ap_profile_id))
    dispatch(inbox_activity(world.rem, activity_type='Follow', object_uri=world.mylist.ap_profile_id))
    assert BlocklistMember.query.filter_by(user_id=world.rem.id).count() == 1
    assert stored(world.mylist).subscriptions_count == 2
    assert [body['type'] for _, body, _ in world.sends] == ['Accept', 'Accept']


def test_a_follow_of_a_remote_blocklist_is_refused(world):
    dispatch(inbox_activity(world.troll, activity_type='Follow', object_uri=world.theirs.ap_profile_id))
    logged('failure', 'Follow request for remote blocklist received')
    assert world.sends == []
    assert BlocklistMember.query.filter_by(user_id=world.troll.id).count() == 0


def undo_follow(actor, target_url):
    follow = inbox_activity(actor, activity_type='Follow', object_uri=target_url)
    return inbox_activity(actor, activity_type='Undo', object_uri=None, object=follow)


def test_an_undo_follow_unsubscribes(world):
    db.session.add(BlocklistMember(user_id=world.rem.id, blocklist_id=world.mylist.id))
    world.mylist.subscriptions_count = 2
    db.session.commit()
    dispatch(undo_follow(world.rem, world.mylist.ap_profile_id))
    logged('success')
    assert BlocklistMember.query.filter_by(user_id=world.rem.id).count() == 0
    assert stored(world.mylist).subscriptions_count == 1


def test_an_undo_follow_from_a_non_member_changes_nothing(world):
    dispatch(undo_follow(world.troll, world.mylist.ap_profile_id))
    logged('success')
    assert stored(world.mylist).subscriptions_count == 1


def test_an_owners_membership_survives_an_undo_follow(world):
    """The list here is our copy of a remote one, and its remote owner is the one undoing."""
    db.session.add(BlocklistMember(user_id=world.rem.id, blocklist_id=world.theirs.id, is_owner=True))
    db.session.commit()
    dispatch(undo_follow(world.rem, world.theirs.ap_profile_id))
    logged('success')
    assert BlocklistMember.query.filter_by(user_id=world.rem.id, is_owner=True).count() == 1
    assert stored(world.theirs).subscriptions_count == 1


def our_follow(world, user):
    """`user`'s pending Follow of the peer's list, its blocks applied. Returns the Follow activity."""
    join_request = BlocklistJoinRequest(user_id=user.id, blocklist_id=world.theirs.id)
    db.session.add_all([join_request, BlocklistMember(user_id=user.id, blocklist_id=world.theirs.id)])
    db.session.add(BlocklistItem(blocklist_id=world.theirs.id, user_id=world.troll.id))
    db.session.commit()
    shared_blocklist.apply_blocklist_to_user(world.theirs.id, user.id)
    return {'type': 'Follow', 'actor': user.public_url(), 'object': world.theirs.ap_profile_id,
            'id': f'{LOCAL}/activities/follow/{join_request.uuid}'}


def test_an_accept_from_the_blocklist_drops_the_join_request(world):
    follow = our_follow(world, world.bob)
    dispatch(inbox_activity(world.theirs, activity_type='Accept', object_uri=None, object=follow))
    logged('success')
    assert BlocklistJoinRequest.query.count() == 0
    assert BlocklistMember.query.filter_by(user_id=world.bob.id, blocklist_id=world.theirs.id).count() == 1
    assert blocks_of(world.bob) == {world.troll.id}


def test_a_reject_from_the_blocklist_undoes_the_subscription(world):
    follow = our_follow(world, world.bob)
    world.theirs.subscriptions_count = 2
    db.session.commit()
    dispatch(inbox_activity(world.theirs, activity_type='Reject', object_uri=None, object=follow))
    logged('success')
    assert BlocklistJoinRequest.query.count() == 0
    assert BlocklistMember.query.filter_by(user_id=world.bob.id).count() == 0
    assert stored(world.theirs).subscriptions_count == 1
    assert blocks_of(world.bob) == set()


def test_a_reject_of_a_pending_follow_with_no_membership(world):
    follow = our_follow(world, world.bob)
    BlocklistMember.query.filter_by(user_id=world.bob.id).delete()
    db.session.commit()
    dispatch(inbox_activity(world.theirs, activity_type='Reject', object_uri=None, object=follow))
    logged('success')
    assert BlocklistJoinRequest.query.count() == 0
    assert stored(world.theirs).subscriptions_count == 1


def announce(world, inner, **outer):
    return inbox_activity(world.theirs, activity_type='Announce', object_uri=None, object=inner, **outer)


def change(world, kind='Add', account=None, **fields):
    """An Add or Remove of one account by the peer's list, with `fields` changed."""
    inner = {'type': kind, 'id': f'https://{PEER}/activities/{kind.lower()}/1', 'actor': world.theirs.ap_profile_id,
             'object': {'type': 'Person', 'id': (account or world.spammer).ap_profile_id},
             'target': {'type': 'Collection', 'id': world.theirs.ap_following_url}}
    inner.update(fields)
    return inner


def test_an_announced_add_then_remove_changes_the_list_and_its_subscribers_blocks(world):
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=world.theirs.id))
    db.session.commit()
    dispatch(announce(world, change(world, 'Add')))
    logged('success')
    assert shared_blocklist.existing_blocklist_item_ids(world.theirs.id) == [world.spammer.id]
    assert blocks_of(world.bob) == {world.spammer.id}
    dispatch(announce(world, change(world, 'Remove', actor={'id': world.theirs.ap_profile_id},
                                    target=world.theirs.ap_following_url)))
    logged('success')
    assert shared_blocklist.existing_blocklist_item_ids(world.theirs.id) == []
    assert blocks_of(world.bob) == set()


@pytest.mark.parametrize('inner, result, message', [
    ('https://peer.example/activities/add/1', 'failure', 'Blocklist Announce object is not an activity'),
    ({'type': 'Create'}, 'ignored', 'Unexpected Create from blocklist'),
    ({'actor': 'https://peer.example/b/other'}, 'failure', 'Blocklist Add/Remove is not by the blocklist'),
    ({'actor': None}, 'failure', 'Blocklist Add/Remove is not by the blocklist'),
    ({'target': 'https://peer.example/b/other/following'}, 'failure', 'Blocklist Add/Remove has wrong target'),
    ({'target': None}, 'failure', 'Blocklist Add/Remove has wrong target'),
    ({'object': None}, 'failure', 'Blocklist Add/Remove names no account'),
    ({'object': 'https://peer.example/c/somegroup'}, 'failure',
     'Could not find account https://peer.example/c/somegroup'),
], ids=['not-a-dict', 'not-add-or-remove', 'other-actor', 'no-actor', 'other-target', 'no-target', 'no-object',
        'not-an-account'])
def test_an_announce_that_is_not_the_blocklists_own_change_is_refused(world, monkeypatch, inner, result, message):
    monkeypatch.setattr('app.activitypub.routes.find_actor_or_create_cached',
                        lambda url, **kwargs: None)   # nothing is looked up or fetched for these
    if isinstance(inner, dict):
        if inner.get('type') == 'Create':
            inner = {**change(world), 'type': 'Create'}
        else:
            inner = change(world, **inner)
    dispatch(announce(world, inner))
    logged(result, message)
    assert BlocklistItem.query.count() == 0


def test_a_list_without_a_following_url_takes_no_change(world):
    world.theirs.ap_following_url = None
    db.session.commit()
    dispatch(announce(world, change(world, target=f'https://{PEER}/b/theirs/following')))
    logged('failure', 'Blocklist Add/Remove has wrong target')


def delete(world, actor, object_id, object_type='Blocklist'):
    return inbox_activity(actor, activity_type='Delete', object_uri=None,
                          object={'type': object_type, 'id': object_id})


def test_the_owners_delete_removes_our_copy_and_its_blocks(world):
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=world.theirs.id))
    db.session.add(BlocklistItem(blocklist_id=world.theirs.id, user_id=world.troll.id))
    db.session.commit()
    shared_blocklist.apply_blocklist_to_user(world.theirs.id, world.bob.id)
    theirs_id = world.theirs.id
    dispatch(delete(world, world.rem, world.theirs.ap_profile_id))
    logged('success', f'Delete: Blocklist {world.theirs.ap_profile_id} deleted')
    db.session.expire_all()
    assert db.session.get(Blocklist, theirs_id) is None
    assert blocks_of(world.bob) == set()


def test_a_delete_of_a_blocklist_we_do_not_know_is_ignored(world):
    dispatch(delete(world, world.rem, f'https://{PEER}/b/unknown'))
    logged('ignored', f'Delete: cannot find https://{PEER}/b/unknown')


@pytest.mark.parametrize('who', ['not-the-owner', 'our-own-list'])
def test_a_delete_from_anyone_but_the_owner_is_refused(world, who):
    actor, target = (world.troll, world.theirs) if who == 'not-the-owner' else (world.rem, world.mylist)
    dispatch(delete(world, actor, target.ap_profile_id))
    logged('failure', 'Delete rejected, request came from non-owner.')
    db.session.expire_all()
    assert db.session.get(Blocklist, target.id) is not None


def test_a_local_blocklist_is_found_by_its_url(app, world):
    with app.test_request_context():
        assert find_actor_by_url(f'{LOCAL}/b/mylist') == world.mylist
        assert find_actor_by_url(f'{LOCAL}/b/nosuchlist') is None
        assert find_actor_by_url(f'{LOCAL}/b/mylist', community_only=True) is None
        assert find_actor_by_url(f'{LOCAL}/b/mylist', feed_only=True) is None


def test_a_known_remote_blocklist_is_found_by_its_url(app, world):
    with app.test_request_context():
        assert find_actor_by_url(world.theirs.ap_profile_id) == world.theirs


def test_a_stale_remote_blocklist_is_refreshed_by_syncing_it(app, world, monkeypatch):
    synced = []
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', synced.append)
    monkeypatch.setattr(ap_actor.cache, 'get', lambda key: None)
    world.theirs.ap_fetched_at = None
    db.session.commit()
    schedule_actor_refresh(world.theirs)
    assert synced == [world.theirs.id]
    assert isinstance(db.session.get(User, world.rem.id), User)
