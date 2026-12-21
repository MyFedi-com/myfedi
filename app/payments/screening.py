"""Sanctions screening of bitcoin checkouts by the payer's location.

A payer located in a country on the BTCPay settings' list is refused before an invoice is made. Where the country
cannot be told (an onion request, a private address, no GeoIP database, an address it does not list) the checkout goes
on and the log says so. It is a risk-based step, not proof of where somebody is.
"""
from __future__ import annotations

import re

from flask import current_app, request
from flask_babel import _

from app.extensions import get_ip_address
from app.geoip import country_of_ip
from app.onion import is_onion_request
from app.payments.btcpay_client import btcpay_config
from app.usage_stats import mark_error_page
from app.utils import render_template

BTCPAY = 'btcpay'
# The list an operator starts with, until they save their own (an empty one turns screening off).
DEFAULT_BLOCKED_COUNTRIES = ('BY', 'CU', 'IR', 'KP', 'RU', 'VE')
_CODE = re.compile(r'^[A-Z]{2}$')


def parse_countries(text: str | None) -> list[str]:
    """Two-letter codes from text separated by spaces, commas or new lines, upper case, sorted, without repeats.
    Raises ValueError naming what is not a two-letter code."""
    codes = {part.strip().upper() for part in re.split(r'[\s,;]+', text or '') if part.strip()}
    wrong = sorted(code for code in codes if not _CODE.fullmatch(code))
    if wrong:
        raise ValueError(', '.join(wrong))
    return sorted(codes)


def blocked_countries(settings: dict | None) -> frozenset[str]:
    """The codes refused: the saved list, or the default list when none has been saved."""
    if not settings or 'blocked_countries' not in settings:
        return frozenset(DEFAULT_BLOCKED_COUNTRIES)
    saved = settings.get('blocked_countries')
    if isinstance(saved, str):
        saved = re.split(r'[\s,;]+', saved)
    if not isinstance(saved, (list, tuple)):
        return frozenset()
    return frozenset(code.strip().upper() for code in saved if isinstance(code, str) and _CODE.fullmatch(code.strip().upper()))


def payer_country() -> str:
    """The requester's country code, or '' when it cannot be told. An onion request's address is the tor
    container's, so it has none. A country header is used only when the operator names one (COUNTRY_SOURCE_HEADER)."""
    if is_onion_request():
        return ''
    header = current_app.config.get('COUNTRY_SOURCE_HEADER') or ''
    if header and request.headers.get(header):
        code = request.headers[header].strip().upper()
        return code if _CODE.fullmatch(code) else ''
    return country_of_ip(get_ip_address())


def refused_country(provider_kind: str, settings: dict | None, offer_id, user_id) -> str | None:
    """The blocked country a checkout with `provider_kind` comes from, or None when it may go on. Both outcomes that
    are not a plain pass are logged for the operator; the address itself is not."""
    if provider_kind != BTCPAY:
        return None
    blocked = blocked_countries(settings)
    if not blocked:
        return None
    country = payer_country()
    if not country:
        current_app.logger.info(f'Sanctions screening: country unknown for BTCPay checkout of offer {offer_id} by user '
                                f'{user_id} (onion: {is_onion_request()}); allowed')
        return None
    if country in blocked:
        current_app.logger.warning(f'Sanctions screening: BTCPay checkout of offer {offer_id} by user {user_id} '
                                   f'refused, located in {country}')
        return country
    return None


def sanctions_refusal(offer, user):
    """None when the checkout of `offer` may go on; otherwise the page that says it cannot be paid from here (451)."""
    if offer.provider_kind != BTCPAY:
        return None
    if refused_country(offer.provider_kind, btcpay_config(), offer.id, user.id if user else None) is None:
        return None
    mark_error_page()   # a 451: not a visit, so no usage beacon
    return render_template('generic_message.html', title=_('Payment unavailable'),
                           message=_('Bitcoin payments cannot be accepted from your location.')), 451
