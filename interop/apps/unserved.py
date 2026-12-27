"""The client calls PieFed did not serve in a run, from its web container's log on stdin: each request it answered
404 or 405, or failed on (5xx), by method and path (ids and query strings folded), with how often. An app's call
that PieFed does not serve is a gap the app meets whether or not a step reaches it, and one it failed on a bug; run.sh
writes results/unserved.txt from this.

    podman logs pyfedi-interop_piefed-web_1 2>&1 | python3 -m interop.apps.unserved"""
import re
import sys
from collections import Counter

REQUEST = re.compile(r'"(GET|POST|PUT|PATCH|DELETE) (/[^ "?]*)[^ "]* HTTP/[\d.]+" (404|405|5\d\d) ')


def unserved(lines) -> Counter:
    """How often each unserved request appears in the log lines, by status, method and path."""
    found = Counter()
    for line in lines:
        match = REQUEST.search(line)
        if match is None:
            continue
        method, path, status = match.groups()
        path = re.sub(r'/\d+(?=/|$)', '/:id', path)
        found[f'{status} {method} {path}'] += 1
    return found


def main() -> int:
    """Print them, the most frequent first."""
    for request, count in sorted(unserved(sys.stdin).items(), key=lambda item: (-item[1], item[0])):
        print(f'{count:6} {request}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
