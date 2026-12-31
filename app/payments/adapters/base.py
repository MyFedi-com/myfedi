"""The contract every integrated payment provider implements, and the errors its adapter raises."""
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from app.payments.errors import InvalidWebhook, ProviderError  # noqa: F401  (re-exported: adapters raise them from here)


class Adapter(Protocol):
    """A payment provider, as `core`, the pages and the tasks see it: each kind has one shared instance, from
    `adapter_for`.

    `prepaid` says that a subscription is a period paid in advance, which the member renews, and not a charge that
    recurs. `available` is whether the provider is set up, and `on_onion` whether it may be offered on the onion.
    `checkout` gets `(offer, user, success_url, cancel_url, discount=None, credit_minor=0)` and returns the address to
    send the member to; `credit_minor` comes off the first payment too, for unused time on a lower tier.
    `parse_webhook` gets `(body, headers)` and returns the event's id with its neutral events, or raises InvalidWebhook.
    `cancel` takes a subscription's reference, and one already gone counts as done; `cancel_at_period_end` returns when
    it will end. `describe_price` returns a dict of amount_minor, currency and
    interval. `check_credentials` raises ProviderError if the provider refuses them.
    """
    kind: str
    prepaid: bool
    available: Callable[[], bool]
    on_onion: Callable[[], bool]
    checkout: Callable[..., str]
    parse_webhook: Callable[..., tuple[str, list]]
    cancel: Callable[[str], None]
    cancel_at_period_end: Callable[[str], datetime]
    billing_portal_url: Callable[[str, str], str]
    describe_price: Callable[[str], dict]
    check_credentials: Callable[[dict], None]
