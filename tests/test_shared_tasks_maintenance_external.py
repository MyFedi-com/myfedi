"""The scheduled tasks that reach beyond the database: `delete_from_s3`, `clean_up_tmp`,
`add_remote_community_from_post`, `add_remote_communities` and `refresh_instance_chooser`.

Helpers of other modules are replaced by recorders in the task's own module, so the tests check what was handed over.

To simulate a failed connection, a test replaces `get_request` as a whole.

`clean_up_tmp` is given a scratch directory, so that no test touches the real `app/static/tmp`.
"""

import json
import os
import re
import tempfile
import time
from types import SimpleNamespace

import httpx
import pytest

from app import db
from app.models import InstanceChooser
from app.utils import set_setting
from app.shared.tasks.maintenance import (
    add_remote_communities, add_remote_community_from_post, clean_up_tmp,
    refresh_instance_chooser,
)
from app.shared.tasks.s3 import delete_from_s3


class _Recorder:
    """Replacement for a function that remembers its calls as `(args, kwargs)` pairs in `calls` and returns `result`."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


class _StubS3:
    """Stands in for a boto3 S3 client. It records `delete_objects` and `close`, and can be told to fail the delete."""

    def __init__(self, raise_on_delete=None):
        self.deleted = []
        self.closed = False
        self.raise_on_delete = raise_on_delete

    def delete_objects(self, **kwargs):
        self.deleted.append(kwargs)
        if self.raise_on_delete:
            raise self.raise_on_delete

    def close(self):
        self.closed = True


class _StubBoto3Session:
    """Stands in for `boto3.session.Session`, returning a fixed client."""

    def __init__(self, client):
        self._client = client

    def __call__(self):
        return self

    def client(self, **kwargs):
        self.client_kwargs = kwargs
        return self._client


class TestDeleteFromS3:
    """A batch of keys is deleted from object storage, and the client is closed whatever happens."""

    def _patch_boto3(self, monkeypatch, client):
        """Replace `boto3` in the s3 task module, so that it hands out `client`. The returned object keeps the client's
        settings in `client_kwargs`.
        """
        stub = _StubBoto3Session(client)
        monkeypatch.setattr('app.shared.tasks.s3.boto3',
                            SimpleNamespace(session=SimpleNamespace(Session=stub)))
        return stub

    def test_the_keys_are_sent_as_a_delete_payload(self, db_session, monkeypatch):
        client = _StubS3()
        self._patch_boto3(monkeypatch, client)

        delete_from_s3(['a.png', 'b.png'])

        assert len(client.deleted) == 1
        payload = client.deleted[0]['Delete']
        assert [o['Key'] for o in payload['Objects']] == ['a.png', 'b.png']
        assert payload['Quiet'] is True

    def test_an_empty_list_still_issues_one_call(self, db_session, monkeypatch):
        """The task has no guard against an empty batch. This records what it does, not what it should do."""
        client = _StubS3()
        self._patch_boto3(monkeypatch, client)

        delete_from_s3([])

        assert client.deleted[0]['Delete']['Objects'] == []

    def test_the_client_is_closed_on_the_success_path(self, db_session, monkeypatch):
        client = _StubS3()
        self._patch_boto3(monkeypatch, client)

        delete_from_s3(['a.png'])

        assert client.closed is True

    def test_the_client_is_closed_when_the_delete_raises(self, db_session, monkeypatch):
        """An unclosed client leaks its connection pool."""
        client = _StubS3(raise_on_delete=RuntimeError('s3 is down'))
        self._patch_boto3(monkeypatch, client)

        with pytest.raises(RuntimeError, match='s3 is down'):
            delete_from_s3(['a.png'])

        assert client.closed is True

    def test_the_client_is_built_from_s3_config_and_targets_the_configured_bucket(
            self, db_session, monkeypatch, app):
        """Each setting has a value of its own, so that swapping any two of them fails."""
        monkeypatch.setitem(app.config, 'S3_REGION', 'test-region')
        monkeypatch.setitem(app.config, 'S3_ENDPOINT', 'https://s3.example.test')
        monkeypatch.setitem(app.config, 'S3_ACCESS_KEY', 'test-access-key')
        monkeypatch.setitem(app.config, 'S3_ACCESS_SECRET', 'test-access-secret')
        monkeypatch.setitem(app.config, 'S3_BUCKET', 'test-bucket')
        client = _StubS3()
        stub = self._patch_boto3(monkeypatch, client)

        delete_from_s3(['a.png'])

        assert stub.client_kwargs == {
            'service_name': 's3',
            'region_name': 'test-region',
            'endpoint_url': 'https://s3.example.test',
            'aws_access_key_id': 'test-access-key',
            'aws_secret_access_key': 'test-access-secret',
        }
        assert client.deleted[0]['Bucket'] == 'test-bucket'


class TestCleanUpTmp:
    """Media files older than a day are deleted from the temporary directory."""

    def _stale(self, directory, name, age_seconds):
        path = os.path.join(directory, name)
        with open(path, 'w') as fh:
            fh.write('x')
        old = time.time() - age_seconds
        os.utime(path, (old, old))
        return path

    def test_a_stale_image_is_removed(self, db_session):
        directory = tempfile.mkdtemp()
        path = self._stale(directory, 'old.jpg', 25 * 60 * 60)

        clean_up_tmp(directory)

        assert not os.path.exists(path)

    def test_a_recent_image_survives(self, db_session):
        directory = tempfile.mkdtemp()
        path = self._stale(directory, 'recent.jpg', 23 * 60 * 60)

        clean_up_tmp(directory)

        assert os.path.exists(path)

    def test_a_file_with_an_undeletable_extension_survives(self, db_session):
        directory = tempfile.mkdtemp()
        path = self._stale(directory, 'old.txt', 25 * 60 * 60)

        clean_up_tmp(directory)

        assert os.path.exists(path)

    def test_the_extension_check_is_case_insensitive(self, db_session):
        directory = tempfile.mkdtemp()
        path = self._stale(directory, 'OLD.JPG', 25 * 60 * 60)

        clean_up_tmp(directory)

        assert not os.path.exists(path)

    def test_a_subdirectory_is_skipped(self, db_session, monkeypatch):
        """The removal attempts are recorded, because the directory would survive without the check too: removing it
        fails, and the task swallows that.
        """
        directory = tempfile.mkdtemp()
        nested = os.path.join(directory, 'sub.jpg')
        os.mkdir(nested)
        old = time.time() - 25 * 60 * 60
        os.utime(nested, (old, old))

        removed = []
        real_remove = os.remove

        def _record(path):
            removed.append(path)
            return real_remove(path)

        monkeypatch.setattr('app.shared.tasks.maintenance.os.remove', _record)

        clean_up_tmp(directory)

        assert removed == []
        assert os.path.isdir(nested)

    def test_a_missing_directory_returns_early(self, db_session):
        directory = tempfile.mkdtemp()
        os.rmdir(directory)

        clean_up_tmp(directory)

    def test_a_failed_unlink_is_swallowed(self, db_session, monkeypatch):
        """One file that cannot be removed must not stop the others from being cleaned up."""
        directory = tempfile.mkdtemp()
        path = self._stale(directory, 'locked.jpg', 25 * 60 * 60)

        def _refuse(_):
            raise PermissionError('nope')

        monkeypatch.setattr('app.shared.tasks.maintenance.os.remove', _refuse)

        clean_up_tmp(directory)

        assert os.path.exists(path)

    def test_the_default_directory_resolves_under_the_app_root(
            self, db_session, app, monkeypatch):
        """The default must not depend on the working directory. `os.path.exists` answers no, so the real directory is
        never touched.
        """
        seen = []

        def _exists(path):
            seen.append(path)
            return False

        monkeypatch.setattr('app.shared.tasks.maintenance.os.path.exists', _exists)

        clean_up_tmp()

        assert seen == [os.path.join(app.root_path, 'static', 'tmp')]


class TestAddRemoteCommunityFromPost:
    """The communities a post announces are looked up: the one its `url` names or, without a url, each `!name@server` in
    its body.
    """

    def test_a_post_with_a_url_yields_one_lookup(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)

        add_remote_community_from_post({'url': 'https://peer.example/c/books'})

        assert [c[0][0] for c in recorder.calls] == ['!books@peer.example']

    def test_a_post_without_a_url_scans_the_body(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)

        add_remote_community_from_post(
            {'body': 'try !books@peer.example and !film@other.example'})

        assert {c[0][0] for c in recorder.calls} == {
            '!books@peer.example', '!film@other.example'}

    def test_a_body_with_no_match_looks_up_nothing(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)

        add_remote_community_from_post({'body': 'nothing here'})

        assert recorder.calls == []

    def test_a_post_with_neither_url_nor_body_looks_up_nothing(self, db_session, monkeypatch):
        """Lemmy leaves `body` out of a post that has none."""
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)

        add_remote_community_from_post({'name': 'A title only'})

        assert recorder.calls == []

    def test_a_null_body_looks_up_nothing(self, db_session, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)

        add_remote_community_from_post({'body': None})

        assert recorder.calls == []

    def test_a_community_on_this_instance_is_skipped(self, db_session, monkeypatch, app):
        recorder = _Recorder()
        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', recorder)
        local = f"!books@{app.config['SERVER_NAME']}"

        add_remote_community_from_post({'body': f'see {local}'})

        assert recorder.calls == []

    def test_a_failing_lookup_is_swallowed(self, db_session, monkeypatch):
        """The recorded call shows that the lookup was reached."""
        called = []

        def _raise(*args, **kwargs):
            called.append(args[0])
            raise RuntimeError('lookup exploded')

        monkeypatch.setattr('app.shared.tasks.maintenance.search_for_community', _raise)

        add_remote_community_from_post({'body': '!books@peer.example'})

        assert called == ['!books@peer.example']


class TestAddRemoteCommunities:
    """New communities are imported from a remote listing of posts that announce them. The id of the last imported post
    is kept in a setting, so that no post is imported twice.
    """

    LISTING = 'https://lemmy.world/api/v3/post/list'

    def _posts(self, *posts):
        return {'posts': [{'post': p} for p in posts]}

    def test_a_new_post_is_handed_over_and_recorded(self, db_session, monkeypatch, http_mock):
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)
        http_mock.get(url__startswith=self.LISTING).respond(
            200, json=self._posts({'id': 7, 'featured_community': False,
                                   'url': 'https://peer.example/c/books'}))

        add_remote_communities()

        assert [c[0][0]['id'] for c in recorder.calls] == [7]
        from app.utils import get_setting
        assert get_setting('last_successful_import', 0) == 7

    def test_a_stickied_post_is_skipped(self, db_session, monkeypatch, http_mock):
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)
        http_mock.get(url__startswith=self.LISTING).respond(
            200, json=self._posts({'id': 8, 'featured_community': True,
                                   'url': 'https://peer.example/c/books'}))

        add_remote_communities()

        assert recorder.calls == []

    def test_an_already_imported_post_is_skipped(self, db_session, monkeypatch, http_mock):
        from app.utils import set_setting
        set_setting('last_successful_import', 20)
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)
        http_mock.get(url__startswith=self.LISTING).respond(
            200, json=self._posts({'id': 15, 'featured_community': False,
                                   'url': 'https://peer.example/c/books'}))

        add_remote_communities()

        assert recorder.calls == []

    def test_a_non_200_response_does_nothing(self, db_session, monkeypatch, http_mock):
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)
        http_mock.get(url__startswith=self.LISTING).respond(503)

        add_remote_communities()

        assert recorder.calls == []

    def test_a_transport_failure_is_swallowed(self, db_session, monkeypatch):
        def _raise(*args, **kwargs):
            raise httpx.HTTPError('simulated transport failure')

        monkeypatch.setattr('app.shared.tasks.maintenance.get_request', _raise)
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)

        add_remote_communities()

        assert recorder.calls == []

    def test_posts_are_processed_oldest_first(self, db_session, monkeypatch, http_mock):
        """The listing comes newest first. Taken in that order, the first post would set the mark too high and the older
        ones would be skipped.
        """
        recorder = _Recorder()
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.add_remote_community_from_post', recorder)
        http_mock.get(url__startswith=self.LISTING).respond(
            200, json=self._posts(
                {'id': 9, 'featured_community': False, 'url': 'https://peer.example/c/b'},
                {'id': 8, 'featured_community': False, 'url': 'https://peer.example/c/a'}))

        add_remote_communities()

        assert [c[0][0]['id'] for c in recorder.calls] == [8, 9]


class TestRefreshInstanceChooser:
    """The table of instances offered to new members is rebuilt from a main list, by asking each listed instance to
    describe itself.

    Failures are swallowed for the list and for each instance, so a mistyped or missing route does not fail a test here:
    it takes the failure path. Register every route a test needs. The instances are asked in random order, so only the
    resulting rows are checked.
    """

    OBSERVER = re.compile(r'https://piefed\.social/static/media/known_instances\.json\?cache_bust=.*')

    def _nodes(self, *domains):
        return [{'domain': d, 'uptime_alltime': 99, 'monthsmonitored': 12} for d in domains]

    def _chooser(self):
        """`newbie_friendly` is False because True is both the column default and the task's fallback, so it would not
        show that the value was read.
        """
        return {'nsfw': False, 'newbie_friendly': False, 'name': 'Peer'}

    def test_a_listed_domain_gets_a_row(self, db_session, http_mock):
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        rows = db.session.query(InstanceChooser).all()
        assert {r.domain for r in rows} == {'peer.example'}

    def test_the_uptime_is_folded_into_the_stored_data(self, db_session, http_mock):
        """The uptime is stored as a string."""
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        row = db.session.query(InstanceChooser).filter_by(domain='peer.example').first()
        assert row.data['uptime'] == '99'
        assert 'monthsmonitored' not in row.data

    def test_an_existing_row_is_updated_rather_than_duplicated(self, db_session, http_mock):
        """Both flags start out opposite to what the instance answers, which shows that they are updated."""
        db.session.add(InstanceChooser(domain='peer.example', nsfw=True, newbie_friendly=True))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        rows = db.session.query(InstanceChooser).filter_by(domain='peer.example').all()
        assert len(rows) == 1
        assert rows[0].nsfw is False
        assert rows[0].newbie_friendly is False

    def test_a_chooser_404_removes_an_existing_row(self, db_session, http_mock):
        db.session.add(InstanceChooser(domain='peer.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(404)

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='peer.example').first() is None

    def test_a_chooser_404_with_no_existing_row_logs_nothing(
            self, db_session, http_mock, monkeypatch, app):
        """Only the log can show that no delete was attempted: a failed one would be caught and logged, and would leave
        the same rows.
        """
        recorder = []
        monkeypatch.setattr(
            app.logger, 'warning', lambda *a, **kw: recorder.append((a, kw)))
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(404)

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='peer.example').first() is None
        assert recorder == []

    def test_a_domain_the_observer_dropped_is_pruned(self, db_session, http_mock):
        db.session.add(InstanceChooser(domain='gone.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        assert {r.domain for r in db.session.query(InstanceChooser).all()} == {'peer.example'}

    def test_a_connection_failure_deletes_an_existing_row_and_continues(
            self, db_session, http_mock, monkeypatch):
        """`down.example` has a row to delete, `newly-down.example` has none, and `peer.example` shows that the run goes
        on. It uses the real `get_request`.
        """
        class _SimulatedOutage(Exception):
            pass

        from app.utils import get_request as _real_get_request

        def _get_request(uri, *args, **kwargs):
            if 'down' in uri:
                raise _SimulatedOutage('simulated-instance-chooser-outage')
            return _real_get_request(uri, *args, **kwargs)

        monkeypatch.setattr('app.shared.tasks.maintenance.get_request', _get_request)
        db.session.add(InstanceChooser(domain='down.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(
            200, json=self._nodes('down.example', 'newly-down.example', 'peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='down.example').first() is None
        assert db.session.query(InstanceChooser).filter_by(
            domain='newly-down.example').first() is None
        assert {r.domain for r in db.session.query(InstanceChooser).all()} == {'peer.example'}

    def test_a_language_in_the_document_is_resolved(self, db_session, http_mock, monkeypatch):
        recorder = _Recorder(result=type('L', (), {'id': 42})())
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.find_language_or_create', recorder)
        doc = self._chooser()
        doc['language'] = {'id': 1, 'code': 'en', 'name': 'English'}
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=doc)

        refresh_instance_chooser()

        db.session.expire_all()
        row = db.session.query(InstanceChooser).filter_by(domain='peer.example').first()
        assert row.language_id == 42
        assert recorder.calls[0][0] == ('en', 'English')

    def test_a_language_without_an_id_is_not_resolved(
            self, db_session, http_mock, monkeypatch):
        recorder = _Recorder(result=type('L', (), {'id': 42})())
        monkeypatch.setattr(
            'app.shared.tasks.maintenance.find_language_or_create', recorder)
        doc = self._chooser()
        doc['language'] = {'code': 'en', 'name': 'English'}
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=doc)

        refresh_instance_chooser()

        db.session.expire_all()
        row = db.session.query(InstanceChooser).filter_by(domain='peer.example').first()
        assert row.language_id is None
        assert recorder.calls == []

    def test_an_observer_non_200_returns_early(self, db_session, http_mock):
        db.session.add(InstanceChooser(domain='kept.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(503)

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='kept.example').first() is not None

    def test_an_unreachable_observer_returns_early_and_keeps_the_rows(self, db_session, http_mock):
        """An outage of the main list must neither stop the rest of the maintenance nor remove the rows of the last good
        run.
        """
        db.session.add(InstanceChooser(domain='kept.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).mock(side_effect=httpx.ConnectError(
            '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol'))

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='kept.example').first() is not None

    def test_a_malformed_observer_response_returns_early(self, db_session, http_mock):
        """The answer is JSON, but not a list of nodes."""
        db.session.add(InstanceChooser(domain='kept.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, json={'unexpected': True})

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='kept.example').first() is not None

    def test_an_answer_that_is_not_json_returns_early(self, db_session, http_mock):
        db.session.add(InstanceChooser(domain='kept.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, content=b'<html>not json</html>')

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(domain='kept.example').first() is not None

    def test_a_crawling_instance_rebuilds_its_list_after_a_run(self, app, db_session, http_mock, monkeypatch):
        """An instance that serves the main list rebuilds it after reading its own."""
        set_setting('crawl_known_instances', True)
        rebuilt = []
        monkeypatch.setattr('app.shared.tasks.maintenance.build_instance_list.delay', lambda: rebuilt.append(True))
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(200, json=self._chooser())

        refresh_instance_chooser()

        assert rebuilt == [True]

    @pytest.mark.parametrize('main_list, rebuilds', [('ours', True), ('piefed.social', False)])
    def test_a_main_list_that_is_down_is_rebuilt_only_by_the_instance_serving_it(
            self, app, db_session, http_mock, monkeypatch, main_list, rebuilds):
        set_setting('crawl_known_instances', True)
        name = app.config['SERVER_NAME'] if main_list == 'ours' else main_list
        set_setting('main_instance_list', name)
        rebuilt = []
        monkeypatch.setattr('app.shared.tasks.maintenance.build_instance_list.delay', lambda: rebuilt.append(True))
        # the test instance's .local name is refused as a fetch target, so the list's answer is stubbed
        monkeypatch.setattr('app.shared.tasks.maintenance.get_request', lambda url, *a, **k: httpx.Response(503))

        refresh_instance_chooser()

        assert rebuilt == ([True] if rebuilds else [])

    def test_a_node_without_a_domain_is_skipped(self, db_session, http_mock):
        """The next node must still be processed."""
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=[{'unexpected': True}] + self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(200, json=self._chooser())

        refresh_instance_chooser()

        db.session.expire_all()
        assert {r.domain for r in db.session.query(InstanceChooser).all()} == {'peer.example'}

    def test_a_failure_after_a_200_response_deletes_an_existing_row(
            self, db_session, http_mock, monkeypatch):
        """The failure comes while the answer is being stored, not from the request. It is a RuntimeError, so catching a
        narrower type would fail here.
        """
        db.session.add(InstanceChooser(domain='peer.example'))
        db.session.commit()

        def _boom(*args, **kwargs):
            raise RuntimeError('language lookup exploded')

        monkeypatch.setattr(
            'app.shared.tasks.maintenance.find_language_or_create', _boom)
        doc = self._chooser()
        doc['language'] = {'id': 1, 'code': 'en', 'name': 'English'}
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=doc)

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='peer.example').first() is None

    def test_a_failure_after_a_200_response_with_no_existing_row_is_a_no_op(
            self, db_session, http_mock):
        """The answer is not JSON, so it fails before the task creates a row, and there is nothing to delete."""
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, content=b'not valid json')

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(
            domain='peer.example').first() is None

    def test_one_domains_database_failure_drops_only_that_domain(self, db_session, http_mock):
        """Each domain is written in a savepoint of its own. `nsfw` is not a boolean here, which the database refuses.
        """
        db.session.add(InstanceChooser(domain='gone.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(
            200, json=self._nodes('peer.example', 'bad.example'))
        http_mock.get('https://peer.example/api/alpha/site/instance_chooser').respond(
            200, json=self._chooser())
        http_mock.get('https://bad.example/api/alpha/site/instance_chooser').respond(
            200, json={'nsfw': 'not a boolean', 'name': 'Bad'})

        refresh_instance_chooser()

        db.session.expire_all()
        assert {r.domain for r in db.session.query(InstanceChooser).all()} == {'peer.example'}

    def test_an_endless_observer_answer_ends_the_task_instead_of_pinning_it(self, db_session, http_mock):
        """`get_request` caps the size of an answer, so an endless one ends up as invalid JSON instead of holding the
        worker.
        """
        db.session.add(InstanceChooser(domain='kept.example'))
        db.session.commit()
        http_mock.get(url__regex=self.OBSERVER).respond(200, content=(b'[{"domain": ' * 10000 for _ in iter(int, 1)))

        refresh_instance_chooser()

        db.session.expire_all()
        assert db.session.query(InstanceChooser).filter_by(domain='kept.example').first() is not None

    def test_a_failure_inside_the_task_propagates(self, db_session, monkeypatch, http_mock):
        """`random.shuffle` runs before the instances are asked. A failure later on would be swallowed for that one
        instance.
        """
        def _boom(*args, **kwargs):
            raise RuntimeError('the task itself failed')

        monkeypatch.setattr('app.shared.tasks.maintenance.random.shuffle', _boom)
        http_mock.get(url__regex=self.OBSERVER).respond(200, json=self._nodes('peer.example'))

        with pytest.raises(RuntimeError, match='the task itself failed'):
            refresh_instance_chooser()
