"""A member's own relation to a community: joining, leaving, blocking, notifications and favorites
(app/shared/community.py). Tests replace `task_selector` as bound in app.shared.community, which is the name these
functions call; it would otherwise run the federation tasks.
"""
from types import SimpleNamespace

import pytest
from flask import current_app, get_flashed_messages
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import NOTIF_COMMUNITY, SRC_API, SRC_PLD, SRC_WEB
from app.models import CommunityBan, CommunityBlock, CommunityFavorite, CommunityMember, NotificationSubscription
from app.shared.community import (block_community, favorite_community, join_community,
                                  leave_community, subscribe_community, unblock_community)
from tests.factories import (ban_user_from_community, bearer, make_community, make_community_member,
                             make_instance, make_site, make_user, web_ctx)


def _seed_member():
    """A local user who is not id 1, and a community.

    `make_community` hardcodes instance_id=1 and user_id=1, so an instance and a user must hold those ids first. The
    throwaway user also keeps `user` off id 1, which `User.is_admin()` treats as an admin.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    user = make_user(instance, 'member', local=True)
    community = make_community('microblogs')
    db.session.commit()
    return SimpleNamespace(user=user, community=community, instance=instance)


def test_block_community_api_creates_the_block_and_returns_the_user(app, db_session):
    s = _seed_member()

    returned = block_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityBlock).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_block_community_web_creates_the_block_and_returns_none(app, db_session):
    """The web branch leaves the flash message to its caller. The row is asserted too, because a function that did
    nothing would also return None.
    """
    s = _seed_member()

    with web_ctx(app, s.user):
        returned = block_community(s.community.id, SRC_WEB)

    assert returned is None
    assert db.session.query(CommunityBlock).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_block_community_is_idempotent(app, db_session):
    s = _seed_member()
    block_community(s.community.id, SRC_API, bearer(s.user))

    returned = block_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityBlock).count() == 1


def test_block_community_blocks_only_for_the_calling_user(app, db_session):
    """Another user's block of the same community exists first, so a lookup by community alone would find it and
    wrongly skip the new block.
    """
    s = _seed_member()
    bystander = make_user(make_instance('other.example'), 'bystander', local=True)
    db.session.add(CommunityBlock(community_id=s.community.id, user_id=bystander.id))
    db.session.commit()

    block_community(s.community.id, SRC_API, bearer(s.user))
    db.session.expire_all()

    owners = {b.user_id for b in db.session.query(CommunityBlock).all()}
    assert owners == {s.user.id, bystander.id}


def test_unblock_community_api_removes_the_block(app, db_session):
    s = _seed_member()
    db.session.add(CommunityBlock(community_id=s.community.id, user_id=s.user.id))
    db.session.commit()

    returned = unblock_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityBlock).count() == 0


def test_unblock_community_web_removes_the_block_and_returns_none(app, db_session):
    s = _seed_member()
    db.session.add(CommunityBlock(community_id=s.community.id, user_id=s.user.id))
    db.session.commit()

    with web_ctx(app, s.user):
        returned = unblock_community(s.community.id, SRC_WEB)

    assert returned is None
    assert db.session.query(CommunityBlock).count() == 0


def test_unblock_community_leaves_another_users_block_alone(app, db_session):
    """The bystander's row is inserted first on purpose: a lookup by community alone would find and delete that one."""
    s = _seed_member()
    bystander = make_user(make_instance('other.example'), 'bystander', local=True)
    db.session.add(CommunityBlock(community_id=s.community.id, user_id=bystander.id))
    db.session.add(CommunityBlock(community_id=s.community.id, user_id=s.user.id))
    db.session.commit()

    unblock_community(s.community.id, SRC_API, bearer(s.user))
    db.session.expire_all()

    owners = {b.user_id for b in db.session.query(CommunityBlock).all()}
    assert owners == {bystander.id}


def test_unblock_community_is_idempotent(app, db_session):
    s = _seed_member()

    returned = unblock_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityBlock).count() == 0



def test_join_community_api_send_async_true_inserts_member_and_returns_user_id(
        app, db_session, monkeypatch):
    """An asynchronous join writes the membership row whatever `task_selector` returns; the double returns False to
    show that.
    """
    s = _seed_member()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: False)

    returned = join_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_join_community_api_leaves_no_stale_joined_list_cached(app, db_session, monkeypatch):
    """The join task clears the cached joined list, but it can run before the row is written, and a read in between
    caches the list without the community. The API's own write must clear it again.
    """
    from cachelib import SimpleCache
    from app import cache
    from app.utils import joined_communities
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    s = _seed_member()

    def task_runs_then_a_read_caches(*args, **kwargs):   # the task's clear, then a read before the row exists
        cache.delete_memoized(joined_communities, s.user.id)
        joined_communities(s.user.id)
        return False
    monkeypatch.setattr('app.shared.community.task_selector', task_runs_then_a_read_caches)

    join_community(s.community.id, SRC_API, bearer(s.user))

    assert [community.id for community in joined_communities(s.user.id)] == [s.community.id]


def test_join_community_web_send_async_false_sync_retval_not_true_skips_insert(
        app, db_session, monkeypatch):
    """A web join is synchronous, so the row is written only when the task reports success."""
    s = _seed_member()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: False)

    with web_ctx(app, s.user):
        returned = join_community(s.community.id, SRC_WEB, user_id=s.user.id)

    assert returned is None
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0


def test_join_community_web_sync_retval_true_inserts_despite_send_async_false(
        app, db_session, monkeypatch):
    s = _seed_member()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: True)

    with web_ctx(app, s.user):
        returned = join_community(s.community.id, SRC_WEB, user_id=s.user.id)

    assert returned is None
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_join_community_debug_true_forces_send_async_false_and_skips_insert(
        app, db_session, monkeypatch):
    """Debug mode makes an API join synchronous too. The flag is restored afterwards because `app` is session-scoped.
    """
    s = _seed_member()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: False)
    original_debug = current_app.config['DEBUG']
    current_app.config['DEBUG'] = True
    try:
        returned = join_community(s.community.id, SRC_API, bearer(s.user))
    finally:
        current_app.config['DEBUG'] = original_debug

    assert returned == s.user.id
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0


def test_join_community_pld_returns_sync_retval_verbatim(app, db_session, monkeypatch):
    """The admin preload gets the task's own result, whatever its type."""
    s = _seed_member()
    sentinel = {'community_id': s.community.id}
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: sentinel)

    returned = join_community(s.community.id, SRC_PLD, user_id=s.user.id)

    assert returned is sentinel


def test_join_community_is_idempotent_for_an_existing_member(app, db_session, monkeypatch):
    s = _seed_member()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: False)
    join_community(s.community.id, SRC_API, bearer(s.user))

    returned = join_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_leave_community_by_a_non_member_is_an_idempotent_success(
        app, db_session, monkeypatch):
    """Someone who is not a member has nothing to leave, so no task is sent and no error is raised."""
    s = _seed_member()
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: calls.append(a))

    returned = leave_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert calls == []


def test_leave_community_neither_owner_nor_moderator_leaves_successfully(
        app, db_session, monkeypatch):
    s = _seed_member()
    make_community_member(s.user, s.community, is_moderator=False)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    returned = leave_community(s.community.id, SRC_API, bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0


def test_leave_community_moderator_without_owner_is_refused(app, db_session, monkeypatch):
    """Holding either role is enough to be refused. Remote moderators are stored as moderators but not owners, so this
    is a common shape. The row is asserted because a raise after the delete would look the same.
    """
    s = _seed_member()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with pytest.raises(Exception, match='Step down as a moderator before leaving the community'):
        leave_community(s.community.id, SRC_API, bearer(s.user))

    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_leave_community_owner_and_moderator_is_refused_via_api(app, db_session, monkeypatch):
    s = _seed_member()
    member = make_community_member(s.user, s.community, is_moderator=True)
    member.is_owner = True
    db.session.commit()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with pytest.raises(Exception, match='Step down as a moderator before leaving the community'):
        leave_community(s.community.id, SRC_API, bearer(s.user))

    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_leave_community_owner_and_moderator_is_refused_via_web_and_flashes(
        app, db_session, monkeypatch):
    s = _seed_member()
    member = make_community_member(s.user, s.community, is_moderator=True)
    member.is_owner = True
    db.session.commit()
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with web_ctx(app, s.user):
        returned = leave_community(s.community.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert returned is None
    assert len(flashed) == 1
    assert 'step down as moderator' in flashed[0]
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 1


def test_leave_community_web_flashes_when_not_bulk_leave(app, db_session, monkeypatch):
    s = _seed_member()
    make_community_member(s.user, s.community, is_moderator=False)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with web_ctx(app, s.user):
        returned = leave_community(s.community.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert returned is None
    assert len(flashed) == 1
    assert 'left the community' in flashed[0]
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0


def test_leave_community_web_bulk_leave_skips_the_flash(app, db_session, monkeypatch):
    s = _seed_member()
    make_community_member(s.user, s.community, is_moderator=False)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with web_ctx(app, s.user):
        returned = leave_community(s.community.id, SRC_WEB, bulk_leave=True)
        flashed = get_flashed_messages()

    assert returned is None
    assert flashed == []
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0


def test_leave_community_a_third_source_reaches_no_flash_the_web_arm_cannot_isolate(
        app, db_session, monkeypatch):
    """The flash belongs to the web source only. SRC_PLD is not a real caller of leave_community: it stands for
    "neither web nor API", and a request context is open so that a wrong flash would be recorded instead of raising.
    """
    s = _seed_member()
    make_community_member(s.user, s.community, is_moderator=False)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)

    with web_ctx(app, s.user):
        returned = leave_community(s.community.id, SRC_PLD, bulk_leave=False)
        flashed = get_flashed_messages()

    assert returned is None
    assert flashed == []
    assert db.session.query(CommunityMember).filter_by(
        user_id=s.user.id, community_id=s.community.id).count() == 0



def test_subscribe_community_web_creates_via_override_and_returns_the_render(app, db_session):
    """On the web `subscribe` is worked out from the current state, not taken from the argument. The test passes False,
    which would create nothing if the argument were used. `make_site()` is needed because rendering reads the site's
    theme.
    """
    make_site()
    s = _seed_member()

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, False, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.community.id, user_id=s.user.id, type=NOTIF_COMMUNITY).count() == 1


def test_subscribe_community_web_banned_user_flashes_and_creates_nothing(app, db_session):
    make_site()
    s = _seed_member()
    ban_user_from_community(s.user, s.community)

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, False, SRC_WEB)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'banned from this community' in flashed[0]
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.community.id, user_id=s.user.id).count() == 0


def test_subscribe_community_web_override_off_removes_an_existing_subscription(app, db_session):
    """The other half of the web toggle: with a subscription in place it is removed, although the argument says True.
    """
    make_site()
    s = _seed_member()
    db.session.add(NotificationSubscription(
        name='pre-existing', user_id=s.user.id, entity_id=s.community.id, type=NOTIF_COMMUNITY))
    db.session.commit()

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, True, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.community.id, user_id=s.user.id, type=NOTIF_COMMUNITY).count() == 0


def test_subscribe_community_a_third_source_reaches_the_flash_branches_the_web_arm_cannot(
        app, db_session):
    """The two mismatch messages, "did not exist" and "already existed", as flashes.

    On the web the toggle always matches the stored state, and the API raises instead, so neither source reaches
    these flashes. SRC_PLD is used only as a third value that does; no caller passes it here. The assertions are on
    the flash and the row count because the rendered result is the same either way.
    """
    make_site()
    s = _seed_member()

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, False, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'did not exist' in flashed[0]
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.community.id, user_id=s.user.id).count() == 0

    subscribe_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, True, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'already existed' in flashed[0]
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.community.id, user_id=s.user.id).count() == 1


def test_favorite_community_api_creates_the_favorite_and_returns_the_user_id(app, db_session):
    s = _seed_member()

    returned = favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_favorite_community_api_toggle_off_removes_it(app, db_session):
    s = _seed_member()
    favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    returned = favorite_community(s.community.id, False, SRC_API, auth=bearer(s.user))

    assert returned == s.user.id
    assert db.session.query(CommunityFavorite).count() == 0


def test_favorite_community_api_remove_nonexistent_raises(app, db_session):
    s = _seed_member()

    with pytest.raises(Exception, match='A favorite for this community did not exist.'):
        favorite_community(s.community.id, False, SRC_API, auth=bearer(s.user))

    assert db.session.query(CommunityFavorite).count() == 0


def test_favorite_community_api_add_existing_raises(app, db_session):
    s = _seed_member()
    favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    with pytest.raises(Exception, match='A favorite for this community already existed.'):
        favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_favorite_community_api_banned_user_raises(app, db_session):
    s = _seed_member()
    ban_user_from_community(s.user, s.community)

    with pytest.raises(Exception, match='You are banned from this community.'):
        favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    assert db.session.query(CommunityFavorite).count() == 0


def test_favorite_community_banned_community_raises_NoResultFound(app, db_session):
    s = _seed_member()
    s.community.banned = True
    db.session.commit()

    with pytest.raises(NoResultFound):
        favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))


def test_favorite_community_web_creates_via_override_and_returns_the_render(app, db_session):
    """On the web the argument is ignored in favour of the current state, as in subscribe_community."""
    make_site()
    s = _seed_member()

    with web_ctx(app, s.user):
        result = favorite_community(s.community.id, False, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_favorite_community_web_banned_user_flashes_and_creates_nothing(app, db_session):
    make_site()
    s = _seed_member()
    ban_user_from_community(s.user, s.community)

    with web_ctx(app, s.user):
        result = favorite_community(s.community.id, False, SRC_WEB)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'banned from this community' in flashed[0]
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 0


def test_favorite_community_web_override_off_removes_an_existing_favorite(app, db_session):
    """The other half of the web toggle: an existing favorite is removed, although the argument says True."""
    make_site()
    s = _seed_member()
    db.session.add(CommunityFavorite(user_id=s.user.id, community_id=s.community.id))
    db.session.commit()

    with web_ctx(app, s.user):
        result = favorite_community(s.community.id, True, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 0


def test_favorite_community_a_third_source_reaches_the_flash_branches_the_web_arm_cannot(
        app, db_session):
    """The same two unreachable flashes as in subscribe_community, reached the same way with SRC_PLD."""
    make_site()
    s = _seed_member()

    with web_ctx(app, s.user):
        result = favorite_community(s.community.id, False, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'did not exist' in flashed[0]
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 0

    favorite_community(s.community.id, True, SRC_API, auth=bearer(s.user))

    with web_ctx(app, s.user):
        result = favorite_community(s.community.id, True, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'already existed' in flashed[0]
    assert db.session.query(CommunityFavorite).filter_by(
        community_id=s.community.id, user_id=s.user.id).count() == 1


def test_the_notification_toggle_is_rendered_through_the_app_wrapper(app, db_session):
    """app.utils.render_template returns a Response with the app's headers; flask's own returns a bare string."""
    make_site()
    s = _seed_member()

    with web_ctx(app, s.user):
        result = subscribe_community(s.community.id, False, SRC_WEB)

    assert result.status_code == 200
    assert 'Link' in result.headers
