#!/usr/bin/env python
import os
from app import celery, create_app


app = create_app()
if not app.debug:
    os.environ['DATABASE_URL'] = 'postgresql+psycopg2://pyfedi:pyfedi@127.0.0.1/pyfedi'
    os.environ['SERVER_NAME'] = 'piefed.ngrok.app'

app.app_context().push()

from app.shared.tasks import maintenance
from app.shared.tasks import follows, likes, notes, deletes, flags, pages, locks, adds, removes, groups, users, blocks, media
# Imported only to register their tasks: no blueprint imports these modules, so the worker would not know the tasks.
# tests/test_celery_worker_tasks.py fails when one is missing here.
from app import domain_check, media_cap  # noqa: F401
from app.atproto import actors as atproto_actors, identity as atproto_identity, ingest as atproto_ingest, \
    notify as atproto_notify  # noqa: F401
from app.connections import bluesky_hosted, upkeep  # noqa: F401
from app.payments import retention  # noqa: F401
