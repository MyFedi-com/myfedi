"""A Celery task acts as the domain that queued it.

`storefront.acting_domain()` names the domain an instance-level request is made as: in a web or API request, the acting
account's or the storefront's. A worker has no request, so without this every fetch a task made would name the primary
domain, whoever caused it. Here the domain is stamped into each task's message headers when it is queued and entered for
the task's run: `ActingTask` is every task's class (`Celery(task_cls=...)`), so every `delay` and `apply_async`, eager
or not, carries it; `task_prerun` enters `acting_for` it and `task_postrun`, sent even when the task fails, leaves it,
so nothing carries over to the next task on a worker. An explicit `acting_for` or `@acting_as_primary()` inside a task
still wins, being the inner block.
"""
from contextlib import ExitStack

from celery import Task
from celery.signals import task_postrun, task_prerun
from flask import has_app_context

from app.storefront import acting_domain, acting_for, domain_by_id

ACTING_HEADER = 'piefed_acting_domain'


def _queuing_domain_id() -> int | None:
    """The site_domain id to stamp on a task queued now: None for the primary domain, and outside an app context."""
    if not has_app_context():
        return None
    domain = acting_domain()
    return None if domain.is_primary else domain.id


class ActingTask(Task):
    """The class of every Celery task: a plain Task whose message also names the domain it was queued on."""
    def apply_async(self, args=None, kwargs=None, task_id=None, producer=None, link=None, link_error=None,
                    shadow=None, **options):
        """Queue the task with ACTING_HEADER set. A caller that already set the header is left alone, which a task
        queued at a commit needs: no lookup may run there.
        """
        headers = dict(options.pop('headers', None) or {})
        if ACTING_HEADER not in headers:   # a caller that names the domain needs no lookup (one queuing at a commit)
            headers[ACTING_HEADER] = _queuing_domain_id()
        return super().apply_async(args, kwargs, task_id, producer, link, link_error, shadow, headers=headers,
                                   **options)


def queued_domain_id(request) -> int | None:
    """The domain id a task's request carries: a worker's message headers are attributes of its request, an eager
    run's are in `request.headers`."""
    value = getattr(request, ACTING_HEADER, None)
    if value is None:
        value = (getattr(request, 'headers', None) or {}).get(ACTING_HEADER)
    return value if isinstance(value, int) else None


# task id -> the acting_for block its run is in
_runs: dict[str, ExitStack] = {}


@task_prerun.connect
def _act_as_the_queuing_domain(task_id=None, task=None, **_kwargs):
    """Before a task runs: act as the domain its message names. That is the primary when it names none, or a domain
    since removed; `acting_for` maps a local-only one to the primary.
    """
    stack = ExitStack()
    stack.enter_context(acting_for(domain_by_id(queued_domain_id(task.request))))
    _runs[task_id] = stack


@task_postrun.connect
def _stop_acting(task_id=None, **_kwargs):
    """After a task ends, failed or not: stop acting as its domain."""
    stack = _runs.pop(task_id, None)
    if stack is not None:
        stack.close()
