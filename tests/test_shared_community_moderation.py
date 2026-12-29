"""Deleting and restoring a community, and adding and removing its moderators (app/shared/community.py). The
`delete_community` and `restore_community` here are not the federation tasks of the same names in
app/shared/tasks/deletes.py.

Tests that get past the guards replace `task_selector` as bound in app.shared.community and assert its call. Left in
place it would run the real task, because the test config runs celery eagerly.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import NoResultFound
from werkzeug.exceptions import NotFound

from app import db
from app.constants import NOTIF_NEW_MOD, SRC_API, SRC_WEB
from app.models import CommunityMember, Conversation, ModLog, Notification, Role, role_grant
from app.shared.community import (add_mod_to_community, delete_community, remove_mod_from_community,
                                  restore_community)
from tests.factories import (bearer, make_community, make_community_member, make_conversation,
                             make_instance, make_user, web_ctx)


def grant_role(user, name):
    """Give `user` a new role called `name`. Without `built_in` it is an ordinary role and carries no admin rights."""
    role = Role(name=name)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()


def _make_site_admin(user):
    """Make `user` a site admin through the built-in Admin role."""
    from app.models import Role, role_grant
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def _burn_a_seed():
    """Use up user id 1, which `User.is_admin()` treats as an admin whatever its roles."""
    inst = make_instance('burn.test')
    burn = make_user(inst, 'burn')
    assert burn.id == 1, f'expected the burn user at id 1, got {burn.id}'
    return inst


def _seed():
    """An instance, a non-admin user, and a local community.

    `make_community` hardcodes instance_id=1 and user_id=1, and `_burn_a_seed` supplies both rows. A bystander
    community takes community id 1, so a hardcoded 1 in the code under test cannot pass for the right id.
    """
    _burn_a_seed()
    instance = make_instance('test.piefed.local')
    user = make_user(instance, 'alice', local=True)
    make_community('bystander', host='bystander.example')
    community = make_community()
    return SimpleNamespace(instance=instance, user=user, community=community)



def test_delete_community_api_owner_alone_deletes_and_returns_user_id(app, db_session, monkeypatch):
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = delete_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert s.community.banned is True
    assert calls == [('delete_community', {'user_id': s.user.id, 'community_id': s.community.id})]


def test_delete_community_web_moderator_alone_is_refused(app, db_session, monkeypatch):
    """Deleting is for the owner and instance admins only, as on the web route `community_delete`."""
    s = _seed()
    make_community_member(s.user, s.community, is_moderator=True)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            delete_community(s.community.id, SRC_WEB)

    assert s.community.banned is False
    assert calls == []


def test_delete_community_staff_alone_is_refused(app, db_session):
    """A role named Staff does not make someone an instance admin."""
    s = _seed()
    grant_role(s.user, 'Staff')

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            delete_community(s.community.id, SRC_WEB)

    assert s.community.banned is False


def test_delete_community_admin_alone_without_membership_deletes(app, db_session, monkeypatch):
    s = _seed()
    _make_site_admin(s.user)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = delete_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert s.community.banned is True
    assert calls == [('delete_community', {'user_id': s.user.id, 'community_id': s.community.id})]


def test_delete_community_permission_refusal_raises_and_leaves_community_untouched(
        app, db_session):
    s = _seed()

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            delete_community(s.community.id, SRC_WEB)

    assert s.community.banned is False


def test_delete_community_non_local_refusal_raises_and_leaves_community_untouched(
        app, db_session):
    """The caller owns the community, so only the locality check can refuse. `make_community` never sets `ap_id`, and a
    community without one counts as local whatever its host, so the test sets it.
    """
    s = _seed()
    remote_community = make_community('faraway', host='remote.example')
    remote_community.ap_id = 'https://remote.example/c/faraway'
    db.session.commit()
    member = make_community_member(s.user, remote_community, is_moderator=False)
    member.is_owner = True
    db.session.commit()

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='Only local communities can be deleted'):
            delete_community(remote_community.id, SRC_WEB)

    assert remote_community.banned is False


def test_delete_community_missing_id_is_a_404(app, db_session):
    s = _seed()

    with web_ctx(app, s.user):
        with pytest.raises(NotFound):
            delete_community(999999, SRC_WEB)



def test_restore_community_api_owner_alone_restores_and_returns_user_id(app, db_session, monkeypatch):
    s = _seed()
    s.community.banned = True
    db.session.commit()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = restore_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert s.community.banned is False
    assert calls == [('restore_community', {'user_id': s.user.id, 'community_id': s.community.id})]


def test_restore_community_web_moderator_alone_is_refused(app, db_session, monkeypatch):
    """Restoring follows the same rule as deleting."""
    s = _seed()
    s.community.banned = True
    db.session.commit()
    make_community_member(s.user, s.community, is_moderator=True)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            restore_community(s.community.id, SRC_WEB)

    assert s.community.banned is True
    assert calls == []


def test_restore_community_admin_alone_without_membership_restores(app, db_session, monkeypatch):
    s = _seed()
    s.community.banned = True
    db.session.commit()
    _make_site_admin(s.user)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = restore_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert s.community.banned is False
    assert calls == [('restore_community', {'user_id': s.user.id, 'community_id': s.community.id})]


def test_restore_community_permission_refusal_raises_and_leaves_community_untouched(
        app, db_session):
    s = _seed()
    s.community.banned = True
    db.session.commit()

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            restore_community(s.community.id, SRC_WEB)

    assert s.community.banned is True


def test_restore_community_non_local_refusal_raises_and_leaves_community_untouched(
        app, db_session):
    s = _seed()
    remote_community = make_community('faraway', host='remote.example')
    remote_community.ap_id = 'https://remote.example/c/faraway'
    remote_community.banned = True
    db.session.commit()
    member = make_community_member(s.user, remote_community, is_moderator=False)
    member.is_owner = True
    db.session.commit()

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='Only local communities can be restored'):
            restore_community(remote_community.id, SRC_WEB)

    assert remote_community.banned is True


def test_restore_community_missing_id_is_a_404(app, db_session):
    s = _seed()

    with web_ctx(app, s.user):
        with pytest.raises(NotFound):
            restore_community(999999, SRC_WEB)



def test_add_mod_to_community_owner_may_add(app, db_session, monkeypatch):
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    new_row = db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).one()
    assert new_row.is_moderator is True
    modlog_row = db.session.query(ModLog).filter_by(action='add_mod').one()
    assert modlog_row.user_id == s.user.id
    assert modlog_row.target_user_id == target.id
    assert modlog_row.community_id == s.community.id
    assert calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                  'community_id': s.community.id})]


def test_add_mod_to_community_admin_who_is_not_owner_may_add(app, db_session, monkeypatch):
    from flask import get_flashed_messages

    s = _seed()
    _make_site_admin(s.user)
    target = make_user(s.instance, 'bob', local=True)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        returned = add_mod_to_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert returned is None
    assert flashed == ['Moderator added']
    new_row = db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).one()
    assert new_row.is_moderator is True
    assert calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                  'community_id': s.community.id})]


def test_add_mod_to_community_plain_member_is_refused(app, db_session):
    """The error is `no_permission` here but `incorrect_login` in remove_mod_from_community."""
    s = _seed()
    make_community_member(s.user, s.community, is_moderator=False)
    target = make_user(s.instance, 'bob', local=True)

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='no_permission'):
            add_mod_to_community(s.community.id, target.id, SRC_WEB)

    assert db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).count() == 0
    assert db.session.query(ModLog).filter_by(action='add_mod').count() == 0


def test_add_mod_to_community_existing_member_is_promoted_without_new_row(
        app, db_session, monkeypatch):
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    make_community_member(target, s.community, is_moderator=False)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    rows = db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).all()
    assert len(rows) == 1
    assert rows[0].is_moderator is True
    assert calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                  'community_id': s.community.id})]


def test_add_mod_to_community_no_existing_member_creates_new_row(app, db_session, monkeypatch):
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    assert db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).count() == 0
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    rows = db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).all()
    assert len(rows) == 1
    assert rows[0].is_moderator is True
    assert calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                  'community_id': s.community.id})]


def test_add_mod_to_community_banned_user_cannot_be_added(app, db_session):
    """Removing has no such check: a banned moderator can still be demoted."""
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    target.banned = True
    db.session.commit()

    with web_ctx(app, s.user):
        with pytest.raises(NoResultFound):
            add_mod_to_community(s.community.id, target.id, SRC_WEB)



def test_add_mod_to_community_local_moderator_gets_notification_and_unread_count(
        app, db_session, monkeypatch):
    """The unread counter is a separate write from the notification row, so both are asserted."""
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    assert target.unread_notifications == 0
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    notif = db.session.query(Notification).filter_by(
        user_id=target.id, author_id=s.user.id).one()
    assert notif.notif_type == NOTIF_NEW_MOD
    assert notif.subtype == 'new_moderator'
    assert notif.url == f'/community/{s.community.id}'      # by id, so it reaches this community on any domain
    assert notif.targets == {'gen': '0', 'community_id': s.community.id}
    assert target.unread_notifications == 1
    assert calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                  'community_id': s.community.id})]


def test_add_mod_to_community_remote_moderator_creates_a_conversation(
        app, db_session, monkeypatch):
    """`send_message` is patched on app.chat.util because app.shared.community looks it up on that module at call time.
    """
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    remote_instance = make_instance('remote.example')
    target = make_user(remote_instance, 'bob', local=False)
    assert db.session.query(Conversation).count() == 0
    task_calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: task_calls.append((task_key, kw)))
    send_calls = []
    monkeypatch.setattr(
        'app.chat.util.send_message',
        lambda message, conversation_id, user=None: send_calls.append(
            (message, conversation_id, user)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(Conversation).count() == 1
    conversation = db.session.query(Conversation).one()
    assert {u.id for u in conversation.members} == {s.user.id, target.id}
    assert len(send_calls) == 1
    message, conversation_id, user_arg = send_calls[0]
    assert s.community.name in message
    assert conversation_id == conversation.id
    assert user_arg.id == s.user.id
    assert task_calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                       'community_id': s.community.id})]


def test_add_mod_to_community_remote_moderator_reuses_an_existing_conversation(
        app, db_session, monkeypatch):
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    remote_instance = make_instance('remote.example')
    target = make_user(remote_instance, 'bob', local=False)
    existing = make_conversation(s.user, target)
    assert db.session.query(Conversation).count() == 1
    task_calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: task_calls.append((task_key, kw)))
    send_calls = []
    monkeypatch.setattr(
        'app.chat.util.send_message',
        lambda message, conversation_id, user=None: send_calls.append(
            (message, conversation_id, user)))

    returned = add_mod_to_community(s.community.id, target.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(Conversation).count() == 1
    assert len(send_calls) == 1
    message, conversation_id, user_arg = send_calls[0]
    assert s.community.name in message
    assert conversation_id == existing.id
    assert user_arg.id == s.user.id
    assert task_calls == [('add_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                       'community_id': s.community.id})]



def _co_owners():
    """`s.user` and `bob` both own the community; `bob` moderates it too."""
    s = _seed()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    target_member = make_community_member(target, s.community, is_moderator=True)
    target_member.is_owner = True
    db.session.commit()
    return s, owner, target, target_member


def test_remove_mod_from_community_api_an_owner_may_not_remove_a_co_owner(app, db_session, monkeypatch):
    """The Owner, 2026-12-29: co-owners may not remove each other. Nothing changes, logs or federates."""
    s, _owner, target, target_member = _co_owners()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    with pytest.raises(Exception, match='^Only a site admin, or the owner themselves, can remove an owner of this '
                                        'community.$'):
        remove_mod_from_community(s.community.id, target.id, SRC_API, bearer(s.user))

    db.session.expire_all()
    assert (target_member.is_moderator, target_member.is_owner) == (True, True)
    assert db.session.query(ModLog).filter_by(action='remove_mod').count() == 0
    assert calls == []


def test_remove_mod_from_community_web_an_owner_may_not_remove_a_co_owner(app, db_session, monkeypatch):
    from flask import get_flashed_messages

    s, _owner, target, target_member = _co_owners()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        returned = remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert returned is None
    assert flashed == [('error', 'Only a site admin, or the owner themselves, can remove an owner of this community.')]
    db.session.expire_all()
    assert (target_member.is_moderator, target_member.is_owner) == (True, True)
    assert calls == []


def test_remove_mod_from_community_api_an_owner_steps_down_from_both_roles(app, db_session, monkeypatch):
    """Removing oneself as a moderator ends one's ownership too, as before: the Remove owner button
    (remove_owner) is the way to stop owning but keep moderating."""
    s, _owner, target, target_member = _co_owners()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    returned = remove_mod_from_community(s.community.id, target.id, SRC_API, bearer(target))

    assert returned == target.id
    assert (target_member.is_moderator, target_member.is_owner) == (False, False)
    modlog_row = db.session.query(ModLog).filter_by(action='remove_mod').one()
    assert (modlog_row.user_id, modlog_row.target_user_id) == (target.id, target.id)
    assert calls == [('remove_mod', {'user_id': target.id, 'mod_id': target.id, 'community_id': s.community.id})]


def test_remove_mod_from_community_web_a_site_admin_removes_an_owner_when_two_owners_remain(
        app, db_session, monkeypatch):
    """The last-owner rule counts owners: with a second one left, a site admin may remove an owner."""
    from flask import get_flashed_messages

    s, _owner, target, target_member = _co_owners()
    admin = make_user(s.instance, 'carol', local=True)
    _make_site_admin(admin)
    assert s.community.num_owners() == 2
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, admin):
        returned = remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert returned is None
    assert flashed == ['Moderator removed']
    assert (target_member.is_moderator, target_member.is_owner) == (False, False)
    assert s.community.num_owners() == 1
    assert calls == [('remove_mod', {'user_id': admin.id, 'mod_id': target.id, 'community_id': s.community.id})]


def test_remove_mod_from_community_admin_who_is_not_owner_may_remove_and_flashes(
        app, db_session, monkeypatch):
    from flask import get_flashed_messages

    s = _seed()
    _make_site_admin(s.user)
    target = make_user(s.instance, 'bob', local=True)
    target_member = make_community_member(target, s.community, is_moderator=True)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        returned = remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert returned is None
    assert flashed == ['Moderator removed']
    assert target_member.is_moderator is False
    assert target_member.is_owner is False
    modlog_row = db.session.query(ModLog).filter_by(action='remove_mod').one()
    assert modlog_row.target_user_id == target.id
    assert calls == [('remove_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                     'community_id': s.community.id})]


def test_remove_mod_from_community_neither_owner_nor_admin_is_refused(app, db_session):
    s = _seed()
    make_community_member(s.user, s.community, is_moderator=False)
    target = make_user(s.instance, 'bob', local=True)
    target_member = make_community_member(target, s.community, is_moderator=True)

    with web_ctx(app, s.user):
        with pytest.raises(Exception, match='incorrect_login'):
            remove_mod_from_community(s.community.id, target.id, SRC_WEB)

    assert target_member.is_moderator is True
    assert db.session.query(ModLog).filter_by(action='remove_mod').count() == 0


def test_remove_mod_from_community_non_member_web_is_refused_and_writes_no_modlog_entry(
        app, db_session, monkeypatch):
    """The moderation log must not record a removal that never happened, so the ModLog count matters more than the
    message. The category is asserted because the last-owner refusal uses 'error' instead.
    """
    s = _seed()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    stranger = make_user(s.instance, 'stranger', local=True)
    assert db.session.query(CommunityMember).filter_by(
        user_id=stranger.id, community_id=s.community.id).count() == 0
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    from flask import get_flashed_messages

    with web_ctx(app, s.user):
        remove_mod_from_community(s.community.id, stranger.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert flashed == [('warning', 'That user is not a moderator of this community.')]
    assert db.session.query(ModLog).filter_by(
        action='remove_mod', target_user_id=stranger.id).count() == 0
    assert db.session.query(CommunityMember).filter_by(
        user_id=stranger.id, community_id=s.community.id).count() == 0
    assert calls == []


def test_remove_mod_from_community_non_member_api_raises_and_writes_no_modlog_entry(
        app, db_session, monkeypatch):
    s = _seed()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    stranger = make_user(s.instance, 'stranger', local=True)
    assert db.session.query(CommunityMember).filter_by(
        user_id=stranger.id, community_id=s.community.id).count() == 0
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with pytest.raises(Exception, match='not a moderator'):
        remove_mod_from_community(s.community.id, stranger.id, SRC_API, bearer(s.user))

    assert db.session.query(ModLog).filter_by(
        action='remove_mod', target_user_id=stranger.id).count() == 0
    assert db.session.query(CommunityMember).filter_by(
        user_id=stranger.id, community_id=s.community.id).count() == 0
    assert calls == []


def test_remove_mod_from_community_plain_member_target_is_refused_and_writes_no_modlog_entry(
        app, db_session, monkeypatch):
    """Every subscriber has a CommunityMember row, so having one is not enough: only a moderator or an owner can be
    removed from the role.
    """
    from flask import get_flashed_messages

    s = _seed()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    make_community_member(target, s.community, is_moderator=False)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert flashed == [('warning', 'That user is not a moderator of this community.')]
    assert db.session.query(ModLog).filter_by(
        action='remove_mod', target_user_id=target.id).count() == 0
    assert db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).one().is_moderator is False
    assert calls == []


def test_remove_mod_from_community_bystander_community_member_is_refused(
        app, db_session, monkeypatch):
    """The target owns and moderates another community. A lookup without the community id would find that row and strip
    it.
    """
    s = _seed()
    from app.models import Community
    bystander = db.session.query(Community).filter_by(name='bystander').one()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    bystander_member = make_community_member(target, bystander, is_moderator=True)
    bystander_member.is_owner = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    from flask import get_flashed_messages

    with web_ctx(app, s.user):
        remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert flashed == [('warning', 'That user is not a moderator of this community.')]
    assert db.session.query(ModLog).filter_by(action='remove_mod').count() == 0
    assert bystander_member.is_moderator is True
    assert bystander_member.is_owner is True
    assert db.session.query(CommunityMember).filter_by(
        user_id=target.id, community_id=s.community.id).count() == 0
    assert calls == []


def test_remove_mod_from_community_refuses_to_strip_the_last_owner(
        app, db_session, monkeypatch):
    """A community must keep at least one owner. The actor is also a site admin, so the permission check passes and
    only this rule can refuse. The route `community_remove_owner` gives the same message.
    """
    from flask import get_flashed_messages

    s = _seed()
    _make_site_admin(s.user)
    owner_member = make_community_member(s.user, s.community, is_moderator=False)
    owner_member.is_owner = True
    db.session.commit()
    assert s.community.num_owners() == 1
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        remove_mod_from_community(s.community.id, s.user.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert flashed == [('error', 'A community must have one or more owners. '
                                  'Make someone else an owner before removing '
                                  'this owner.')]
    assert s.community.num_owners() == 1
    assert owner_member.is_owner is True
    assert owner_member.is_moderator is False
    assert db.session.query(ModLog).filter_by(action='remove_mod').count() == 0
    assert calls == []


def test_remove_mod_from_community_api_refuses_to_strip_the_last_owner(
        app, db_session, monkeypatch):
    s = _seed()
    _make_site_admin(s.user)
    owner_member = make_community_member(s.user, s.community, is_moderator=False)
    owner_member.is_owner = True
    db.session.commit()
    assert s.community.num_owners() == 1
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with pytest.raises(Exception, match='one or more owners'):
        remove_mod_from_community(s.community.id, s.user.id, SRC_API, bearer(s.user))

    assert s.community.num_owners() == 1
    assert owner_member.is_owner is True
    assert owner_member.is_moderator is False
    assert db.session.query(ModLog).filter_by(action='remove_mod').count() == 0
    assert calls == []


def test_remove_mod_from_community_a_plain_moderator_is_removed_from_a_one_owner_community(
        app, db_session, monkeypatch):
    """The last-owner rule is about owners: a plain moderator can be removed while only one owner is left."""
    from flask import get_flashed_messages

    s = _seed()
    owner = make_community_member(s.user, s.community, is_moderator=False)
    owner.is_owner = True
    db.session.commit()
    target = make_user(s.instance, 'bob', local=True)
    target_member = make_community_member(target, s.community, is_moderator=True)
    assert s.community.num_owners() == 1
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                         lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        remove_mod_from_community(s.community.id, target.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert flashed == ['Moderator removed']
    assert target_member.is_moderator is False
    assert target_member.is_owner is False
    assert s.community.num_owners() == 1
    modlog_row = db.session.query(ModLog).filter_by(action='remove_mod').one()
    assert modlog_row.target_user_id == target.id
    assert calls == [('remove_mod', {'user_id': s.user.id, 'mod_id': target.id,
                                     'community_id': s.community.id})]


def test_delete_community_web_owner_deletes_and_returns_nothing(app, db_session, monkeypatch):
    """The route does its own flash and redirect, so the web branch returns nothing; the API branch returns the
    caller's id.
    """
    s = _seed()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        returned = delete_community(s.community.id, SRC_WEB)

    assert returned is None
    assert s.community.banned is True
    assert calls == [('delete_community', {'user_id': s.user.id, 'community_id': s.community.id})]


def test_restore_community_web_owner_restores_and_returns_nothing(app, db_session, monkeypatch):
    s = _seed()
    s.community.banned = True
    db.session.commit()
    member = make_community_member(s.user, s.community, is_moderator=False)
    member.is_owner = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda task_key, **kw: calls.append((task_key, kw)))

    with web_ctx(app, s.user):
        returned = restore_community(s.community.id, SRC_WEB)

    assert returned is None
    assert s.community.banned is False
    assert calls == [('restore_community', {'user_id': s.user.id, 'community_id': s.community.id})]
