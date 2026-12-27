"""v1.9.3's federated blocklists: app/shared/blocklist.py, the code behind the web views, the alpha API and the inbox.

Each local subscriber of a list gets a UserBlock (`blocked_via_blocklist`) for the accounts on it, except one that holds
a permission grant. Blocks a member made by hand are never touched. Remote lists are refreshed from their /following
collection.
"""
from types import SimpleNamespace

import pytest

import app.activitypub.util as activitypub_util
import app.shared.blocklist as shared_blocklist
from app import db
from app.constants import SRC_API, SRC_WEB, SUBSCRIPTION_MEMBER, SUBSCRIPTION_NONMEMBER, SUBSCRIPTION_PENDING
from app.models import Blocklist, BlocklistItem, BlocklistJoinRequest, BlocklistMember, User, UserBlock
from tests.factories import make_admin, make_instance, make_user, make_user_block, web_ctx

pytestmark = pytest.mark.usefixtures('site')

PEER = 'peer.example'


def sent_to(monkeypatch):
    """Record each activity sent, as (inbox, activity, key id), instead of sending it."""
    sent = []
    monkeypatch.setattr(shared_blocklist, 'send_post_request',
                        lambda inbox, body, key, key_id, **kwargs: sent.append((inbox, body, key_id)))
    return sent


@pytest.fixture
def world(app, monkeypatch):
    """Three local members (`owner`, `bob`, `carol`) and three accounts on a peer. An API call acts as `acting`, which
    is `owner` until a test changes it.
    """
    local = make_instance('test.piefed.local', software='piefed')
    burn = make_user(local, 'burnseat', local=True)
    assert burn.id == 1  # user 1 holds a grant and is never blocked through a list
    peer = make_instance(PEER, software='piefed')
    peer.inbox = f'https://{PEER}/inbox'
    db.session.commit()
    w = SimpleNamespace(local=local, peer=peer)
    w.owner = make_user(local, 'owner', local=True, with_keys=True)
    w.bob = make_user(local, 'bob', local=True, with_keys=True)
    w.carol = make_user(local, 'carol', local=True)
    w.troll = make_user(peer, 'troll')
    w.spammer = make_user(peer, 'spammer')
    w.remote_member = make_user(peer, 'remotemember')
    w.acting = w.owner
    monkeypatch.setattr(shared_blocklist, 'authorise_api_user',
                        lambda auth, return_type=None: w.acting if return_type == 'model' else w.acting.id)
    return w


def local_list(w, *blocked, name='mylist') -> Blocklist:
    """A list `owner` makes through the API, holding the accounts in `blocked`."""
    blocklist, unresolved = shared_blocklist.make_blocklist({'url': name, 'title': 'My list'}, SRC_API, 'token')
    assert unresolved == []
    for user in blocked:
        shared_blocklist.add_to_blocklist(blocklist, user.id, federate=False)
    return blocklist


def remote_list(w, *blocked) -> Blocklist:
    """Our copy of a peer's list, owned by `troll`, holding the accounts in `blocked`."""
    base = f'https://{PEER}/b/theirs'
    blocklist = Blocklist(user_id=w.troll.id, title='Theirs', machine_name='theirs', ap_id=f'theirs@{PEER}',
                          ap_profile_id=base, ap_public_url=base, ap_inbox_url=f'{base}/inbox',
                          ap_following_url=f'{base}/following', ap_domain=PEER, instance_id=w.peer.id,
                          subscriptions_count=0, num_blocked=len(blocked))
    db.session.add(blocklist)
    db.session.commit()
    for user in blocked:
        db.session.add(BlocklistItem(blocklist_id=blocklist.id, user_id=user.id))
    db.session.commit()
    return blocklist


def blocks_of(user) -> dict:
    """The accounts `user` blocks, each with whether a list put the block there."""
    return {b.blocked_id: b.blocked_via_blocklist for b in UserBlock.query.filter_by(blocker_id=user.id)}


def subscribe(user, blocklist):
    """Subscribe `user` to the blocklist with its blocks applied."""
    db.session.add(BlocklistMember(user_id=user.id, blocklist_id=blocklist.id))
    db.session.commit()
    shared_blocklist.apply_blocklist_to_user(blocklist.id, user.id)


def test_the_owner_cannot_be_put_on_their_own_list_and_an_account_is_listed_once(world):
    blocklist = local_list(world, world.troll)
    assert shared_blocklist.add_to_blocklist(blocklist, world.owner.id) is False
    assert shared_blocklist.add_to_blocklist(blocklist, world.troll.id) is False
    assert blocklist.num_blocked == 1
    assert BlocklistItem.query.filter_by(blocklist_id=blocklist.id).count() == 1


def test_adding_blocks_the_account_for_each_local_subscriber(world):
    blocklist = local_list(world)
    subscribe(world.bob, blocklist)
    assert shared_blocklist.add_to_blocklist(blocklist, world.troll.id, federate=False) is True
    assert blocks_of(world.bob) == {world.troll.id: True}
    assert blocks_of(world.owner) == {world.troll.id: True}


def test_removing_unblocks_unless_another_list_or_a_hand_block_holds_it(world):
    blocklist = local_list(world, world.troll, world.spammer)
    subscribe(world.bob, blocklist)
    other = local_list(world, world.spammer, name='otherlist')
    subscribe(world.bob, other)
    make_user_block(world.carol, world.troll)   # carol's own block, she is not subscribed
    hand = UserBlock.query.filter_by(blocker_id=world.carol.id).one()
    assert hand.blocked_via_blocklist is False

    assert shared_blocklist.remove_from_blocklist(blocklist, world.troll.id, federate=False) is True
    assert shared_blocklist.remove_from_blocklist(blocklist, world.spammer.id, federate=False) is True
    assert blocks_of(world.bob) == {world.spammer.id: True}   # still on otherlist
    assert blocks_of(world.carol) == {world.troll.id: False}
    assert blocklist.num_blocked == 0
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == []


def test_removing_an_account_not_on_the_list_changes_nothing(world):
    blocklist = local_list(world, world.troll)
    assert shared_blocklist.remove_from_blocklist(blocklist, world.spammer.id) is False
    assert blocklist.num_blocked == 1


def test_num_blocked_never_goes_negative(world):
    blocklist = local_list(world, world.troll)
    blocklist.num_blocked = None
    db.session.commit()
    shared_blocklist.remove_from_blocklist(blocklist, world.troll.id, federate=False)
    assert blocklist.num_blocked == 0


def test_a_change_to_a_local_list_is_announced_to_subscribed_instances(world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = local_list(world)
    db.session.add(BlocklistMember(user_id=world.remote_member.id, blocklist_id=blocklist.id))
    db.session.commit()

    shared_blocklist.add_to_blocklist(blocklist, world.troll.id)
    shared_blocklist.remove_from_blocklist(blocklist, world.troll.id)
    assert [inbox for inbox, _, _ in sent] == [f'https://{PEER}/inbox'] * 2
    add, remove = sent[0][1], sent[1][1]
    assert (add['type'], add['object']['type'], remove['object']['type']) == ('Announce', 'Add', 'Remove')
    assert add['actor'] == blocklist.public_url()
    assert add['object']['object'] == {'type': 'Person', 'id': world.troll.public_url()}
    assert add['object']['target']['id'] == blocklist.ap_following_url
    assert sent[0][2] == blocklist.public_url() + '#main-key'


@pytest.mark.parametrize('spoil', ['no_inbox', 'dormant', 'banned'])
def test_an_instance_offline_banned_or_without_an_inbox_is_not_told(world, monkeypatch, spoil):
    sent = sent_to(monkeypatch)
    blocklist = local_list(world)
    db.session.add(BlocklistMember(user_id=world.remote_member.id, blocklist_id=blocklist.id))
    if spoil == 'no_inbox':
        world.peer.inbox = None
    elif spoil == 'dormant':
        world.peer.dormant = True
    db.session.commit()
    if spoil == 'banned':
        monkeypatch.setattr(shared_blocklist, 'instance_banned', lambda domain: domain == PEER)
    shared_blocklist.add_to_blocklist(blocklist, world.troll.id)
    assert sent == []
    assert shared_blocklist._remote_subscriber_inboxes(blocklist) == []


def test_an_announce_naming_an_account_that_is_gone_is_not_sent(world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = local_list(world)
    db.session.add(BlocklistMember(user_id=world.remote_member.id, blocklist_id=blocklist.id))
    db.session.commit()
    shared_blocklist.announce_blocklist_add_remove(blocklist, 'Add', 999999)
    assert sent == []


def test_a_remote_lists_change_is_never_announced_by_us(world, monkeypatch):
    sent = sent_to(monkeypatch)
    monkeypatch.setattr(shared_blocklist, '_remote_subscriber_inboxes', lambda blocklist: ['https://x.example/inbox'])
    blocklist = remote_list(world)
    shared_blocklist.add_to_blocklist(blocklist, world.spammer.id)
    shared_blocklist.remove_from_blocklist(blocklist, world.spammer.id)
    assert sent == []


class _Response:
    """What a fetch of an ActivityPub document returns, noting whether it was closed."""

    def __init__(self, status, document=None):
        self.status_code, self.document, self.closed = status, document, False

    def json(self):
        return self.document

    def close(self):
        self.closed = True


def serve_following(monkeypatch, world, status=200, document=None, raises=None):
    """Answer the fetch of a list's /following collection, and resolve the actor URLs in it. Returns the URLs fetched.
    """
    fetched = []

    def fake_get(url, headers=None):
        fetched.append(url)
        if raises:
            raise raises
        return _Response(status, document)

    monkeypatch.setattr(shared_blocklist, 'get_request', fake_get)
    by_url = {u.public_url(): u for u in (world.troll, world.spammer, world.remote_member)}
    by_url['https://peer.example/c/somecommunity'] = SimpleNamespace(id=-1)   # not a User: left out
    monkeypatch.setattr(activitypub_util, 'find_actor_or_create', lambda url: by_url.get(url))
    return fetched


def test_a_remote_lists_copy_is_made_to_match_its_following_collection(world, monkeypatch):
    blocklist = remote_list(world, world.troll)
    subscribe(world.bob, blocklist)
    document = {'orderedItems': [world.spammer.public_url(), {'id': world.remote_member.public_url()}, {'id': None},
                                 'https://peer.example/c/somecommunity', 'https://peer.example/u/unknown', '']}
    fetched = serve_following(monkeypatch, world, document=document)
    shared_blocklist.sync_remote_blocklist_items(blocklist)
    assert fetched == [blocklist.ap_following_url]
    assert set(shared_blocklist.existing_blocklist_item_ids(blocklist.id)) == {world.spammer.id, world.remote_member.id}
    assert blocks_of(world.bob) == {world.spammer.id: True, world.remote_member.id: True}
    assert blocklist.ap_fetched_at is not None


def test_items_are_read_before_ordered_items(world, monkeypatch):
    blocklist = remote_list(world)
    serve_following(monkeypatch, world, document={'items': [world.remote_member.public_url()],
                                                  'orderedItems': [world.spammer.public_url()]})
    shared_blocklist.sync_remote_blocklist_items(blocklist)
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [world.remote_member.id]


def test_an_empty_collection_empties_the_copy(world, monkeypatch):
    blocklist = remote_list(world, world.spammer)
    serve_following(monkeypatch, world, document={})
    shared_blocklist.sync_remote_blocklist_items(blocklist)
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == []


@pytest.mark.parametrize('how', ['status', 'raises'])
def test_a_failed_fetch_leaves_the_copy_alone(world, monkeypatch, how):
    blocklist = remote_list(world, world.spammer)
    if how == 'status':
        serve_following(monkeypatch, world, status=404)
    else:
        serve_following(monkeypatch, world, raises=RuntimeError('down'))
    shared_blocklist.sync_remote_blocklist_items(blocklist)
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [world.spammer.id]
    assert blocklist.ap_fetched_at is None


def test_a_local_list_or_one_without_a_following_url_is_never_fetched(world, monkeypatch):
    fetched = serve_following(monkeypatch, world, document={})
    shared_blocklist.sync_remote_blocklist_items(local_list(world))
    blocklist = remote_list(world)
    blocklist.ap_following_url = None
    db.session.commit()
    shared_blocklist.sync_remote_blocklist_items(blocklist)
    assert fetched == []


@pytest.mark.parametrize('debug', [True, False])
def test_the_sync_task_refreshes_then_applies_the_list_to_the_new_subscriber(app, world, monkeypatch, debug):
    blocklist = remote_list(world)
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=blocklist.id))
    db.session.commit()
    serve_following(monkeypatch, world, document={'items': [world.spammer.public_url()]})
    monkeypatch.setattr(app, 'debug', debug)
    shared_blocklist.sync_remote_blocklist(blocklist.id, then_apply_to_user_id=world.bob.id)
    assert blocks_of(world.bob) == {world.spammer.id: True}


def test_the_sync_task_skips_a_list_that_is_gone_and_needs_no_subscriber(world, monkeypatch):
    calls = []
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist_items', calls.append)
    shared_blocklist.sync_remote_blocklist_task(999999)
    assert calls == []
    blocklist = remote_list(world)
    shared_blocklist.sync_remote_blocklist_task(blocklist.id)
    assert [b.id for b in calls] == [blocklist.id]


def test_the_sync_task_rolls_back_and_reraises_a_failure(world, monkeypatch):
    def boom(blocklist):
        raise RuntimeError('sync failed')
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist_items', boom)
    blocklist = remote_list(world)
    with pytest.raises(RuntimeError, match='sync failed'):
        shared_blocklist.sync_remote_blocklist_task(blocklist.id)


def test_joining_on_the_web_blocks_the_list_and_says_so(app, world):
    blocklist = local_list(world, world.troll)
    with web_ctx(app, world.bob):
        from flask import get_flashed_messages
        shared_blocklist.join_blocklist(blocklist, SRC_WEB)
        assert get_flashed_messages() == ['You subscribed to My list']
    assert blocks_of(world.bob) == {world.troll.id: True}
    assert blocklist.subscribed(world.bob.id) == SUBSCRIPTION_MEMBER
    assert blocklist.subscriptions_count == 2


def test_joining_by_user_id_needs_no_signed_in_user(app, world):
    blocklist = local_list(world, world.troll)
    with app.test_request_context('/'):
        shared_blocklist.join_blocklist(blocklist, SRC_WEB, user_id=world.carol.id)
    assert blocks_of(world.carol) == {world.troll.id: True}


def test_joining_twice_is_refused(app, world):
    blocklist = local_list(world)
    world.acting = world.bob
    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    with pytest.raises(Exception, match='already_subscribed'):
        shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    with web_ctx(app, world.bob):
        from flask import get_flashed_messages
        shared_blocklist.join_blocklist(blocklist, SRC_WEB)
        assert get_flashed_messages() == ['Already subscribed, or subscription pending']
    assert BlocklistMember.query.filter_by(user_id=world.bob.id).count() == 1


def test_joining_a_remote_list_sends_a_follow_and_refreshes_it(app, world, monkeypatch):
    sent = sent_to(monkeypatch)
    synced = []
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', lambda *a, **k: synced.append((a, k)))
    blocklist = remote_list(world, world.spammer)
    world.acting = world.bob
    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    join_request = BlocklistJoinRequest.query.filter_by(user_id=world.bob.id, blocklist_id=blocklist.id).one()
    ((inbox, follow, key_id),) = sent
    assert inbox == blocklist.ap_inbox_url
    assert follow['type'] == 'Follow' and follow['object'] == blocklist.public_url()
    assert follow['id'].endswith(f'/activities/follow/{join_request.uuid}')
    assert key_id == world.bob.public_url() + '#main-key'
    assert synced == [((blocklist.id,), {'then_apply_to_user_id': world.bob.id})]
    assert blocks_of(world.bob) == {world.spammer.id: True}   # blocked straight away


def test_joining_a_remote_list_on_an_instance_that_is_down_sends_no_follow(world, monkeypatch):
    sent = sent_to(monkeypatch)
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', lambda *a, **k: None)
    world.peer.gone_forever = True
    db.session.commit()
    blocklist = remote_list(world)
    world.acting = world.bob
    shared_blocklist.join_blocklist(blocklist, SRC_API, 'token')
    assert sent == []
    assert blocklist.subscribed(world.bob.id) == SUBSCRIPTION_MEMBER


def test_leaving_takes_away_the_lists_blocks_only(app, world):
    blocklist = local_list(world, world.troll, world.spammer)
    subscribe(world.bob, blocklist)
    UserBlock.query.filter_by(blocker_id=world.bob.id, blocked_id=world.spammer.id).delete()
    db.session.commit()
    make_user_block(world.bob, world.spammer)   # by hand
    with web_ctx(app, world.bob):
        from flask import get_flashed_messages
        shared_blocklist.leave_blocklist(blocklist, SRC_WEB)
        assert get_flashed_messages() == ['You have unsubscribed from My list']
    assert blocks_of(world.bob) == {world.spammer.id: False}
    assert blocklist.subscribed(world.bob.id) == SUBSCRIPTION_NONMEMBER


def test_leaving_a_list_never_joined(app, world):
    blocklist = local_list(world)
    world.acting = world.bob
    with pytest.raises(Exception, match='not_subscribed'):
        shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    with web_ctx(app, world.bob):
        from flask import get_flashed_messages
        assert shared_blocklist.leave_blocklist(blocklist, SRC_WEB) is None
        assert get_flashed_messages() == []


def test_the_owner_cannot_leave_their_own_list(app, world):
    blocklist = local_list(world)
    with pytest.raises(Exception, match='cannot_leave_own_blocklist'):
        shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    with web_ctx(app, world.owner):
        from flask import get_flashed_messages
        shared_blocklist.leave_blocklist(blocklist, SRC_WEB)
        assert get_flashed_messages(with_categories=True) == [
            ('warning', 'You cannot unsubscribe from your own blocklist. Delete it instead.')]
    assert BlocklistMember.query.filter_by(blocklist_id=blocklist.id, is_owner=True).count() == 1


def test_leaving_a_pending_remote_list_undoes_the_follow(world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = remote_list(world)
    join_request = BlocklistJoinRequest(user_id=world.bob.id, blocklist_id=blocklist.id)
    db.session.add(join_request)
    blocklist.subscriptions_count = 3
    db.session.commit()
    assert blocklist.subscribed(world.bob.id) == SUBSCRIPTION_PENDING
    world.acting = world.bob
    shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    ((inbox, undo, _),) = sent
    assert inbox == blocklist.ap_inbox_url
    assert undo['type'] == 'Undo'
    assert undo['object']['id'].endswith(f'/activities/follow/{join_request.uuid}')
    assert BlocklistJoinRequest.query.count() == 0
    assert blocklist.subscriptions_count == 3   # a pending request was never counted


def test_leaving_a_remote_list_on_an_instance_gone_forever_sends_nothing(world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = remote_list(world)
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=blocklist.id))
    world.peer.gone_forever = True
    blocklist.subscriptions_count = None
    db.session.commit()
    world.acting = world.bob
    shared_blocklist.leave_blocklist(blocklist, SRC_API, 'token')
    assert sent == []
    assert blocklist.subscriptions_count == 0


def form(**fields):
    """A stand-in for a submitted web form."""
    return SimpleNamespace(**{name: SimpleNamespace(data=value) for name, value in fields.items()})


def test_a_web_form_makes_a_list_and_reports_lines_it_could_not_resolve(app, world):
    with web_ctx(app, world.owner):
        blocklist, unresolved = shared_blocklist.make_blocklist(
            form(url=' WebList ', title='Web', description=None, members='carol\nnosuchperson'), SRC_WEB)
    assert blocklist.machine_name == 'weblist'
    assert blocklist.ap_profile_id.endswith('/b/weblist')
    assert unresolved == ['nosuchperson']
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [world.carol.id]
    assert blocks_of(world.owner) == {world.carol.id: True}
    assert blocklist.description == ''


def test_editing_on_the_web_changes_the_title_and_the_accounts(app, world, monkeypatch):
    blocklist = local_list(world, world.troll)
    with web_ctx(app, world.owner):
        unresolved = shared_blocklist.edit_blocklist(
            form(title='Renamed', description='**bold**', members='carol\nghost'), blocklist, SRC_WEB)
    assert unresolved == ['ghost']
    assert blocklist.title == 'Renamed'
    assert '<strong>bold</strong>' in blocklist.description_html
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [world.carol.id]
    assert blocks_of(world.owner) == {world.carol.id: True}


def test_editing_without_members_leaves_the_accounts_alone(world):
    blocklist = local_list(world, world.troll)
    assert shared_blocklist.edit_blocklist({'title': 'T'}, blocklist, SRC_API, 'token') == []
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [world.troll.id]
    assert blocklist.description == ''


def test_only_the_owner_or_an_admin_edits_or_deletes(app, world):
    blocklist = local_list(world)
    world.acting = world.bob
    with pytest.raises(Exception, match='incorrect_login'):
        shared_blocklist.edit_blocklist({'title': 'Mine now'}, blocklist, SRC_API, 'token')
    with web_ctx(app, world.bob), pytest.raises(Exception, match='incorrect_login'):
        shared_blocklist.delete_blocklist(blocklist, SRC_WEB)
    assert db.session.get(Blocklist, blocklist.id).title == 'My list'

    make_admin(world.bob)
    shared_blocklist.edit_blocklist({'title': 'Admin edit'}, blocklist, SRC_API, 'token')
    assert blocklist.title == 'Admin edit'


def test_deleting_a_local_list_tells_remote_subscribers_and_removes_every_block(app, world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = local_list(world, world.troll)
    subscribe(world.bob, blocklist)
    db.session.add(BlocklistMember(user_id=world.remote_member.id, blocklist_id=blocklist.id))
    db.session.commit()
    blocklist_id, public_url = blocklist.id, blocklist.public_url()
    with web_ctx(app, world.owner):
        shared_blocklist.delete_blocklist(blocklist, SRC_WEB)
    ((inbox, delete, key_id),) = sent
    assert inbox == f'https://{PEER}/inbox'
    assert delete['type'] == 'Delete' and delete['object'] == {'type': 'Blocklist', 'id': public_url}
    assert key_id == world.owner.public_url() + '#main-key'
    assert db.session.get(Blocklist, blocklist_id) is None
    assert blocks_of(world.bob) == {} and blocks_of(world.owner) == {}
    assert BlocklistItem.query.count() == BlocklistMember.query.count() == 0


def test_an_admin_deletes_a_remote_list_locally_without_federating(world, monkeypatch):
    sent = sent_to(monkeypatch)
    blocklist = remote_list(world, world.spammer)
    subscribe(world.bob, blocklist)
    db.session.add(BlocklistJoinRequest(user_id=world.bob.id, blocklist_id=blocklist.id))
    db.session.commit()
    world.acting = make_admin(world.carol)
    shared_blocklist.delete_blocklist(blocklist, SRC_API, 'token')
    assert sent == []
    assert Blocklist.query.count() == 0
    assert BlocklistJoinRequest.query.count() == 0
    assert blocks_of(world.bob) == {}
    assert db.session.get(User, world.spammer.id) is not None


def test_an_account_holding_a_grant_is_listed_but_never_blocked(world):
    blocklist = local_list(world)
    subscribe(world.bob, blocklist)
    assert shared_blocklist.add_to_blocklist(blocklist, 1, federate=False) is True   # user 1 holds a grant
    assert shared_blocklist.existing_blocklist_item_ids(blocklist.id) == [1]
    assert blocks_of(world.bob) == {} and blocks_of(world.owner) == {}


@pytest.mark.parametrize('owned_by', ['local owner', 'remote owner'])
def test_purging_a_lists_owner_takes_away_the_blocks_it_gave_and_deletes_the_list(world, owned_by):
    """A subscriber must not keep a block that nobody could take away once the list is gone; one made by hand stays. An
    admin purges a local owner and an inbound Delete a remote one, and both run `delete_dependencies`.
    """
    if owned_by == 'local owner':
        blocklist, owner = local_list(world, world.troll, world.spammer), world.owner
    else:
        blocklist, owner = remote_list(world, world.spammer, world.remote_member), world.troll
    blocked = {item.user_id for item in BlocklistItem.query.filter_by(blocklist_id=blocklist.id)}
    by_hand = world.spammer
    make_user_block(world.bob, by_hand)   # before subscribing: the list never adds a block already there
    subscribe(world.bob, blocklist)
    subscribe(world.carol, blocklist)
    assert blocks_of(world.carol) == {user_id: True for user_id in blocked}
    blocklist_id = blocklist.id
    db.session.add(BlocklistJoinRequest(user_id=world.carol.id, blocklist_id=blocklist_id))
    db.session.commit()

    owner.delete_dependencies()
    db.session.commit()

    assert blocks_of(world.bob) == {by_hand.id: False}
    assert blocks_of(world.carol) == {}
    assert db.session.get(Blocklist, blocklist_id) is None
    assert BlocklistItem.query.filter_by(blocklist_id=blocklist_id).count() == 0
    assert BlocklistMember.query.filter_by(blocklist_id=blocklist_id).count() == 0
    assert BlocklistJoinRequest.query.filter_by(blocklist_id=blocklist_id).count() == 0


def test_purging_an_account_that_owns_no_list_leaves_others_lists_alone(world):
    """The control: only the purged account's own lists go."""
    blocklist = local_list(world, world.troll)
    subscribe(world.bob, blocklist)
    world.carol.delete_dependencies()
    db.session.commit()
    assert db.session.get(Blocklist, blocklist.id) is not None
    assert blocks_of(world.bob) == {world.troll.id: True}
