"""`block_another_user`, `unblock_another_user` and `bot_challenge_user` in app/shared/user.py, each through its web arm
(SRC_WEB) and its API arm (SRC_API).

A block is refused when `holds_given_grant` is true for the target: somebody an admin gave the built-in Admin role or a
role with at least one permission, or user id 1. So the helpers use up id 1 first.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app import db
from app.constants import NOTIF_USER, SRC_API, SRC_WEB
from app.models import (BotChallenge, ChatMessage, Conversation,
                         NotificationSubscription, Role, RoleGrant, UserBlock, role_grant)
from app.shared.user import block_another_user, bot_challenge_user, unblock_another_user
from tests.factories import staff_role, admin_role, bearer, grant_role, make_instance, make_user, web_ctx


def _seed_blockers():
    """A blocker and a target, both local. Id 1 goes to a third user, because `User.is_admin()` is true for id 1
    whatever its roles.
    """
    instance = make_instance('remote.example')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    blocker = make_user(instance, 'blocker', local=True)
    target = make_user(instance, 'target', local=True)
    db.session.commit()
    return SimpleNamespace(blocker=blocker, target=target)


def _give_role(user, name):
    """Grant `user` the built-in Admin role ('Admin'), the seeded Staff role, or a role of this name holding nothing."""
    grant_role(user, admin_role() if name == 'Admin' else staff_role() if name == 'Staff' else
               Role.query.filter_by(name=name).first() or _new_role(name))


def _new_role(name):
    role = Role(name=name)
    db.session.add(role)
    db.session.commit()
    return role


def test_block_another_user_api_creates_the_block_and_returns_the_blocker(app, db_session):
    s = _seed_blockers()

    returned = block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(UserBlock).filter_by(
        blocker_id=s.blocker.id, blocked_id=s.target.id).count() == 1


def test_block_another_user_web_creates_the_block_and_returns_none(app, db_session):
    """The row is asserted as well as the None: a function that did nothing would also return None."""
    s = _seed_blockers()

    with web_ctx(app, s.blocker):
        returned = block_another_user(s.target.id, SRC_WEB)

    assert returned is None
    assert db.session.query(UserBlock).filter_by(
        blocker_id=s.blocker.id, blocked_id=s.target.id).count() == 1


def test_block_another_user_deletes_the_targets_subscription_to_the_blocker(app, db_session):
    """Only the target's subscription to the blocker goes. Subscriptions in both directions are seeded, so swapped ids
    in the DELETE would fail.
    """
    s = _seed_blockers()
    db.session.add(NotificationSubscription(
        name='target follows blocker', user_id=s.target.id,
        entity_id=s.blocker.id, type=NOTIF_USER))
    db.session.add(NotificationSubscription(
        name='blocker follows target', user_id=s.blocker.id,
        entity_id=s.target.id, type=NOTIF_USER))
    db.session.commit()

    block_another_user(s.target.id, SRC_API, bearer(s.blocker))
    db.session.expire_all()

    survivors = {(n.user_id, n.entity_id)
                 for n in db.session.query(NotificationSubscription).all()}
    assert survivors == {(s.blocker.id, s.target.id)}


def test_block_another_user_is_idempotent(app, db_session):
    s = _seed_blockers()
    block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    returned = block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(UserBlock).filter_by(
        blocker_id=s.blocker.id, blocked_id=s.target.id).count() == 1


def test_block_another_user_api_refuses_self(app, db_session):
    s = _seed_blockers()

    with pytest.raises(Exception, match='cannot_block_self'):
        block_another_user(s.blocker.id, SRC_API, bearer(s.blocker))

    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_web_refuses_self_without_raising(app, db_session):
    """The web arm flashes where the API arm raises."""
    s = _seed_blockers()

    with web_ctx(app, s.blocker):
        from flask import session
        returned = block_another_user(s.blocker.id, SRC_WEB)
        flashed = [message for _category, message in session.get('_flashes', [])]

    assert returned is None
    assert flashed == ['You cannot block yourself.']
    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_api_refuses_an_admin(app, db_session):
    s = _seed_blockers()
    _give_role(s.target, 'Admin')

    with pytest.raises(Exception, match='cannot_block_admin_or_staff'):
        block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_api_refuses_staff(app, db_session):
    s = _seed_blockers()
    _give_role(s.target, 'Staff')

    with pytest.raises(Exception, match='cannot_block_admin_or_staff'):
        block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_allows_a_target_holding_an_unprivileged_role(app, db_session):
    """The positive control: without it, refusing every user who holds any role would pass the tests above."""
    s = _seed_blockers()
    _give_role(s.target, 'Moderator')

    returned = block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(UserBlock).count() == 1


def test_a_paying_member_whose_tier_carries_a_role_can_be_blocked_unless_an_admin_gave_them_one(app, db_session):
    s = _seed_blockers()
    db.session.add(RoleGrant(user_id=s.target.id, role_id=staff_role().id, via_tier=True))
    db.session.commit()
    assert block_another_user(s.target.id, SRC_API, bearer(s.blocker)) == s.blocker.id
    assert db.session.query(UserBlock).count() == 1

    unblock_another_user(s.target.id, SRC_API, bearer(s.blocker))
    _give_role(s.target, 'Admin')
    with pytest.raises(Exception, match='cannot_block_admin_or_staff'):
        block_another_user(s.target.id, SRC_API, bearer(s.blocker))
    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_refuses_an_admin_who_also_holds_another_role(app, db_session):
    """Every role counts, not only the first row read. The unprivileged role is granted first so that a check of one row
    would see it.
    """
    s = _seed_blockers()
    _give_role(s.target, 'Moderator')
    _give_role(s.target, 'Admin')

    with pytest.raises(Exception, match='cannot_block_admin_or_staff'):
        block_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert db.session.query(UserBlock).count() == 0


def test_block_another_user_web_refuses_an_admin_without_raising(app, db_session):
    s = _seed_blockers()
    _give_role(s.target, 'Admin')

    with web_ctx(app, s.blocker):
        from flask import session
        returned = block_another_user(s.target.id, SRC_WEB)
        flashed = [message for _category, message in session.get('_flashes', [])]

    assert returned is None
    assert flashed == ['You cannot block admin or staff.']
    assert db.session.query(UserBlock).count() == 0


def test_unblock_another_user_api_removes_the_block(app, db_session):
    s = _seed_blockers()
    db.session.add(UserBlock(blocker_id=s.blocker.id, blocked_id=s.target.id))
    db.session.commit()

    returned = unblock_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(UserBlock).count() == 0


def test_unblock_another_user_web_removes_the_block_and_returns_none(app, db_session):
    s = _seed_blockers()
    db.session.add(UserBlock(blocker_id=s.blocker.id, blocked_id=s.target.id))
    db.session.commit()

    with web_ctx(app, s.blocker):
        returned = unblock_another_user(s.target.id, SRC_WEB)

    assert returned is None
    assert db.session.query(UserBlock).count() == 0


def test_unblock_another_user_leaves_someone_elses_block_alone(app, db_session):
    """A second user's block of the same target shows that the delete is limited to the caller's own."""
    s = _seed_blockers()
    bystander = make_user(make_instance('other.example'), 'bystander', local=True)
    db.session.add(UserBlock(blocker_id=s.blocker.id, blocked_id=s.target.id))
    db.session.add(UserBlock(blocker_id=bystander.id, blocked_id=s.target.id))
    db.session.commit()

    unblock_another_user(s.target.id, SRC_API, bearer(s.blocker))
    db.session.expire_all()

    remaining = {(b.blocker_id, b.blocked_id)
                 for b in db.session.query(UserBlock).all()}
    assert remaining == {(bystander.id, s.target.id)}


def test_unblock_another_user_is_idempotent(app, db_session):
    s = _seed_blockers()

    returned = unblock_another_user(s.target.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(UserBlock).count() == 0


def test_unblock_another_user_api_refuses_self(app, db_session):
    s = _seed_blockers()

    with pytest.raises(Exception, match='cannot_unblock_self'):
        unblock_another_user(s.blocker.id, SRC_API, bearer(s.blocker))


def test_unblock_another_user_web_refuses_self_without_raising(app, db_session):
    s = _seed_blockers()

    with web_ctx(app, s.blocker):
        from flask import session
        returned = unblock_another_user(s.blocker.id, SRC_WEB)
        flashed = [message for _category, message in session.get('_flashes', [])]

    assert returned is None
    assert flashed == ['You cannot unblock yourself.']


def test_bot_challenge_user_web_sends_a_message_and_records_the_challenge(app, db_session):
    """The uuid must be in the message body, because it is the link the recipient has to visit."""
    s = _seed_blockers()

    with web_ctx(app, s.blocker):
        bot_challenge_user(s.target.id, SRC_WEB)

    challenge = db.session.query(BotChallenge).filter_by(user_id=s.target.id).one()
    assert challenge.sent_by == s.blocker.id
    assert len(challenge.uuid) == 49

    message = db.session.query(ChatMessage).one()
    assert f'/botchallenge/{challenge.uuid}' in message.body


def test_bot_challenge_user_puts_the_recipient_in_the_conversation(app, db_session):
    s = _seed_blockers()

    with web_ctx(app, s.blocker):
        bot_challenge_user(s.target.id, SRC_WEB)

    conversation = db.session.query(Conversation).one()
    assert {m.id for m in conversation.members} == {s.blocker.id, s.target.id}
    assert conversation.user_id == s.blocker.id


def test_bot_challenge_user_reuses_the_uuid_of_an_unanswered_challenge(app, db_session):
    """An unanswered challenge has `is_a_bot` NULL. The stored uuid is a recognisable constant, so reusing it cannot be
    confused with making a new one.
    """
    s = _seed_blockers()
    db.session.add(BotChallenge(user_id=s.target.id, sent_by=s.blocker.id,
                                uuid='reused-uuid-from-the-first-challenge-0000000000000'[:49]))
    db.session.commit()

    with web_ctx(app, s.blocker):
        bot_challenge_user(s.target.id, SRC_WEB)

    assert db.session.query(BotChallenge).filter_by(user_id=s.target.id).count() == 1
    message = db.session.query(ChatMessage).one()
    stored = db.session.query(BotChallenge).filter_by(user_id=s.target.id).one().uuid
    assert f'/botchallenge/{stored}' in message.body


def test_bot_challenge_user_refuses_someone_who_already_answered(app, db_session):
    """Only an explicit False refuses. The test above leaves `is_a_bot` NULL and goes through, so a plain falsiness
    check would fail one of the two.
    """
    s = _seed_blockers()
    db.session.add(BotChallenge(user_id=s.target.id, sent_by=s.blocker.id,
                                uuid='x' * 49, is_a_bot=False))
    db.session.commit()

    with web_ctx(app, s.blocker):
        with pytest.raises(Exception, match='already responded to the challenge'):
            bot_challenge_user(s.target.id, SRC_WEB)

    assert db.session.query(ChatMessage).count() == 0
    assert db.session.query(Conversation).count() == 0


def test_bot_challenge_user_continues_for_a_confirmed_bot(app, db_session):
    """`is_a_bot` True does not refuse, so the check cannot be `is not None`."""
    s = _seed_blockers()
    db.session.add(BotChallenge(user_id=s.target.id, sent_by=s.blocker.id,
                                uuid='y' * 49, is_a_bot=True))
    db.session.commit()

    with web_ctx(app, s.blocker):
        bot_challenge_user(s.target.id, SRC_WEB)

    assert db.session.query(ChatMessage).count() == 1


def test_bot_challenge_user_src_api_uses_the_authorised_caller(app, db_session):
    """There is no request user here, so using `current_user` anywhere in the API arm would crash."""
    s = _seed_blockers()

    bot_challenge_user(s.target.id, SRC_API, bearer(s.blocker))

    message = db.session.query(ChatMessage).one()
    assert message.sender_id == s.blocker.id
    assert {m.id for m in message.conversation.members} == {s.blocker.id, s.target.id}
    assert db.session.query(BotChallenge).filter_by(user_id=s.target.id, sent_by=s.blocker.id).count() == 1
