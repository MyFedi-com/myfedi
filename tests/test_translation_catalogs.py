"""Every translation catalog passes Babel's own checks, the ones `pybabel compile` runs when the image is built.

A translation whose placeholders do not match its msgid is compiled into the .mo and raises KeyError on the page that
shows it. Fuzzy entries are left out of the .mo but still fail the check, so they are held to it too.
"""
from pathlib import Path

import pytest
from babel.messages.pofile import read_po

CATALOGS = sorted((Path(__file__).resolve().parent.parent / 'app' / 'translations').glob('*/LC_MESSAGES/messages.po'))


@pytest.mark.parametrize('po', CATALOGS, ids=lambda p: p.parent.parent.name)
def test_catalog_passes_babels_checks(po):
    with po.open('rb') as f:
        catalog = read_po(f, locale=po.parent.parent.name)
    errors = [f'{message.lineno}: {message.id!r}: {err}' for message, errs in catalog.check() for err in errs]
    assert not errors, '\n'.join(errors)
