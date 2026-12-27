#!/usr/bin/env bash
# Run the test suite against disposable containers. The stack lives only as
# long as the run: it is started here and removed on exit, pass or fail.
#
#   ./scripts/run_tests.sh                      # everything
#   ./scripts/run_tests.sh tests/test_foo.py -v # passed straight through to pytest
#   ./scripts/run_tests.sh --affected [BASE] [pytest args]
#                                       # only the test modules the changes since BASE affect (tests/README.md)
#   ./scripts/run_tests.sh --down               # remove a stack left by a killed run
#   ./scripts/run_tests.sh --fuzz TARGET [args] # an atheris campaign instead of pytest (tests/fuzz/run_campaign.py)
#
# PYTEST_WORKERS sets the number of workers of a whole-suite run (4; at most 7; 0 or 1 is serial). IMPACT_RECORD=0 keeps
# a run from updating the map --affected chooses from. LINT_BASE is the commit the security lint compares with. Two runs
# in one checkout wait for each other; other checkouts have a stack of their own.
set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE="podman-compose -f compose.test.yaml"

# In a git worktree, .git is a file naming a directory inside the main checkout's .git, by its absolute host path,
# which the bind mount of ./ does not reach, and the tests that run `git ls-files` need it. So the common git dir is
# mounted too, read-only, at the same absolute path. The override lives in this worktree's own git dir, never in the
# tree. Not for a run on another podman connection (run_tests_remote.sh): its copy is a repository of its own, and the
# host path is not there.
if [ -f .git ] && [ -z "${CONTAINER_CONNECTION:-}" ] && [ "${1:-}" != "--down" ]; then
    git_common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
    worktree_compose="$(git rev-parse --path-format=absolute --git-dir)/compose.test.worktree.yaml"
    printf 'services:\n  test-runner:\n    volumes:\n      - "%s:%s:ro,z"\n' "$git_common_dir" "$git_common_dir" \
        > "$worktree_compose"
    COMPOSE="$COMPOSE -f $worktree_compose"
fi

if [ "${1:-}" = "--down" ]; then
    $COMPOSE down
    exit 0
fi

affected=false
affected_base=()
if [ "${1:-}" = "--affected" ]; then
    affected=true
    shift
    if [ -n "${1:-}" ] && [ "${1#-}" = "$1" ] && git rev-parse -q --verify "$1^{commit}" >/dev/null 2>&1; then
        affected_base=("$1")
        shift
    fi
fi

shard=""
previous=""
for argument in "$@"; do
    case "$argument" in --shard=*) shard="${argument#--shard=}" ;; esac
    [ "$previous" = --shard ] && shard="$argument"
    previous="$argument"
done

# On the host: the test container has no node. In a split run they belong to the first shard alone.
if [ -n "$shard" ] && [ "${shard%%/*}" != 1 ]; then
    echo "run_tests.sh: shard $shard: the JavaScript tests run in shard 1."
elif command -v node >/dev/null 2>&1; then
    npm run --silent test:js
else
    echo "run_tests.sh: node not found; the JavaScript tests did not run." >&2
fi

if [ -z "$shard" ] && command -v ruff >/dev/null 2>&1 && command -v git >/dev/null 2>&1; then
    lint_base="${LINT_BASE:-$(git merge-base HEAD '@{upstream}' 2>/dev/null || git merge-base HEAD main 2>/dev/null || true)}"
    if [ -n "$lint_base" ]; then
        python3 tests/check_new_lint_findings.py "$lint_base"
    else
        echo "run_tests.sh: no upstream branch, no main and no LINT_BASE; the security lint on added lines did not run." >&2
    fi
fi

# The choice comes before the stack, so a change that affects no test starts none.
if [ "$affected" = true ]; then
    chosen=$(python3 tests/impact_select.py select "${affected_base[@]}")
    if [ -z "$chosen" ]; then
        echo "run_tests.sh: no test module is affected."
        exit 0
    elif [ "$chosen" = ALL ]; then
        affected=false
        set -- tests/ "$@"
    else
        mapfile -t chosen_modules <<< "$chosen"
        set -- "${chosen_modules[@]}" "$@"
    fi
fi

# Waits up to a minute for Postgres to accept connections. Returns non-zero if it never does.
wait_for_postgres() {
    printf 'Waiting for Postgres'
    for _ in $(seq 1 60); do
        if $COMPOSE exec -T test-db pg_isready -U pyfedi -d pyfedi_test >/dev/null 2>&1; then
            printf '\n'
            return 0
        fi
        printf '.'
        sleep 1
    done
    printf '\n'
    return 1
}

# The stack is shared by name, so a second concurrent run in this checkout would lose it when the first one exits: it
# waits here instead. The git dir is per worktree, so other checkouts still run in parallel. macOS has no flock: runs
# there are not serialised.
if command -v flock >/dev/null 2>&1; then
    exec 9>"$(git rev-parse --git-dir)/run_tests.lock"
    if ! flock -n 9; then
        echo "run_tests.sh: another run in this checkout holds the test stack; waiting." >&2
        flock 9
    fi
fi

# Removes the stack on every exit, Ctrl-C included, and with it a pytest still running inside test-runner. The
# containers' logs go too, so Postgres's, which says which query a crashed backend was running, is kept first when
# TEST_DIAGNOSTICS_DIR names a place for it.
teardown() {
    if [ -n "${TEST_DIAGNOSTICS_DIR:-}" ]; then
        $COMPOSE logs test-db > "$TEST_DIAGNOSTICS_DIR/postgres.log" 2>&1 || true
    fi
    $COMPOSE down >/dev/null 2>&1 || echo "run_tests.sh: could not remove the test stack; run ./scripts/run_tests.sh --down" >&2
}
trap teardown EXIT

if ! $COMPOSE up -d; then
    echo "run_tests.sh: could not start the test stack. See the output above." >&2
    exit 1
fi

if ! wait_for_postgres; then
    {
        echo
        echo "run_tests.sh: Postgres did not become ready within 60 seconds."
        echo
        echo "Container status:"
        $COMPOSE ps 2>&1 || true
        echo
        echo "The usual cause is another checkout of this repository running its own"
        echo "test stack. podman-compose names the project after the directory, so a"
        echo "second checkout (a git worktree, for instance) starts a SEPARATE stack."
        echo "Check with:  podman ps"
        echo "Then stop the other one from ITS OWN directory:  ./scripts/run_tests.sh --down"
    } >&2
    exit 1
fi

echo "Applying migrations..."
$COMPOSE exec -T test-runner flask db upgrade

# Parallel, but only for a WHOLE-suite run. Each worker needs its own copy of the database (tests/conftest.py's
# build_worker_database), because the per-test teardown DELETEs every row. A copy costs about a second, most of the
# cost of a single-file run, so a run that names a path stays serial. Seven is the ceiling because Redis ships with 16
# databases and each worker takes two of them.
WORKERS="${PYTEST_WORKERS:-4}"
if [ "$WORKERS" -gt 7 ]; then
    echo "run_tests.sh: PYTEST_WORKERS is capped at 7 (Redis has 16 databases," >&2
    echo "and each worker takes two). Using 7." >&2
    WORKERS=7
fi

if [ "$affected" = true ] && [ "${#chosen_modules[@]}" -lt "$WORKERS" ]; then
    WORKERS=${#chosen_modules[@]}
fi

# True when the pytest arguments name a SUBSET of the suite (a file, a node id, a -k or -m expression) or already say how
# to distribute it: -n and --dist conflict with the ones this script passes, and pytest takes the last. `tests` and
# `tests/` are the whole suite. An option that takes a SEPARATE value must be listed below, or its value is read as a
# path and the whole suite silently runs on one worker.
names_a_subset() {
    skip_next=false
    for argument in "$@"; do
        if [ "$skip_next" = true ]; then
            skip_next=false
            continue
        fi
        case "$argument" in
            -n|-n*|--dist|--dist=*) return 0 ;;
            -k|-k*|-m|-m*) return 0 ;;
            -p|-c|-o|-W|--rootdir|--override-ini|--deselect|--ignore|--junit-xml|--log-file|--shard|--shard-times)
                skip_next=true ;;
            -*) ;;
            tests|tests/) ;;
            *) return 0 ;;
        esac
    done
    return 1
}

if [ "${1:-}" = "--fuzz" ]; then
    shift
    status=0
    $COMPOSE exec -T test-runner python -m tests.fuzz.run_campaign "$@" || status=$?
    exit "$status"
fi

# Which test runs what, for --affected (tests/impact_recorder.py): recorded by a run on this machine of the whole suite
# or of what --affected chose. A --last-failed run hides tests before they can be counted, so it records nothing.
recording=()
if [ "${IMPACT_RECORD:-1}" != 0 ] && [ -z "$shard" ] && [ -z "${CONTAINER_CONNECTION:-}" ] \
        && { [ "$affected" = true ] || ! names_a_subset "$@"; }; then
    recording_tree=$(python3 tests/impact_select.py tree 2>/dev/null || true)
    recording_dir="tmp/impact-map.$$"
    rm -rf tmp/impact-map.*
    [ -n "$recording_tree" ] && recording=(env "IMPACT_DIR=/app/$recording_dir")
    for argument in "$@"; do
        case "$argument" in --lf|--last-failed) recording=() ;; esac
    done
fi
# `python -m` puts /app on sys.path, where a plugin named by -p has to be found: the `pytest` command does not.
runner=(pytest)
[ "${#recording[@]}" -gt 0 ] && runner=(python -m pytest -p tests.impact_recorder)
# Installs what this run recorded as the map --affected chooses from. Call it once pytest is done. A tree that changed
# during the run keeps the old map, since the recording describes neither state.
keep_recording() {
    [ "${#recording[@]}" -gt 0 ] || return 0
    if [ "$(python3 tests/impact_select.py tree)" = "$recording_tree" ]; then
        python3 tests/impact_select.py install "$recording_dir" "$recording_tree" && rm -rf "$recording_dir"
    else
        echo "run_tests.sh: the tree changed during the run; the map for --affected stays as it was." >&2
    fi
}

# A whole-suite parallel run has two phases. The tests marked `serial` (pytest.ini) load the whole Postgres server and can
# cost ANOTHER worker its connection, so they run alone afterwards, their coverage appended to the first phase's. The
# exit status is the worse of the two. `--max-worker-restart 0`: xdist would silently replace a worker that died and
# report a short count as if it were the suite; this way the run fails.
status=0
if [ "$WORKERS" -gt 1 ] && { [ "$affected" = true ] || ! names_a_subset "$@"; }; then
    # Each worker mounts its own copy of app/static (tests/private_static.py), which takes a user namespace. Where the
    # host refuses one, the modules that write there share one worker instead: slower, the same tests.
    private_static=(env PYFEDI_PRIVATE_STATIC=1 unshare --user --map-root-user --mount)
    if ! $COMPOSE exec -T test-runner "${private_static[@]}" mount -t tmpfs tmpfs /mnt >/dev/null 2>&1; then
        echo "run_tests.sh: no user namespace here; the tests that write to app/static share one worker." >&2
        private_static=()
    fi
    $COMPOSE exec -T test-runner "${recording[@]}" "${private_static[@]}" "${runner[@]}" -n "$WORKERS" \
        --dist loadgroup --max-worker-restart 0 -m 'not serial' "$@" || status=$?
    # pytest's 5 is "no tests ran": either phase may have none, which is not a failure.
    [ "$affected" = true ] && [ "$status" -eq 5 ] && status=0
    serial_args=(-m serial)
    for argument in "$@"; do
        case "$argument" in --cov|--cov=*) serial_args+=(--cov-append); break ;; esac
    done
    echo "Running the serial tests alone..."
    serial_status=0
    $COMPOSE exec -T test-runner "${recording[@]}" "${runner[@]}" "${serial_args[@]}" "$@" || serial_status=$?
    [ "$serial_status" -eq 5 ] && serial_status=0
    [ "$serial_status" -gt "$status" ] && status=$serial_status
    keep_recording || true
    exit "$status"
fi

# Not `exec`: the shell has to survive pytest so the EXIT trap removes the stack.
# pytest's exit status is still the script's.
$COMPOSE exec -T test-runner "${recording[@]}" "${runner[@]}" "$@" || status=$?
keep_recording || true
exit "$status"
