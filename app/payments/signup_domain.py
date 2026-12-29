"""Which domain an account belongs to when it is made by choosing a tier: the tier's sign-up domain, whichever domain the
form is on, or the one signed up on where the tier names none. A tier whose sign-up domain cannot take the account is
not offered: nobody is given an account on another domain than the one they were shown."""
from flask_babel import lazy_gettext as _l

from app.extensions import db
from app.payments.offers import offers_on
from app.storefront import DomainInfo, domain_rows, paid_registration, registration_mode_of
from app.tables.payments import Offer


def membership_tiers(domain: DomainInfo, onion: bool) -> list[Offer]:
    """What membership of `domain` may be paid for with: every subscription on offer there in the group of the domain's
    own. None where members do not pay, or while the domain's own isn't on offer. `onion` is whether the request is on
    one, where few providers can be used."""
    if not paid_registration(domain):
        return []
    offers = offers_on(domain.id, onion)
    own = next((offer for offer in offers if offer.id == domain.registration_offer_id), None)
    return [offer for offer in offers if own is not None and offer.kind == 'subscription'
            and offer.offer_group == own.offer_group]


def domain_fault(home: DomainInfo, offer: Offer, group: str):
    """Why `home` cannot be the sign-up domain of `offer` in `group`, for the admin, or None. Its accounts would never
    lapse on a domain that charges nothing, or that another group pays for."""
    if home.is_onion:
        return _l('An onion domain cannot be a sign-up domain.')
    if not home.federates:
        return _l('The sign-up domain does not federate.')
    if not paid_registration(home):
        return _l('Members of the sign-up domain do not pay.')
    if home.registration_offer_id == offer.id:
        return None
    own = db.session.get(Offer, home.registration_offer_id) if home.registration_offer_id else None
    if own is None or own.offer_group != group:
        return _l('Registration on the sign-up domain is paid for with another group of offers.')
    return None


def signup_domain(offer: Offer) -> DomainInfo | None:
    """The hosted domain `offer` names as its sign-up domain, or None."""
    return next((row for row in domain_rows() if row.id == offer.signup_domain_id), None) \
        if offer.signup_domain_id is not None else None


def signup_fault(offer: Offer):
    """Why accounts cannot be made on the sign-up domain of `offer` now, for the admin, or None."""
    home = signup_domain(offer)
    if home is None:
        return None
    if (fault := domain_fault(home, offer, offer.offer_group)) is not None:
        return fault
    if registration_mode_of(home) == 'Closed':
        return _l('Registration on the sign-up domain is closed.')
    if offer.id not in {tier.id for tier in membership_tiers(home, False)}:
        return _l('The sign-up domain does not sell this offer.')
    return None


def account_domain(offer: Offer, here: DomainInfo) -> DomainInfo | None:
    """The domain of an account made on `here` by choosing `offer`; None when it cannot be chosen there. On an onion only
    a tier whose accounts stay on it can: an account made there never federates."""
    home = signup_domain(offer)
    if home is None or home.id == here.id:
        return here
    return None if here.is_onion or signup_fault(offer) is not None else home
