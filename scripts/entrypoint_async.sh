#!/usr/bin/env sh
# The entrypoint of the notifications server (fastapi_server.py): the event streams, and outgoing deliveries handed over
# through Redis.
set -e

echo "Starting async server..."

# Only the web container migrates, and a deployment may restart them all at once: never run on a half-migrated schema.
# If the schema never matches, `set -e` stops the script here and the service manager restarts it.
python wait_for_schema.py

if [ "${FLASK_DEBUG:-}" = "1" ] && [ "${FLASK_ENV:-}" = "development" ]; then
  uvicorn fastapi_server:app --reload --host 0.0.0.0 --port 8000
else
  echo "Starting Uvicorn..."
  uvicorn fastapi_server:app --host 0.0.0.0 --port 8000
fi
