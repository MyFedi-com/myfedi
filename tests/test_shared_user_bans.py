"""`ban_user` and `unban_user` in app/shared/user.py, called directly as the website (SRC_WEB) and as an API
(SRC_API): the ban itself, purging, IP bans, the modlog, the federated task and the website's flash messages.

Federation is recorded, not run (`_recording_task_selector`). A remote purge runs inline, as Celery is eager in tests;
a local one is recorded by `no_real_purge`.
"""
import contextlib
from types import SimpleNamespace

import pytest
from flask import session as flask_session

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import InstanceRole, IpBan, ModLog, Post, PostReply, User
from app.shared.user import ban_user, unban_user
from tests.factories import (staff_role, bearer, grant_permission, make_community,
                             make_instance, make_post, make_post_reply,
                             make_user, web_ctx)


class _BanForm:
    """Stands in for the website's ban form, the `input` of `ban_user` on the web: `person_id` is a plain attribute,
    set by the route, and the other fields have a `.data`.
    """

    class _Field:
        """One form field, of which `ban_user` reads only `data`."""

        def __init__(self, data):
            self.data = data

    def __init__(self, person_id, purge=False, ip_address=False, reason='',
                 flush=False):
        self.person_id = person_id
        self.purge = self._Field(purge)
        self.ip_address = self._Field(ip_address)
        self.reason = self._Field(reason)
        self.flush = self._Field(flush)


def _seed_ban_scenario(target_local=True):
    """An admin who may ban, and a target to ban.

    User 1 may do anything, whatever its roles, so a spare account takes that id. The admin then bans only through the
    permission granted here, and the target counts as holding no role.
    """
    instance = make_instance('remote.example')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    admin = make_user(instance, 'banner', local=True)
    target = make_user(instance, 'target', local=target_local)
    grant_permission(admin, 'ban users')
    db.session.commit()
    return SimpleNamespace(admin=admin, target=target, instance=instance)


@contextlib.contextmanager
def _recording_task_selector():
    """Collect the (task key, arguments) of every task `ban_user` and `unban_user` federate, and run none.

    It rebinds the name in app.shared.user, which imported `task_selector` by name: a patch on app.shared.tasks would
    not reach it.
    """
    import app.shared.user as user_module
    calls = []
    original = user_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append((task_key, kwargs))
        return None

    user_module.task_selector = recorder
    try:
        yield calls
    finally:
        user_module.task_selector = original


def test_ban_user_api_without_purge_bans_and_logs(app, db_session):
    s = _seed_ban_scenario()

    with app.test_request_context('/'):
        with _recording_task_selector() as calls:
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    db.session.expire_all()
    assert db.session.get(User, s.target.id).banned is True
    entry = db.session.query(ModLog).one()
    assert entry.action == 'ban_user'
    assert entry.reason == 'spam'
    assert [key for key, _kwargs in calls] == ['ban_from_site']


@pytest.mark.parametrize('src', [SRC_API, SRC_WEB])
def test_ban_user_refuses_a_caller_without_ban_permission(app, db_session, src):
    """`ban_user` checks the permission itself, so a caller that forgets to cannot let anyone ban."""
    from werkzeug.exceptions import Forbidden
    s = _seed_ban_scenario()
    nobody = make_user(s.instance, 'nobody', local=True)
    db.session.commit()

    if src == SRC_API:
        with pytest.raises(Forbidden):
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'}, SRC_API, bearer(nobody))
    else:
        form = SimpleNamespace(person_id=s.target.id, purge=SimpleNamespace(data=False),
                               ip_address=SimpleNamespace(data=False), reason=SimpleNamespace(data='spam'),
                               flush=SimpleNamespace(data=False))
        with web_ctx(app, nobody):
            with pytest.raises(Forbidden):
                ban_user(form, SRC_WEB, None)

    db.session.expire_all()
    assert db.session.get(User, s.target.id).banned is False


def test_ban_user_without_purge_does_not_delete_the_target(app, db_session):
    """Banning and purging both write a modlog row, so `deleted` is checked as well as the action."""
    s = _seed_ban_scenario()

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    db.session.expire_all()
    target = db.session.get(User, s.target.id)
    assert target.deleted is False
    assert db.session.query(ModLog).one().action == 'ban_user'


def test_ban_user_passes_remove_data_false_when_not_purging(app, db_session):
    """`remove_data` tells other servers to delete the person's content, so a plain ban must not set it."""
    s = _seed_ban_scenario()

    with app.test_request_context('/'):
        with _recording_task_selector() as calls:
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    key, kwargs = calls[0]
    assert key == 'ban_from_site'
    assert kwargs['remove_data'] is False
    assert kwargs['user_id'] == s.target.id
    assert kwargs['mod_id'] == s.admin.id


def test_ban_user_api_does_not_flash(app, db_session):
    """A flash from an API call would sit in the caller's session. The request context is there so that a flash would
    work, and the modlog row, written just before the flash, shows the code got that far.
    """
    s = _seed_ban_scenario()

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == []
    db.session.expire_all()
    assert db.session.get(User, s.target.id).banned is True
    assert db.session.query(ModLog).one().action == 'ban_user'


def test_ban_user_web_flashes_the_plain_message(app, db_session):
    """The target holds no role; one who does gets a warning instead (the next test)."""
    s = _seed_ban_scenario()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, reason='spam'), SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == [f'{s.target.display_name()} has been banned.']


def test_ban_user_warns_instead_when_the_target_holds_a_role(app, db_session):
    """The whole list is compared, because the plain "has been banned" message must be absent."""
    s = _seed_ban_scenario()
    from app.models import role_grant
    role = staff_role()   # a role holder, not an Admin: only an Admin may ban an Admin
    db.session.execute(role_grant.insert().values(user_id=s.target.id,
                                                 role_id=role.id))
    db.session.commit()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, reason='spam'), SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == ['Banned user with role permissions.']


def test_ban_user_creates_an_ip_ban(app, db_session):
    s = _seed_ban_scenario()
    s.target.ip_address = '203.0.113.7'
    db.session.commit()

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': True, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    ban = db.session.query(IpBan).one()
    assert ban.ip_address == '203.0.113.7'
    assert ban.notes == 'spam'


def test_ban_user_skips_the_ip_ban_when_the_target_has_no_address(app, db_session):
    """The box is ticked but there is nothing to ban: no row with an empty address is stored."""
    s = _seed_ban_scenario()
    assert s.target.ip_address is None

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': True, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    assert db.session.query(IpBan).count() == 0


def test_ban_user_skips_the_ip_ban_when_the_flag_is_false(app, db_session):
    """The target has an address, so only the unticked box prevents the IP ban."""
    s = _seed_ban_scenario()
    s.target.ip_address = '203.0.113.7'
    db.session.commit()
    assert s.target.ip_address == '203.0.113.7'

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    assert db.session.query(IpBan).count() == 0


def test_ban_user_does_not_duplicate_an_existing_ip_ban(app, db_session):
    s = _seed_ban_scenario()
    s.target.ip_address = '203.0.113.7'
    db.session.add(IpBan(ip_address='203.0.113.7', notes='an earlier ban'))
    db.session.commit()

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': False,
                      'ban_ip_address': True, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    ban = db.session.query(IpBan).one()
    assert ban.notes == 'an earlier ban'


def test_unban_user_api_clears_banned_and_deleted(app, db_session):
    """Both flags are set first, so clearing only `banned` fails here."""
    s = _seed_ban_scenario()
    s.target.banned = True
    s.target.deleted = True
    db.session.commit()

    with _recording_task_selector() as calls:
        returned = unban_user({'person_id': s.target.id}, SRC_API,
                              bearer(s.admin))

    db.session.expire_all()
    target = db.session.get(User, s.target.id)
    assert target.banned is False
    assert target.deleted is False
    assert [key for key, _kwargs in calls] == ['unban_from_site']
    assert returned is None
    assert db.session.query(ModLog).one().action == 'unban_user'


def test_unban_user_web_takes_the_same_dict_shaped_input(app, db_session):
    """Unlike `ban_user`, `unban_user` takes a dict from the website too. `mod_id` shows the actor came from the
    signed-in user.
    """
    s = _seed_ban_scenario()
    s.target.banned = True
    db.session.commit()

    with web_ctx(app, s.admin):
        with _recording_task_selector() as calls:
            unban_user({'person_id': s.target.id}, SRC_WEB, None)

    db.session.expire_all()
    assert db.session.get(User, s.target.id).banned is False
    _key, kwargs = calls[0]
    assert kwargs['mod_id'] == s.admin.id


@pytest.fixture
def no_real_purge(monkeypatch):
    """Record the (user id, flush) of each `purge_user_then_delete` call instead of running it. Celery is eager in
    tests, so the real one would purge the account inline. It is patched in app.shared.user, which imported it by name.
    """
    calls = []
    monkeypatch.setattr('app.shared.user.purge_user_then_delete',
                        lambda user_id, flush=True: calls.append((user_id, flush)))
    return calls


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    """An `app.redis_client` whose `lock` always succeeds, for a remote purge, which takes a lock to mark the account
    deleted. The shared `redis_double` cannot release one: see "The fakeredis lock limitation" in tests/README.md.
    """
    class _LockOnly:
        """`set` and `get` do nothing: the app keeps the time of the newest content there."""

        def lock(self, *args, **kwargs):
            return contextlib.nullcontext()

        def set(self, *args, **kwargs):
            return True

        def get(self, *args, **kwargs):
            return None

    monkeypatch.setattr('app.redis_client', _LockOnly())


def test_ban_user_purging_a_local_target_deletes_it_through_the_purge_task(
        app, db_session, no_real_purge):
    """An API has no way to choose about the CDN, so its purge always includes it: the True in the recorded call."""
    s = _seed_ban_scenario(target_local=True)

    with _recording_task_selector():
        ban_user({'person_id': s.target.id, 'purge_content': True,
                  'ban_ip_address': False, 'reason': 'spam'},
                 SRC_API, bearer(s.admin))

    db.session.expire_all()
    assert no_real_purge == [(s.target.id, True)]
    assert db.session.get(User, s.target.id).deleted_by == s.admin.id
    assert db.session.query(ModLog).one().action == 'delete_user'


def test_ban_user_purging_passes_remove_data_true_for_a_local_target(
        app, db_session, no_real_purge):
    s = _seed_ban_scenario(target_local=True)

    with _recording_task_selector() as calls:
        ban_user({'person_id': s.target.id, 'purge_content': True,
                  'ban_ip_address': False, 'reason': 'spam'},
                 SRC_API, bearer(s.admin))

    _key, kwargs = calls[0]
    assert kwargs['remove_data'] is True


def test_ban_user_purging_a_remote_target_runs_the_remote_accounts_purge(
        app, db_session, no_real_purge, redis_lock_only_double):
    """A remote account has a purge task of its own, which runs for real here and marks the account deleted. The empty
    `no_real_purge` shows that the local accounts' task was not used.
    """
    s = _seed_ban_scenario(target_local=False)

    with _recording_task_selector():
        ban_user({'person_id': s.target.id, 'purge_content': True,
                  'ban_ip_address': False, 'reason': 'spam'},
                 SRC_API, bearer(s.admin))

    db.session.expire_all()
    assert no_real_purge == []
    target = db.session.get(User, s.target.id)
    assert target.deleted is True
    assert target.deleted_by == s.admin.id
    assert db.session.query(ModLog).one().action == 'delete_user'


def test_ban_user_purging_passes_remove_data_for_a_remote_target_too(
        app, db_session, no_real_purge, redis_lock_only_double):
    """Other servers are told to remove the content wherever the account lives, not only for our own accounts."""
    s = _seed_ban_scenario(target_local=False)

    with _recording_task_selector() as calls:
        ban_user({'person_id': s.target.id, 'purge_content': True,
                  'ban_ip_address': False, 'reason': 'spam'},
                 SRC_API, bearer(s.admin))

    _key, kwargs = calls[0]
    assert kwargs['remove_data'] is True


def test_ban_user_purging_a_local_target_flashes_on_the_web(
        app, db_session, no_real_purge):
    """The website's form carries the admin's own choice about the CDN, ticked here."""
    s = _seed_ban_scenario(target_local=True)

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, purge=True, reason='spam',
                              flush=True), SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert no_real_purge == [(s.target.id, True)]
    assert flashed == [
        f'{s.target.display_name()} has been banned, deleted and all their '
        f'content deleted. This might take a few minutes.']


def test_ban_user_on_the_web_purges_without_the_cdn_when_the_box_is_left_clear(
        app, db_session, no_real_purge):
    s = _seed_ban_scenario(target_local=True)

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, purge=True, reason='spam', flush=False), SRC_WEB, None)

    assert no_real_purge == [(s.target.id, False)]


def test_ban_user_purging_a_remote_target_flashes_the_shorter_message(
        app, db_session, no_real_purge, redis_lock_only_double):
    """The remote message leaves out "This might take a few minutes." Comparing it whole catches a swapped pair."""
    s = _seed_ban_scenario(target_local=False)

    # Read before the ban: the purge marks the account deleted in a session of its own, and the message keeps the name
    name = s.target.display_name()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, purge=True, reason='spam'),
                     SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == [
        f'{name} has been banned, deleted and all their '
        f'content deleted.']


def test_ban_user_purging_an_instance_admin_warns_first(
        app, db_session, no_real_purge, redis_lock_only_double):
    """An admin of a remote instance is an InstanceRole row, not one of our roles, so the role warning must not appear.
    The whole list is compared to catch an extra or repeated message.
    """
    s = _seed_ban_scenario(target_local=False)
    db.session.add(InstanceRole(instance_id=s.target.instance_id,
                                user_id=s.target.id, role='admin'))
    db.session.commit()

    # Read before the ban: the purge marks the account deleted in a session of its own, and the message keeps the name
    name = s.target.display_name()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, purge=True, reason='spam'),
                     SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == [
        'Purged user was a remote instance admin.',
        f'{name} has been banned, deleted and all their '
        f'content deleted.']


def test_ban_user_purging_a_role_holder_warns_about_permissions(
        app, db_session, no_real_purge, redis_lock_only_double):
    """The target has no InstanceRole, so this warning must come without the instance admin one."""
    s = _seed_ban_scenario(target_local=False)
    from app.models import role_grant
    role = staff_role()   # a role holder, not an Admin: only an Admin may ban an Admin
    db.session.execute(role_grant.insert().values(user_id=s.target.id,
                                                 role_id=role.id))
    db.session.commit()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, purge=True, reason='spam'),
                     SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert 'Purged user with role permissions.' in flashed
    assert 'Purged user was a remote instance admin.' not in flashed


def test_ban_user_purging_via_the_api_does_not_warn(
        app, db_session, no_real_purge, redis_lock_only_double):
    """The target would earn the instance admin warning on the website. The modlog row shows the purge branch ran."""
    s = _seed_ban_scenario(target_local=False)
    db.session.add(InstanceRole(instance_id=s.target.instance_id,
                                user_id=s.target.id, role='admin'))
    db.session.commit()

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': True,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == []
    assert db.session.query(ModLog).one().action == 'delete_user'


def test_ban_user_purging_a_local_target_via_the_api_does_not_flash(
        app, db_session, no_real_purge):
    """The recorded purge shows the branch that flashes on the website was taken."""
    s = _seed_ban_scenario(target_local=True)

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': True,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == []
    assert no_real_purge == [(s.target.id, True)]


def test_ban_user_purging_a_remote_target_via_the_api_does_not_flash(
        app, db_session, no_real_purge, redis_lock_only_double):
    """The modlog row shows the purge branch, which flashes on the website, was taken."""
    s = _seed_ban_scenario(target_local=False)

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': True,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == []
    assert db.session.query(ModLog).one().action == 'delete_user'


def test_ban_user_without_purge_warns_about_an_instance_admin_too(
        app, db_session):
    """The instance admin warning does not replace the plain message, as the role warning does: this target holds no
    role of ours, so both appear.
    """
    s = _seed_ban_scenario()
    db.session.add(InstanceRole(instance_id=s.target.instance_id,
                                user_id=s.target.id, role='admin'))
    db.session.commit()

    with web_ctx(app, s.admin):
        with _recording_task_selector():
            ban_user(_BanForm(s.target.id, reason='spam'), SRC_WEB, None)
        flashed = [message for _category, message in
                   flask_session.get('_flashes', [])]

    assert flashed == [
        'Banned user was a remote instance admin.',
        f'{s.target.display_name()} has been banned.']


def test_ban_user_purging_a_remote_target_deletes_the_targets_posts_and_replies(
        app, db_session, no_real_purge, redis_lock_only_double):
    """The real `User.purge_content` runs: marking the account deleted would not touch its posts and replies."""
    s = _seed_ban_scenario(target_local=False)
    assert s.target.is_local() is False
    community = make_community()
    post = make_post(community, s.target, ap_id='https://remote.example/post/1')
    reply = make_post_reply(post, s.target)

    with app.test_request_context('/'):
        with _recording_task_selector():
            ban_user({'person_id': s.target.id, 'purge_content': True,
                      'ban_ip_address': False, 'reason': 'spam'},
                     SRC_API, bearer(s.admin))

    db.session.expire_all()
    assert no_real_purge == []
    assert db.session.get(Post, post.id).deleted is True
    assert db.session.get(PostReply, reply.id).deleted is True
