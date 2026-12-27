"""Block until the database schema matches the code's migrations.

A deployment may restart every process at once, and only the web container runs `flask db upgrade`. Another process
that starts first (a Celery worker, the notifs, streaming or Jetstream server) would run on a half-migrated schema, so
its entrypoint runs this guard. It does not call create_app (slow, and it has side effects): it reads DATABASE_URL from
the environment and compares alembic's own view of the database with the migrations directory.

Exit 0 when the schema is current, 1 on timeout (the service manager then restarts the process)."""
import os
import sys
import time

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')


def schema_is_current(connection, script_location):
    """True only when the revisions in alembic_version equal the heads of the code's migrations. A database ahead of
    the code is not current either."""
    database = set(MigrationContext.configure(connection).get_current_heads())
    return database == set(ScriptDirectory(script_location).get_heads())


def wait_for_schema(connect, check, timeout, interval, sleep=time.sleep, clock=time.monotonic):
    """Poll until check(connection) is true; an unreachable database counts as "not yet". False on timeout."""
    deadline = clock() + timeout
    while True:
        try:
            connection = connect()
            try:
                if check(connection):
                    return True
            finally:
                connection.close()
        except OperationalError:
            pass
        if clock() >= deadline:
            return False
        sleep(interval)


def main():
    """Wait for the schema of DATABASE_URL, up to SCHEMA_WAIT_TIMEOUT seconds (600 by default), and return the exit
    code. The side processes' entrypoints run it before they start; the web entrypoint must not, as it runs the
    migrations."""
    timeout = int(os.environ.get('SCHEMA_WAIT_TIMEOUT', '600'))
    engine = create_engine(os.environ['DATABASE_URL'])
    print(f'Waiting for the database schema to match the migrations (up to {timeout}s)...', flush=True)
    try:
        current = wait_for_schema(engine.connect, lambda connection: schema_is_current(connection, MIGRATIONS),
                                  timeout=timeout, interval=2)
    finally:
        engine.dispose()
    if not current:
        print(f'The database schema was not current after {timeout}s.', file=sys.stderr, flush=True)
        return 1
    print('The database schema is current.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
