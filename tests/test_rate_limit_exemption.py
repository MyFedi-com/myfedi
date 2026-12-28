"""Who is exempt from the alpha API's rate limits: `SKIP_RATE_LIMIT_IPS`, and `is_trusted_request` that reads it.

An environment variable is a string, and `address in 'string'` is a substring test: with '192.168.1.10' configured, the
public address 92.168.1.1 would be exempt, and could guess passwords without limit. So `config.ip_list` turns a string
or a list into a list, both where config.py reads the variable and where `is_trusted_request` reads the config.

`debug` exempts everybody, so the tests of the rest turn it off.
"""
from pathlib import Path

import pytest

from config import Config, ip_list

# Each `remote` is a substring of the configured value, and is not an address in it.
SUBSTRING_CASES = [
    ('10.0.0.5', '0.0.0.5'),
    ('10.0.0.5', '0.0.5'),
    ('10.0.0.5', '.0.0.5'),
    ('192.168.1.10', '92.168.1.1'),
    ('192.168.1.10', '2.168.1.1'),
    ('192.168.1.10', '68.1.10'),
    ('10.0.0.5,10.0.0.6', '5,10.0.0.6'),
    ('203.0.113.42', '3.0.113.4'),
]


@pytest.fixture
def untrusted(app, monkeypatch):
    """Ask `is_trusted_request` about a caller, with `debug` off. The config is set through monkeypatch because the
    `app` fixture is session scoped: a plain assignment would leak into later tests.
    """
    monkeypatch.setattr(app, 'debug', False)

    def asked(configured, remote):
        return _asked(app, monkeypatch, configured, remote)

    return asked


def _asked(app, monkeypatch, configured, remote):
    from app.trusted_request import is_trusted_request
    monkeypatch.setitem(app.config, 'SKIP_RATE_LIMIT_IPS', configured)
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': remote}):
        return is_trusted_request()


class TestTheParser:
    """`config.ip_list`."""
    def test_a_comma_separated_string_becomes_a_list(self):
        assert ip_list('10.0.0.5,10.0.0.6') == ['10.0.0.5', '10.0.0.6']

    def test_whitespace_around_an_entry_is_dropped(self):
        assert ip_list(' 10.0.0.5 , 10.0.0.6 ') == ['10.0.0.5', '10.0.0.6']

    def test_an_empty_entry_is_dropped(self):
        """A trailing comma is not an entry."""
        assert ip_list('10.0.0.5,,') == ['10.0.0.5']
        assert '' not in ip_list('10.0.0.5,,')

    def test_a_list_is_returned_as_a_list(self):
        assert ip_list(['127.0.0.1', '10.0.0.5']) == ['127.0.0.1', '10.0.0.5']

    def test_a_single_address_is_a_list_of_one(self):
        assert ip_list('10.0.0.5') == ['10.0.0.5']

    @pytest.mark.parametrize('value', [None, '', [], '   ', ','])
    def test_nothing_configured_and_no_default_is_an_empty_list(self, value):
        """Empty rather than `['']`, so that nothing is trusted."""
        assert ip_list(value) == []

    @pytest.mark.parametrize('value', [None, ''])
    def test_nothing_configured_falls_back_to_the_default(self, value):
        assert ip_list(value, '127.0.0.1') == ['127.0.0.1']

    def test_a_configured_value_beats_the_default(self):
        assert ip_list('10.0.0.5', '127.0.0.1') == ['10.0.0.5']


def test_the_shipped_configuration_is_a_list_of_one_loopback_address():
    """What an instance runs with when it has not set the variable. The next test covers one that has."""
    assert Config.SKIP_RATE_LIMIT_IPS == ['127.0.0.1']
    assert isinstance(Config.SKIP_RATE_LIMIT_IPS, list)


@pytest.mark.parametrize('value,expected', [
    ('192.168.1.10', ['192.168.1.10']),
    ('10.0.0.5,10.0.0.6', ['10.0.0.5', '10.0.0.6']),
    (' 10.0.0.5 , 10.0.0.6 ', ['10.0.0.5', '10.0.0.6']),
    ('', ['127.0.0.1']),
])
def test_setting_the_variable_still_yields_a_list(monkeypatch, tmp_path, value,
                                                 expected):
    """config.py reads the environment once, at import, so setting the variable does not reach the `Config` this process
    holds. The file is therefore run again under another module name; `importlib.reload` would replace
    `sys.modules['config']` under the running app.
    """
    import importlib.util
    import sys

    monkeypatch.setenv('SKIP_RATE_LIMIT_IPS', value)
    spec = importlib.util.spec_from_file_location(
        'config_under_test', Path(__file__).resolve().parent.parent / 'config.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules.pop('config_under_test', None)
    spec.loader.exec_module(module)

    assert module.Config.SKIP_RATE_LIMIT_IPS == expected
    assert isinstance(module.Config.SKIP_RATE_LIMIT_IPS, list)


class TestWhoIsTrusted:
    """`is_trusted_request` for each shape of the setting."""
    @pytest.mark.parametrize('configured,remote', SUBSTRING_CASES)
    def test_an_address_merely_inside_the_configured_string_is_not_trusted(
            self, untrusted, configured, remote):
        assert untrusted(configured, remote) is False

    @pytest.mark.parametrize('configured', ['10.0.0.5', ['10.0.0.5'],
                                            '10.0.0.4,10.0.0.5',
                                            ['10.0.0.4', '10.0.0.5'],
                                            ' 10.0.0.5 '])
    def test_a_configured_address_is_trusted_however_it_was_written(
            self, untrusted, configured):
        """The control: the exemption has to work for a string and for a Python list."""
        assert untrusted(configured, '10.0.0.5') is True

    def test_the_loopback_default_trusts_the_loopback(self, untrusted):
        assert untrusted(['127.0.0.1'], '127.0.0.1') is True

    @pytest.mark.parametrize('remote', ['9.9.9.9', '127.0.0.2', '1270.0.1',
                                        '', None])
    def test_an_unrelated_caller_is_not_trusted(self, untrusted, remote):
        assert untrusted(['127.0.0.1'], remote) is False

    @pytest.mark.parametrize('configured', ['', None, [], ','])
    def test_nothing_configured_trusts_nobody(self, untrusted, configured):
        """The caller passes no default to `ip_list`, so a setting cleared on purpose stays empty."""
        assert untrusted(configured, '127.0.0.1') is False

    def test_debug_trusts_everybody(self, app, monkeypatch):
        """Intended, for a development instance."""
        monkeypatch.setattr(app, 'debug', True)
        assert _asked(app, monkeypatch, ['127.0.0.1'], '9.9.9.9') is True


def test_every_api_limit_exempts_a_trusted_caller():
    """Reads the source, so that a `with limiter.limit(...)` or `with limiter.shared_limit(...)` in the alpha routes
    without the exemption fails here. The two that guard a password check, 20/hour and 6/hour, must be among them, and
    so must the six buckets shared with Lemmy's API.
    """
    import ast
    import inspect

    import app.api.alpha.routes as routes

    tree = ast.parse(inspect.getsource(routes))
    exempt, plain = [], []
    for node in ast.walk(tree):
        # only the limits inside the handlers: those of the route decorators are the web form's
        if not isinstance(node, ast.With):
            continue
        node = node.items[0].context_expr
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ('limit', 'shared_limit')
                and isinstance(node.func.value, ast.Name) and node.func.value.id == 'limiter'):
            continue
        is_exempt = any(isinstance(kw.value, ast.Name) and kw.value.id == 'is_trusted_request'
                        and kw.arg == 'exempt_when' for kw in node.keywords)
        (exempt if is_exempt else plain).append(ast.unparse(node.args[0]))

    assert plain == []
    assert {"'20/hour'", "'6/hour'"} <= set(exempt)
    assert {'COMMUNITY_LIMIT', 'METADATA_LIMIT', 'POST_LIMIT', 'COMMENT_LIMIT', 'MESSAGE_LIMIT', 'UPLOAD_LIMIT'} \
        <= set(exempt)
