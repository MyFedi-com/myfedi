"""Which peer contracts (tests/fixtures/ap_contracts/<server>.json) were read from an older release than the peer's
newest.

    python3 -m interop.contract_versions

Prints one line per contract: the server, the version it was read from, the newest stable release tagged in the
server's repository (`git ls-remote`, no clone), and `current` or `behind`. Exits 1 when any is behind, so a schedule
can alert on it. A contract that is behind is picked up by reading the new release (rust_models for Lemmy, the
*_rules.py modules for the rest) and reviewing the contract diff. Only the server's own release is compared: a Rust
contract's library versions are the ones that release pins."""
import json
import os
import re
import subprocess
import sys

CONTRACTS = os.path.join(os.path.dirname(__file__), '..', 'tests', 'fixtures', 'ap_contracts')
REPOSITORIES = {'lemmy': 'https://github.com/LemmyNet/lemmy', 'mbin': 'https://github.com/MbinOrg/mbin',
                'mastodon': 'https://github.com/mastodon/mastodon',
                'peertube': 'https://github.com/Chocobozzz/PeerTube'}
RELEASE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')
READ_FROM = re.compile(r'^\S+ v?(\d+\.\d+\.\d+)\b')


def recorded(contract: dict) -> str:
    """The release a contract was read from: a Rust contract's `sources` maps names to versions, the server's first;
    a hand-read one's is a list whose first entry starts '<server> <version>'."""
    sources = contract['sources']
    if isinstance(sources, dict):
        return sources[contract['server']]
    match = READ_FROM.match(sources[0])
    if not match:
        raise ValueError(f'{contract["server"]}: no version in {sources[0]!r}')
    return match.group(1)


def newest(tags: list[str]) -> str | None:
    """The highest stable release among `tags`, without a leading v."""
    releases = [tuple(int(part) for part in match.groups()) for match in map(RELEASE.match, tags) if match]
    return '.'.join(map(str, max(releases))) if releases else None


def remote_tags(repository: str) -> list[str]:
    """The tags of a git repository, read with `git ls-remote`: no clone, but it needs the network."""
    listing = subprocess.run(['git', 'ls-remote', '--tags', '--refs', repository], capture_output=True, text=True,
                             check=True, timeout=60).stdout
    return [line.split('refs/tags/', 1)[1] for line in listing.splitlines() if 'refs/tags/' in line]


def report(contracts: dict[str, dict], tags_of=remote_tags) -> list[tuple[str, str, str | None, bool]]:
    """(server, recorded, newest, behind) for each contract whose server has a known repository."""
    rows = []
    for server, contract in sorted(contracts.items()):
        if server not in REPOSITORIES:
            continue
        mine, theirs = recorded(contract), newest(tags_of(REPOSITORIES[server]))
        behind = theirs is not None and tuple(map(int, theirs.split('.'))) > tuple(map(int, mine.split('.')))
        rows.append((server, mine, theirs, behind))
    return rows


def load(directory: str = CONTRACTS) -> dict[str, dict]:
    """Every contract in `directory`, by the server it names."""
    contracts = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith('.json'):
            with open(os.path.join(directory, name)) as handle:
                contract = json.load(handle)
            contracts[contract['server']] = contract
    return contracts


def main(argv=None, tags_of=remote_tags, out=sys.stdout) -> int:
    """Print one line per contract and return 1 when any is behind (see the module docstring). `argv` may name another
    contracts directory."""
    rows = report(load(*(argv or [])), tags_of)
    for server, mine, theirs, behind in rows:
        print(f'{server}\t{mine}\t{theirs or "no release tag"}\t{"behind" if behind else "current"}', file=out)
    return 1 if any(behind for *_rest, behind in rows) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
