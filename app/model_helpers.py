"""Helpers that read no model, for both app/models.py and app/utils.py.

app.utils imports the models, so the models cannot import app.utils. A helper either of them needs belongs here as
long as it needs neither; app.utils keeps offering the names.
"""
import math
import mimetypes
import os
import re
from typing import List

from babel.numbers import format_compact_decimal
from bs4 import BeautifulSoup
from flask import g
from sqlalchemy import text

from app.extensions import cache, db

# A browser normalises a URL before it reads the scheme (https://url.spec.whatwg.org/#concept-basic-url-parser): it
# strips leading and trailing U+0000 to U+0020, and removes tabs and newlines anywhere. So "jav<TAB>ascript:alert(1)"
# runs, and no scheme may be decided here without applying these two first.
_URL_LEADING_TRAILING_STRIP = ''.join(chr(c) for c in range(0x21))
_URL_TAB_OR_NEWLINE = str.maketrans('', '', '\t\n\r')

_URL_SCHEME_PATTERN = re.compile(r'\A([A-Za-z][A-Za-z0-9+.\-]*):')

# Schemes an anchor's href may never carry out of sanitisation: they run script in the page's origin, or ('data') supply
# the whole document. A blocklist, though an allowlist would be stronger: federated content carries many legitimate
# schemes (matrix:, xmpp:, magnet: and more), and leaving one out would destroy links in remote posts.
UNSAFE_URL_SCHEMES = frozenset({'javascript', 'vbscript', 'livescript', 'mocha', 'data'})


def url_scheme(url: str) -> str:
    """The scheme a browser would read from `url`, lowercased, or '' if it has none: url_scheme('
    jav\\tascript:alert(1)') is 'javascript'.
    """
    normalized = url.strip(_URL_LEADING_TRAILING_STRIP).translate(_URL_TAB_OR_NEWLINE)
    match = _URL_SCHEME_PATTERN.match(normalized)
    return match.group(1).lower() if match else ''


def has_unsafe_url_scheme(url: str, unsafe_schemes: frozenset = UNSAFE_URL_SCHEMES) -> bool:
    """True if a browser would read a scheme in `unsafe_schemes` from `url`.

    A whole scheme is compared, never a prefix: 'javascriptic:' and 'javascript:' inside an https URL's path are
    safe. A src attribute is checked with UNSAFE_SRC_SCHEMES (app/url_checks.py).
    """
    return url_scheme(url) in unsafe_schemes


def html_to_text(html) -> str:
    """The text of an HTML fragment, without its tags; '' for None. For previews and plain-text fields, not for
    sanitising.
    """
    if html is None or html == '':
        return ''
    soup = BeautifulSoup(html, 'html.parser')
    return soup.get_text()


def mastodon_extra_field_link(extra_field: str) -> str:
    """The href of the first anchor that has one in a Mastodon PropertyValue field, else `extra_field` unchanged.

    Always a str: a peer's value may hold '<a ' with no href, or no anchor at all.
    """
    soup = BeautifulSoup(extra_field, 'html.parser')
    for tag in soup.find_all('a'):
        href = tag.get('href')
        if href is not None:
            return href
    return extra_field


def boost_cache_entries(rows) -> list:
    """Shape (user_id, ap_id, display_name, created_at) rows into the post_boosts cache's JSON, in the order given."""
    return [
        {
            'user_id': user_id,
            'ap_id': ap_id if ap_id else '',
            'display_name': display_name,
            'created_at': created_at.isoformat() if created_at else '',
        }
        for user_id, ap_id, display_name, created_at in rows
    ]


def guess_mime_type(file_path: str) -> str:
    """The MIME type of a file by its name or URL. An unknown extension is taken as an image's, as custom emoji are what
    this is mostly asked about; no extension is application/octet-stream.
    """
    try:
        guessed_type = mimetypes.guess_type(file_path)[0]
    except ValueError:
        # mimetypes urlparses its argument, which refuses an unbalanced IPv6 bracket ('https://[x/e.png'), as a peer's
        # custom emoji url may hold
        guessed_type = None
    if guessed_type is None:
        ext = os.path.splitext(file_path)[1].lower().lstrip('.')
        return f'image/{ext}' if ext else 'application/octet-stream'
    return guessed_type


def wilson_confidence_lower_bound(ups, downs, z = 1.281551565545) -> float:
    """The score a comment is ranked by: the low end of the likely share of upvotes, so a few votes count for less than
    many of the same proportion. 0.0 with no votes.
    """
    if ups is None or ups < 0:
        ups = 0
    if downs is None or downs < 0:
        downs = 0
    n = ups + downs
    if n == 0:
        return 0.0
    p = float(ups) / n
    left = p + 1 / (2 * n) * z * z
    right = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    under = 1 + 1 / n * z * z
    return (left - right) / under


def humanize_number(value):
    """Return an abbreviated, human-readable number (e.g. 1.2k instead of 1215)"""

    if not value:
        return "0"

    return format_compact_decimal(value, locale=g.locale)


@cache.memoize(timeout=600)
def recently_upvoted_posts(user_id) -> List[int]:
    """The user's last 3000 upvoted post ids, ascending as in_sorted_list needs them, so a page marks its votes without
    a query per post. Cached for ten minutes: a caller that stores a vote clears it.
    """
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)


@cache.memoize(timeout=600)
def recently_downvoted_posts(user_id) -> List[int]:
    """`recently_upvoted_posts` for downvotes."""
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)


@cache.memoize(timeout=600)
def recently_upvoted_post_replies(user_id) -> List[int]:
    """`recently_upvoted_posts` for comments."""
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)


@cache.memoize(timeout=600)
def recently_downvoted_post_replies(user_id) -> List[int]:
    """`recently_upvoted_posts` for downvoted comments."""
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)
