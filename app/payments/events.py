"""What a provider adapter tells core, in nobody's vocabulary but ours. No provider payload gets past an adapter."""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Paid:
    """Money arrived. The reference is unique per provider, and is what a later refund names."""
    reference: str
    amount_minor: int
    currency: str
    user_id: int | None = None
    offer_id: int | None = None


@dataclass(frozen=True)
class Refunded:
    """A payment was given back in whole. Adapters never send this for part of one."""
    reference: str


@dataclass(frozen=True)
class SubscriptionStarted:
    """A subscription began. `renews_at` is the provider's next billing date in naive UTC, for one that renews by
    itself."""
    reference: str
    user_id: int | None
    offer_id: int | None
    renews_at: datetime | None = None


@dataclass(frozen=True)
class Renewed:
    """A subscription that renews by itself is paid through this naive UTC time: the provider's next billing date."""
    reference: str
    paid_through: datetime


@dataclass(frozen=True)
class SubscriptionEnded:
    """The provider says a subscription is over. `by_member` when it says that ending it was asked for there, rather
    than payments failing or a prepaid period running out."""
    reference: str
    by_member: bool = False


@dataclass(frozen=True)
class RenewalResumed:
    """A subscription set to end at its period end renews again: the member turned its renewal back on at the provider."""
    reference: str


@dataclass(frozen=True)
class CustomerKnown:
    """The provider's id for this member, which later events with no account in them are matched by."""
    user_id: int | None
    customer: str
