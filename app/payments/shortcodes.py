"""Shortcodes in a CMS page, drawn when the page is shown, so they know who is looking and carry their CSRF token:

* `[checkout N]` draws offer N's payment button where it stands, much as /donations draws it (or a link to join, to log
  in or to the plan already held). A link written in markdown can't start a checkout, which is a POST carrying the
  member's CSRF token. `[checkout N Some words]` puts those words on the payment button. A BTCPay offer's button shows
  the day's bitcoin price beside it.
* `[btcprice N]` writes BTCPay offer N's price in bitcoin today, or nothing.

The stored HTML keeps the shortcodes. Code (`...` or an indented block) shows a shortcode as it is written.

Only the page's text is rewritten, never its markup: a shortcode in an attribute stays as written, since a button drawn
there would close the attribute and turn what follows into markup the sanitizer never saw.
"""
import re
import secrets

import flask
from bs4 import BeautifulSoup, NavigableString
from flask_login import current_user
from markupsafe import Markup

from app.complimentary import complimentary_of
from app.onion import is_onion_request
from app.payments.adapters import adapter_for
from app.payments.btc_price import todays_btc_price
from app.payments.core import active_subscriptions_of
from app.payments.offers import LINK, offers_here
from app.payments.registration import joinable_tier_ids

SHORTCODE = re.compile(r'\[(checkout|btcprice) (\d+)(?: ([^\]]+))?\]')
MARKS = ('[checkout ', '[btcprice ')
LITERAL = {'pre', 'code', 'script', 'style', 'textarea'}
BTCPAY = 'btcpay'


def checkout_shortcodes(html: str) -> Markup:
    """The page's own HTML, from its admin, with each shortcode in its text replaced by what it draws."""
    if not any(mark in html for mark in MARKS):
        return Markup(html)
    soup = BeautifulSoup(html, 'html.parser')
    texts = [text for text in soup.find_all(string=SHORTCODE)
             if type(text) is NavigableString   # an exact match: comments and CDATA are subclasses
             and not any(parent.name in LITERAL for parent in text.parents)]
    if not texts:
        return Markup(html)
    offers = {offer.id: offer for offer in offers_here()}
    prepaid = {offer.id for offer in offers.values() if offer.provider_kind != LINK and adapter_for(offer.provider_kind).prepaid}
    held = set()
    if current_user.is_authenticated:
        onion = is_onion_request()
        held = {row.offer_id for row in active_subscriptions_of(current_user) if not onion or row.current_period_end}
    held -= prepaid
    joinable = joinable_tier_ids(getattr(flask.g, 'site', None)) if current_user.is_anonymous else frozenset()
    complimentary = complimentary_of(current_user) is not None

    def btc_price(offer) -> str | None:
        return todays_btc_price(offer.amount_minor, offer.currency) \
            if offer is not None and offer.provider_kind == BTCPAY else None

    def button(match: re.Match) -> str:
        offer = offers.get(int(match.group(2)))
        if match.group(1) == 'btcprice':
            return btc_price(offer) or ''   # digits and a point, so no escaping is needed
        label = match.group(3).strip() if match.group(3) else None   # plain text: the template escapes it
        return flask.render_template('payments/_checkout_button.html', offer=offer, label=label,
                                     held=offer is not None and offer.id in held, complimentary=complimentary,
                                     joinable=offer is not None and offer.id in joinable,
                                     prepaid=offer is not None and offer.id in prepaid, btc_price=btc_price(offer))

    # Each button goes in after the soup is written out, at a marker no page can contain, so that the parser never
    # rewrites the template's markup
    marker = secrets.token_hex(16)
    buttons = []
    for text in texts:
        pieces, end = [], 0
        for match in SHORTCODE.finditer(text):
            pieces.append(text[end:match.start()])
            pieces.append(f'{marker}{len(buttons)}{marker}')
            buttons.append(button(match))
            end = match.end()
        pieces.append(text[end:])
        text.replace_with(''.join(pieces))
    return Markup(re.sub(f'{marker}(\\d+){marker}', lambda found: buttons[int(found.group(1))], str(soup)))

