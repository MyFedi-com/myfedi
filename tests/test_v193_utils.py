"""app/utils.py after v1.9.3: `activity_is_type` over every shape of type, how `handle_indented_codeblocks` sets
footnotes aside and wraps indented code, `get_notable_accounts`, `auth_required_if_private`, `is_shipped_theme`, and
`blocklist_membership` for no blocklist.
"""
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.models import Site
from app.utils import (activity_is_type, auth_required_if_private, blocklist_membership, get_notable_accounts,
                       handle_indented_codeblocks, is_shipped_theme, pop_footnotes, stash_footnotes)
from tests.factories import bearer, make_instance, make_user


@pytest.mark.parametrize('obj, wanted, expected', [
    ({'type': 'Note'}, 'Note', True),
    ({'type': 'Note'}, 'Page', False),
    ({'type': 'Note'}, ['Page', 'Note'], True),
    ({'type': 'Note'}, ('Page', 'Article'), False),
    ({'type': 'Note'}, {'Note'}, True),
    ({'type': 'Note'}, 7, False),                                   # neither a string nor a collection to find
    ({'type': ['Note', 'Hashtag']}, 'Hashtag', True),
    ({'type': ['Note', 'Hashtag']}, 'Page', False),
    ({'type': ('Note',)}, ['Page', 'Note'], True),
    ({'type': ['Note']}, {'Page'}, False),
    ({'type': [{'nested': 1}, ['x'], 'Note']}, ['Note'], True),     # unhashable members are skipped, not a TypeError
    ({'type': [{'nested': 1}]}, ['Note'], False),
    ({'type': ['Note']}, 7, False),
    ({'type': 7}, 'Note', False),
    ({}, 'Note', False),
    (['Note'], 'Note', False),                                      # not an object at all
    ('Note', 'Note', False),
    (None, 'Note', False),
])
def test_activity_is_type(obj, wanted, expected):
    assert activity_is_type(obj, wanted) is expected


P = 'PLACEHOLDER'


@pytest.mark.parametrize('text, snippets, stashed', [
    ('no footnotes\n', [], 'no footnotes\n'),
    ('[^1]: one\n[^2]: two\n', ['[^1]: one\n', '[^2]: two\n'], f'{P}0$\n{P}1$\n'),
    ('[^1]: one\n\n[^2]: two\n', ['[^1]: one\n', '[^2]: two\n'], f'{P}0$\n\n{P}1$\n'),
    ('[^1]: one\nafter\n', ['[^1]: one\n'], f'{P}0$\nafter\n'),
    ('[^1]: one\n\nafter\n', ['[^1]: one\n'], f'{P}0$\n\nafter\n'),
    ('[^1]: one\n    more\n\n    still\nafter\n', ['[^1]: one\n    more\n\n    still\n'], f'{P}0$\nafter\n'),
    ('[^1]: one\n\n', ['[^1]: one\n'], f'{P}0$\n\n'),
])
def test_footnotes_are_stashed_whole_and_restored(text, snippets, stashed):
    found, out = stash_footnotes(text, P)
    assert (found, out) == (snippets, stashed)
    restored = pop_footnotes(found, out, P)
    assert all(snippet in restored for snippet in snippets)
    assert P not in restored


def test_a_footnote_is_not_mistaken_for_an_indented_code_block():
    text = '[^1]: a note\n    that continues indented\n\nbody\n'
    html = handle_indented_codeblocks(text)
    assert '<pre><code>' not in html
    assert '    that continues indented' in html


def test_an_indented_block_becomes_a_code_block_without_its_indent():
    assert '<pre><code>first\n  second\n</code></pre>' in handle_indented_codeblocks('text\n\n    first\n      second\n')


def test_a_tab_indented_block_strips_tabs_and_four_space_lines_alike():
    assert '<pre><code>tabbed\nspaced\n</code></pre>' in handle_indented_codeblocks('text\n\n\ttabbed\n    spaced\n')


def test_a_tab_line_inside_a_space_indented_block_is_kept_as_it_is():
    assert '<pre><code>spaced\n\ttabbed\n</code></pre>' in handle_indented_codeblocks('text\n\n    spaced\n\ttabbed\n')


def test_whitespace_only_indented_lines_are_not_a_code_block():
    out = handle_indented_codeblocks('text\n    \nmore\n')
    assert '<pre>' not in out and out == 'text\n    \nmore\n'


def test_notable_accounts_are_the_lowercased_names_sorted():
    listed = 'https://b.example/u/Zed\n  https://a.example/u/alice  \nhttps://c.example/u/Bob'
    with patch('app.utils.file_get_contents', return_value=listed) as read:
        assert get_notable_accounts() == ['alice', 'bob', 'zed']
    read.assert_called_once_with('notable.txt')


def test_without_notable_txt_there_are_none():
    with patch('app.utils.file_get_contents', side_effect=FileNotFoundError):
        assert get_notable_accounts() == []


@auth_required_if_private
def _view(value):
    """A view behind the decorator, to see whether a caller gets through."""
    return f'viewed {value}'


@pytest.fixture
def private_site(app, db_session):
    """The site row and a local member."""
    from tests.factories import make_site
    site = make_site()
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'reader', local=True)
    return site, user


def test_a_public_instance_lets_anyone_through(app, private_site):
    site, user = private_site
    site.private_instance = False
    db.session.commit()
    with app.test_request_context('/api/alpha/site'):
        g.site = db.session.get(Site, 1)
        assert _view(1) == 'viewed 1'


def test_a_private_instance_refuses_a_caller_with_no_token(app, private_site):
    site, user = private_site
    site.private_instance = True
    db.session.commit()
    with app.test_request_context('/api/alpha/site'):
        g.site = db.session.get(Site, 1)
        with pytest.raises(Exception, match='instance_is_private'):
            _view(1)


def test_a_private_instance_lets_a_valid_token_through(app, private_site):
    site, user = private_site
    site.private_instance = True
    db.session.commit()
    with app.test_request_context('/api/alpha/site', headers={'Authorization': bearer(user)}):
        g.site = db.session.get(Site, 1)
        assert _view(2) == 'viewed 2'


def test_is_shipped_theme():
    assert is_shipped_theme('dillo') is True
    assert is_shipped_theme('no_such_theme') is False
    assert is_shipped_theme('') is False
    assert is_shipped_theme(None) is False


def test_no_blocklist_has_no_membership(app, db_session):
    user = make_user(make_instance('test.piefed.local'), 'reader', local=True)
    assert blocklist_membership(user, None) is False
