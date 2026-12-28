"""`process_report`'s notification subtypes, and the template blocks they choose.

`app/templates/user/notifs/20.html` picks a block by `notification.subtype`, and each block reads its own `targets`
keys, so a wrong subtype shows the recipient the wrong heading and no post title or body, without raising. These tests
read the template and the source: moderators and admins must be told the same thing about one report, and each
`user_reported` producer must supply the reasons and description its block reads.
"""
import ast
import pathlib
import re

import pytest
from tests.app_source import APP, app_trees

TEMPLATE = pathlib.Path('app/templates/user/notifs/20.html')
UTIL = APP / 'activitypub' / 'util.py'
SOURCES = [(p, src, tree) for p, src, tree in app_trees()
           if p.name != 'cli.py' and p.relative_to(APP).parts[0] != 'nntp']


def template_blocks() -> dict:
    """{subtype: set of targets keys its block reads}."""
    text = TEMPLATE.read_text()
    parts = re.split(r'\{%-?\s*(?:el)?if notification\.subtype\s*==\s*"([^"]+)"',
                     text)
    blocks = {}
    for i in range(1, len(parts) - 1, 2):
        # a stored name is read through `target_link(notification.targets, 'key')`
        keys = set(re.findall(r'targets\.(\w+)|target_link\(notification\.targets, \'(\w+)\'', parts[i + 1]))
        keys = {name or quoted for name, quoted in keys}
        if keys:
            blocks.setdefault(parts[i], set()).update(keys)
    return blocks


def producers() -> list:
    """[(path, lineno, subtype, keys of the nearest targets_data above)]."""
    found = []
    for path, src, tree in SOURCES:
        if 'subtype' not in src:
            continue
        dicts = [(n.lineno, {k.value for k in n.value.keys
                             if isinstance(k, ast.Constant)
                             and isinstance(k.value, str)})
                 for n in ast.walk(tree)
                 if isinstance(n, ast.Assign) and len(n.targets) == 1
                 and isinstance(n.targets[0], ast.Name)
                 and n.targets[0].id.endswith('targets_data')
                 and isinstance(n.value, ast.Dict)]
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == 'Notification'):
                continue
            st = [kw.value.value for kw in n.keywords
                  if kw.arg == 'subtype' and isinstance(kw.value, ast.Constant)]
            if not st:
                continue
            above = [(ln, keys) for ln, keys in dicts if ln < n.lineno]
            found.append((str(path), n.lineno, st[0],
                          max(above)[1] if above else set()))
    return found


def branch_ranges(function_name: str) -> dict:
    """{the isinstance test: (first line, last line)} for one function's chain."""
    tree = next(t for p, _s, t in app_trees() if p == UTIL)
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == function_name:
            out = {}
            for n in ast.walk(fn):
                if isinstance(n, ast.If) and 'isinstance(reported' in ast.unparse(n.test):
                    out[ast.unparse(n.test)] = (
                        min(b.lineno for b in n.body),
                        max(b.end_lineno for b in n.body))
            return out
    raise AssertionError(function_name)



class TestEachBranchTellsEveryoneTheSameThing:
    """Within one `isinstance(reported, X)` branch every notification carries the same subtype: moderators and admins
    are looking at one report."""

    def test_no_branch_mixes_subtypes(self):
        ranges = branch_ranges('process_report')
        assert ranges, 'the isinstance chain moved'

        by_branch = {}
        for path, line, subtype, _keys in producers():
            if not path.endswith('activitypub/util.py'):
                continue
            for test, (first, last) in ranges.items():
                if first <= line <= last:
                    by_branch.setdefault(test, set()).add(subtype)

        mixed = {t: sorted(s) for t, s in by_branch.items() if len(s) > 1}
        assert not mixed, mixed

    @pytest.mark.parametrize('test, expected', [
        ('isinstance(reported, User)', 'user_reported'),
        ('isinstance(reported, Post)', 'post_reported'),
        ('isinstance(reported, PostReply)', 'comment_reported'),
    ])
    def test_each_branch_uses_the_subtype_for_what_was_reported(self, test,
                                                               expected):
        """Agreeing is not enough: it must be the subtype for what was reported."""
        first, last = branch_ranges('process_report')[test]

        subtypes = {subtype for path, line, subtype, _ in producers()
                    if path.endswith('activitypub/util.py') and first <= line <= last}

        assert subtypes == {expected}, subtypes


class TestTheSubtypeChoosesWhatIsShown:
    """The template's side: the keys each block reads, and that producers supply them."""

    def test_every_report_subtype_but_one_has_a_template_block(self):
        """A report with no block shows the recipient an empty notification. `community_reported` has none: a fault of
        the app, asserted as it is. When it gets its block, the last line must expect an empty set.
        """
        raised = {subtype for _path, _line, subtype, _keys in producers() if subtype.endswith('_reported')}
        handled = set(re.findall(r'if notification\.subtype\s*==\s*"([^"]+)"', TEMPLATE.read_text()))

        assert {'user_reported', 'post_reported', 'comment_reported'} <= raised
        assert raised - handled == {'community_reported'}

    @pytest.mark.parametrize('subtype', ['post_reported', 'comment_reported'])
    def test_the_report_blocks_read_the_keys_a_report_dict_has(self, subtype):
        """These blocks read the keys a post or comment report's dict carries; the `user_reported` block reads
        `reasons` and `description`, which that dict lacks."""
        keys = template_blocks()[subtype]

        assert 'suspect_user_user_name' in keys
        assert 'reasons' not in keys and 'description' not in keys

    def test_every_user_report_producer_supplies_the_detail_panel(self):
        """The block's "More details" panel is guarded, so a producer that omits both keys leaves it closed without
        raising, and the admin never learns why the user was reported.
        """
        keys = template_blocks()['user_reported']
        assert {'reasons', 'description'} <= keys, keys

        supplied = [(path, line, k) for path, line, subtype, k in producers()
                    if subtype == 'user_reported']
        assert supplied, 'no user_reported producer found'
        for path, line, k in supplied:
            assert {'reasons', 'description'} <= k, (path, line, sorted(k))


class TestTheTitlesMatchTheSubtypes:
    """The title must name what was reported too."""

    @pytest.mark.parametrize('test', ['isinstance(reported, Post)',
                                      'isinstance(reported, PostReply)'])
    def test_no_post_or_comment_report_says_reported_user(self, test):
        """Only these two branches: the `User` branch's own 'Reported user' title is correct."""
        lines = pathlib.Path('app/activitypub/util.py').read_text().splitlines()
        first, last = branch_ranges('process_report')[test]

        branch = '\n'.join(lines[first - 1:last])
        assert 'Reported user' not in branch
