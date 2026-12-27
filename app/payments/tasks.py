"""Calls to a provider that must not hold up a webhook or a page, and are worth retrying."""
from flask import current_app

from app.extensions import celery
from app.payments.adapters import adapter_for
from app.payments.adapters.base import ProviderError
from app.payments.reward_notices import stop_again
from app.utils import get_task_session, patch_db_session

RETRY_SECONDS = 300
MAX_RETRIES = 12   # an hour of retries, long enough for most outages


@celery.task(bind=True, max_retries=MAX_RETRIES, default_retry_delay=RETRY_SECONDS)
def cancel_at_provider_task(self, kind: str, reference: str):
    """Tell a provider to stop charging, retrying for an hour. Queue it with `cancel_at_provider`."""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                adapter_for(kind).cancel(reference)
        except ProviderError as error:
            current_app.logger.warning(f'Payments: {kind} cancel failed for {reference}: {error}')
            raise self.retry(exc=error)
        finally:
            session.close()


def cancel_at_provider(kind: str, reference: str) -> None:
    """Tell a provider to stop charging for a subscription that has already ended here. Call it after the commit. In
    debug mode it runs at once."""
    if current_app.debug:
        cancel_at_provider_task(kind, reference)
    else:
        cancel_at_provider_task.delay(kind, reference)


@celery.task(bind=True, max_retries=MAX_RETRIES, default_retry_delay=RETRY_SECONDS)
def stop_renewal_again_task(self, kind: str, reference: str):
    """A renewal the organizer reward stopped, turned back on by the member while a reward period follows."""
    with current_app.app_context():
        session = get_task_session()
        try:
            with patch_db_session(session):
                stop_again(kind, reference)
        except ProviderError as error:
            current_app.logger.warning(f'Payments: {kind} renewal not stopped again for {reference}: {error}')
            raise self.retry(exc=error)
        finally:
            session.close()


def stop_renewal_again(kind: str, reference: str) -> None:
    """Queue `stop_renewal_again_task`, or run it at once in debug mode. Call it after the commit."""
    if current_app.debug:
        stop_renewal_again_task(kind, reference)
    else:
        stop_renewal_again_task.delay(kind, reference)
