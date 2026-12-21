#!/usr/bin/env bash
# Run the test suite against disposable containers. The stack lives only as
# long as the run: it is started here and removed on exit, pass or fail.
#
#   ./scripts/run_tests.sh                      # everything
#   ./scripts/run_tests.sh tests/test_foo.py -v # passed straight through to pytest
#   ./scripts/run_tests.sh --affected [BASE] [pytest args]
#                                       # only the test modules the changes since BASE affect (tests/README.md)
#   ./scripts/run_tests.sh --down               # remove a stack left by a killed run
set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE="podman-compose -f compose.test.yaml"

# In a git worktree, .git is a file naming a directory inside the main checkout's .git, by its absolute host path,
# which the bind mount of ./ does not reach: `git ls-files` failed in test-runner, and with it the guards that list
# the tracked files (tests/test_no_first_domain_literal.py). So the common git dir is mounted too, read-only, at the
# same absolute path. The override lives in this worktree's own git dir, never in the tree. Not for a run on another
# podman connection (run_tests_remote.sh): its copy is a repository of its own, and the host path is not there.
if [ -f .git ] && [ -z "${CONTAINER_CONNECTION:-}" ] && [ "${1:-}" != "--down" ]; then
    git_common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
    worktree_compose="$(git rev-parse --path-format=absolute --git-dir)/compose.test.worktree.yaml"
    printf 'services:\n  test-runner:\n    volumes:\n      - "%s:%s:ro,z"\n' "$git_common_dir" "$git_common_dir" \
        > "$worktree_compose"
    COMPOSE="$COMPOSE -f $worktree_compose"
fi

if [ "${1:-}" = "--down" ]; then
    # podman-compose names the project after this directory, so this only stops
    # the stack belonging to THIS checkout. Another checkout's stack keeps running.
    $COMPOSE down
    exit 0
fi

# --affected [BASE] (tests/impact_select.py): the first argument, replaced further down by the test modules it chooses.
# BASE is the next argument if that names a commit.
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

# --shard=I/N (tests/sharding.py): this run is one machine's share of a split suite. The JavaScript tests below
# belong to the first share alone, so a split run does them once.
shard=""
previous=""
for argument in "$@"; do
    case "$argument" in --shard=*) shard="${argument#--shard=}" ;; esac
    [ "$previous" = --shard ] && shard="$argument"
    previous="$argument"
done

# The client-side tests (package.json's test:js) need only node, on the host: the test
# container has none. They take about a second and fail below 100% coverage of live_feed.js.
if [ -n "$shard" ] && [ "${shard%%/*}" != 1 ]; then
    echo "run_tests.sh: shard $shard: the JavaScript tests run in shard 1."
elif command -v node >/dev/null 2>&1; then
    npm run --silent test:js
else
    echo "run_tests.sh: node not found; the JavaScript tests did not run." >&2
fi

# Security lint (ruff's S rules) on the lines this branch added, on the host like the JavaScript tests: against
# LINT_BASE if set, else where the branch left its upstream or, with none, `main`. CI runs the same gate against the pushed range.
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
        affected=false   # an ordinary run of the whole suite, which records a new map
        set -- tests/ "$@"
    else
        mapfile -t chosen_modules <<< "$chosen"
        set -- "${chosen_modules[@]}" "$@"
    fi
fi

# Waits for Postgres to accept connections. Returns non-zero if it never does.
# Called once, at the only place the stack is started. (It used to be called
# twice -- the second call followed the staleness reset described below, which
# was removed with the TRUNCATE teardown in ec98595c.)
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

# One run at a time per checkout. The stack is shared by name, so a second
# concurrent run would have it torn down underneath it when the first one exits.
# The second run waits here instead. The lock lives in the git dir, which is
# per-worktree, so other checkouts still run in parallel. (No flock on macOS:
# the runs are then not serialised, as before.)
if command -v flock >/dev/null 2>&1; then
    exec 9>"$(git rev-parse --git-dir)/run_tests.lock"
    if ! flock -n 9; then
        echo "run_tests.sh: another run in this checkout holds the test stack; waiting." >&2
        flock 9
    fi
fi

# The stack must not outlive the run. EXIT fires on success, failure and
# Ctrl-C alike; `down` also stops a pytest still running inside test-runner.
teardown() {
    # The containers' logs go with them. Postgres's says which query a crashed backend was running.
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

# NOTE: there used to be a staleness reset here -- a pg_class size probe that
# restarted test-db once the catalog had grown past a threshold. It existed
# because the db_session teardown TRUNCATEd all ~90 tables after every test, and
# TRUNCATE allocates a fresh relfilenode per table. That churn drove the catalog
# up and each teardown from ~76ms on a fresh database to ~124ms, which is what
# pushed the suite past pytest.ini's session_timeout.
#
# The teardown now uses DELETE with FK triggers disabled instead (see
# tests/conftest.py), which touches no catalog at all: measured 2026-09-06 on an
# identical fresh stack, the same 629-test subset went from 124.5ms mean
# teardown / 55.13s to 5.2ms / 16.18s. With the churn gone there is nothing for
# a staleness reset to detect, so it was removed rather than left to fire on
# nothing and pay for an 8-second migration replay.

# Tests run inside test-runner: there is no host Python environment.
#
# This repository has ~269 migrations. Every run starts from an empty tmpfs
# database, so they replay in full each time -- measured at about 8 seconds, not
# the minutes their count suggests. That is the price of a stack that does not
# outlive the run.
echo "Applying migrations..."
$COMPOSE exec -T test-runner flask db upgrade

# Parallel, but only for a WHOLE-suite run.
#
# Each worker builds its own copy of the database (tests/conftest.py's
# build_worker_database) and takes its own pair of Redis databases, because the
# suite's per-test teardown DELETEs every row and resets every sequence -- two
# workers against one database would wipe each other's rows mid-test. That copy
# costs about a second per worker, which is nothing against a 35-minute suite
# and most of the cost of a single-file run, so a run that NAMES A PATH stays
# serial and behaves exactly as it always has. That keeps every mutation pass
# (which runs one file, hundreds of times) on the old, cheap path.
#
# PYTEST_WORKERS overrides the count; 0 or 1 forces serial. Seven is the ceiling
# because Redis ships with 16 databases and each worker takes two of them.
WORKERS="${PYTEST_WORKERS:-4}"
if [ "$WORKERS" -gt 7 ]; then
    echo "run_tests.sh: PYTEST_WORKERS is capped at 7 (Redis has 16 databases," >&2
    echo "and each worker takes two). Using 7." >&2
    WORKERS=7
fi

# --affected names files too, but often hundreds: a worker for each, up to the usual number.
if [ "$affected" = true ] && [ "${#chosen_modules[@]}" -lt "$WORKERS" ]; then
    WORKERS=${#chosen_modules[@]}
fi

# True when the caller asked for a SUBSET of the suite -- a file, a node id, a
# -k expression -- or has already said how it wants to be distributed. `tests`
# and `tests/` are the whole suite, so they do not count as a subset; anything
# else that is not an option does.
#
# Options that take a SEPARATE value have to consume it, or the value is read as
# a path and the whole suite silently drops to one worker. `-p no:randomly` did
# exactly that: `-p` was listed beside -n and --dist as if it conflicted with
# them, so `./scripts/run_tests.sh tests/ -q -p no:randomly` ran the 12,000-test suite
# serially -- 23 minutes instead of 8 -- and said nothing about why.
#
# -n and --dist stay here because they genuinely conflict: this script passes its
# own, and pytest takes the last one. -k and -m name a subset by definition.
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

# `--max-worker-restart 0`, so a worker that dies FAILS THE RUN. Without it xdist
# silently starts a replacement, and a run whose workers kept dying reported
# "5 failed, 7073 passed" -- 4,800 tests short -- followed by an INTERNALERROR
# from its own scheduler. A short count is not a pass, and this makes it say so.
#
# A whole-suite parallel run has two phases. The tests marked `serial` (pytest.ini) do work the whole Postgres server
# feels -- a concurrent index build waits on every transaction of the server and loads it hard -- and three full runs
# lost a backend of ANOTHER worker about ten seconds after one (2026-11-08/09, .crash-diagnostics). So the parallel
# phase leaves them out, and they run alone afterwards, their coverage appended to the first phase's (--cov-append),
# so a --cov run still writes one report of the whole suite. The exit status is the worse of the two.
# --fuzz <target> [libFuzzer args]: an atheris campaign (tests/fuzz/run_campaign.py) in the same stack, against the
# migrated test database, instead of pytest. A route target (tests/fuzz/routes.py) needs that database; a finding is
# written into tests/fuzz/corpus/<target>/, which run_tests_remote.sh brings back.
if [ "${1:-}" = "--fuzz" ]; then
    shift
    status=0
    $COMPOSE exec -T test-runner python -m tests.fuzz.run_campaign "$@" || status=$?
    exit "$status"
fi

# A run of the whole suite on this machine, or of what --affected chose, also records which test runs what
# (tests/impact_recorder.py) and updates the map --affected chooses from. IMPACT_RECORD=0 leaves that out. Modules that
# failed, or did not run whole, are not recorded; nothing is when the tree changed meanwhile.
recording=()
if [ "${IMPACT_RECORD:-1}" != 0 ] && [ -z "$shard" ] && [ -z "${CONTAINER_CONNECTION:-}" ] \
        && { [ "$affected" = true ] || ! names_a_subset "$@"; }; then
    recording_tree=$(python3 tests/impact_select.py tree 2>/dev/null || true)
    recording_dir="tmp/impact-map.$$"
    rm -rf tmp/impact-map.*   # what a run that was cut short left
    [ -n "$recording_tree" ] && recording=(env "IMPACT_DIR=/app/$recording_dir")
    for argument in "$@"; do
        case "$argument" in --lf|--last-failed) recording=() ;; esac   # it hides tests before they can be counted
    done
fi
# `python -m` puts /app on sys.path, where a plugin named by -p has to be found: the `pytest` command does not.
runner=(pytest)
[ "${#recording[@]}" -gt 0 ] && runner=(python -m pytest -p tests.impact_recorder)
keep_recording() {
    [ "${#recording[@]}" -gt 0 ] || return 0
    if [ "$(python3 tests/impact_select.py tree)" = "$recording_tree" ]; then
        python3 tests/impact_select.py install "$recording_dir" "$recording_tree" && rm -rf "$recording_dir"
    else
        echo "run_tests.sh: the tree changed during the run; the map for --affected stays as it was." >&2
    fi
}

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
    # Every chosen test may be a serial one: nothing to run in this phase is then not a failure.
    [ "$affected" = true ] && [ "$status" -eq 5 ] && status=0
    serial_args=(-m serial)
    for argument in "$@"; do
        case "$argument" in --cov|--cov=*) serial_args+=(--cov-append); break ;; esac
    done
    echo "Running the serial tests alone..."
    serial_status=0
    $COMPOSE exec -T test-runner "${recording[@]}" "${runner[@]}" "${serial_args[@]}" "$@" || serial_status=$?
    [ "$serial_status" -eq 5 ] && serial_status=0   # none marked serial: nothing to run is not a failure
    [ "$serial_status" -gt "$status" ] && status=$serial_status
    keep_recording || true
    exit "$status"
fi

# Not `exec`: the shell has to survive pytest so the EXIT trap removes the stack.
# pytest's exit status is still the script's.
$COMPOSE exec -T test-runner "${recording[@]}" "${runner[@]}" "$@" || status=$?
keep_recording || true
exit "$status"
