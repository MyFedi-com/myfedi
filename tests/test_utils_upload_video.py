"""`can_upload_video` in app/utils.py: who may upload a video under each value of the `allow_video_file_uploads`
setting ('no', 'user 1', 'admins' or 'users').

User 1 is special to two of the policies and the first account made gets that id, so each test is deliberate about who
takes it.
"""

from flask_login import AnonymousUserMixin, current_user, login_user

from app.models import Role, role_grant
from app import db
from app.utils import can_upload_video, get_setting, set_setting
from tests.factories import make_instance, make_user


def _make_admin(user):
    """Give `user` the built-in admin role. Make another account first to take id 1, which is an admin without any
    role.
    """
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


class TestCanUploadVideoNoPolicy:
    """'no' refuses everyone, whoever they are."""

    def test_no_policy_refuses_unconditionally_even_for_an_id_1_admin(self, app, db_session):
        """This account would pass both 'user 1' and 'admins'."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'noadmin', local=True)  # occupies id 1
        _make_admin(user)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'no')
            assert can_upload_video(user) is False
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_a_different_policy_does_not_hit_the_no_branch(self, app, db_session):
        """The control: the same account passes once the setting changes."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'noswitch', local=True)  # occupies id 1
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'user 1')
            assert can_upload_video(user) is True
        finally:
            set_setting('allow_video_file_uploads', original)


class TestCanUploadVideoUser1Policy:
    """The policy that lets only the user with id 1 upload."""

    def test_user_1_policy_permits_the_user_with_id_1(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'firstuser', local=True)  # occupies id 1
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'user 1')
            assert user.get_id() == 1
            assert can_upload_video(user) is True
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_user_1_policy_refuses_a_user_who_is_not_id_1(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)  # occupies id 1
        user = make_user(None, 'seconduser', local=True)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'user 1')
            assert user.get_id() != 1
            assert can_upload_video(user) is False
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_a_different_policy_does_not_gate_by_id_1(self, app, db_session):
        """The control: under 'admins' an admin who is not user 1 is allowed."""
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler2', local=True)  # occupies id 1
        user = make_user(None, 'seconduseradmin', local=True)
        _make_admin(user)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'admins')
            assert user.get_id() != 1
            assert can_upload_video(user) is True
        finally:
            set_setting('allow_video_file_uploads', original)


class TestCanUploadVideoAdminsPolicy:
    """Nobody tested here is user 1, so only the role can explain an acceptance."""

    def test_admins_policy_permits_an_admin_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler', local=True)  # occupies id 1
        admin = make_user(None, 'realadmin', local=True)
        _make_admin(admin)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'admins')
            assert admin.get_id() != 1
            assert can_upload_video(admin) is True
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_admins_policy_refuses_an_ordinary_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler2', local=True)  # occupies id 1
        user = make_user(None, 'ordinaryuploader', local=True)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'admins')
            assert can_upload_video(user) is False
        finally:
            set_setting('allow_video_file_uploads', original)


class TestCanUploadVideoUsersPolicy:
    """Any signed-in account may upload. With no user passed in, the check falls back to `current_user`, which needs a
    request context and `login_user`.
    """

    def test_users_policy_permits_an_authenticated_current_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'loggedinuploader', local=True)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'users')
            with app.test_request_context('/'):
                login_user(user)
                assert current_user_is_authenticated_via_login(user)
                assert can_upload_video() is True
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_users_policy_refuses_an_anonymous_current_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'users')
            with app.test_request_context('/'):
                assert can_upload_video() is False
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_users_policy_judges_the_injected_user(self, app, db_session):
        """The API passes its user in, and `current_user` is anonymous there. The user passed in must be the one
        judged.
        """
        make_instance('test.piefed.local', software='piefed')
        injected = make_user(None, 'injecteduploader', local=True)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'users')
            with app.test_request_context('/'):
                assert can_upload_video(injected) is True
                assert can_upload_video(AnonymousUserMixin()) is False
        finally:
            set_setting('allow_video_file_uploads', original)

    def test_a_different_policy_does_not_hit_the_users_branch(self, app, db_session):
        """The control: signing in is not enough under 'admins'."""
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'filler3', local=True)  # occupies id 1
        user = make_user(None, 'notadminuploader', local=True)
        original = get_setting('allow_video_file_uploads')
        try:
            set_setting('allow_video_file_uploads', 'admins')
            with app.test_request_context('/'):
                login_user(user)
                assert can_upload_video() is False
        finally:
            set_setting('allow_video_file_uploads', original)


def current_user_is_authenticated_via_login(user):
    """Whether `login_user` really put `user` behind `current_user`."""
    return current_user.is_authenticated and current_user.get_id() == user.get_id()
