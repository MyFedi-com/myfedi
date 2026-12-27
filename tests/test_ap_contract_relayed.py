"""What our community relays: a member on another server acts in one of our communities, and the community Announces
each activity to the servers that follow it (`announce_activity_to_followers`), the same Announce to every kind of
server.

Lemmy 0.19.22's own samples, read as in test_ap_contract_lemmy_received, arrive as a Lemmy member sends them, and so do
activities recorded from Mastodon and Mbin. Each relayed delivery is checked by the follower's inbox rules. PeerTube
cannot follow an ordinary community (test_ap_contract_peertube_sent), so it is sent none. What a follower has no use for
is listed, by its own rules.
"""
import pytest
import respx

from app import db
from app.activitypub import routes
from app.activitypub.routes import process_inbox_request
from app.models import Community, Instance
from app.relays import current_relay_id
from tests.factories import make_community_member, make_instance, make_user
from tests.ap_recorded_replay import deliver, steps
from tests.mastodon_inbox import Mastodon, mastodon_inbox
from tests.mbin_inbox import mbin_inbox
from tests.test_ap_contract_lemmy_received import ALPHA, DS9, ENTERPRISE, MAIN, SERVER, as_received
from tests.test_ap_contract_lemmy_sent import lemmy_inbox
from tests import test_ap_contract_lemmy_received as lemmy_received
from tests import test_ap_contract_mastodon_received as mastodon_received
from tests import test_ap_contract_mbin_received as mbin_received
from tests import test_ap_contract_mbin_sent as mbin_sent
from tests import test_ap_contract_lemmy_sent as lemmy_sent

lemmy = lemmy_received.lemmy   # the two Lemmy servers the samples come from, answering our fetches
sent = lemmy_sent.sent         # every signed delivery
OURS = f'{SERVER}/c/main'
FOLLOWERS = {'lemmy': 'lemmy.example', 'mbin': 'mbin.example', 'mastodon': 'mastodon.example'}
# the samples in our community, in an order where each one's subject exists
RELAYED = [
    'activities/create_or_update/create_page.json',
    'activities/create_or_update/update_page.json',
    'activities/create_or_update/create_note.json',
    'activities/voting/like_note.json',
    'activities/voting/dislike_page.json',
    'activities/voting/undo_dislike_page.json',
    'activities/deletion/delete_page.json',
    'activities/deletion/undo_delete_page.json',
]


@pytest.fixture
def world(app, db_session, monkeypatch, lemmy, redis_double):
    """Our community `main`, which a Lemmy, an Mbin and a Mastodon server follow; the samples' Lemmy users."""
    lemmy_received.world.__wrapped__(app, db_session, monkeypatch, lemmy, redis_double)
    ours = Community.query.filter_by(ap_profile_id=OURS).one()
    for software, domain in FOLLOWERS.items():
        instance = make_instance(f'follower.{domain}', software)
        instance.inbox = f'https://follower.{domain}/inbox'
        make_community_member(make_user(instance, f'{software}_follower'), ours)
    db.session.commit()
    return ours


def received(name: str) -> dict:
    """A sample as a Lemmy member sends it to our community: their community, `main` on enterprise, is ours."""
    activity = as_received(name)
    text = lemmy_sent.json.dumps(activity).replace(f'"{MAIN}"', f'"{OURS}"')
    return lemmy_sent.json.loads(text)


def relayed(sent, software: str) -> list[dict]:
    host = f'follower.{FOLLOWERS[software]}'
    return [body for uri, body in sent if uri.startswith(f'https://{host}/')]


def _drive(world, lemmy, sent) -> dict:
    """Every sample through our community's inbox; what each relayed, by the sample's activity id."""
    origins = {}
    for name in RELAYED:
        activity = received(name)
        lemmy.publish(activity)
        origins[activity['id']] = activity
        process_inbox_request(activity, store_ap_json=False)
        db.session.expire_all()
    return origins


def mastodon_follower(origins: dict) -> Mastodon:
    """The Mastodon server: it follows our community, and fetches an activity from the Lemmy server that sent it,
    which serves its activities at their ids (Lemmy's /activities/{type}/{id})."""
    served = {key: {'@context': 'https://www.w3.org/ns/activitystreams', **value} for key, value in origins.items()}
    return Mastodon(f'follower.{FOLLOWERS["mastodon"]}', followed=frozenset({OURS}), fetch=served.get)


FETCHED_ONLY = ('Mastodon takes only a status, a Create or an Announce there',)
# (the relayed activity's type, its object's type) -> what Mastodon does not take of it: it fetches the activity
# the Announce names and takes only a status, a Create or an Announce there. A Lemmy member's edit, vote or
# deletion reaches Mastodon only from the member's own server. (Lemmy names every undone vote a Like.)
MASTODON_NOT_TAKEN = {('Update', 'Page'), ('Like', None), ('Dislike', None), ('Undo', 'Like'),
                      ('Delete', None), ('Undo', 'Delete')}
# Mbin routes no Undo of a Delete, as in test_ap_contract_mbin_sent.
MBIN_NOT_TAKEN = {('Undo', 'Delete'): 'routes no Undo of Delete'}


def _key(announce: dict) -> tuple:
    inner = announce['object']
    target = inner.get('object')
    return inner['type'], target.get('type') if isinstance(target, dict) else None


def test_every_relayed_activity_is_announced_to_each_follower(world, lemmy, sent):
    origins = _drive(world, lemmy, sent)
    for software in FOLLOWERS:
        bodies = relayed(sent, software)
        # Lemmy's sample Like is its author's of their own comment, a vote cast by writing it: ignored, not relayed
        expected = [key for key, activity in origins.items() if activity['type'] != 'Like']
        assert [body['object']['id'] for body in bodies] == expected, software
        assert all(body['type'] == 'Announce' and body['actor'] == OURS for body in bodies), software


def test_lemmy_takes_what_we_relay(world, lemmy, sent):
    _drive(world, lemmy, sent)
    for body in relayed(sent, 'lemmy'):
        assert lemmy_inbox(body) == [], body


def test_mbin_takes_what_we_relay(world, lemmy, sent):
    _drive(world, lemmy, sent)
    kinds = {OURS: 'Group', ALPHA: 'Person', f'https://{ENTERPRISE}/u/lemmy_beta': 'Person'}
    for body in relayed(sent, 'mbin'):
        problems = mbin_inbox(body, lambda url, path: kinds.get(url))
        reason = MBIN_NOT_TAKEN.get(_key(body))
        if reason:
            assert problems and all(reason in problem for problem in problems), (problems, body)
        else:
            assert problems == [], body


def test_mastodon_takes_a_relayed_post_or_comment_and_nothing_else(world, lemmy, sent):
    origins = _drive(world, lemmy, sent)
    follower = mastodon_follower(origins)
    for body in relayed(sent, 'mastodon'):
        problems = mastodon_inbox(body, follower, OURS)
        if _key(body) in MASTODON_NOT_TAKEN:
            assert problems and all(any(r in p for r in FETCHED_ONLY) for p in problems), (problems, body)
        else:
            assert problems == [], body


def test_the_relay_skips_the_members_own_server(world, lemmy, sent):
    """The member's own server already has the activity."""
    ds9 = Instance.query.filter_by(domain=DS9).one()
    ds9.inbox = f'https://{DS9}/inbox'
    make_community_member(make_user(ds9, 'ds9_follower'), world)
    db.session.commit()
    _drive(world, lemmy, sent)
    relayed_to_ds9 = [body['object']['actor'] for uri, body in sent
                      if uri.startswith(f'https://{DS9}/') and body.get('type') == 'Announce']
    assert ALPHA not in relayed_to_ds9 and relayed_to_ds9, relayed_to_ds9   # beta's, from enterprise, go there


MASTODON_STEPS = ('CreateNoteReply', 'UpdateNoteReply', 'LikePost', 'UndoLikePost', 'DeleteNoteReply')


@pytest.fixture
def microblogs(app, db_session, monkeypatch, redis_double):
    """bob on Mastodon replies to alice's post in our microblogs community (the recording of
    test_ap_contract_mastodon_received), which a Lemmy and an Mbin server follow.
    """
    replay = mastodon_received.world.__wrapped__(app, db_session, monkeypatch, redis_double)
    w = next(replay)
    for software in ('lemmy', 'mbin'):
        instance = make_instance(f'follower.{FOLLOWERS[software]}', software)
        instance.inbox = f'https://follower.{FOLLOWERS[software]}/inbox'
        make_community_member(make_user(instance, f'{software}_follower'), w['microblogs'])
    db.session.commit()
    yield w
    next(replay, None)


def _replay_mastodon(sent) -> list[str]:
    ids = []
    for name, entries in steps(mastodon_received.RECORDING):
        if name in MASTODON_STEPS:
            for entry in entries:
                deliver(entry['document'])
                ids.append(entry['document']['id'])
    return ids


@pytest.mark.parametrize('software', ['lemmy', 'mbin'])
def test_a_mastodon_members_activity_is_relayed_to_each_follower(microblogs, sent, software):
    ids = _replay_mastodon(sent)
    assert [body['object']['id'] for body in relayed(sent, software)] == ids


def test_lemmy_takes_a_mastodon_members_activity_we_relay(microblogs, sent):
    _replay_mastodon(sent)
    for body in relayed(sent, 'lemmy'):
        assert lemmy_inbox(body) == [], body


def test_mbin_takes_a_mastodon_members_activity_we_relay(microblogs, sent):
    _replay_mastodon(sent)
    kinds = {microblogs['microblogs'].public_url(): 'Group', mastodon_received.BOB: 'Person'}
    for body in relayed(sent, 'mbin'):
        assert mbin_inbox(body, lambda url, path: kinds.get(url)) == [], body


MBIN_TO_US = [snapshot for snapshot in mbin_received.SNAPSHOTS
              if mbin_received.route(mbin_received.snapshot_name(snapshot)) == 'to us']


@pytest.fixture
def mbin_world(app, db_session, monkeypatch, redis_double):
    """Mbin's users act in our community `test` (test_ap_contract_mbin_received), which a Lemmy and another Mbin
    server follow."""
    with respx.mock(assert_all_called=False) as router:
        server = mbin_received.MbinServer()
        for host in (mbin_received.MBIN, 'joinmbin.org'):   # the second, a link an entry shares
            router.route(host=host).mock(side_effect=server.answer)
        w = mbin_received.world.__wrapped__(app, db_session, monkeypatch, server, redis_double)
        for software in ('lemmy', 'mbin'):
            instance = make_instance(f'follower.{FOLLOWERS[software]}', software)
            instance.inbox = f'https://follower.{FOLLOWERS[software]}/inbox'
            make_community_member(make_user(instance, f'{software}_follower'), w['ours'])
        db.session.commit()
        yield w


# what a moderator does in our community: Mbin's `owner` is one of ours (test_ap_contract_mbin_received)
MODERATION = {'AddModerator', 'AddPinnedPost', 'BlockUser', 'LockEntryByModerator', 'LockPostByModerator',
              'RemoveModerator', 'RemovePinnedPost', 'UndoBlockUser'}
# Mbin names a link post's URL as `source`, where Lemmy reads a Source: Lemmy keeps the post and drops the field
MBIN_LINK_SOURCE = '$.object.source: not an object (a Source)'


@pytest.mark.parametrize('snapshot', MBIN_TO_US)
def test_lemmy_takes_an_mbin_members_activity_we_relay(mbin_world, sent, snapshot):
    name = mbin_received.snapshot_name(snapshot)
    mbin_received.seed_content(mbin_world, snapshot)
    mbin_received.prepare(mbin_world, name, mbin_world['ours'])
    document = mbin_received.deliver(snapshot)
    bodies = relayed(sent, 'lemmy')
    if name in MODERATION:   # a remote moderator's action is relayed, as a local moderator's is announced
        assert [body['object']['id'] for body in bodies] == [document['id']], name
    for body in bodies:
        problems = [problem for problem in lemmy_inbox(body) if MBIN_LINK_SOURCE not in problem]
        assert problems == [], (name, body)


@pytest.mark.parametrize('snapshot', MBIN_TO_US)
def test_another_mbin_takes_an_mbin_members_activity_we_relay(app, mbin_world, sent, snapshot):
    """Mbin reads a moderator's Add or Remove against the collections of the Group it stored: ours."""
    name = mbin_received.snapshot_name(snapshot)
    mbin_received.seed_content(mbin_world, snapshot)
    mbin_received.prepare(mbin_world, name, mbin_world['ours'])
    mbin_received.deliver(snapshot)
    ours = mbin_world['ours'].public_url()
    group = mbin_sent.our_group(app, mbin_world['ours'])
    collections = {group['featured']: 'featured', group['attributedTo']: 'moderators'}
    kinds = {ours: 'Group', **{user.ap_profile_id: 'Person' for user in mbin_world['users'].values()}}
    for body in relayed(sent, 'mbin'):
        problems = mbin_inbox(body, lambda url, path: kinds.get(url), collections.get)
        reason = MBIN_NOT_TAKEN.get(_key(body))
        assert (problems and all(reason in p for p in problems)) if reason else problems == [], (name, problems, body)


def test_a_moderators_action_a_relay_forwarded_is_not_relayed_again(monkeypatch):
    """Relayed content is never broadcast again, and that goes for a moderator's action too."""
    announced = []
    monkeypatch.setattr(routes, 'announce_activity_to_followers', lambda *args: announced.append(args))
    token = current_relay_id.set(7)
    try:
        routes.relay_moderation('community', 'mod', {'type': 'Lock'}, announced=False)
    finally:
        current_relay_id.reset(token)
    assert announced == []
    routes.relay_moderation('community', 'mod', {'type': 'Lock'}, announced=True)
    assert announced == []
    routes.relay_moderation('community', 'mod', {'type': 'Lock'}, announced=False)
    assert announced == [('community', 'mod', {'type': 'Lock'})]
