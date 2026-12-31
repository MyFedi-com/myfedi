"""Complimentary membership: given by an admin, or to a local account being set up that has held no subscription, never
bought. Its row is all there is, so the code that looks a subscription's provider up (cancelling on account deletion)
finds nothing to do."""
from datetime import datetime

from app.complimentary import KIND
from app.models import utcnow
from app.payments.adapters.base import InvalidWebhook, ProviderError


class ComplimentaryAdapter:
    """The adapter contract for complimentary membership: it is never on offer, and whatever would need a provider is
    refused. Not prepaid, as it has no end date."""
    kind = KIND
    prepaid = False

    def available(self) -> bool:
        """Never offered at checkout, and there is no webhook to answer."""
        return False

    def on_onion(self) -> bool:
        """Never on offer, there or anywhere."""
        return False

    def checkout(self, offer, user, success_url: str, cancel_url: str, discount=None, credit_minor: int = 0) -> str:
        """Refused: complimentary membership is given, not bought."""
        raise ProviderError('complimentary membership is given, not bought')

    def parse_webhook(self, body: bytes, headers) -> tuple[str, list]:
        """Refused: no provider sends one."""
        raise InvalidWebhook('complimentary membership has no webhook')

    def cancel(self, reference: str) -> None:
        """Nobody to tell: its row is all there is."""
        return None

    def cancel_at_period_end(self, reference: str) -> datetime:
        """Now, with nobody to tell."""
        return utcnow()

    def billing_portal_url(self, customer: str, return_url: str) -> str:
        """Refused: there is no billing."""
        raise ProviderError('complimentary membership has no billing')

    def describe_price(self, price_id: str) -> dict:
        """Refused: it has no price."""
        raise ProviderError('complimentary membership has no price')

    def check_credentials(self, values: dict) -> None:
        """Refused: it has no credentials."""
        raise ProviderError('complimentary membership has no credentials')
