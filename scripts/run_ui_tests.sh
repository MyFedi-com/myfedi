#!/usr/bin/env bash
# The modern UI's browser checks (tests/ui): axe for WCAG 2.2 AA, screenshots, layout, keyboard order and the rest.
# Disposable containers, as run_tests.sh: started here, removed on exit.
#
#   ./scripts/run_ui_tests.sh                     # every check
#   ./scripts/run_ui_tests.sh visual --update-snapshots   # re-record every screenshot (look at them, then commit them alone)
#   ./scripts/run_ui_tests.sh --down              # remove a stack left by a killed run
#
# REMOTE_PODMAN=<connection> runs it on another podman connection. Unlike run_tests_remote.sh it copies nothing: that
# machine must already have this checkout at the same path.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -n "${REMOTE_PODMAN:-}" ]; then
    export CONTAINER_HOST
    CONTAINER_HOST="$(podman system connection list --format '{{.Name}} {{.URI}}' | awk -v name="$REMOTE_PODMAN" '$1 == name {print $2}')"
    if [ -z "$CONTAINER_HOST" ]; then
        echo "run_ui_tests.sh: no podman connection named $REMOTE_PODMAN" >&2
        exit 1
    fi
fi

COMPOSE="podman-compose -f compose.test.yaml -f compose.ui-test.yaml"

if [ "${1:-}" = "--down" ]; then
    $COMPOSE down
    exit 0
fi

# Playwright's own --update-snapshots leaves alone a screenshot that still passes, so a change too small to fail stays
# recorded as it was, and its leftovers add to the next change's. Re-record them all.
args=()
for arg in "$@"; do
    if [ "$arg" = "--update-snapshots" ]; then arg="--update-snapshots=all"; fi
    args+=("$arg")
done

if command -v flock >/dev/null 2>&1; then
    exec 9>"$(git rev-parse --git-dir)/run_ui_tests.lock"
    flock 9
fi

# Removes the stack on every exit, after printing the app's own tracebacks, so a 500 in a check names its cause.
teardown() {
    $COMPOSE exec -T test-runner sh -c 'cat /tmp/ui-app.log logs/*.log 2>/dev/null | grep -A40 Traceback | tail -120' >&2 || true
    $COMPOSE down >/dev/null 2>&1 || echo "run_ui_tests.sh: could not remove the stack; run ./scripts/run_ui_tests.sh --down" >&2
}
trap teardown EXIT

$COMPOSE up -d

printf 'Waiting for Postgres'
for _ in $(seq 1 60); do
    if $COMPOSE exec -T test-db pg_isready -U pyfedi -d pyfedi_test >/dev/null 2>&1; then break; fi
    printf '.'
    sleep 1
done
printf '\n'

$COMPOSE exec -T test-runner flask db upgrade
$COMPOSE exec -T test-runner python -m tests.ui.seed
# podman-compose's `exec -d` does not detach: background the server inside the container instead
# For this server alone, never a default anywhere else: plain http inside the test network, so the session cookie
# cannot be Secure there; and every check comes from one address, many at once, which rate limits would refuse.
$COMPOSE exec -T test-runner sh -c 'SESSION_COOKIE_SECURE=0 RATELIMIT_ENABLED=0 nohup flask run --host 0.0.0.0 --port 80 --no-reload > /tmp/ui-app.log 2>&1 &'

printf 'Waiting for the app'
for _ in $(seq 1 60); do
    if $COMPOSE exec -T test-runner python -c "import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1/ui/styleguide', headers={'Host': 'test.piefed.local'}), timeout=5)" >/dev/null 2>&1; then
        break
    fi
    printf '.'
    sleep 1
done
printf '\n'

$COMPOSE exec -T ui-browser npm ci --no-audit --no-fund --loglevel=error
$COMPOSE exec -T ui-browser npx playwright test --config tests/ui/playwright.config.mjs ${args[@]+"${args[@]}"}
