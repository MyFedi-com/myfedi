"""The role, membership and ban factories write the rows the permission code reads. A factory that wrote to the wrong
table would make the permission tests built on it pass without testing the permission.
"""

from app.utils import communities_banned_from, user_access
from tests.factories import (ban_user_from_community, grant_permission, make_community,
                             make_community_member, make_instance, make_user)


def test_grant_permission_makes_user_access_true(app, db_session):
    make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
    # user_access() is always True for user id 1, the instance's superadmin, so a throwaway user takes that id
    make_user(None, 'filler', local=True)
    user = make_user(None, 'roleuser', local=True)
    grant_permission(user, 'change instance settings')

    assert user_access('change instance settings', user.id) is True
    assert user_access('some other permission', user.id) is False


def test_community_member_is_visible_to_the_model(app, db_session):
    make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
    user = make_user(None, 'member', local=True)  # gets id 1, which make_community() uses as its owner
    community = make_community('memberland')
    make_community_member(user, community)

    # is_member() returns the rows, not a bool; its callers only test it for truth
    assert community.is_member(user)


def test_moderator_membership_is_visible_to_the_model(app, db_session):
    make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
    user = make_user(None, 'mod', local=True)  # gets id 1, which make_community() uses as its owner
    community = make_community('modland')
    make_community_member(user, community, is_moderator=True)

    assert community.is_moderator(user) is True


def test_community_ban_is_visible_to_communities_banned_from(app, db_session):
    make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
    user = make_user(None, 'banned', local=True)  # gets id 1, which make_community() uses as its owner
    community = make_community('banland')
    ban_user_from_community(user, community)

    assert community.id in communities_banned_from(user.id)


def test_communities_banned_from_is_not_cached_between_calls(app, db_session):
    """A cached answer would show up in other tests as failures that look like flakes."""
    make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
    user = make_user(None, 'cachecheck', local=True)  # gets id 1, which make_community() uses as its owner
    community = make_community('cacheland')

    assert communities_banned_from(user.id) == []
    ban_user_from_community(user, community)
    assert community.id in communities_banned_from(user.id)
