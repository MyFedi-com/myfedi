"""Every activity we deliver to a Mastodon 5.0.1 server is one it acts on, or one listed in `NOT_TAKEN`.

The scenarios are those of tests/test_ap_contract_lemmy_sent.py, without the ones set in a remote community,
as Mastodon hosts none. Each delivery is checked by Mastodon's routing and rules (tests/mastodon_inbox.py)
against what bob's server holds. A community's Announce makes Mastodon fetch the id announced, so that fetch
is made here too.
"""
import pytest

from app import db
from app.models import UserFollower
from tests.ap_peer_world import author_of, fetcher, signed
from tests.mastodon_inbox import Mastodon, key_verifies, mastodon_inbox, mastodon_reads
from tests.test_ap_contract_lemmy_sent import _alices_post, _boost, _follow_from_a_banned_lemmy_user, \
    _follow_from_lemmy, _moderation_in_our_community, _person_follow, _post_edit_delete_restore, _private_message, \
    _profile_update, _reply_edit_delete_restore, _reports, _votes, _votes_in_our_community, peer_world
from tests import test_ap_contract_lemmy_sent as lemmy_sent

MASTODON = 'mastodon.example'
sent = lemmy_sent.sent   # the fixture capturing every signed delivery


@pytest.fixture
def world(app, db_session):
    return peer_world(app, MASTODON, 'mastodon', 'mastodonbooks', '/featured', '/moderators')


def receiver(app, world, inbox: str) -> Mastodon:
    """The Mastodon server bob is on, as it stands once the scenario has run."""
    followed = {world.local.public_url()}   # bob follows our community
    if UserFollower.query.filter_by(local_user_id=world.alice.id, remote_user_id=world.bob.id).first():
        followed.add(world.alice.public_url())
    statuses = {world.bobs_post.ap_id, f'https://{MASTODON}/comment/1', f'https://{MASTODON}/post/2'}
    kinds = {world.bob.ap_profile_id: 'Person', **{status: 'Note' for status in statuses}}
    return Mastodon(MASTODON, kinds.get, frozenset(followed), author_of, fetcher(app),
                    personal=inbox != world.peer.inbox)


A, U = 'Announce', 'Undo'
# scenario -> (what drives it, the (type, its object's type) of each delivery to Mastodon, in order)
SCENARIOS = {
    'votes on a Mastodon status and a reply': (_votes, [
        ('Like', None), ('Dislike', None), (U, 'Like'), ('Like', None), (U, 'Like')]),
    'a reply to a Mastodon status, edited, deleted and restored': (lambda w: _reply_edit_delete_restore(w, w.bobs_post),
                                                                   [('Create', 'Note'), ('Update', 'Note'),
                                                                    ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a post in our community, Announced': (lambda w: _post_edit_delete_restore(w, w.local), [
        (A, None), ('Update', 'Page'), ('Delete', 'Tombstone'), (A, U)]),
    'a comment in our community, Announced': (lambda w: _reply_edit_delete_restore(w, _alices_post(w, w.local)), [
        (A, None), ('Update', 'Note'), ('Delete', 'Tombstone'), (A, U)]),
    'votes in our community, Announced, and to the author': (_votes_in_our_community, [
        (A, 'Like'), ('Like', None), (A, U), (U, 'Like')]),
    'a report of a Mastodon status': (_reports, [('Flag', None)]),
    'following and unfollowing a Mastodon user': (_person_follow, [('Follow', None), (U, 'Follow')]),
    'a private message to a Mastodon user, deleted and restored': (_private_message, [
        ('Create', 'Note'), ('Delete', 'Tombstone'), (U, 'Delete')]),
    'a Mastodon user follows our community: Accept': (_follow_from_lemmy, [('Accept', 'Follow')]),
    'a Mastodon user follows alice: Accept': (lambda w: _follow_from_lemmy(w, w.alice), [('Accept', 'Follow')]),
    'a banned Mastodon user follows our community: Reject': (_follow_from_a_banned_lemmy_user,
                                                              [('Reject', 'Follow')]),
    'moderation in our community, Announced': (_moderation_in_our_community, [
        (A, None), (A, 'Lock'), (A, U), (A, 'Add'), (A, 'Remove'), (A, 'Add'), (A, 'Remove'), (A, 'Block'), (A, U),
        (A, 'Update')]),
    'a profile update': (_profile_update, [('Update', 'Person')]),
    'a boost of a Mastodon status, and its undoing': (_boost, [(A, None), (U, A)]),
}

# What Mastodon finds at the inner activity's id: nothing (404), or something other than a status, a Create or
# an Announce.
FETCHED_ONLY = ('gets nothing Mastodon reads', 'Mastodon takes only a status, a Create or an Announce there')
# (the delivery's type, its object's type) -> why Mastodon has no use for it. Known limits, kept.
NOT_TAKEN = {
    # no dislikes
    ('Dislike', None): ('no case for a Dislike',),
    # No Undo of a Delete, and a deleted status's uri is tombstoned: what we restore stays deleted on Mastodon.
    (U, 'Delete'): ('routes no Undo of Delete',),
    # Mastodon fetches the announced activity's id and takes only a Create or an Announce there, so it has no
    # use for votes, moderation and edits of the community.
    **{(A, kind): FETCHED_ONLY for kind in (U, 'Like', 'Lock', 'Add', 'Remove', 'Block', 'Update')},
}


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_mastodon_can_act_on_what_we_send(app, world, sent, scenario):
    drive, expected_sequence = SCENARIOS[scenario]
    drive(world)
    deliveries = signed(sent, MASTODON)
    assert [(body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
            for _, body, _ in deliveries] == expected_sequence
    for inbox, body, signer in deliveries:
        problems = mastodon_inbox(body, receiver(app, world, inbox), signer)
        key = (body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None)
        if key in NOT_TAKEN:
            assert problems and all(any(reason in problem for reason in NOT_TAKEN[key]) for problem in problems), \
                (key, problems, body)
        else:
            assert problems == [], f'Mastodon 5.0.1 cannot act on our {body["type"]}: {problems}\n{body}'


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_mastodon_can_read_each_signer(app, world, sent, scenario):
    """Mastodon fetches the signing actor by its key id to verify the signature, and stores it as an account."""
    SCENARIOS[scenario][0](world)
    fetch = fetcher(app)
    for signer in {signer for _, _, signer in signed(sent, MASTODON)}:
        assert mastodon_reads(fetch(signer), 'Actor', signer) == [], signer


@pytest.mark.parametrize('scenario', SCENARIOS)
def test_mastodon_verifies_each_signature(app, world, sent, scenario):
    """Mastodon 5.0 finds the key a delivery is signed with by its exact id among the keys the signer publishes."""
    SCENARIOS[scenario][0](world)
    fetch = fetcher(app)
    for (uri, _body), key_id in zip(sent, sent.signers):
        if uri.startswith(f'https://{MASTODON}/'):
            assert key_verifies(key_id, fetch(key_id.split('#')[0])) == [], key_id


def test_a_report_names_the_account_and_says_why(app, world, sent):
    """Mastodon files a report against each account a Flag names, with their statuses it names, and takes
    `content` as the comment.
    """
    _reports(world)
    [(_, flag, _)] = signed(sent, MASTODON)
    assert flag['object'] == [world.bob.public_url(), world.bobs_post.ap_id]
    assert flag['content'] == 'spam'


def test_a_post_deleted_in_our_community_reaches_mastodon_as_its_authors_delete(app, world, sent):
    """Mastodon deletes a status only at its author's word, so the author's own Delete goes to it, not the
    community's Announce.
    """
    post = _alices_post(world, world.local)
    lemmy_sent.pages.make_post(False, post.id)
    lemmy_sent.deletes.delete_post(False, world.alice.id, post.id, reason='spam')
    inbox, delete, signer = signed(sent, MASTODON)[-1]
    assert (delete['type'], delete['actor'], signer) == ('Delete', world.alice.public_url(), world.alice.public_url())
    assert mastodon_inbox(delete, receiver(app, world, inbox), signer) == []


def test_a_moderators_removal_reaches_mastodon_as_the_authors_delete(app, world, sent):
    """Mastodon takes the removal only as the author's, whom this server speaks for."""
    post = _alices_post(world, world.local)
    lemmy_sent.pages.make_post(False, post.id)
    moderator = lemmy_sent.make_user(None, 'mod', local=True, with_keys=True)
    db.session.commit()
    lemmy_sent.deletes.delete_post(False, moderator.id, post.id, reason='off topic')
    inbox, delete, signer = signed(sent, MASTODON)[-1]
    assert signer == world.alice.public_url() and 'summary' not in delete   # the reason stays here
    assert mastodon_inbox(delete, receiver(app, world, inbox), signer) == []


def test_a_remote_authors_post_removed_in_our_community_sends_mastodon_nothing(app, world, sent):
    """Only the author's own server can speak for a remote author, and Mastodon has no use for the community's
    Announce of the Delete.
    """
    post = lemmy_sent.make_post(world.local, world.bob, f'https://{MASTODON}/post/2', title='bob in books')
    db.session.commit()
    lemmy_sent.deletes.delete_post(False, world.alice.id, post.id, reason='spam')
    assert [uri for uri, _ in sent if uri.startswith(f'https://{MASTODON}/')] == []


def test_a_deleted_authors_post_removed_sends_mastodon_nothing(app, world, sent):
    """A deleted account cannot sign."""
    post = _alices_post(world, world.local)
    moderator = lemmy_sent.make_user(None, 'mod', local=True, with_keys=True)
    world.alice.deleted = True
    db.session.commit()
    lemmy_sent.deletes.delete_post(False, moderator.id, post.id, reason='spam')
    assert [uri for uri, _ in sent if uri.startswith(f'https://{MASTODON}/')] == []


def test_a_communitys_deletion_still_goes_to_mastodon_announced(app, world, sent):
    """A community's own Delete has no status author to send it, so it stays an Announce."""
    lemmy_sent.deletes.delete_community(False, world.alice.id, world.local.id)
    [(_, announce, signer)] = signed(sent, MASTODON)
    assert (announce['type'], announce['object']['object'], signer) == ('Announce', world.local.public_url(),
                                                                         world.local.public_url())



def _capitalised(world):
    """alice as registration leaves a member who signed up as 'Alice': her profile id lowercased, her public url
    as typed.
    """
    world.alice.user_name = 'Alice'
    world.alice.ap_public_url = world.alice.ap_public_url.replace('/u/alice', '/u/Alice')
    db.session.commit()
    assert world.alice.public_url() != world.alice.profile_id()


@pytest.mark.parametrize('scenario', [name for name in SCENARIOS if 'banned' not in name])
def test_a_member_whose_name_has_capitals_reaches_mastodon(app, world, sent, scenario):
    """Mastodon 5.0 matches ids exactly: the signer must be the activity's actor, the keyId a key it publishes,
    and its document served at its own id.
    """
    _capitalised(world)
    drive, expected_sequence = SCENARIOS[scenario]
    drive(world)
    fetch = fetcher(app)
    deliveries = signed(sent, MASTODON)
    assert len(deliveries) == len(expected_sequence)
    for inbox, body, signer in deliveries:
        problems = [p for p in mastodon_inbox(body, receiver(app, world, inbox), signer)
                    if not any(pinned in p for pinned in NOT_TAKEN.get(
                        (body['type'], body['object'].get('type') if isinstance(body['object'], dict) else None), ()))]
        assert problems == [], (body['type'], problems)
        assert mastodon_reads(fetch(signer), 'Actor', signer) == [], signer
    for (uri, _body), key_id in zip(sent, sent.signers):
        if uri.startswith(f'https://{MASTODON}/'):
            assert key_verifies(key_id, fetch(key_id.split('#')[0])) == [], key_id
