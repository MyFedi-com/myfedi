"""Migrations never import app code, and migration 6d1a8f4c2e95's frozen normaliser agrees with app.email_address.

A backfill must give the same result whenever it is replayed, whatever the app has become, so it carries its own copy of
the logic. This test holds the two equal over a varied corpus, so that a change to either is made on purpose, with a new
migration for a new normal form.
"""
import ast
from pathlib import Path

import pytest

from app import email_address
from tests.schema_history import load_revision

VERSIONS = Path(__file__).resolve().parent.parent / 'migrations' / 'versions'

ADDRESSES = [
    None, '', '   ', 'no-at-sign', '@', 'a@', '@b.example.test', 'a@@b.example.test', 'a@b@c.example.test',
    'plain@example.test', 'Plain@Example.Test', ' padded@example.test ', 'trailing@example.test.',
    'Back.Fill+x@BÜCHER.example.test', 'back.fill+x@xn--bcher-kva.example.test', 'x+y+z@example.test',
    '.dots.@example.test', '+only@example.test', 'a@straße.example.test', 'a@ΣΊΣΥΦΟΣ.example.test',
    'a@a⁡b.example.test', 'a@a‍b.example.test', 'a@-bad-.example.test', 'a@single', 'a@a..b.example.test',
    'a@' + 'l' * 64 + '.example.test', 'a@' + '.'.join(['abcdefghi'] * 30) + '.test', 'a@例え.テスト',
    'a@xn--zz.example.test', 'a@under_score.example.test', 'a@1.2.3.4', 'a@[192.0.2.1]', 'a@EXAMPLE.TEST..',
    'ünïcode.lôcal@example.test', 'a@ex ample.test', 'a@。example.test', 'a@example。test',
    'a@ＦＵＬＬＷＩＤＴＨ.example.test', 'a@ﬁle.example.test', 12, b'bytes@example.test',
]

IPS = [
    None, '', ' ', 'not an ip', '192.0.2.7', ' 192.0.2.7 ', '192.0.2.7/32', '192.0.2.0/24', '192.0.2.7/24',
    '2001:DB8::40', '2001:0db8:0000:0000:0000:0000:0000:0040', '2001:db8::40/128', '2001:db8::/64', '::ffff:192.0.2.7',
    '::FFFF:C000:0207', '::1', '0.0.0.0', '255.255.255.255', '256.1.1.1', '192.0.2', 'fe80::1%eth0', '::', 7,
]


@pytest.fixture(scope='module')
def frozen():
    return load_revision('6d1a8f4c2e95_*.py')


@pytest.mark.parametrize('address', ADDRESSES)
def test_the_frozen_domain_and_digest_agree_with_the_app(frozen, address):
    assert frozen.stored_domain(address) == email_address.stored_domain(address)
    assert frozen.canonical_hash(address) == email_address.canonical_hash(address)


@pytest.mark.parametrize('raw', IPS)
def test_the_frozen_ip_agrees_with_the_app(frozen, raw):
    assert frozen.normalised_ip(raw) == email_address.normalised_ip(raw)


def test_the_corpus_reaches_every_branch_the_copy_has(frozen):
    """The corpus holds parsed and lenient domains, no domain, no local part, and single, ranged, mapped and unreadable
    IPs.
    """
    domains = [frozen.stored_domain(address) for address in ADDRESSES]
    assert 'xn--bcher-kva.example.test' in domains and 'single' in domains and None in domains
    assert frozen.canonical_hash('+only@example.test') is None
    assert {frozen.normalised_ip(raw) for raw in ('192.0.2.0/24', 'not an ip', '::ffff:192.0.2.7')} == {None, '192.0.2.7'}


def _app_imports(path: Path) -> list[str]:
    """The app modules the file imports, in either form."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.ImportFrom) and node.module and (node.module == 'app' or node.module.startswith('app.')):
            found.append(node.module)
        elif isinstance(node, ast.Import):
            found += [alias.name for alias in node.names if alias.name == 'app' or alias.name.startswith('app.')]
    return found


def test_no_migration_imports_app_code():
    offenders = {path.name: _app_imports(path) for path in sorted(VERSIONS.glob('*.py')) if _app_imports(path)}
    assert offenders == {}


def test_the_import_guard_sees_both_import_forms(tmp_path):
    sample = tmp_path / 'sample.py'
    sample.write_text('import app.models\nfrom app.utils import x\nfrom application import y\nimport os\n')
    assert _app_imports(sample) == ['app.models', 'app.utils']
