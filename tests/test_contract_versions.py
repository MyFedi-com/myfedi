"""interop/contract_versions.py: which peer contracts were read from a release older than the peer's newest."""
import io
import json
import subprocess

import pytest

from interop import contract_versions as versions

TAGS = {'https://github.com/LemmyNet/lemmy': ['0.19.21', '0.19.22', '1.0.0-rc.3', 'v0.8.10'],
        'https://github.com/mastodon/mastodon': ['v4.5.19', 'v5.0.0-beta.1', 'v4.10.0', 'v5.0.1', 'stable-4.5'],
        'https://github.com/MbinOrg/mbin': ['v1.11.2', 'v1.11.1'],
        'https://github.com/Chocobozzz/PeerTube': ['nightly']}


def test_a_rust_contract_records_its_servers_own_release():
    assert versions.recorded({'server': 'lemmy', 'sources': {'lemmy': '0.19.22', 'activitypub_federation': '0.5.12'}}) \
        == '0.19.22'


def test_a_hand_read_contract_records_the_release_its_first_source_names():
    assert versions.recorded({'server': 'mbin', 'sources': ['mbin 1.11.2 (be5e1710), read by hand']}) == '1.11.2'
    assert versions.recorded({'server': 'mastodon', 'sources': ['mastodon v4.5.19 (ad0c9ce)']}) == '4.5.19'


def test_a_source_naming_no_release_is_refused_not_guessed():
    with pytest.raises(ValueError, match='no version'):
        versions.recorded({'server': 'mbin', 'sources': ['mbin main, read by hand']})


def test_the_newest_release_is_compared_by_number_and_skips_prereleases_and_branches():
    assert versions.newest(['v4.9.0', 'v4.10.0', 'v5.0.0-rc.1', 'stable-5.0']) == '4.10.0'
    assert versions.newest(['nightly', '1.0.0-beta']) is None


def test_the_report_marks_each_contract_current_or_behind():
    contracts = {'lemmy': {'server': 'lemmy', 'sources': {'lemmy': '0.19.22'}},
                 'mastodon': {'server': 'mastodon', 'sources': ['mastodon 4.5.19 (ad0c9ce)']},
                 'mbin': {'server': 'mbin', 'sources': ['mbin 1.11.2 (be5e1710)']},
                 'peertube': {'server': 'peertube', 'sources': ['peertube 8.3.1 (3324876)']},
                 'other': {'server': 'other', 'sources': ['other 1.0.0']}}
    assert versions.report(contracts, TAGS.__getitem__) == [
        ('lemmy', '0.19.22', '0.19.22', False), ('mastodon', '4.5.19', '5.0.1', True),
        ('mbin', '1.11.2', '1.11.2', False), ('peertube', '8.3.1', None, False)]


def test_main_prints_the_report_and_fails_when_a_contract_is_behind(tmp_path):
    (tmp_path / 'mbin.json').write_text(json.dumps({'server': 'mbin', 'sources': ['mbin 1.11.2 (x)']}))
    (tmp_path / 'notes.txt').write_text('not a contract')
    out = io.StringIO()
    assert versions.main([str(tmp_path)], TAGS.__getitem__, out) == 0
    assert out.getvalue() == 'mbin\t1.11.2\t1.11.2\tcurrent\n'
    (tmp_path / 'mastodon.json').write_text(json.dumps({'server': 'mastodon', 'sources': ['mastodon 4.5.19 (x)']}))
    (tmp_path / 'peertube.json').write_text(json.dumps({'server': 'peertube', 'sources': ['peertube 8.3.1 (x)']}))
    out = io.StringIO()
    assert versions.main([str(tmp_path)], TAGS.__getitem__, out) == 1
    assert out.getvalue().splitlines() == ['mastodon\t4.5.19\t5.0.1\tbehind', 'mbin\t1.11.2\t1.11.2\tcurrent',
                                           'peertube\t8.3.1\tno release tag\tcurrent']


def test_every_contract_we_ship_names_a_release_it_was_read_from():
    contracts = versions.load()
    assert set(versions.REPOSITORIES) <= set(contracts)
    for contract in contracts.values():
        assert versions.RELEASE.match(versions.recorded(contract)), contract['server']


def test_tags_are_read_with_git_ls_remote_and_no_clone(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout='abc\trefs/tags/v1.0.0\ndef\trefs/tags/v1.1.0\nnoise\n')
    monkeypatch.setattr(versions.subprocess, 'run', run)
    assert versions.remote_tags('https://example.com/peer') == ['v1.0.0', 'v1.1.0']
    assert calls[0][0] == ['git', 'ls-remote', '--tags', '--refs', 'https://example.com/peer']
    assert calls[0][1]['check'] is True and calls[0][1]['timeout'] == 60
