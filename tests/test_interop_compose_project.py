"""The interop stack and the unit-test stack are separate podman-compose projects.

podman-compose names a project after the directory unless the compose file names it. Both compose files sit in the
repository root, so both stacks were the project `pyfedi`, in one pod: `run_tests.sh`'s teardown removed a running
interop stack's containers, and the reverse. compose.interop.yaml names its own project."""
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _project(compose_file):
    return yaml.safe_load((ROOT / compose_file).read_text()).get('name') or ROOT.name


def test_the_interop_stack_is_its_own_project():
    assert _project('compose.interop.yaml') == 'pyfedi-interop'
    assert _project('compose.interop.yaml') != _project('compose.test.yaml')


def test_the_btcpay_regtest_stack_is_its_own_project():
    assert _project('tests/compose.btcpay-regtest.yaml') == 'pyfedi-btcpay-regtest'
    assert _project('tests/compose.btcpay-regtest.yaml') != _project('compose.test.yaml')


def test_conformance_runner_is_in_the_interop_project():
    services = yaml.safe_load((ROOT / 'compose.interop.yaml').read_text())['services']
    runner = services['conformance-runner']
    assert runner['profiles'] == ['conformance']
    assert runner['networks'] == services['interop-runner']['networks']


def test_conformance_run_script_fails_without_a_webfinger_transcript():
    script = (ROOT / 'interop/conformance/run.sh').read_text()
    feditest = re.search(r'feditest run (?:[^\n]*\\\n)*[^\n]*', script).group()   # the first feditest command, continuations and all
    assert 'webfinger.testplan.json' in feditest
    assert '</dev/null' in feditest   # a plan regression fails instead of waiting on a prompt
    assert '|| true' in feditest
    assert '[ -s results/webfinger.json ]' in script


def test_conformance_run_script_runs_from_its_own_directory():
    """The script's paths are relative to interop/conformance, so it moves there itself instead of assuming the caller
    stands in the repository root."""
    script = (ROOT / 'interop/conformance/run.sh').read_text()
    assert 'cd "$(dirname "$0")"' in script
    assert 'cd interop/conformance' not in script


def test_the_client_app_harness_is_its_own_profile():
    """interop/run.sh apps starts these; `up` and `test` never do (podman-compose leaves a profiled service out)."""
    services = yaml.safe_load((ROOT / 'compose.interop.yaml').read_text())['services']
    apps = {name for name, service in services.items() if service.get('profiles') == ['apps']}
    assert apps == {'android-emulator', 'voyager-web', 'blorp-web', 'photon-web', 'phanpy-web', 'elk-web', 'apps-runner'}
    assert services['android-emulator']['devices'] == ['/dev/kvm']
    run_sh = (ROOT / 'interop/run.sh').read_text()
    # the web apps first, then the emulator on its own (run.sh, 2026-11-15): together, every app service
    web = re.search(r'^WEB_SERVICES="([^"]*)"', run_sh, re.M).group(1).split()
    assert 'up -d --force-recreate --no-deps android-emulator' in run_sh
    assert set(web) | {'android-emulator'} == apps - {'apps-runner'}


def test_the_emulator_reaches_the_harness_and_nothing_else():
    """The apps open on their default instance's live feed, which reflows under the harness's taps: offline, the
    emulator sees only the harness names, which Caddy answers there too, and a stand-in for Jerboa's default instance,
    lemmy.ml, which it must reach before anything else, and connectivity.test, Android's connectivity check
    (interop/Caddyfile)."""
    compose = yaml.safe_load((ROOT / 'compose.interop.yaml').read_text())
    services, networks = compose['services'], compose['networks']
    assert services['android-emulator']['networks'] == ['apps-offline']
    assert networks['apps-offline']['internal'] is True
    caddy = services['caddy']['networks']
    assert caddy['apps-offline']['aliases'] == caddy['interop']['aliases'] + ['lemmy.ml', 'connectivity.test']
    for stand_in in ('lemmy.ml', 'connectivity.test'):   # the federating servers never see the stand-ins
        assert stand_in not in caddy['interop']['aliases']
    assert 'piefed.test' in caddy['apps-offline']['aliases']
    assert set(services['apps-runner']['networks']) == {'interop', 'apps-offline'}


def test_the_interop_runner_leaves_the_app_harness_alone():
    """interop/apps needs the apps-runner image (Playwright, uiautomator2); the interop runner has neither."""
    ini = (ROOT / 'interop/pytest.ini').read_text()
    assert 'apps' in re.search(r'^norecursedirs = (.*)$', ini, re.M).group(1).split()
