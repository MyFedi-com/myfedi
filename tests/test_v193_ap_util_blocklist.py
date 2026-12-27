"""v1.9.3's remote Blocklist actors in app/activitypub/util.py: `actor_json_to_model` turns a fetched Blocklist
document into our copy of the list, filled from its /following collection, and `find_actor_or_create_cached` serves one
from its cache.
"""
from types import SimpleNamespace

import pytest

import app.activitypub.util as ap_util
import app.shared.blocklist as shared_blocklist
from app import db
from app.models import Blocklist
from tests.factories import a_keypair, make_community, make_instance, make_user

PEER = 'peer.example'
BASE = f'https://{PEER}/b/theirs'


@pytest.fixture
def world(app, db_session, monkeypatch):
    """A peer, the account that owns its list, and stand-ins for the two network steps: `synced` records the lists that
    would be filled, and `found` maps the actor URLs that resolve.
    """
    from tests.factories import make_site
    make_site()
    make_instance('test.piefed.local', software='piefed')
    peer = make_instance(PEER, software='piefed')
    owner = make_user(peer, 'listowner')
    synced = []
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist_items', synced.append)
    found = {owner.ap_profile_id: owner}
    monkeypatch.setattr(ap_util, 'find_actor_or_create', lambda url, **kwargs: found.get(url))
    return SimpleNamespace(peer=peer, owner=owner, synced=synced, found=found)


def document(world, **fields):
    """The peer's Blocklist document, with `fields` changed; a None removes a field."""
    _, public_key = a_keypair()
    doc = {'type': 'Blocklist', 'id': BASE, 'preferredUsername': 'Theirs', 'name': ' Their list ',
           'inbox': f'{BASE}/inbox', 'outbox': f'{BASE}/outbox', 'followers': f'{BASE}/followers',
           'following': f'{BASE}/following', 'moderators': f'{BASE}/moderators',
           'attributedTo': world.owner.ap_profile_id, 'publicKey': {'publicKeyPem': public_key}}
    doc.update(fields)
    return {k: v for k, v in doc.items() if v is not None}


def test_a_blocklist_document_makes_our_copy_and_fills_it(app, world):
    doc = document(world, summary='<p>Spam <b>accounts</b></p>', endpoints={'sharedInbox': f'https://{PEER}/inbox'},
                   source={'mediaType': 'text/markdown', 'content': 'Spam **accounts**'},
                   published='2026-01-02T03:04:05Z', updated='2026-02-03T04:05:06Z')
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(doc, '%Theirs', PEER)
    assert isinstance(blocklist, Blocklist)
    assert (blocklist.title, blocklist.machine_name, blocklist.ap_id) == ('Their list', 'theirs', f'theirs@{PEER}')
    assert blocklist.user_id == world.owner.id
    assert blocklist.ap_inbox_url == f'https://{PEER}/inbox'   # the shared inbox, when there is one
    assert blocklist.ap_following_url == f'{BASE}/following'
    assert blocklist.description == 'Spam **accounts**'
    assert '<strong>accounts</strong>' in blocklist.description_html
    assert blocklist.instance_id == world.peer.id
    assert world.synced == [blocklist]
    assert blocklist.is_local() is False


@pytest.mark.parametrize('endpoints', [
    {},
    {'proxyUrl': f'https://{PEER}/proxy'},
    'https://elsewhere.example/b/theirs/endpoints',
    {'sharedInbox': 'https://elsewhere.example/inbox'},
], ids=['empty', 'no-shared-inbox', 'off-host-document', 'off-host-shared-inbox'])
def test_endpoints_without_a_usable_shared_inbox_fall_back_to_the_own_inbox(app, world, endpoints):
    """The spec lets `endpoints` omit sharedInbox or be a URI; neither may stop the copy being made."""
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world, endpoints=endpoints), '%Theirs', PEER)
    assert isinstance(blocklist, Blocklist)
    assert blocklist.ap_inbox_url == f'{BASE}/inbox'


def test_an_endpoints_document_on_the_lists_host_gives_its_shared_inbox(app, world, http_mock):
    route = http_mock.get(f'{BASE}/endpoints').respond(200, json={'sharedInbox': f'https://{PEER}/inbox'})
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world, endpoints=f'{BASE}/endpoints'), '%Theirs', PEER)
    assert blocklist.ap_inbox_url == f'https://{PEER}/inbox'
    assert blocklist.instance_id == world.peer.id
    assert route.call_count == 1  # read once, for the inbox and the instance alike


def test_a_known_blocklist_is_answered_as_it_is(app, world):
    with app.test_request_context():
        first = ap_util.actor_json_to_model(document(world), 'theirs', PEER)
        again = ap_util.actor_json_to_model(document(world, name='Renamed'), 'theirs', PEER)
    assert again.id == first.id and again.title == 'Their list'
    assert world.synced == [first]


def test_an_html_summary_alone_gives_a_text_description(app, world):
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world, summary='<p>Only text</p>', name=None),
                                                'theirs', PEER)
    assert blocklist.description_html == '<p>Only text</p>'
    assert blocklist.description.strip() == 'Only text'
    assert blocklist.title == 'Theirs'  # no name: its preferredUsername
    assert blocklist.ap_inbox_url == f'{BASE}/inbox'


def test_no_summary_leaves_no_description(app, world):
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world), 'theirs', PEER)
    assert blocklist.description is None and blocklist.description_html is None


class _Response:
    """What a fetch of an ActivityPub document returns."""

    def __init__(self, status, document=None):
        self.status_code, self.document = status, document

    def json(self):
        return self.document

    def close(self):
        pass


def test_the_owner_may_come_from_the_moderators_collection(app, world, monkeypatch):
    monkeypatch.setattr(ap_util, 'get_request',
                        lambda url, headers=None: _Response(200, {'orderedItems': [world.owner.ap_profile_id]}))
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world, attributedTo=None), 'theirs', PEER)
    assert blocklist.user_id == world.owner.id


def test_a_moderators_object_is_read_by_its_id(app, world, monkeypatch):
    """AS2 allows an embedded collection (AS2 Core section 4.1). Its `id` is fetched, and stored as the moderators url.
    """
    fetched = []
    monkeypatch.setattr(ap_util, 'get_request', lambda url, headers=None: fetched.append(url) or
                        _Response(200, {'orderedItems': [world.owner.ap_profile_id]}))
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(
            document(world, attributedTo=None, moderators={'type': 'OrderedCollection', 'id': f'{BASE}/moderators'}),
            'theirs', PEER)
    assert blocklist.user_id == world.owner.id
    assert fetched == [f'{BASE}/moderators'] and blocklist.ap_moderators_url == f'{BASE}/moderators'


def test_a_moderators_object_with_no_id_names_no_owner(app, world, monkeypatch):
    monkeypatch.setattr(ap_util, 'get_request', lambda url, headers=None: pytest.fail('nothing to fetch'))
    with app.test_request_context():
        assert ap_util.actor_json_to_model(document(world, attributedTo=None, moderators={'type': 'Collection'}),
                                           'theirs', PEER) is None


@pytest.mark.parametrize('answer', [_Response(404), _Response(200, {'orderedItems': []}), RuntimeError('down')],
                         ids=['gone', 'empty', 'unreachable'])
def test_no_blocklist_without_an_owner_from_the_moderators_collection(app, world, monkeypatch, answer):
    def fetch(url, headers=None):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(ap_util, 'get_request', fetch)
    with app.test_request_context():
        assert ap_util.actor_json_to_model(document(world, attributedTo=None), 'theirs', PEER) is None
    assert Blocklist.query.count() == 0


def test_no_blocklist_without_any_owner_or_one_that_is_no_account(app, world):
    community = make_community('agroup', host=PEER)
    world.found['https://peer.example/c/agroup'] = community
    with app.test_request_context():
        assert ap_util.actor_json_to_model(document(world, attributedTo=None, moderators=None), 'theirs', PEER) is None
        assert ap_util.actor_json_to_model(document(world, attributedTo='https://peer.example/c/agroup'),
                                           'theirs', PEER) is None
    assert Blocklist.query.count() == 0


def test_a_copy_made_meanwhile_by_another_worker_is_answered(app, world, monkeypatch):
    """Two workers meet the same new list at once: the second insert is refused, and the first one's row is returned."""
    real_find_instance_id = ap_util.find_instance_id

    def and_meanwhile(server, shared_inbox=None):
        other = Blocklist(user_id=world.owner.id, title='Meanwhile', machine_name='theirs', ap_id=f'theirs@{PEER}',
                          ap_profile_id=BASE.lower(), instance_id=world.peer.id)
        db.session.add(other)
        db.session.commit()
        return real_find_instance_id(server, shared_inbox=shared_inbox)
    monkeypatch.setattr(ap_util, 'find_instance_id', and_meanwhile)
    with app.test_request_context():
        blocklist = ap_util.actor_json_to_model(document(world), 'theirs', PEER)
    assert blocklist.title == 'Meanwhile'
    assert Blocklist.query.count() == 1
    assert world.synced == []


def test_a_cached_blocklist_is_served_from_the_cache(app, world, monkeypatch):
    blocklist = Blocklist(user_id=world.owner.id, title='Theirs', machine_name='theirs', ap_id=f'theirs@{PEER}',
                          ap_profile_id=BASE, instance_id=world.peer.id, ap_domain=PEER)
    db.session.add(blocklist)
    db.session.commit()
    monkeypatch.setattr(ap_util, '_find_actor_id_cached', lambda url, community_only, feed_only: (blocklist.id,
                                                                                                  'Blocklist'))
    monkeypatch.setattr(ap_util.activitypub_actor, 'schedule_actor_refresh', lambda actor: None)
    with app.test_request_context():
        assert ap_util.find_actor_or_create_cached(BASE) == blocklist
