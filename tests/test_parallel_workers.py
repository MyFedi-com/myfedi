"""The wiring that lets the suite run on several workers at once.

`run_tests.sh` passes `-n <workers> --dist loadgroup` for a whole-suite run, and tests/conftest.py gives each worker its
own database and pair of Redis databases. The per-test teardown deletes every row and resets every sequence, so two
workers on one database would wipe each other's rows mid-test.

Creating the databases and distributing the tests are exercised by every parallel run, so only the pure parts of that
wiring are tested here. Also here: which runs get workers, and scans for tests that write to the shared app's config or
patch a `current_app` proxy bare.
"""
from pathlib import Path

import pytest

from tests import private_static
from tests.conftest import (MAX_XDIST_WORKERS, REDIS_DBS_PER_WORKER,
                            SHARED_STATIC_GROUP, SHARED_STATIC_MODULES, WorkerGroupScheduling,
                            is_disposable_database_url, pytest_xdist_make_scheduler, touches_shared_static,
                            worker_database_url, worker_group, worker_index, worker_redis_url)

DATABASE = 'postgresql+psycopg2://pyfedi:pyfedi@test-db:5432/pyfedi_test'
REDIS = 'redis://test-redis:6379/1'


class TestNamingAWorker:
    def test_the_first_worker(self):
        assert worker_index('gw0') == 0

    def test_a_later_one(self):
        assert worker_index('gw11') == 11

    def test_a_serial_run_has_no_index(self):
        assert worker_index(None) is None

    def test_a_name_with_no_digits_is_not_a_worker(self):
        """xdist calls the controller 'master'. If that mapped to 0, `build_worker_database` would drop gw0's database
        while gw0 is using it.
        """
        assert worker_index('master') is None

    def test_a_process_that_is_not_a_worker_keeps_the_shared_database(self):
        assert worker_database_url(DATABASE, 'master') == DATABASE
        assert worker_redis_url(REDIS, 'master', 0) == REDIS


class TestTheTemplateIsNeverTheTarget:
    """`build_worker_database` drops the database it builds. Pointed at the template, it would delete what every
    worker copies from.
    """

    def test_it_refuses_to_rebuild_the_template(self):
        from tests.conftest import build_worker_database

        with pytest.raises(RuntimeError, match='refusing to rebuild'):
            build_worker_database(DATABASE, DATABASE)

    def test_it_refuses_even_when_the_hosts_differ(self):
        from tests.conftest import build_worker_database

        with pytest.raises(RuntimeError, match='refusing to rebuild'):
            build_worker_database(
                'postgresql+psycopg2://u:p@elsewhere:5432/pyfedi_test', DATABASE)


class TestTheDatabaseEachWorkerGets:
    def test_each_worker_gets_its_own(self):
        first = worker_database_url(DATABASE, 'gw0')
        second = worker_database_url(DATABASE, 'gw1')
        assert first != second
        assert first.endswith('/pyfedi_gw0_test')
        assert second.endswith('/pyfedi_gw1_test')

    def test_the_server_is_the_same_one(self):
        assert worker_database_url(DATABASE, 'gw0').startswith(
            'postgresql+psycopg2://pyfedi:pyfedi@test-db:5432/')

    def test_a_serial_run_keeps_the_database_it_was_given(self):
        assert worker_database_url(DATABASE, None) == DATABASE

    def test_no_url_at_all(self):
        assert worker_database_url(None, 'gw0') is None

    def test_the_name_still_ends_test(self):
        """The teardown deletes every row, and `is_disposable_database_url` only lets it run on a name that ends in
        `test`. That is why the worker's index goes in the middle.
        """
        for worker in ('gw0', 'gw3', 'gw11'):
            url = worker_database_url(DATABASE, worker)
            assert is_disposable_database_url(url), url

    def test_a_database_whose_name_does_not_end_test_is_still_suffixed(self):
        url = worker_database_url(
            'postgresql+psycopg2://u:p@host:5432/something', 'gw2')
        assert url.endswith('/something_gw2_test')


class TestTheRedisDatabasesEachWorkerGets:
    def test_the_two_a_worker_takes_are_its_own(self):
        broker = worker_redis_url(REDIS, 'gw0', 0)
        cache = worker_redis_url(REDIS, 'gw0', 1)
        assert broker.endswith('/2')
        assert cache.endswith('/3')

    def test_no_two_workers_share_one(self):
        seen = set()
        for index in range(MAX_XDIST_WORKERS):
            for offset in range(REDIS_DBS_PER_WORKER):
                seen.add(worker_redis_url(REDIS, f'gw{index}', offset))
        assert len(seen) == MAX_XDIST_WORKERS * REDIS_DBS_PER_WORKER

    def test_none_of_them_is_one_a_serial_run_uses(self):
        """.env.test uses 0 for Celery and 1 for the cache. A serial run afterwards would read whatever a parallel run
        left there.
        """
        for index in range(MAX_XDIST_WORKERS):
            for offset in range(REDIS_DBS_PER_WORKER):
                assert worker_redis_url(REDIS, f'gw{index}', offset)[-2:] not in \
                    ('/0', '/1')

    def test_the_last_worker_still_fits_in_redis(self):
        """Redis has 16 databases by default, numbered 0-15. run_tests.sh caps the worker count for the same reason."""
        last = worker_redis_url(REDIS, f'gw{MAX_XDIST_WORKERS - 1}',
                                REDIS_DBS_PER_WORKER - 1)
        assert int(last.rpartition('/')[2]) <= 15

    def test_the_server_is_the_same_one(self):
        assert worker_redis_url(REDIS, 'gw2', 0).startswith('redis://test-redis:6379/')

    def test_a_serial_run_keeps_the_database_it_was_given(self):
        assert worker_redis_url(REDIS, None, 0) == REDIS

    def test_no_url_at_all(self):
        assert worker_redis_url(None, 'gw0', 0) is None


class TestWhatHasToStayOnOneWorker:
    """`app/static/media`, `/tmp` and `/posts` are one directory each for the whole container, so the modules that
    name them share a group, unless each worker mounts its own (tests/private_static.py).
    """

    def test_a_module_that_writes_an_upload(self):
        assert touches_shared_static('tests/test_admin_upload_forms.py')

    def test_and_the_module_that_asserts_that_directory_is_clean(self):
        """On another worker, tests/test_admin_upload_forms.py would leave files that this module does not expect."""
        assert touches_shared_static('tests/test_admin_federation.py')

    def test_a_module_that_touches_nothing_shared(self):
        assert not touches_shared_static('tests/test_safe_order_by.py')

    def test_this_module_is_in_the_group_itself(self):
        """This module only names `app/static/` in its text. The detection is textual on purpose: a false match costs
        a little parallelism, and nobody has to judge whether a module really writes there.
        """
        assert touches_shared_static('tests/test_parallel_workers.py')

    def test_a_module_that_does_not_exist(self):
        assert not touches_shared_static('tests/test_no_such_module.py')

    def test_a_module_that_writes_there_through_app_code(self):
        """It names no path itself, so reading its source cannot find it. SHARED_STATIC_MODULES lists it instead."""
        assert touches_shared_static('tests/test_shared_user_bans.py')
        assert 'app/static/' not in \
            Path('tests/test_shared_user_bans.py').read_text(encoding='utf8')

    def test_every_module_in_that_list_still_exists(self):
        """A renamed module would leave a stale entry here and then run in parallel when it should not."""
        for module in sorted(SHARED_STATIC_MODULES):
            assert Path(module).is_file(), module

    def test_every_module_naming_that_directory_is_found(self):
        """The group is worked out from the source, so a new test that writes there joins it without anybody
        remembering to list it.
        """
        missed = [str(path) for path in sorted(Path('tests').glob('test_*.py'))
                  if 'app/static/' in path.read_text(encoding='utf8')
                  and not touches_shared_static(str(path))]
        assert missed == []

    def test_there_are_modules_in_the_group_at_all(self):
        """If the detection found nothing, the test above would still pass."""
        grouped = [path for path in sorted(Path('tests').glob('test_*.py'))
                   if touches_shared_static(str(path))]
        assert len(grouped) > 10


class TestTheScheduler:
    @pytest.fixture(autouse=True)
    def one_static_tree(self, monkeypatch):
        """A host where the workers cannot have a static tree each."""
        monkeypatch.delenv(private_static.ENVIRONMENT_FLAG, raising=False)

    def test_with_a_static_tree_each_every_module_is_its_own_group(self, monkeypatch):
        monkeypatch.setenv(private_static.ENVIRONMENT_FLAG, '1')
        assert worker_group('tests/test_admin_federation.py::test_z') == 'tests/test_admin_federation.py'

    def test_a_test_runs_with_its_module_or_with_the_shared_static_modules(self):
        assert worker_group('tests/test_safe_order_by.py::TestX::test_y') == 'tests/test_safe_order_by.py'
        assert worker_group('tests/test_admin_federation.py::test_z') == SHARED_STATIC_GROUP

    def test_two_tests_in_one_module_get_the_same_group(self):
        assert worker_group('tests/test_safe_order_by.py::TestA::test_one') == \
            worker_group('tests/test_safe_order_by.py::TestB::test_two')

    def test_a_group_suffix_on_the_node_id_changes_nothing(self):
        """Some xdist versions add the group to the node id. The group must come out the same."""
        assert worker_group('tests/test_safe_order_by.py::test_y@tests/test_safe_order_by.py') == \
            'tests/test_safe_order_by.py'

    def test_loadgroup_is_scheduled_by_the_worker_group(self, pytestconfig, monkeypatch):
        monkeypatch.setattr(pytestconfig.option, 'dist', 'loadgroup')
        monkeypatch.setattr(pytestconfig.option, 'numprocesses', 2, raising=False)
        monkeypatch.setattr(pytestconfig.option, 'tx', ['popen', 'popen'], raising=False)
        monkeypatch.setattr(pytestconfig.option, 'maxschedchunk', None, raising=False)
        scheduler = pytest_xdist_make_scheduler(pytestconfig, log=None)
        assert isinstance(scheduler, WorkerGroupScheduling)
        assert scheduler._split_scope('tests/test_admin_federation.py::test_z') == SHARED_STATIC_GROUP

    def test_another_dist_mode_keeps_xdists_own_scheduler(self, pytestconfig, monkeypatch):
        monkeypatch.setattr(pytestconfig.option, 'dist', 'loadfile')
        assert pytest_xdist_make_scheduler(pytestconfig, log=None) is None


class TestNothingLeaksConfigIntoLaterTests:
    """`app` is session-scoped, so `app.config['X'] = y` outlives the test and can break a later one, depending on the
    order the modules run in. `monkeypatch.setitem` does not.

    KNOWN is the most bare writes each tests/test_*.py file may have. A file above its number fails here, and a file
    not listed may have none. Lower a number when writes are removed.
    """

    KNOWN = {
        'test_activitypub_signature.py': 2, 'test_ap_create_reply.py': 2,
        'test_ap_notify_post.py': 2, 'test_app_factory.py': 1,
        'test_client_ip.py': 2, 'test_community_show.py': 4,
        'test_community_syndication.py': 3, 'test_error_handlers.py': 2,
        'test_feed_display_preferences.py': 4,
        'test_form_validate_guards_super.py': 2, 'test_instance_stickies.py': 2,
        'test_redirect_policy.py': 2, 'test_safe_redirect_target.py': 4,
        'test_shared_community_membership.py': 2,
        'test_shared_tasks_maintenance_cleanup.py': 8,
        'test_shared_tasks_maintenance_lifecycle.py': 33,
        'test_shared_upload.py': 12, 'test_user_misc.py': 4,
        'test_user_settings.py': 2, 'test_utils_request_context.py': 6,
    }

    # This module quotes the pattern in its own assertions, so a scan of it would count the guard as an offender.
    SELF = 'test_parallel_workers.py'

    def bare_writes(self):
        import collections
        import re

        pattern = re.compile(r"(app|current_app)\.config\['[A-Z_]+'\]\s*=\s")
        counts = collections.Counter()
        for path in sorted(Path('tests').glob('test_*.py')):
            if path.name == self.SELF:
                continue
            for line in path.read_text(encoding='utf8').splitlines():
                if pattern.search(line) and 'monkeypatch' not in line:
                    counts[path.name] += 1
        return counts

    def test_no_file_has_more_of_them_than_it_did(self):
        counts = self.bare_writes()
        grew = {name: count for name, count in counts.items()
                if count > self.KNOWN.get(name, 0)}
        assert grew == {}, \
            'use monkeypatch.setitem(app.config, ...) instead: ' + repr(grew)

    def test_the_page_length_writes_are_all_scoped(self):
        """A leftover PAGE_LENGTH breaks the tests that expect the site's own page length."""
        for name in ('test_topic_routes.py', 'test_feed_reading_routes.py'):
            text = (Path('tests') / name).read_text(encoding='utf8')
            assert "app.config['PAGE_LENGTH'] = " not in text, name
            assert "monkeypatch.setitem(app.config, 'PAGE_LENGTH'" in text, name

    def test_the_list_names_files_that_exist(self):
        for name in sorted(self.KNOWN):
            assert (Path('tests') / name).is_file(), name


class TestPatchingAProxyDoesNotGiveAnAsyncMock:
    """A bare `patch('...current_app')` gives an AsyncMock, not a MagicMock.

    `unittest.mock` uses AsyncMock for anything `inspect.isawaitable` accepts, and werkzeug's LocalProxy defines
    `__await__`. Calling `current_app.logger.exception(...)` on that mock builds a coroutine nobody awaits, and Python
    warns about it. Pass `new_callable=MagicMock` instead.
    """

    def test_the_proxy_is_what_mock_reads_as_async(self, app):
        """`inspect.iscoroutinefunction` says False for the proxy, so it does not explain the AsyncMock. mock's own
        `_is_async_obj` does.
        """
        import inspect
        from unittest.mock import _is_async_obj

        import app.api.alpha as alpha

        assert inspect.iscoroutinefunction(alpha.current_app) is False
        assert _is_async_obj(alpha.current_app) is True

    def test_a_bare_patch_of_it_is_an_async_mock(self, app):
        """Shows the behaviour that `new_callable=MagicMock` works around."""
        from unittest.mock import AsyncMock, patch

        with patch('app.api.alpha.current_app') as mock:
            assert isinstance(mock, AsyncMock)

    def test_new_callable_gives_a_plain_mock(self, app):
        from unittest.mock import AsyncMock, MagicMock, patch

        with patch('app.api.alpha.current_app', new_callable=MagicMock) as mock:
            assert isinstance(mock, MagicMock)
            assert not isinstance(mock, AsyncMock)
            assert not isinstance(mock.logger.exception, AsyncMock)

    def test_no_test_patches_a_current_app_proxy_bare(self):
        """A bare patch leaves an unawaited coroutine as soon as the code under test calls a method on the mock."""
        import re

        offenders = []
        pattern = re.compile(r"patch\((['\"])app\.[a-z_.]*current_app\1\)")
        for path in sorted(Path('tests').glob('test_*.py')):
            if path.name == 'test_parallel_workers.py':
                continue
            for number, line in enumerate(path.read_text(encoding='utf8').splitlines(), 1):
                if pattern.search(line):
                    offenders.append(f'{path.name}:{number}')
        assert offenders == []


class TestWhichRunsGetWorkers:
    """`run_tests.sh` passes `-n <workers> --dist loadgroup` only when its arguments name the whole suite, which its
    `names_a_subset` function decides.

    An option that takes a separate value has to consume it. Otherwise the value is read as a path, and the whole
    suite silently runs on one worker, which looks like nothing worse than a slow suite.
    """

    def decide(self, *arguments):
        """Run the script's own `names_a_subset` in bash with these arguments."""
        import subprocess

        script = Path('scripts/run_tests.sh').read_text(encoding='utf8')
        start = script.index('names_a_subset() {')
        end = script.index('\n}\n', start) + 3
        harness = script[start:end] + \
            '\nif names_a_subset "$@"; then echo subset; else echo whole; fi\n'
        result = subprocess.run(['bash', '-c', harness, 'run_tests.sh', *arguments],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    @pytest.mark.parametrize('arguments', [
        (),
        ('tests',),
        ('tests/',),
        ('-q',),
        ('tests/', '-q'),
        ('tests/', '-q', '--cov=app', '--cov-report=json'),
        ('tests/', '-q', '-p', 'no:randomly'),
        ('-p', 'no:randomly'),
        ('tests/', '-p', 'no:cacheprovider', '-q'),
        ('tests/', '--ignore', 'tests/test_slow.py'),
        ('tests/', '-o', 'addopts='),
        ('tests/', '--shard=2/4'),   # one machine's share of a split CI run still uses workers
        ('tests/', '--shard', '2/4', '-q'),
        ('tests/', '--shard-times', 'shard-times/shard2.json', '--shard=2/4'),
    ])
    def test_the_whole_suite_keeps_its_workers(self, arguments):
        assert self.decide(*arguments) == 'whole'

    @pytest.mark.parametrize('arguments', [
        ('tests/test_models_voting.py',),
        ('tests/test_models_voting.py::TestAVote',),
        ('tests/', '-k', 'voting'),
        ('-k', 'voting'),
        ('tests/', '-m', 'slow'),
        ('tests/', '-kvoting'),
    ])
    def test_a_subset_stays_serial(self, arguments):
        assert self.decide(*arguments) == 'subset'

    @pytest.mark.parametrize('arguments', [
        ('tests/', '-n', '2'),
        ('tests/', '-n2'),
        ('tests/', '--dist', 'loadfile'),
        ('tests/', '--dist=loadfile'),
    ])
    def test_a_caller_that_said_how_to_distribute_is_obeyed(self, arguments):
        """The script passes its own `-n` and `--dist`, and pytest takes the last one, so the caller's choice would be
        ignored.
        """
        assert self.decide(*arguments) == 'subset'


class TestTheJavaScriptTestsRunOnceInASplitRun:
    """`run_tests.sh --shard=I/N` runs the JavaScript tests only in share 1, so a CI run split over N machines runs
    them once.
    """

    def shard_and_decision(self, *arguments):
        import subprocess

        script = Path('scripts/run_tests.sh').read_text(encoding='utf8')
        start = script.index('shard=""')
        end = script.index('elif command -v node', start)
        harness = script[start:end] + 'else echo run; fi\necho "shard=$shard"\n'
        result = subprocess.run(['bash', '-c', harness, 'run_tests.sh', *arguments], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        return lines[-1], 'run' in lines   # a line of its own: the skip message says "run" too

    @pytest.mark.parametrize('arguments, shard, runs', [
        ((), 'shard=', True),
        (('tests/', '-q'), 'shard=', True),
        (('tests/', '--shard=1/4'), 'shard=1/4', True),
        (('tests/', '--shard=2/4'), 'shard=2/4', False),
        (('tests/', '--shard', '4/4', '-q'), 'shard=4/4', False),
        (('tests/', '--shard', '1/4'), 'shard=1/4', True),
    ])
    def test_only_the_first_share_runs_them(self, arguments, shard, runs):
        assert self.shard_and_decision(*arguments) == (shard, runs)
