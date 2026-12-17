#!/usr/bin/env sh
set -e

# Mastodon's streaming API (docs/superpowers/specs/2026-11-07-mastodon-client-api-design.md §9): one uvicorn process
# beside gunicorn, holding every app's WebSocket and server-sent events. It runs PieFed's own code, so it waits for
# the schema as the other side processes do. With STREAMING_URL empty it answers 404 and reads nothing.
python wait_for_schema.py

# Bound to loopback unless STREAMING_HOST says otherwise (a container, where the proxy reaches it over the compose
# network): the port is for the reverse proxy alone, never for clients.
echo "Starting the Mastodon streaming server..."
exec uvicorn --factory app.mastodon.streaming.asgi:create --host "${STREAMING_HOST:-127.0.0.1}" --port 4000 \
  --ws-ping-interval 20 --ws-ping-timeout 20 --ws-max-size 4096 --no-access-log
