"""Gifts: a free period of a tier, given by a code. Nothing is charged and nobody is asked, but a gift is a subscription
like the others: prepaid, so the daily sweep ends it and the reminder warns before it does."""
from datetime import datetime

from app.models import utcnow
from app.payments.adapters.base import InvalidWebhook, ProviderError


class GiftAdapter:
    """The adapter contract for a gift: it is never on offer, and whatever would need a provider is refused."""
    kind = 'gift'
    prepaid = True

    def available(self) -> bool:
        """Never offered at checkout, and there is no webhook to answer."""
        return False

    def on_onion(self) -> bool:
        """Never on offer, there or anywhere."""
        return False

    def checkout(self, offer, user, success_url: str, cancel_url: str, discount=None, credit_minor: int = 0) -> str:
        """Refused: a gift is given, not bought."""
        raise ProviderError('a gift is given by a code, not bought')

    def parse_webhook(self, body: bytes, headers) -> tuple[str, list]:
        """Refused: no provider sends one."""
        raise InvalidWebhook('gifts have no webhook')

    def cancel(self, reference: str) -> None:
        """Nobody to tell: its row is all there is."""
        return None

    def cancel_at_period_end(self, reference: str) -> datetime:
        """Now, with nobody to tell."""
        return utcnow()

    def billing_portal_url(self, customer: str, return_url: str) -> str:
        """Refused: there is no billing."""
        raise ProviderError('a gift has no billing')

    def describe_price(self, price_id: str) -> dict:
        """Refused: it has no price."""
        raise ProviderError('a gift has no price')

    def check_credentials(self, values: dict) -> None:
        """Refused: it has no credentials."""
        raise ProviderError('a gift has no credentials')
