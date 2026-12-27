"""The integrated payment providers, by kind."""
from app.payments.adapters.base import Adapter
from app.payments.adapters.btcpay_adapter import BtcpayAdapter
from app.payments.adapters.complimentary_adapter import ComplimentaryAdapter
from app.payments.adapters.gift_adapter import GiftAdapter
from app.payments.adapters.paypal_adapter import PaypalAdapter
from app.payments.adapters.reward_adapter import RewardAdapter
from app.payments.adapters.stripe_adapter import StripeAdapter

_ADAPTERS: dict[str, Adapter] = {StripeAdapter.kind: StripeAdapter(), BtcpayAdapter.kind: BtcpayAdapter(),
                                PaypalAdapter.kind: PaypalAdapter(), GiftAdapter.kind: GiftAdapter(),
                                ComplimentaryAdapter.kind: ComplimentaryAdapter(), RewardAdapter.kind: RewardAdapter()}


def adapter_for(kind: str) -> Adapter | None:
    """The provider of `kind`, or None for one there is no adapter for (a link-out, say). Every caller gets its adapter
    here."""
    return _ADAPTERS.get(kind)
