#!/bin/bash

# The Jetstream consumer's entrypoint (ATProto): one long-lived process per deployment, beside the web and Celery
# containers, that follows Jetstream for the Bluesky accounts PieFed wants (wanted_dids in app/atproto/jetstream.py) and
# hands their events to Celery. Like a worker it waits for the schema first (wait_for_schema.py).
python wait_for_schema.py || exit 1
exec flask --app pyfedi.py atproto-jetstream
