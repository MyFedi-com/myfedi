#!/usr/bin/env bash
# The interop harness's one entry point: builds, starts, seeds, tests and removes the stack of compose.interop.yaml
# (interop/README.md).
#
#   interop/run.sh up                   start and seed the stack
#   interop/run.sh test [args]          up, then pytest interop/ in the runner (args pass through)
#   interop/run.sh conformance [args]   up, then interop/conformance/run.sh in the conformance-runner (args pass through)
#   interop/run.sh apps [args]          PieFed alone, then the client-app harness (interop/apps/README.md)
#   interop/run.sh bluesky [args]       PieFed + PLC + PDS + Jetstream, then interop/bluesky's end-to-end tests
#   interop/run.sh bluesky-spike        PLC + PDS, then the atproto OAuth spike
#   interop/run.sh atproto-spike        PLC + PDS (invites required) + Jetstream, then the ATProto spike
#   interop/run.sh down                 remove the stack and its volumes
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE="podman-compose -f compose.interop.yaml"

# wait_http <service> <url>: waits up to 120s for a 2xx or 3xx, asked from inside <service>, which must have curl.
wait_http() {
    for _ in $(seq 1 120); do
        if $COMPOSE exec -T "$1" sh -c "curl -fsS -o /dev/null --cacert /tmp/harness-ca.crt '$2'" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    echo "run.sh: $2 never answered" >&2; return 1
}

PIEFED_SERVICES="caddy piefed-db piefed-redis piefed-web piefed-celery piefed-celery-background"
WEB_SERVICES="voyager-web blorp-web photon-web phanpy-web elk-web"
WEB_IMAGES="ghcr.io/aeharding/voyager:latest ghcr.io/blorp-labs/blorp:latest ghcr.io/xyphyn/photon:latest ghcr.io/elk-zone/elk:latest"

# PieFed alone, built from this tree, initialised and seeded: what `apps` and `bluesky` need, and the first half of
# `up`. Safe to repeat: the data stays, and the containers are recreated so they run the code just built.
up_piefed() {
    interop/gen_env.sh
    $COMPOSE build piefed-web
    # shellcheck disable=SC2086
    $COMPOSE up -d $PIEFED_SERVICES
    # podman-compose's `up -d` keeps a running container whose image was just rebuilt
    $COMPOSE up -d --force-recreate --no-deps piefed-web piefed-celery piefed-celery-background
    # The media and tmp folders to the image's user python: podman-compose mounts them with --mount, which drops the
    # :U, and podman gives an EMPTY volume to whichever container mounts it next (root's apps-runner too), where
    # PieFed could write no upload. Its own folders made in them, as python, so they are empty no longer.
    podman exec -u 0 pyfedi-interop_piefed-web_1 chown python:python /app/app/static/media /app/app/static/tmp
    podman exec pyfedi-interop_piefed-web_1 mkdir -p /app/app/static/media/posts /app/app/static/media/users \
        /app/app/static/media/communities /app/app/static/tmp/uploads
    wait_http piefed-web https://piefed.test/health
    # init-db drops every table first, so run it only before it has seeded the languages (a re-run of `up` keeps the
    # data). Not the instance table: the migrations `flask db upgrade` ran at start-up seed a row there. Not the site
    # table either: the first request makes Site(id=1), and wait_http above is a request.
    if [ "$($COMPOSE exec -T piefed-db psql -U piefed -tAc 'select count(*) from language' | tr -d '[:space:]')" = 0 ]; then
        $COMPOSE exec -T piefed-web sh -c 'FLASK_APP=pyfedi.py flask init-db --interactive no'
    fi
    # piped into `python -` (an interactive `flask shell` chokes on the blank-line rules of a pasted script)
    { printf 'from pyfedi import app\napp.app_context().push()\n'; cat interop/seed_piefed.py; } \
        | $COMPOSE exec -T -e SSL_CERT_FILE=/tmp/harness-ca.crt piefed-web python -   # trust_ca.sh's bundle: it
    # exports it to the container's own process alone, and the off state asks the PDS to delete accounts
}

LOOPS_IMAGE=localhost/loops-server:v1.0.0-beta.15
LOOPS_TAG=v1.0.0-beta.15
LOOPS_COMMIT=0d2a881e459327ff5d551850ec55664e29717982
# Loops publishes no image: builds the pinned release from source the first time a host needs it (compose.interop.yaml's
# x-loops). Refuses a tag that no longer names the commit the harness was verified against.
ensure_loops_image() {
    podman image exists "$LOOPS_IMAGE" && return 0
    src=interop/.loops-src
    rm -rf "$src"
    git clone -q --depth 1 --branch "$LOOPS_TAG" https://github.com/joinloops/loops-server.git "$src"
    commit=$(git -C "$src" rev-parse HEAD)
    [ "$commit" = "$LOOPS_COMMIT" ] || { echo "run.sh: loops-server $LOOPS_TAG is $commit, not $LOOPS_COMMIT" >&2; return 1; }
    podman build -t "$LOOPS_IMAGE" "$src"
    rm -rf "$src"
}

# The whole federating stack, initialised and seeded, with every API token in interop/.tokens.json. Safe to repeat.
up() {
    interop/gen_env.sh
    ensure_loops_image
    if ! grep -q '^VAPID_PRIVATE_KEY=' interop/.env.interop; then
        # plain podman run: podman-compose cannot clear the service entrypoint, and no CA exists yet at this point
        podman run --rm --entrypoint '' --env-file interop/.env.interop ghcr.io/mastodon/mastodon:v5.0.1@sha256:2e0ed71321396391fe80e64d82aac38e83ab731a5c2408d8465c1bde5f2f0119 \
            bundle exec rails mastodon:webpush:generate_vapid_key | grep '^VAPID_' >> interop/.env.interop
    fi
    up_piefed
    $COMPOSE up -d
    wait_http piefed-web https://mastodon.test/health   # piefed-web has curl; the Mastodon image may not
    wait_http piefed-web https://peertube.test/api/v1/ping
    # Castopod's boot migration loses the race with MariaDB and leaves no tables, so its login page answers 500 until
    # init-database (idempotent) has run; retry it until MariaDB accepts connections
    initialised=
    for _ in $(seq 1 60); do
        if $COMPOSE exec -T castopod-web php spark install:init-database > /dev/null 2>&1; then
            initialised=1
            break
        fi
        sleep 2
    done
    [ -n "$initialised" ] || { echo "run.sh: castopod init-database never succeeded" >&2; return 1; }
    wait_http piefed-web https://castopod.test/cp-auth/login
    token=$($COMPOSE exec -T mastodon-web bin/rails runner - < interop/seed_mastodon.rb | tail -n 1)
    peertube=$($COMPOSE exec -T piefed-web python - < interop/seed_peertube.py | tail -n 1)
    # Castopod's image migrates at boot, but races MariaDB; init-database is idempotent. The superadmin prompt reads
    # its password twice from stdin, and the command exits 1 with "already created" once an owner exists.
    $COMPOSE exec -T castopod-web php spark install:init-database > /dev/null
    out=$(printf 'interop-admin-pw-1\ninterop-admin-pw-1\n' \
        | $COMPOSE exec -T castopod-web php spark install:create-superadmin -n admin -e admin@castopod.test) \
        || grep -q 'already created' <<< "$out" || { echo "$out" >&2; return 1; }
    castopod=$($COMPOSE exec -T piefed-web python - < interop/seed_castopod.py | tail -n 1)
    wait_http piefed-web https://pixelfed.test/api/nodeinfo/2.0.json
    pixelfed=$($COMPOSE exec -T pixelfed-web php artisan tinker --execute="$(sed 1d interop/seed_pixelfed.php)" \
        | sed -n 's/^TOKEN=//p')
    [ -n "$pixelfed" ] || { echo "run.sh: seed_pixelfed.php printed no token" >&2; return 1; }
    wait_http piefed-web https://loops.test/up
    wait_http piefed-web https://relay.test/actor   # seed_loops.php subscribes Loops to it
    seeded=$($COMPOSE exec -T loops-web php artisan tinker --execute="$(sed 1d interop/seed_loops.php)")
    loops=$(sed -n 's/^TOKEN=//p' <<< "$seeded")
    mia=$(sed -n 's/^MIA=//p' <<< "$seeded")
    [ -n "$loops" ] && [ -n "$mia" ] || { echo "run.sh: seed_loops.php printed no tokens" >&2; return 1; }
    { printf 'from pyfedi import app\napp.app_context().push()\n'; cat interop/seed_piefed_relay.py; } \
        | $COMPOSE exec -T -e SSL_CERT_FILE=/tmp/harness-ca.crt piefed-web python -
    # test_loops' clip, made by Loops' ffmpeg: Loops refuses an upload under 250 KB, and the fixtures are smaller
    if [ ! -s interop/.loops_clip.mp4 ]; then
        $COMPOSE exec -T loops-web sh -c 'ffmpeg -loglevel error -y -f lavfi -i testsrc2=size=720x1280:rate=30:duration=6 \
            -f lavfi -i sine=frequency=440:duration=6 -c:v libx264 -b:v 1500k -pix_fmt yuv420p -c:a aac -shortest \
            /tmp/interop_clip.mp4 && cat /tmp/interop_clip.mp4' > interop/.loops_clip.mp4
    fi
    printf '%s\n%s' "$peertube" "$castopod" | python3 -c 'import json, sys; t = {}; [t.update(json.loads(l)) for l in sys.stdin]; t["mastodon_bob"] = sys.argv[1]; t["pixelfed_erin"] = sys.argv[2]; t["loops_lucy"] = sys.argv[3]; t["loops_mia"] = sys.argv[4]; print(json.dumps(t))' \
        "$token" "$pixelfed" "$loops" "$mia" > interop/.tokens.json
}

# PieFed with nothing in it: removes its containers and the volumes of its database (tmpfs), Redis and folders. The apps
# run starts from here every time, so nothing an earlier run, or another suite, left is in what its apps see. The
# peers keep theirs: they meet a fresh PieFed after any reboot of the host too.
fresh_piefed() {
    for service in piefed-web piefed-celery piefed-celery-background piefed-db piefed-redis; do
        podman rm -f "pyfedi-interop_${service}_1" > /dev/null 2>&1 || true   # podman-compose has no rm
    done
    podman volume rm -f pyfedi-interop_piefed-media pyfedi-interop_piefed-tmp > /dev/null 2>&1 || true
}

# The client-app harness (interop/apps/README.md): a fresh PieFed, the web apps' tests, then the Android apps' on the
# emulator. The tests record what each app did; the verdict is interop.apps.matrix's, against interop/apps/matrix.json,
# so a failing test does not end the run. APPS_SURFACE=web or android runs that half alone, while a driver is written;
# the gate then names the other half's apps as not run.
apps() {
    fresh_piefed
    up_piefed
    $COMPOSE --profile apps build android-emulator apps-runner
    phanpy_release=$(curl -fsS https://api.github.com/repos/cheeaun/phanpy/releases/latest \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])')
    $COMPOSE --profile apps build --build-arg "PHANPY_RELEASE=$phanpy_release" phanpy-web
    # shellcheck disable=SC2086
    for image in $WEB_IMAGES; do podman pull -q "$image" > /dev/null; done
    # Caddy joins the emulator's offline network, which a stack started by `up` lacks until it is recreated (its CA
    # lives in the caddy-data volume, which stays)
    $COMPOSE --profile apps up -d --force-recreate --no-deps caddy
    # The web apps first, with no emulator running (the last run's is stopped): its boot and load slow their pages past
    # their waits.
    $COMPOSE --profile apps stop android-emulator > /dev/null 2>&1 || true
    # recreated every run: a freshly pulled web image, and (below) an emulator wiped of the last run's apps and logins
    # shellcheck disable=SC2086
    $COMPOSE --profile apps up -d --force-recreate --no-deps $WEB_SERVICES
    rm -rf interop/apps/results
    mkdir -p interop/apps/results
    # which build of each web app ran: its image has no version the app shows, so its digest and build date stand in
    for image in $WEB_IMAGES; do
        podman image inspect "$image" --format '{{index .RepoTags 0}} {{.Digest}} {{.Created}}'
    done > interop/apps/results/images.txt
    echo "phanpy $phanpy_release (the release's static build)" >> interop/apps/results/images.txt
    if [ "${APPS_SURFACE:-all}" != android ]; then
        $COMPOSE --profile apps run --rm -e APPS_EXPLORE="${APPS_EXPLORE:-}" apps-runner python -m pytest -c interop/apps/pytest.ini \
            interop/apps/test_web_apps.py "$@" || true
    fi
    if [ "${APPS_SURFACE:-all}" = web ]; then
        podman logs pyfedi-interop_piefed-web_1 > interop/apps/results/piefed-web.log 2>&1 || true
        python3 -m interop.apps.unserved < interop/apps/results/piefed-web.log > interop/apps/results/unserved.txt
        python3 -m interop.apps.matrix
        return
    fi
    $COMPOSE --profile apps up -d --force-recreate --no-deps android-emulator
    for _ in $(seq 1 600); do
        if $COMPOSE --profile apps exec -T android-emulator test -e /tmp/ready 2>/dev/null; then break; fi
        sleep 1
    done
    $COMPOSE --profile apps exec -T android-emulator test -e /tmp/ready \
        || { $COMPOSE --profile apps logs --tail 50 android-emulator >&2; echo "run.sh: the emulator never got ready" >&2; return 1; }
    $COMPOSE --profile apps run --rm -e APPS_EXPLORE="${APPS_EXPLORE:-}" apps-runner python -m pytest -c interop/apps/pytest.ini \
        --ignore=interop/apps/test_web_apps.py interop/apps "$@" || true
    podman logs pyfedi-interop_piefed-web_1 > interop/apps/results/piefed-web.log 2>&1 || true
    python3 -m interop.apps.unserved < interop/apps/results/piefed-web.log > interop/apps/results/unserved.txt
    # on the host, not in a container: podman-compose's `run` loses the exit status, and the checker is standard library
    python3 -m interop.apps.matrix
}

# The Bluesky OAuth spike: a PLC directory, a PDS and the spike client, nothing else. The spike
# prints its findings and writes interop/spike_bluesky/report.json.
bluesky_spike() {
    interop/gen_env.sh
    $COMPOSE --profile apps build apps-runner
    $COMPOSE --profile bluesky up -d --force-recreate --no-deps caddy
    start_plc
    $COMPOSE --profile bluesky run --rm --name bluesky-runner bluesky-runner python interop/spike_bluesky_oauth.py "$@"
}

# The ATProto spike: the PLC directory, a PDS that requires invites, Jetstream over the PDS, and
# interop/spike_atproto.py, which also serves the stand-in AppView. Writes interop/spike_atproto/report.json.
atproto_spike() {
    interop/gen_env.sh
    $COMPOSE --profile apps build apps-runner
    $COMPOSE --profile bluesky up -d --force-recreate --no-deps caddy
    export PDS_INVITE_REQUIRED=true
    start_plc
    # a PDS left running by another profile has the old environment, and Jetstream starts from an empty archive
    $COMPOSE --profile bluesky up -d --force-recreate --no-deps pds jetstream
    $COMPOSE --profile bluesky run --rm --name bluesky-runner bluesky-runner python interop/spike_atproto.py "$@" \
        || status=$?
    mkdir -p interop/spike_atproto
    $COMPOSE --profile bluesky logs --tail 60 jetstream > interop/spike_atproto/jetstream.log 2>&1 || true
    return "${status:-0}"
}

# The PLC directory and the PDS. The PLC server exits on its first refused database connection, so its Postgres takes
# TCP connections first (the image's first-boot server listens on its socket alone: TCP means the real one is up).
start_plc() {
    $COMPOSE --profile bluesky up -d --no-deps plc-db
    for _ in $(seq 1 120); do
        if $COMPOSE --profile bluesky exec -T plc-db pg_isready -q -h 127.0.0.1 -U plc 2>/dev/null; then break; fi
        sleep 1
    done
    $COMPOSE --profile bluesky exec -T plc-db pg_isready -q -h 127.0.0.1 -U plc \
        || { echo "run.sh: the PLC database never got ready" >&2; return 1; }
    $COMPOSE --profile bluesky up -d --no-deps plc pds
}

# Switches PieFed's Bluesky state (interop/bluesky/piefed_state.py): `on` for interop/bluesky's run, `off` after it.
bluesky_state() {
    { printf "from pyfedi import app\napp.app_context().push()\nSTATE = '%s'\n" "$1"; cat interop/bluesky/piefed_state.py; } \
        | $COMPOSE exec -T -e SSL_CERT_FILE=/tmp/harness-ca.crt piefed-web python -   # trust_ca.sh's bundle: it
    # exports it to the container's own process alone, and the off state asks the PDS to delete accounts
}

# Bluesky end to end: PieFed, the PLC directory and the PDS, then interop/bluesky in the Playwright
# runner. PieFed's Bluesky key is made once, in its own image (the host may have no cryptography), into .env.interop.
bluesky() {
    interop/gen_env.sh
    $COMPOSE build piefed-web
    if ! grep -q '^BLUESKY_OAUTH_KEY=' interop/.env.interop; then
        key=$(podman run --rm --entrypoint python localhost/piefed-interop:latest -c "$BLUESKY_KEY_PY")
        printf '# Bluesky (connected accounts)\nBLUESKY_OAUTH_KEY=%s\nBLUESKY_PLC_URL=https://plc.test\nBLUESKY_RESOLVER=https://pds.test\nBLUESKY_DEFAULT_SERVER=https://pds.test\n' "$key" >> interop/.env.interop
    fi
    if ! grep -q '^ATPROTO_PDS_URL=' interop/.env.interop; then
        admin=$(grep '^PDS_ADMIN_PASSWORD=' interop/.env.interop | cut -d= -f2-)
        printf '# Bluesky accounts made here: one place, so the second member waits\nATPROTO_PDS_URL=https://pds.test\nATPROTO_PDS_ADMIN_PASSWORD=%s\nATPROTO_MAX_ACCOUNTS=1\n' "$admin" >> interop/.env.interop
    fi
    up_piefed   # recreates PieFed's containers, so they read the key
    $COMPOSE --profile apps build apps-runner
    start_plc
    wait_http piefed-web https://plc.test/_health
    wait_http piefed-web https://pds.test/xrpc/_health
    # Jetstream over the PDS, and PieFed's consumer of it: a fresh one each run. Started before the tests,
    # since a container coming up changes the network under the browser (net::ERR_NETWORK_CHANGED)
    $COMPOSE --profile bluesky up -d --force-recreate --no-deps jetstream piefed-jetstream
    sleep 5
    bluesky_state on
    trap 'bluesky_state off' EXIT
    $COMPOSE --profile bluesky run --rm --name bluesky-runner bluesky-runner \
        python -m pytest -c interop/pytest.ini interop/bluesky "$@"
}

# an ES256 private JWK, printed: cryptography, in the PieFed image
BLUESKY_KEY_PY='import base64, json
from cryptography.hazmat.primitives.asymmetric import ec
numbers = ec.generate_private_key(ec.SECP256R1()).private_numbers()
part = lambda value: base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()
print(json.dumps({"kty": "EC", "crv": "P-256", "x": part(numbers.public_numbers.x), "y": part(numbers.public_numbers.y), "d": part(numbers.private_value)}, separators=(",", ":")))'

case "${1:-}" in
    up)   up ;;
    bluesky-spike) shift; bluesky_spike "$@" ;;
    atproto-spike) shift; atproto_spike "$@" ;;
    bluesky) shift; bluesky "$@" ;;
    apps) shift; apps "$@" ;;
    test) shift; up; $COMPOSE --profile runner run --rm interop-runner \
              python -m pytest -c interop/pytest.ini interop "$@" ;;
    conformance) shift; up; $COMPOSE --profile conformance run --rm conformance-runner \
              interop/conformance/run.sh "$@" ;;
    down) $COMPOSE --profile bluesky down -v   # the PLC and PDS are profiled: a plain down leaves them
          # a container that survives keeps its app's state (Pixelfed remembering a follow of a PieFed database since
          # dropped), and the next `up` reuses it beside fresh ones: refuse to leave a mixed stack behind
          left=$(podman ps -a --filter name=pyfedi-interop_ --format '{{.Names}}')
          [ -z "$left" ] || { echo "run.sh: down left containers behind:" $left >&2; exit 1; } ;;
    *)    echo "usage: interop/run.sh up|test|apps|conformance|bluesky|bluesky-spike|atproto-spike|down" >&2; exit 2 ;;
esac
