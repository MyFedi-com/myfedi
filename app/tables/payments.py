"""Offers, payments, memberships, bitcoin invoices, promo codes and referrals."""
from __future__ import annotations

from app.clock import utcnow
from app.extensions import db


class Referral(db.Model):
    """Who referred whom (spec 2026-10-31 referral codes): one row per account created with a referral code."""
    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    referred_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True, nullable=False)
    code = db.Column(db.String(36), nullable=False, index=True)   # the code used, so a regenerated code's uses are told apart
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    referrer = db.relationship('User', foreign_keys=[referrer_id])
    referred = db.relationship('User', foreign_keys=[referred_id])


class PaymentProvider(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, unique=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    credentials = db.Column(db.Text)   # sealed by app/payments/credentials.py
    settings = db.Column(db.JSON)      # nothing secret


class Offer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(20), nullable=False)   # donation, subscription, link
    title = db.Column(db.String(255), nullable=False)
    offer_group = db.Column(db.String(50), nullable=False)   # a new subscription replaces others in its group (M7)
    provider_price_id = db.Column(db.String(255))
    url = db.Column(db.String(1024))   # a link-out's address (kind 'link'), which is all a link-out has
    amount_minor = db.Column(db.BigInteger)   # NULL only for a plan migrated from the environment, until it is imported
    currency = db.Column(db.String(3))
    interval = db.Column(db.String(10))
    grants_donor = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    donor_days = db.Column(db.Integer)   # how long a one-off payment grants the label; NULL means for good
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime, default=utcnow)


class OfferDomain(db.Model):
    """Which domains an offer is on. No rows means all of them (M2)."""
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', ondelete='CASCADE'), primary_key=True)


class Payment(db.Model):
    """The ledger (M6): no names, emails or IP addresses. Only app/payments/core.py writes it."""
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
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id'), index=True)   # NULL: migrated, and in group 'legacy'
    provider_kind = db.Column(db.String(20), nullable=False)
    provider_reference = db.Column(db.String(255), nullable=False, unique=True)
    status = db.Column(db.String(20), nullable=False)   # active, ended
    current_period_end = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow)
    ended_at = db.Column(db.DateTime)
    ends_at = db.Column(db.DateTime)   # cancelled, and paid up until then (plan phase 3, S22)
    reminded_at = db.Column(db.DateTime)   # last told their prepaid period is about to run out: daily, from 10 days before
    # One that renews by itself: the provider's next billing date, so what it is paid through. Prepaid ones keep their end
    # in current_period_end, which the expiry sweep keeps to; this one ends only when the provider says so.
    renews_at = db.Column(db.DateTime)
    # An organizer reward period: when its member was told the next one will not follow (organizer reward D4, OR13)
    renewal_noticed_at = db.Column(db.DateTime)
    reward_stopped_at = db.Column(db.DateTime)   # the organizer reward stopped it renewing at its provider


class BtcDailyRate(db.Model):
    """The price of one bitcoin in a currency, fixed at midnight UTC and held for that day (plan 2026-11-15 B1, B2)."""
    day = db.Column(db.Date, primary_key=True)
    currency = db.Column(db.String(3), primary_key=True)   # lower case, as offers keep it
    rate = db.Column(db.Numeric(24, 8), nullable=False)
    fixed_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class BtcpayInvoice(db.Model):
    """A BTCPay invoice this site made, with what it asked: its settlement is checked against this, not against the
    invoice's metadata (B3, B4)."""
    invoice_id = db.Column(db.String(255), primary_key=True)
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    expected_minor = db.Column(db.BigInteger, nullable=False)   # the price in the site's currency, after any code
    currency = db.Column(db.String(3), nullable=False)
    sats = db.Column(db.BigInteger, nullable=False)
    rate_day = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


# The roles a subscription tier carries (plan 2026-11-16-tier-roles D1): its members hold them while they have access
offer_role = db.Table('offer_role',
                      db.Column('offer_id', db.Integer, db.ForeignKey('offer.id', ondelete='CASCADE'), primary_key=True),
                      db.Column('role_id', db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'), primary_key=True,
                                index=True))


class PromoCode(db.Model):
    """A code to join or renew with (spec 2026-11-15-paid-membership-design.md D3, plan phase 2 G1): a gift of a free
    period of a tier now; percent and amount off later (phase 3). A member's referral code has a row too (owner_id),
    which carries the gift that joining with it gives (PM7)."""
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(64), nullable=False, unique=True)   # stored lower case and stripped (gifts.normalise)
    kind = db.Column(db.String(10), nullable=False)   # gift, percent, amount
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'), index=True)   # a gift's tier
    periods = db.Column(db.Integer)   # a gift's length: how many of its tier's billing periods (owner 2026-11-17)
    percent = db.Column(db.Integer)
    amount_minor = db.Column(db.BigInteger)
    max_uses = db.Column(db.Integer)   # NULL: as many as come
    expires_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), unique=True)   # a referral code's
    # A referral code's one benefit (plan 2026-11-16 R1): NULL the site's default; 'gift' (offer_id, days), 'discount'
    # (discount_code_id) or 'none' of its own
    benefit = db.Column(db.String(10))
    discount_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='SET NULL'))
    # A gift or discount code an admin made for this member to hand out (owner 2026-11-16): listed on their referral
    # page, but not a referral; it stays a working code if the account goes
    assigned_to = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    created_at = db.Column(db.DateTime, default=utcnow)


class PromoCodeUse(db.Model):
    """Each use of a code, which max_uses counts and the admin sees (G1, G7)."""
    __table_args__ = (db.UniqueConstraint('promo_code_id', 'user_id', name='uq_promo_code_use_once'),)

    id = db.Column(db.Integer, primary_key=True)
    promo_code_id = db.Column(db.Integer, db.ForeignKey('promo_code.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('member_subscription.id', ondelete='SET NULL'))
    used_at = db.Column(db.DateTime, default=utcnow)
    # A discount's use is reserved at checkout (plan phase 3 D4): the offer and the price expected, then the payment
    offer_id = db.Column(db.Integer, db.ForeignKey('offer.id', ondelete='SET NULL'))
    expected_minor = db.Column(db.BigInteger)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id', ondelete='SET NULL'))


class PaymentEvent(db.Model):
    """Which provider events have been applied, so a repeated webhook does nothing."""
    __table_args__ = (db.UniqueConstraint('provider_kind', 'event_id', name='uq_payment_event'),)

    id = db.Column(db.Integer, primary_key=True)
    provider_kind = db.Column(db.String(20), nullable=False)
    event_id = db.Column(db.String(255), nullable=False)
    received_at = db.Column(db.DateTime, default=utcnow)
