"""`user_access`, `role_access` and `Site.admins()`: who holds a permission and who counts as an administrator.

`user_access` permits user 1 everything, so a test about an ordinary account first makes a throwaway one to use up that
id. Users belong to instance 1, which must exist before them.
"""
from app import db
from app.models import Role, Site, role_grant
from app.utils import role_access, user_access
from tests.factories import grant_permission, make_instance, make_user


class TestUserAccess:
    """user_access: a permission held through a role."""

    def test_user_zero_is_always_denied(self, app, db_session):
        """No user 0 exists, so this would also hold without the guard; the tests below cover the query itself."""
        assert user_access('change instance settings', 0) is False

    def test_user_one_is_always_permitted(self, app, db_session):
        """User 1 is permitted everything without holding any role."""
        assert user_access('change instance settings', 1) is True

    def test_a_granted_permission_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)
        user = make_user(None, 'granted', local=True)
        grant_permission(user, 'change instance settings')
        assert user_access('change instance settings', user.id) is True

    def test_a_different_permission_is_denied(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)
        user = make_user(None, 'granted2', local=True)
        grant_permission(user, 'change instance settings')
        assert user_access('ban users', user.id) is False

    def test_a_user_with_no_role_is_denied(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)
        user = make_user(None, 'norole', local=True)
        assert user_access('change instance settings', user.id) is False

    def test_another_users_permission_does_not_leak(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)
        granted = make_user(None, 'has', local=True)
        other = make_user(None, 'hasnot', local=True)
        grant_permission(granted, 'ban users')
        assert user_access('ban users', other.id) is False


class TestRoleAccess:
    """role_access: a permission of the role itself."""

    def test_a_role_with_the_permission(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'roleholder', local=True)
        role = grant_permission(user, 'ban users')
        assert role_access('ban users', role.id) is True

    def test_a_role_without_the_permission(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'roleholder2', local=True)
        role = grant_permission(user, 'ban users')
        assert role_access('change instance settings', role.id) is False

    def test_an_unknown_role(self, app, db_session):
        assert role_access('ban users', 999999) is False


class TestSiteAdmins:
    """Who counts as an admin of the site."""

    def test_user_one_with_no_role_row_is_an_admin(self, app, db_session):
        """The founding account is an administrator without a role, so the list must not depend on a join with the
        grants.
        """
        make_instance('test.piefed.local', software='piefed')
        founder = make_user(None, 'founder', local=True)
        make_user(None, 'ordinary', local=True)
        assert founder.id == 1 and founder.is_admin()

        assert [u.id for u in Site.admins()] == [founder.id]

    def test_admins_are_matched_by_the_built_in_role(self, app, db_session):
        """The built-in role makes an administrator, whatever it is called. An ordinary role named 'Admin' does not."""
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'founder', local=True)                 # user 1, listed regardless
        built_in_admin = make_user(None, 'built-in-admin', local=True)
        named_staff = make_user(None, 'named-staff', local=True)
        name_only = make_user(None, 'name-only', local=True)
        admin_role = Role(name='Superuser', built_in=True)
        staff_role = Role(name='Staff')
        impostor = Role(name='Admin')
        db.session.add_all([admin_role, staff_role, impostor])
        db.session.commit()
        for user, role in ((built_in_admin, admin_role), (named_staff, staff_role), (name_only, impostor)):
            db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
        db.session.commit()

        assert (built_in_admin.is_admin(), name_only.is_admin()) == (True, False)
        assert [u.id for u in Site.admins()] == [1, built_in_admin.id]
