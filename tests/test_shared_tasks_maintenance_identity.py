"""The second half of `monitor_healthy_instances`: the admin roles and custom emoji of Lemmy, PieFed and Pylova
instances, and the admin roles of Mbin ones. The first half is in `test_shared_tasks_maintenance_health.py`.

The `software` of an instance decides which part runs. The first half always runs before it, so `_quiet_http_half` keeps
it quiet: it only adds two failures, as an instance that doesn't answer gets.

An error in these parts is swallowed and counted as one more failure. So several tests that expect something to be
skipped also check that `failures` rose by exactly two: more would mean a crash, not a skip.
"""

from datetime import timedelta

import httpx
import pytest

from app import db
from app.models import Emoji, Instance, InstanceRole, User, utcnow
from app.shared.tasks.maintenance import monitor_healthy_instances
from tests.factories import make_instance, make_user


class _Recorder:
    """Replacement for a function that remembers its calls as `(args, kwargs)` pairs in `calls` and returns `result`."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def _response(status_code=200, payload=None):
    """A real `httpx.Response`, because the task parses and closes it."""
    if payload is None:
        return httpx.Response(status_code=status_code)
    return httpx.Response(status_code=status_code, json=payload)


def _seed_instance(domain, software='mastodon'):
    """Create an instance that the task will look at.

    It skips the instances we host, and in an empty database id 1 counts as ours. So a dormant, gone instance, which the
    task ignores, is created first to take that id.
    """
    if db.session.query(Instance).filter_by(domain='reserved-id-one.example').first() is None:
        reserved = Instance(domain='reserved-id-one.example', software='mastodon')
        reserved.dormant = True
        reserved.gone_forever = True
        reserved.start_trying_again = utcnow() + timedelta(days=365)
        db.session.add(reserved)
        db.session.commit()
    return make_instance(domain, software=software)


def _quiet_http_half(monkeypatch):
    """Answer every nodeinfo request with a 404. That adds two failures, which leaves the instance online."""
    monkeypatch.setattr(
        'app.shared.tasks.maintenance.get_request_instance',
        lambda *args, **kwargs: _response(404))


def _site_payload(*actor_ids, emojis=None):
    """The body of a Lemmy `/api/v3/site` answer: admins and, optionally, custom emoji."""
    return {
        'admins': [{'person': {'actor_id': a}} for a in actor_ids],
        'custom_emojis': emojis if emojis is not None else [],
    }


def _emoji(shortcode, url='https://peer.example/e.png', category='cat', keywords=('happy',)):
    """One entry for the `emojis` of `_site_payload`."""
    return {
        'custom_emoji': {'shortcode': shortcode, 'image_url': url, 'category': category},
        'keywords': [{'keyword': k} for k in keywords],
    }


def _mbin_payload(*items):
    """The body of an Mbin `/api/users/admins` answer."""
    return {'items': list(items)}


def _lemmy(monkeypatch, payload, actor=None):
    """Answer the site request with `payload`, and resolve every admin's profile id to `actor`."""
    _quiet_http_half(monkeypatch)
    monkeypatch.setattr(
        'app.shared.tasks.maintenance.get_request',
        _Recorder(result=_response(200, payload)))
    monkeypatch.setattr(
        'app.shared.tasks.maintenance.find_actor_or_create',
        lambda profile_id, **kwargs: actor)


class TestTheTaskLevelHandler:
    """Errors are handled per instance, except one from the ban check, which reaches the task's own handler."""

    def test_a_raising_ban_check_rolls_back_and_re_raises(self, db_session, monkeypatch):
        """Celery must see the failure."""
        def _boom(domain):
            raise RuntimeError('ban check exploded')

        monkeypatch.setattr('app.shared.tasks.maintenance.instance_banned', _boom)
        _quiet_http_half(monkeypatch)
        _seed_instance('peer.example', software='lemmy')

        with pytest.raises(RuntimeError, match='ban check exploded'):
            monitor_healthy_instances()


class TestIdentityPhaseFailures:
    """What happens when the request for the admins fails."""

    def test_a_raising_request_does_not_end_the_whole_sweep(self, db_session, monkeypatch):
        """One instance that cannot be asked must not end the run for the others. More than two failures show that this
        part counted one too.
        """
        def _raise(*args, **kwargs):
            raise httpx.HTTPError('transport down')

        monkeypatch.setattr('app.shared.tasks.maintenance.get_request', _raise)
        _quiet_http_half(monkeypatch)
        for domain in ('one.example', 'two.example'):
            _seed_instance(domain, software='lemmy')

        monitor_healthy_instances()

        db.session.expire_all()
        touched = {i.domain for i in db.session.query(Instance).all() if i.failures > 2}
        assert touched == {'one.example', 'two.example'}


class TestLemmyAdminRoles:
    """The listed admins get an `InstanceRole`, and those no longer listed lose it."""

    def test_a_listed_admin_gets_an_instance_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        admin = make_user(instance, 'adminuser')
        _lemmy(monkeypatch, _site_payload(admin.ap_profile_id), actor=admin)

        monitor_healthy_instances()

        db.session.expire_all()
        roles = db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()
        assert {(r.user_id, r.role) for r in roles} == {(admin.id, 'admin')}

    def test_a_non_http_actor_id_is_skipped(self, db_session, monkeypatch):
        """The resolver's calls are checked, because an admin that could not be resolved would leave no role either."""
        _seed_instance('peer.example', software='lemmy')
        resolver = _Recorder(result=None)
        _quiet_http_half(monkeypatch)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request',
            _Recorder(result=_response(200, _site_payload('acct:admin@peer.example'))))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.find_actor_or_create', resolver)

        monitor_healthy_instances()

        assert resolver.calls == []

    def test_a_plain_http_profile_id_is_accepted(self, db_session, monkeypatch):
        """The other tests use https ids."""
        instance = _seed_instance('peer.example', software='lemmy')
        admin = make_user(instance, 'adminuser')
        # The scheme must match the listed id, or the new role is removed as stale in the same run.
        admin.ap_profile_id = f'http://{instance.domain}/users/adminuser'
        db.session.commit()
        _lemmy(monkeypatch, _site_payload(admin.ap_profile_id), actor=admin)

        monitor_healthy_instances()

        db.session.expire_all()
        roles = db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()
        assert {(r.user_id, r.role) for r in roles} == {(admin.id, 'admin')}

    def test_a_piefed_instance_gets_admin_roles_too(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='piefed')
        admin = make_user(instance, 'adminuser')
        _lemmy(monkeypatch, _site_payload(admin.ap_profile_id), actor=admin)

        monitor_healthy_instances()

        db.session.expire_all()
        roles = db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()
        assert {(r.user_id, r.role) for r in roles} == {(admin.id, 'admin')}

    def test_a_pylova_instance_gets_admin_roles_too(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='pylova')
        admin = make_user(instance, 'adminuser')
        _lemmy(monkeypatch, _site_payload(admin.ap_profile_id), actor=admin)

        monitor_healthy_instances()

        db.session.expire_all()
        roles = db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()
        assert {(r.user_id, r.role) for r in roles} == {(admin.id, 'admin')}

    def test_an_unresolvable_actor_creates_no_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        _lemmy(
            monkeypatch, _site_payload('https://peer.example/users/ghost'), actor=None)
        before = instance.failures

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0
        assert reloaded.failures == before + 2

    def test_an_existing_admin_is_not_added_twice(self, db_session, monkeypatch):
        """The primary key would refuse a second row for the same instance and user."""
        instance = _seed_instance('peer.example', software='lemmy')
        admin = make_user(instance, 'adminuser')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=admin.id, role='admin'))
        db.session.commit()
        before = instance.failures
        _lemmy(monkeypatch, _site_payload(admin.ap_profile_id), actor=admin)

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 1
        assert reloaded.failures == before + 2

    def test_a_non_200_site_response_creates_no_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        admin = make_user(instance, 'adminuser')
        _quiet_http_half(monkeypatch)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request',
            _Recorder(result=_response(503)))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.find_actor_or_create',
            lambda profile_id, **kwargs: admin)
        before = instance.failures

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0
        assert reloaded.failures == before + 2

    def test_an_admin_no_longer_listed_loses_the_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        staying = make_user(instance, 'staying')
        leaving = make_user(instance, 'leaving')
        for user in (staying, leaving):
            db.session.add(InstanceRole(
                instance_id=instance.id, user_id=user.id, role='admin'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload(staying.ap_profile_id), actor=staying)

        monitor_healthy_instances()

        db.session.expire_all()
        remaining = {
            r.user_id for r in
            db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()}
        assert remaining == {staying.id}

    def test_a_still_listed_admin_keeps_the_role(self, db_session, monkeypatch):
        """Without this, a task that removed every role would pass."""
        instance = _seed_instance('peer.example', software='lemmy')
        staying = make_user(instance, 'staying')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=staying.id, role='admin'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload(staying.ap_profile_id), actor=staying)

        monitor_healthy_instances()

        db.session.expire_all()
        remaining = {
            r.user_id for r in
            db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()}
        assert remaining == {staying.id}

    def test_an_admin_arrives_while_another_leaves_in_the_same_sweep(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        leaving = make_user(instance, 'leaving')
        arriving = make_user(instance, 'arriving')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=leaving.id, role='admin'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload(arriving.ap_profile_id), actor=arriving)

        monitor_healthy_instances()

        db.session.expire_all()
        remaining = {
            r.user_id for r in
            db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()}
        assert remaining == {arriving.id}

    def test_a_lemmy_instance_gone_dormant_this_sweep_is_not_queried(self, db_session, monkeypatch):
        """The first half makes the instance dormant during this very run, with its sixth failure."""
        get_request_recorder = _Recorder(result=_response(200, _site_payload()))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request', get_request_recorder)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            lambda *args, **kwargs: _response(404))
        instance = _seed_instance('peer.example', software='lemmy')
        instance.nodeinfo_href = 'https://peer.example/nodeinfo/2.0'
        instance.failures = 5
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert reloaded.dormant is True
        assert get_request_recorder.calls == []

    def test_another_instances_admin_role_is_untouched_by_this_sweep(self, db_session, monkeypatch):
        """The same user is an admin of both instances, and only `peer.example` is asked. Its removal must be limited to
        its own row.
        """
        instance = _seed_instance('peer.example', software='lemmy')
        other = _seed_instance('other.example', software='mastodon')
        admin = make_user(instance, 'adminuser')
        db.session.add(InstanceRole(instance_id=instance.id, user_id=admin.id, role='admin'))
        db.session.add(InstanceRole(instance_id=other.id, user_id=admin.id, role='admin'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload())

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id, user_id=admin.id).count() == 0
        assert db.session.query(InstanceRole).filter_by(
            instance_id=other.id, user_id=admin.id).count() == 1

    def test_a_non_admin_role_on_the_same_instance_survives(self, db_session, monkeypatch):
        """Everyone not listed is a candidate for removal, so only the role's name protects this row."""
        instance = _seed_instance('peer.example', software='lemmy')
        moderator = make_user(instance, 'moduser')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=moderator.id, role='moderator'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload())

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id, user_id=moderator.id, role='moderator').count() == 1


class TestLemmyCustomEmoji:
    """The custom emoji of the instance are refreshed. No constraint in the database prevents duplicates."""

    def test_a_new_emoji_is_created(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        _lemmy(monkeypatch, _site_payload(emojis=[
            _emoji('blobcat', url='https://peer.example/blob.png',
                   category='blobs', keywords=('happy', 'cat'))]))

        monitor_healthy_instances()

        db.session.expire_all()
        rows = db.session.query(Emoji).filter_by(instance_id=instance.id).all()
        assert len(rows) == 1
        assert rows[0].token == ':blobcat:'
        assert rows[0].url == 'https://peer.example/blob.png'
        assert rows[0].category == 'blobs'
        assert rows[0].aliases == 'happy cat'

    def test_an_existing_emoji_is_updated_not_duplicated(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='lemmy')
        db.session.add(Emoji(
            instance_id=instance.id, token=':blobcat:',
            url='https://peer.example/old.png', category='old', aliases='stale'))
        db.session.commit()
        _lemmy(monkeypatch, _site_payload(emojis=[
            _emoji('blobcat', url='https://peer.example/new.png',
                   category='blobs', keywords=('happy',))]))

        monitor_healthy_instances()

        db.session.expire_all()
        rows = db.session.query(Emoji).filter_by(instance_id=instance.id).all()
        assert len(rows) == 1
        assert rows[0].url == 'https://peer.example/new.png'
        assert rows[0].category == 'blobs'
        assert rows[0].aliases == 'happy'

    def test_the_emoji_refresh_does_not_commit_once_per_emoji(self, db_session, monkeypatch):
        """The other server controls the length of the list, so the number of commits must not grow with it."""
        from sqlalchemy.orm import Session as _Session

        def commits_for(emojis):
            db.session.query(Emoji).delete()
            db.session.commit()
            count = [0]

            def _make():
                session = _Session(bind=db.engine)
                real_commit = session.commit

                def commit():
                    count[0] += 1
                    return real_commit()

                session.commit = commit
                return session

            monkeypatch.setattr('app.shared.tasks.maintenance.get_task_session', _make)
            _lemmy(monkeypatch, _site_payload(emojis=emojis))
            monitor_healthy_instances()
            return count[0]

        instance = _seed_instance('peer.example', software='lemmy')
        one = commits_for([_emoji('a')])
        three = commits_for([_emoji('a'), _emoji('b'), _emoji('c')])

        assert three == one
        db.session.expire_all()
        assert db.session.query(Emoji).filter_by(instance_id=instance.id).count() == 3

    def test_a_banned_domain_skips_the_emoji_refresh(self, db_session, monkeypatch):
        """The ban check runs twice: first for the whole instance, then for the emoji alone. Only the second answers yes
        here, so the admins are still handled.
        """
        instance = _seed_instance('peer.example', software='lemmy')
        _lemmy(monkeypatch, _site_payload(emojis=[_emoji('blobcat')]))
        calls = {'count': 0}

        def _banned_after_loop_gate(domain):
            calls['count'] += 1
            return calls['count'] > 1

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.instance_banned', _banned_after_loop_gate)

        monitor_healthy_instances()

        assert calls['count'] >= 2
        db.session.expire_all()
        assert db.session.query(Emoji).filter_by(instance_id=instance.id).count() == 0

    def test_a_non_200_does_not_invalidate_the_emoji_cache(self, db_session, monkeypatch):
        """The call is recorded because the tests run without a cache. An error from one instance must not drop
        everyone's cached emoji.
        """
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.forget_emoji', recorder)
        _quiet_http_half(monkeypatch)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request',
            _Recorder(result=_response(404)))
        _seed_instance('peer.example', software='lemmy')

        monitor_healthy_instances()

        assert recorder.calls == []

    def test_a_200_does_invalidate_the_emoji_cache(self, db_session, monkeypatch):
        """Without this, never dropping the cache would pass."""
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.forget_emoji', recorder)
        _seed_instance('peer.example', software='lemmy')
        _lemmy(monkeypatch, _site_payload(emojis=[_emoji('blobcat')]))

        monitor_healthy_instances()

        assert len(recorder.calls) == 1


class TestMbinAdminRoles:
    """The listed admins and global moderators get an `InstanceRole`, and those no longer listed lose it. Unlike for
    Lemmy, only users we already know can get one: the answer holds too little to create them.
    """

    def _mbin(self, monkeypatch, payload):
        _quiet_http_half(monkeypatch)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request',
            _Recorder(result=_response(200, payload)))

    def test_a_listed_admin_gets_an_instance_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        admin = make_user(instance, 'adminuser')
        self._mbin(monkeypatch, _mbin_payload(
            {'username': 'adminuser', 'isAdmin': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        roles = db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()
        assert {r.user_id for r in roles} == {admin.id}

    def test_a_global_moderator_also_gets_the_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        admin = make_user(instance, 'moduser')
        self._mbin(monkeypatch, _mbin_payload(
            {'username': 'moduser', 'isGlobalModerator': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id, user_id=admin.id).count() == 1

    def test_a_plain_user_gets_no_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        make_user(instance, 'plainuser')
        self._mbin(monkeypatch, _mbin_payload({'username': 'plainuser'}))

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0

    def test_an_item_without_a_username_is_skipped(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        before = instance.failures
        self._mbin(monkeypatch, _mbin_payload({'isAdmin': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0
        assert reloaded.failures == before + 2

    def test_an_empty_username_is_skipped(self, db_session, monkeypatch):
        """A user with an empty name exists here, so looking the name up would find somebody."""
        instance = _seed_instance('peer.example', software='mbin')
        make_user(instance, '')
        self._mbin(monkeypatch, _mbin_payload({'username': '', 'isAdmin': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0

    def test_an_unknown_username_gets_no_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        self._mbin(monkeypatch, _mbin_payload(
            {'username': 'stranger', 'isAdmin': True}))
        before = instance.failures

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0
        assert reloaded.failures == before + 2

    def test_an_admin_no_longer_listed_loses_the_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        staying = make_user(instance, 'staying')
        leaving = make_user(instance, 'leaving')
        for user in (staying, leaving):
            db.session.add(InstanceRole(
                instance_id=instance.id, user_id=user.id, role='admin'))
        db.session.commit()
        self._mbin(monkeypatch, _mbin_payload(
            {'username': 'staying', 'isAdmin': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        remaining = {
            r.user_id for r in
            db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()}
        assert remaining == {staying.id}

    def test_a_still_listed_admin_keeps_the_role(self, db_session, monkeypatch):
        """Without this, a task that removed every role would pass."""
        instance = _seed_instance('peer.example', software='mbin')
        staying = make_user(instance, 'staying')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=staying.id, role='admin'))
        db.session.commit()
        self._mbin(monkeypatch, _mbin_payload(
            {'username': 'staying', 'isAdmin': True}))

        monitor_healthy_instances()

        db.session.expire_all()
        remaining = {
            r.user_id for r in
            db.session.query(InstanceRole).filter_by(instance_id=instance.id).all()}
        assert remaining == {staying.id}

    def test_a_non_200_admins_response_creates_no_role(self, db_session, monkeypatch):
        instance = _seed_instance('peer.example', software='mbin')
        make_user(instance, 'adminuser')
        _quiet_http_half(monkeypatch)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request',
            _Recorder(result=_response(503)))
        before = instance.failures

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id).count() == 0
        assert reloaded.failures == before + 2

    def test_a_mbin_instance_gone_dormant_this_sweep_is_not_queried(self, db_session, monkeypatch):
        """The first half makes the instance dormant during this very run, with its sixth failure."""
        get_request_recorder = _Recorder(result=_response(200, _mbin_payload()))
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request', get_request_recorder)
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.get_request_instance',
            lambda *args, **kwargs: _response(404))
        instance = _seed_instance('peer.example', software='mbin')
        instance.nodeinfo_href = 'https://peer.example/nodeinfo/2.0'
        instance.failures = 5
        db.session.commit()

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert reloaded.dormant is True
        assert get_request_recorder.calls == []

    def test_another_instances_admin_role_is_untouched_by_this_sweep(self, db_session, monkeypatch):
        """The same user is an admin of both instances, and only `peer.example` is asked. Its removal must be limited to
        its own row.
        """
        instance = _seed_instance('peer.example', software='mbin')
        other = _seed_instance('other.example', software='mastodon')
        admin = make_user(instance, 'adminuser')
        db.session.add(InstanceRole(instance_id=instance.id, user_id=admin.id, role='admin'))
        db.session.add(InstanceRole(instance_id=other.id, user_id=admin.id, role='admin'))
        db.session.commit()
        self._mbin(monkeypatch, _mbin_payload())

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id, user_id=admin.id).count() == 0
        assert db.session.query(InstanceRole).filter_by(
            instance_id=other.id, user_id=admin.id).count() == 1

    def test_a_non_admin_role_on_the_same_instance_survives(self, db_session, monkeypatch):
        """Everyone not listed is a candidate for removal, so only the role's name protects this row."""
        instance = _seed_instance('peer.example', software='mbin')
        moderator = make_user(instance, 'moduser')
        db.session.add(InstanceRole(
            instance_id=instance.id, user_id=moderator.id, role='moderator'))
        db.session.commit()
        self._mbin(monkeypatch, _mbin_payload())

        monitor_healthy_instances()

        db.session.expire_all()
        assert db.session.query(InstanceRole).filter_by(
            instance_id=instance.id, user_id=moderator.id, role='moderator').count() == 1


class TestMbinAdminRoleFailures:
    """What happens when the request for the admins fails."""

    def test_a_raising_request_is_caught_as_a_failure(self, db_session, monkeypatch):
        """The third failure is this part's own."""
        def _raise(*args, **kwargs):
            raise httpx.HTTPError('transport down')

        _quiet_http_half(monkeypatch)
        monkeypatch.setattr('app.shared.tasks.maintenance.get_request', _raise)
        instance = _seed_instance('peer.example', software='mbin')
        before = instance.failures

        monitor_healthy_instances()

        db.session.expire_all()
        reloaded = db.session.query(Instance).filter_by(domain='peer.example').first()
        assert reloaded.failures == before + 3
