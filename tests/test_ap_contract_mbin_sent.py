"""Every activity we deliver to an Mbin 1.11.2 server is one its inbox acts on, or one listed in `NOT_TAKEN`. Two known
limits have tests of their own: our community's Reject, and the undoing of a boost.

The scenarios are those of tests/test_ap_contract_lemmy_sent.py, checked by Mbin's routing and rules
(tests/mbin_inbox.py). A reference Mbin fetches must lead to the kind of actor it needs, and an Add's or Remove's target
must be a collection the Group it stored names.
"""
import pytest

from tests.mbin_inbox import mbin_inbox
from tests.test_ap_contract_lemmy_sent import SCENARIOS, SERVER, _boost, _follow_from_a_banned_lemmy_user, delivered, \
    peer_world
from tests import test_ap_contract_lemmy_sent as lemmy_sent

MBIN = 'mbin.example'
sent = lemmy_sent.sent   # the fixture capturing every signed delivery


@pytest.fixture
def world(app, db_session):
    # Mbin's Group names its moderators collection as `attributedTo` and its pinned entries as `featured`
    return peer_world(app, MBIN, 'mbin', 'mbinbooks', '/m/mbinbooks/pinned', '/m/mbinbooks/moderators')


def our_group(app, community) -> dict:
    """The Group document we serve for `community`."""
    with app.test_client() as client:
        return client.get(f'/c/{community.name}', headers={'Accept': 'application/activity+json'}).get_json()


def readers(app, world):
    """What a reference leads to, as Mbin would find it, and which collection of a Group Mbin stored a URL is."""
    kinds = {world.bob.ap_profile_id: 'Person', world.alice.ap_profile_id: 'Person',
             world.remote.ap_profile_id: 'Group', world.local.ap_profile_id: 'Group', f'{SERVER}/actor': 'Application'}
    message = f'{SERVER}/private_message/'
    group = our_group(app, world.local)
    names = {world.moderators: 'moderators', world.featured: 'featured', group.get('featured'): 'featured'}
    if isinstance(group.get('attributedTo'), str):  # Mbin takes a string as the moderators collection
        names[group['attributedTo']] = 'moderators'
    return (lambda url, path: 'ChatMessage' if str(url).startswith(message) else kinds.get(url)), names.get


A, U = 'Announce', 'Undo'
# (the delivery's type, its object's type) -> why Mbin does not act on it. Known limits, kept.
NOT_TAKEN = {
    # Mbin has no Undo of a Delete, so a restored post or comment stays deleted there
    (U, 'Delete'): 'routes no Undo of Delete',
    # nor does it delete a private message
    ('Delete', 'Tombstone', 'message'): 'Mbin deletes no private message',
    # our community answers a Follow as itself; Mbin has already subscribed its member and reads no Accept from
    # a Group
    ('Accept', 'Follow'): 'is a Group, not a User',
}


def _expected_problems(body) -> str | None:
    """The reason in `NOT_TAKEN` that covers `body`, or None when Mbin must act on it."""
    key = (body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
    if key == ('Delete', 'Tombstone') and '/private_message/' in body['object']['id']:
        key += ('message',)
    if key == (A, U):   # an Announced Undo: what it undoes decides
        inner = body['object']['object']
        key = (U, inner.get('type') if isinstance(inner, dict) else None)
    return NOT_TAKEN.get(key)


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_mbin_can_act_on_what_we_send(app, world, sent, scenario):
    drive, expected_sequence = SCENARIOS[scenario]
    drive(world)
    resolve, collections = readers(app, world)
    bodies = delivered(sent, MBIN)
    assert [(body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
            for body in bodies] == expected_sequence  # the same as is sent to Lemmy
    for body in bodies:
        problems = mbin_inbox(body, resolve=resolve, collections=collections)
        expected = _expected_problems(body)
        if expected is None:
            assert problems == [], f'Mbin 1.11.2 cannot act on our {body["type"]}: {problems}\n{body}'
        else:
            assert problems and all(expected in problem for problem in problems), (expected, problems, body)


def test_mbin_has_no_use_for_our_communitys_reject(app, world, sent):
    """A known limit, kept: our community answers a banned member's Follow with a Reject as itself, and Mbin
    takes a Reject only from a User. It has already subscribed its member, so it goes on showing them
    subscribed; we deliver them nothing.
    """
    _follow_from_a_banned_lemmy_user(world)
    resolve, collections = readers(app, world)
    [reject] = [body for body in delivered(sent, MBIN) if body['type'] == 'Reject']
    assert mbin_inbox(reject, resolve=resolve, collections=collections) == [
        f'$.actor: {world.local.ap_profile_id} is a Group, not a User (User)']


def test_mbin_takes_a_members_boost_but_not_its_undoing(app, world, sent):
    """Mbin reads a boost as an upvote. A known limit, kept: it routes the Undo and does nothing with it, so the
    upvote stays.
    """
    _boost(world)
    resolve, collections = readers(app, world)
    announce, undo = delivered(sent, MBIN)
    assert mbin_inbox(announce, resolve=resolve, collections=collections) == []
    assert mbin_inbox(undo, resolve=resolve, collections=collections) == [
        '$: Mbin takes no Undo of an Announce (I/AnnounceHandler.php:70-72)']
