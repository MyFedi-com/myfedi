#!/usr/bin/env bash
# The web container's entrypoint: migrates the database, starts the cron jobs when CRON is set, then serves the app.
# It alone runs the migrations; the other containers wait for them.
set -e

export FLASK_APP=pyfedi.py
echo "Running database migrations..."

flask db upgrade
# A slow or absent lemmyverse must not stop the start: the list of the last run stays.
flask populate_community_search || echo "The community search list was not refreshed (data.lemmyverse.net); starting anyway."

if [[ "${CRON:-}" == [YyTt1]* ]]; then
  supercronic -quiet -no-reap /app/docker.cron &
fi

if [ "${FLASK_DEBUG:-}" = "1" ] && [ "${FLASK_ENV:-}" = "development" ]; then
  export FLASK_RUN_EXTRA_FILES=$(find app/templates app/static -type f | tr '\n' ':')
  echo "Starting flask development server..."
  exec flask run -h 0.0.0.0 -p 5000
else
  echo "Starting Gunicorn..."
  exec gunicorn --config gunicorn.conf.py --preload pyfedi:app
fi