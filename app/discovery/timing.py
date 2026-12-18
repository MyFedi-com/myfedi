"""How long each part of the nightly discovery run takes, in the log, as daily-maintenance logs its steps."""
from contextlib import contextmanager
from time import perf_counter

from flask import current_app


@contextmanager
def timed(name: str):
    """Log `discovery: {name} took N.Ns` when the block ends, whether it returned or raised."""
    started = perf_counter()
    try:
        yield
    finally:
        current_app.logger.info(f'discovery: {name} took {perf_counter() - started:.1f}s')
