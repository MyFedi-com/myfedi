"""Offers, payments, memberships, bitcoin invoices, promo codes and referrals."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class Referral(db.Model):
    """Who referred whom: one row per account created with a referral code."""
    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    referred_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True, nullable=False)
    code = db.Column(db.String(36), nullable=False, index=True)   # the code used, so a regenerated code's uses are told apart
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    referrer = db.relationship('User', foreign_keys=[referrer_id])
    referred = db.relationship('User', foreign_keys=[referred_id])


class PaymentProvider(db.Model):
    """A payment provider an admin has set up, one row per kind. `credentials` is sealed by app/payments/credentials.py;
    `settings` holds nothing secret, so it may be shown."""
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, unique=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    credentials = db.Column(db.Text)   # sealed by app/payments/credentials.py
    settings = db.Column(db.JSON)


class Offer(db.Model):
    """Something a member can pay for: a donation, a subscription, or a link out to another site (which has only a
    `url`). A new subscription replaces the member's others in the same `offer_group`, at once or, for a higher tier than
    it, when what is paid for of that one runs out."""
    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(20), nullable=False)   # donation, subscription, link
    title = db.Column(db.String(255), nullable=False)
    offer_group = db.Column(db.String(50), nullable=False)
    provider_price_id = db.Column(db.String(255))
    url = db.Column(db.String(1024))
    amount_minor = db.Column(db.BigInteger)   # NULL only for a plan migrated from the environment, until it is imported
    currency = db.Column(db.String(3))
    interval = db.Column(db.String(10))
    grants_donor = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    donor_days = db.Column(db.Integer)   # how long a one-off payment grants the label; NULL means for good
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime, default=utcnow)
    # the domain an account made by choosing it belongs to; NULL: the one signed up on (app/payments/signup_domain.py)
    signup_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='SET NULL',
                                                           name='fk_offer_signup_domain'))
    includes_site = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())


class OfferDomain(db.Model):
    """Which domains an offer is on. No rows means all of them."""
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='CASCADE'), primary_key=True)


class Payment(db.Model):
    """The ledger: no names, emails or IP addresses. Only app/payments/core.py writes it."""
    __table_args__ = (db.UniqueConstraint('provider_kind', 'provider_reference', name='uq_payment_provider_reference'),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id'), index=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    provider_reference = db.Column(db.String(255), nullable=False)
    amount_minor = db.Column(db.BigInteger, nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    status = db.Column(db.String(20), nullable=False)   # paid, refunded, mismatch
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    settled_at = db.Column(db.DateTime)


class MemberSubscription(db.Model):
    """A member's subscription to an offer, at a provider or paid for in advance.

    A prepaid one keeps its end in `current_period_end`, which the expiry sweep keeps to. One that renews by itself has
    the provider's next billing date in `renews_at` and ends only when the provider says so. `ends_at` is set once it is
    cancelled: paid up until then. The daily task reminds the holder of a prepaid one from 10 days before its end
    (`reminded_at`). `renewal_noticed_at` is when the holder of an organizer reward period was told that the next one
    will not follow; `reward_stopped_at` when the reward stopped a subscription renewing at its provider.
    `cancelled_at` is when its member chose to end it: cancelled it here or at the provider, had it refunded in whole or
    moved to another tier. `replaced_by_id` is the later one that took over the time it still had, which gets it back if
    that one is refunded (app/payments/core.py).
    """
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id'), index=True)   # NULL: migrated, and in group 'legacy'
    provider_kind = db.Column(db.String(20), nullable=False)
    provider_reference = db.Column(db.String(255), nullable=False, unique=True)
    status = db.Column(db.String(20), nullable=False)   # active, ended
    current_period_end = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow)
    ended_at = db.Column(db.DateTime)
    ends_at = db.Column(db.DateTime)
    reminded_at = db.Column(db.DateTime)
    renews_at = db.Column(db.DateTime)
    renewal_noticed_at = db.Column(db.DateTime)
    reward_stopped_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    replaced_by_id = db.Column(db.Integer, db.ForeignKey('member_subscription.id', ondelete='SET NULL'), index=True)


class BtcDailyRate(db.Model):
    """The price of one bitcoin in a currency, fixed at midnight UTC and held for that day."""
    day = db.Column(db.Date, primary_key=True)
    currency = db.Column(db.String(3), primary_key=True)   # lower case, as offers keep it
    rate = db.Column(db.Numeric(24, 8), nullable=False)
    fixed_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class BtcpayInvoice(db.Model):
    """A BTCPay invoice this site made, with what it asked: its settlement is checked against this, not against the
    invoice's metadata."""
    invoice_id = db.Column(db.String(255), primary_key=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    expected_minor = db.Column(db.BigInteger, nullable=False)   # the price in the site's currency, after any code
    currency = db.Column(db.String(3), nullable=False)
    sats = db.Column(db.BigInteger, nullable=False)
    rate_day = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


# The roles a subscription tier carries: its members hold them while they have access
offer_role = db.Table('offer_role',
                      db.Column('offer_id', db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True),
                      db.Column('role_id', db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'), primary_key=True,
                                index=True))


class PromoCode(db.Model):
    """A code to join or renew with: a gift of free periods of a tier, or a percentage or amount off. A member's
    referral code has a row too (owner_id), carrying the gift that joining with it gives."""
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(64), nullable=False, unique=True)   # stored lower case and stripped (gifts.normalise)
    kind = db.Column(db.String(10), nullable=False)   # gift, percent, amount
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)   # a gift's tier
    periods = db.Column(db.Integer)   # a gift's length: how many of its tier's billing periods
    percent = db.Column(db.Integer)
    amount_minor = db.Column(db.BigInteger)
    max_uses = db.Column(db.Integer)   # NULL: as many as come
    expires_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True)   # a referral code's
    # A referral code's one benefit: NULL the site's default; 'gift' (offer_id, periods), 'discount' (discount_code_id)
    # or 'none' of its own
    benefit = db.Column(db.String(10))
    discount_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='SET NULL'))
    # A gift or discount code an admin made for this member to hand out: listed on their referral page, but not a
    # referral; it stays a working code if the account goes
    assigned_to = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, default=utcnow)


class PromoCodeUse(db.Model):
    """Each use of a code, which max_uses counts and the admin sees. A discount's use is reserved at checkout with the
    offer and the price expected, and gets its payment later."""
    __table_args__ = (db.UniqueConstraint('promo_code_id', 'user_id', name='uq_promo_code_use_once'),)

    id = db.Column(db.Integer, primary_key=True)
    promo_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('member_subscription.id', ondelete='SET NULL'))
    used_at = db.Column(db.DateTime, default=utcnow)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'))
    expected_minor = db.Column(db.BigInteger)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id', ondelete='SET NULL'))


class TierCredit(db.Model):
    """What a member's unused time on a lower tier takes off a higher one's first payment. Reserved at checkout with the
    price expected; `payment_id` is set once it is paid, and `subscription_id` once the higher tier has started. A
    discount code taken off the same payment is `promo_code_use_id`. `sources` is what it took from each payment for the
    lower tier, by that payment's id, so that one refunded later no longer counts."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), nullable=False)
    amount_minor = db.Column(db.BigInteger, nullable=False)
    expected_minor = db.Column(db.BigInteger, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    promo_code_use_id = db.Column(db.Integer, db.ForeignKey('promo_code_use.id', ondelete='SET NULL'))
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id', ondelete='CASCADE'), index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('member_subscription.id', ondelete='CASCADE'))
    sources = db.Column(db.JSON)


class PaymentEvent(db.Model):
    """Which provider events have been applied, so a repeated webhook does nothing."""
    __table_args__ = (db.UniqueConstraint('provider_kind', 'event_id', name='uq_payment_event'),)

    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    event_id = db.Column(db.String(255), nullable=False)
    received_at = db.Column(db.DateTime, default=utcnow)
