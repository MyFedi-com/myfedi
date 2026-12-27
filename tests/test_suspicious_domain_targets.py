"""The `targets` dict of the `post_from_suspicious_domain` notification: every place that builds it must write the same
keys, and those must cover what the template (user/notifs/20.html) reads.

Jinja renders a missing key as empty text, so a mismatch shows as a blank line and never as an error. The keys are read
from the source. The sibling `post_with_suspicious_image` is checked the same way.
"""
import ast
import pathlib
import re

import pytest

TEMPLATE = pathlib.Path('app/templates/user/notifs/20.html')
SUBTYPE = 'post_from_suspicious_domain'

WRITERS = [
    'app/shared/new_content.py',
    'app/activitypub/util.py',
    'app/shared/post.py',
]


def keys_written_near_subtype(path: str) -> list[set]:
    """For each notification of this subtype in a file, the keys of the nearest `targets_data = {...}` literal above it.

    Read from the source, because running two of the writers needs a federated activity and a configured Domain. Matched
    by nearness to the subtype, because other notifications build similar dicts with keys of their own.
    """
    source = pathlib.Path(path).read_text()
    tree = ast.parse(source)

    dicts = []           # (lineno, keys) for every targets_data literal
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'targets_data'
                and isinstance(node.value, ast.Dict)):
            dicts.append((node.lineno,
                          {k.value for k in node.value.keys
                           if isinstance(k, ast.Constant)
                           and isinstance(k.value, str)}))

    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'Notification'):
            continue
        if not any(kw.arg == 'subtype' and isinstance(kw.value, ast.Constant)
                   and kw.value.value == SUBTYPE for kw in node.keywords):
            continue
        above = [(ln, keys) for ln, keys in dicts if ln < node.lineno]
        assert above, f'{path}:{node.lineno} has no targets_data above it'
        found.append(max(above)[1])
    return found


def targets_read(block: str) -> set:
    """The `targets` keys a template block reads: `targets.<key>`, or `target_link(notification.targets, '<key>')`,
    which is how a stored name is linked.
    """
    found = re.findall(r"targets\.(\w+)|target_link\(notification\.targets, '(\w+)'", block)
    return {attribute or quoted for attribute, quoted in found}


def keys_the_template_reads() -> set:
    text = TEMPLATE.read_text()
    start = text.index(f'"{SUBTYPE}"')
    end = text.index('{% elif notification.subtype', start + 1)
    return targets_read(text[start:end])


class TestTheWritersAgreeWithEachOther:
    """Every place that builds the dict writes one shape, so no recipient gets less than another."""
    def test_every_writer_produces_the_same_keys(self):
        shapes = {}
        for path in WRITERS:
            for keys in keys_written_near_subtype(path):
                shapes.setdefault(frozenset(keys), []).append(path)

        assert len(shapes) == 1, {sorted(k): v for k, v in shapes.items()}

    def test_there_is_at_least_one_writer_per_file(self):
        """Guards the sweep: were `targets_data` renamed, the test above would compare nothing."""
        for path in WRITERS:
            assert keys_written_near_subtype(path), path


class TestTheWritersCoverTheTemplate:
    """What the template reads is written by somebody."""
    def test_the_template_reads_only_keys_that_are_written(self):
        written = set().union(*[keys
                                for path in WRITERS
                                for keys in keys_written_near_subtype(path)])

        missing = keys_the_template_reads() - written

        assert not missing, missing

    def test_the_template_really_reads_three_keys(self):
        """Guards the test above, which would pass on an empty set if the block moved or was renamed."""
        assert keys_the_template_reads() == {
            'orig_post_title', 'orig_post_body', 'suspect_user_user_name'}


class TestTheSiblingSubtype:
    """`post_with_suspicious_image` has one producer, in app/shared/post_images.py, and its own block in the same
    template.
    """

    SUBTYPE = 'post_with_suspicious_image'

    def _keys(self):
        import ast as _ast

        source = pathlib.Path('app/shared/post_images.py').read_text()
        tree = _ast.parse(source)
        dicts = [(n.lineno, {k.value for k in n.value.keys
                             if isinstance(k, _ast.Constant)})
                 for n in _ast.walk(tree)
                 if isinstance(n, _ast.Assign) and len(n.targets) == 1
                 and isinstance(n.targets[0], _ast.Name)
                 and n.targets[0].id == 'targets_data'
                 and isinstance(n.value, _ast.Dict)]
        for n in _ast.walk(tree):
            if (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Name)
                    and n.func.id == 'Notification'
                    and any(kw.arg == 'subtype'
                            and isinstance(kw.value, _ast.Constant)
                            and kw.value.value == self.SUBTYPE
                            for kw in n.keywords)):
                above = [(ln, keys) for ln, keys in dicts if ln < n.lineno]
                assert above
                return max(above)[1]
        raise AssertionError(f'no producer found for {self.SUBTYPE}')

    def test_the_template_reads_only_keys_that_are_written(self):
        text = TEMPLATE.read_text()
        start = text.index(f'"{self.SUBTYPE}"')
        nxt = text.find('{% elif notification.subtype', start + 1)
        block = text[start:nxt if nxt > 0 else len(text)]
        read = targets_read(block)

        assert read, 'the block moved or was renamed'
        assert not read - self._keys(), read - self._keys()


class TestTheKeysThemselves:
    """The keys by name, and the two values that were once written wrongly."""
    @pytest.mark.parametrize('key', ['gen', 'post_id', 'orig_post_title',
                                     'orig_post_body', 'orig_post_domain',
                                     'suspect_user_user_name'])
    def test_each_expected_key_is_present(self, key):
        """One row a key, so that a failure says which went missing."""
        for path in WRITERS:
            for keys in keys_written_near_subtype(path):
                assert key in keys, (path, sorted(keys))

    def test_no_writer_still_uses_the_old_author_key(self):
        """The template blocks of other subtypes do read `author_user_name`; this one reads `suspect_user_user_name`."""
        for path in WRITERS:
            for keys in keys_written_near_subtype(path):
                assert 'author_user_name' not in keys, path

    def test_no_writer_stores_the_domain_relationship(self):
        """`orig_post_domain` must be a name: a Domain object cannot be stored as JSON. It is checked in the source
        because it would fail only at flush, and only for a post that already had a domain.
        """
        for path in WRITERS:
            source = pathlib.Path(path).read_text()
            assert "'orig_post_domain': post.domain," not in source, path
            assert "'orig_post_domain': post.domain}" not in source, path
