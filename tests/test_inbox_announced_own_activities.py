"""What an Announce may not carry. Its inner actor is only the announcing community's word, so an activity that speaks
for a person or a site (a follow, a boost, a personal block, a site ban) is refused, and one about content (a report, a
move) is taken from that content's own community alone. Each test has a control that the same activity works when it
comes from where it should.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.dedupe import remember_undoable
from app.models import (ActivityPubLog, CommunityBan, CommunityMember, InstanceRole, ModLog, Post, Report, UserBlock,
                        UserFollower, utcnow)
from app.utils import add_to_modlog, set_setting
from tests.factories import (inbox_activity, make_community, make_community_member, make_instance, make_post,
                             make_site, make_user)
from tests.test_inbox_dispatch_preamble import dispatch

REFUSED = 'Announced activity refused: only its own actor may send it'
ELSEWHERE = 'Announced by a different community'


@pytest.fixture
def world(app, db_session, monkeypatch):
    """A community on evil.example, whose server announces, and an admin, a victim and a community on peer.example."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    peer = make_instance('peer.example')
    make_user(peer, 'community_owner')
    evil = make_instance('evil.example')
    admin, victim = make_user(peer, 'admin'), make_user(peer, 'victim')
    db.session.add(InstanceRole(instance_id=peer.id, user_id=admin.id, role='admin'))
    home, announcer = make_community('home', host='peer.example'), make_community('evil', host='evil.example')
    announcer.instance_id = evil.id
    target = make_community('target', host='peer.example')
    make_community_member(admin, home, is_moderator=True)
    post = make_post(home, victim, ap_id='https://peer.example/objects/1')
    for actor in (admin, victim, home, announcer, target):
        actor.ap_fetched_at = utcnow()
    db.session.commit()
    return SimpleNamespace(admin=admin, victim=victim, home=home, announcer=announcer, target=target, post=post,
                           post_id=post.id, target_id=target.id)


def _announced(announcer, inner):
    dispatch(inbox_activity(announcer, activity_type='Announce', object=inner))


def _undo(actor, inner):
    return inbox_activity(actor, activity_type='Undo', object=inner)


def _last():
    log = ActivityPubLog.query.order_by(ActivityPubLog.id.desc()).first()
    return log.result, log.exception_message


@pytest.mark.parametrize('direct', [False, True], ids=['announced', 'sent by the admin'])
def test_a_site_ban_is_taken_only_from_the_admin(world, direct):
    ban = inbox_activity(world.admin, activity_type='Block', object=world.victim.ap_profile_id,
                         target='https://peer.example/')

    dispatch(ban) if direct else _announced(world.announcer, ban)

    db.session.expire_all()
    assert world.victim.banned is direct
    if not direct:
        assert _last() == ('failure', REFUSED)


@pytest.mark.parametrize('direct', [False, True], ids=['announced', 'sent by the admin'])
def test_a_site_ban_is_lifted_only_by_the_admin(world, direct):
    world.victim.banned = True
    db.session.commit()
    undo = _undo(world.admin, inbox_activity(world.admin, activity_type='Block', object=world.victim.ap_profile_id,
                                             target='https://peer.example/'))

    dispatch(undo) if direct else _announced(world.announcer, undo)

    db.session.expire_all()
    assert world.victim.banned is not direct


@pytest.mark.parametrize('direct', [False, True], ids=['announced', 'sent by the person'])
@pytest.mark.parametrize('lifts', [False, True], ids=['block', 'unblock'])
def test_a_personal_block_is_taken_only_from_the_person(world, direct, lifts):
    activity = inbox_activity(world.admin, activity_type='Block', object=world.victim.ap_profile_id)
    if lifts:
        db.session.add(UserBlock(blocker_id=world.admin.id, blocked_id=world.victim.id))
        db.session.commit()
        activity = _undo(world.admin, activity)

    dispatch(activity) if direct else _announced(world.announcer, activity)

    assert UserBlock.query.count() == (lifts != direct)
    if not direct:
        assert _last() == ('failure', REFUSED)


def test_a_community_still_announces_its_own_bans(world):
    ban = inbox_activity(world.admin, activity_type='Block', object=world.victim.ap_profile_id,
                         target=world.home.ap_profile_id)

    _announced(world.home, ban)
    assert CommunityBan.query.filter_by(community_id=world.home.id, user_id=world.victim.id).count() == 1

    _announced(world.home, _undo(world.admin, ban))
    assert CommunityBan.query.count() == 0


@pytest.mark.parametrize('direct', [False, True], ids=['announced', 'sent by the follower'])
def test_an_unfollow_is_taken_only_from_the_follower(world, direct):
    make_community_member(world.victim, world.home)
    db.session.commit()
    undo = _undo(world.victim, inbox_activity(world.victim, activity_type='Follow', object=world.home.ap_profile_id))

    dispatch(undo) if direct else _announced(world.announcer, undo)

    assert CommunityMember.query.filter_by(user_id=world.victim.id).count() == (0 if direct else 1)


def test_an_undo_that_names_a_follow_by_its_id_leaves_it_to_the_follower(world):
    """Looking the id up uses its record up, so a forged Undo must not, or the follower's own would find nothing."""
    make_community_member(world.victim, world.home)
    db.session.commit()
    follow = inbox_activity(world.victim, activity_type='Follow', object=world.home.ap_profile_id)
    remember_undoable(follow)
    undo = _undo(world.victim, follow['id'])

    _announced(world.announcer, dict(undo))   # a copy: the dispatcher writes what it looked up into the Undo
    assert _last() == ('failure', REFUSED)
    assert CommunityMember.query.filter_by(user_id=world.victim.id).count() == 1

    dispatch(undo)
    assert CommunityMember.query.filter_by(user_id=world.victim.id).count() == 0


@pytest.mark.parametrize('kind', ['Follow', 'Accept', 'Reject', 'QuoteRequest', 'Announce'])
def test_what_a_person_says_for_themselves_is_refused(world, kind):
    inner = inbox_activity(world.admin, activity_type=kind, object=world.victim.ap_profile_id)

    _announced(world.announcer, inner)

    assert _last() == ('failure', REFUSED)
    assert UserFollower.query.count() == 0


@pytest.mark.parametrize('direct', [False, True], ids=['announced', 'sent by the booster'])
def test_a_boost_is_taken_back_only_by_the_booster(world, monkeypatch, direct):
    undone = []
    monkeypatch.setattr(activitypub_routes, 'undo_boost', lambda uri, user: undone.append(user.id))
    undo = _undo(world.admin, inbox_activity(world.admin, activity_type='Announce', object=world.post.ap_id))

    dispatch(undo) if direct else _announced(world.announcer, undo)

    assert len(undone) == direct


@pytest.mark.parametrize('own', [False, True], ids=['another community', 'its own community'])
def test_an_announced_move_is_taken_only_from_the_posts_community(world, own):
    move = inbox_activity(world.victim, activity_type='Move', object=world.post.ap_id,
                          origin=world.home.ap_profile_id, target=world.target.ap_profile_id)

    _announced(world.home if own else world.announcer, move)

    db.session.expire_all()
    assert (db.session.get(Post, world.post_id).community_id == world.target_id) is own
    if not own:
        assert _last() == ('failure', ELSEWHERE)


@pytest.mark.parametrize('own', [False, True], ids=['another community', 'its own community'])
def test_an_announced_report_is_taken_only_from_the_contents_community(world, own):
    flag = inbox_activity(world.admin, activity_type='Flag', object=world.post.ap_id, summary='spam')

    _announced(world.home if own else world.announcer, flag)

    assert Report.query.count() == own
    if not own:
        assert _last() == ('failure', ELSEWHERE)


@pytest.mark.parametrize('announcer', [None, 'home', 'announcer'], ids=['the reporter', 'its community', 'another'])
def test_a_report_is_withdrawn_only_by_the_reporter(world, announcer):
    """Not even the content's own community may withdraw it for them."""
    flag = inbox_activity(world.admin, activity_type='Flag', object=world.post.ap_id, summary='spam')
    dispatch(flag)
    undo = _undo(world.admin, flag)

    dispatch(undo) if announcer is None else _announced(getattr(world, announcer), undo)

    assert Report.query.count() == (0 if announcer is None else 1)
    if announcer:
        assert _last() == ('failure', REFUSED)


def test_an_announced_report_of_a_person_is_refused(world):
    _announced(world.home, inbox_activity(world.admin, activity_type='Flag', object=world.victim.ap_profile_id))

    assert Report.query.count() == 0
    assert _last() == ('failure', ELSEWHERE)


@pytest.mark.parametrize('private', [True, False])
def test_a_deleted_private_communitys_log_entries_stay_with_the_staff(world, private):
    """The entry outlives the community, so nothing is left to say who may read it."""
    set_setting('public_modlog', True)
    world.home.private = private
    db.session.commit()
    add_to_modlog('delete_post', actor=world.admin, target_user=world.victim, community=world.home, link_text='title')

    world.home.delete_dependencies()

    entry = ModLog.query.one()
    assert (entry.community_id, entry.public) == (None, not private)
