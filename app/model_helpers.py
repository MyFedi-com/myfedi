"""What app/models.py needs and app/utils.py offers too: helpers that read no model, so both can import them.

app.utils imports the models, so the models cannot import app.utils. A helper either of them needs belongs here as long as
it needs neither; app.utils keeps offering the names.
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

# The WHATWG URL Standard's basic URL parser normalises a URL BEFORE it reads
# the scheme (https://url.spec.whatwg.org/#concept-basic-url-parser):
#
#   step 1 - "remove any leading and trailing C0 control or space from input";
#            a C0 control or space is U+0000 to U+001F, or U+0020.
#   step 2 - "remove all ASCII tab or newline from input", from anywhere in it;
#            an ASCII tab or newline is U+0009, U+000A or U+000D.
#
# So a browser resolves href=" jav<TAB>ascript:alert(1)" to javascript:alert(1)
# and runs it on click. Deciding the scheme from the raw attribute value - which
# is what furl(href).scheme does, since furl performs none of this - misses every
# padded spelling. These two constants are that normalisation, and nothing else
# in this module may decide a scheme without applying them first.
_URL_LEADING_TRAILING_STRIP = ''.join(chr(c) for c in range(0x21))
_URL_TAB_OR_NEWLINE = str.maketrans('', '', '\t\n\r')

# WHATWG URL Standard, scheme start state and scheme state: a scheme is an ASCII
# alpha followed by any number of ASCII alphanumerics, '+', '-' and '.', ending
# at the first ':'. It is ASCII-lowercased before it is compared to anything,
# which is why the comparison below is case-insensitive.
_URL_SCHEME_PATTERN = re.compile(r'\A([A-Za-z][A-Za-z0-9+.\-]*):')

# Schemes an anchor's href may never carry out of sanitisation.
#
# THIS IS A BLOCKLIST, AND A BLOCKLIST IS THE WEAKER DESIGN. Its whole failure
# mode is the entry nobody thought of: 'livescript' and 'mocha' were missing
# until they were noticed in review, and there is no argument that the set is
# now complete - only that nothing else is currently known to be missing. An
# ALLOWLIST of known-safe schemes (http, https, mailto, and whatever else is
# genuinely needed) would be strictly stronger, because an unknown scheme would
# then be refused rather than admitted.
#
# It was not changed to an allowlist here, and the reason is scope rather than
# preference: allowlisting means auditing every scheme that legitimately appears
# in federated content across the fediverse - matrix:, xmpp:, gemini:, magnet:,
# ipfs:, tel:, ftp:, and the long tail of app-specific schemes remote software
# emits - and getting that audit wrong silently destroys legitimate links in
# every remote post, comment and profile that carries one. That audit is a
# separate piece of work with its own evidence and its own review. Until it
# happens this stays a blocklist, documented as one.
#
# What is in it and why:
#
# 'javascript' and 'vbscript' execute script in the current document's origin.
# 'livescript' (Netscape 4) and 'mocha' (Netscape 2/3) are the two legacy
# spellings of the same thing; no current browser executes either, so they are
# not a live hole - they are here because the set is a blocklist and they belong
# in it.
# 'data' lets an attacker supply the whole document (data:text/html,... or
# data:image/svg+xml,...); current browsers block top-level navigation to a
# data: URL, so blocking it here is defence in depth rather than a live hole,
# but PieFed has no reason to carry a data: URL in a link.
UNSAFE_URL_SCHEMES = frozenset({'javascript', 'vbscript', 'livescript', 'mocha', 'data'})


def url_scheme(url: str) -> str:
    """The scheme a browser would read from `url`, lowercased, or '' if it has none.

    Applies the WHATWG normalisation described above before looking, so
    url_scheme(' jav\\tascript:alert(1)') is 'javascript'.
    """
    normalized = url.strip(_URL_LEADING_TRAILING_STRIP).translate(_URL_TAB_OR_NEWLINE)
    match = _URL_SCHEME_PATTERN.match(normalized)
    return match.group(1).lower() if match else ''


def has_unsafe_url_scheme(url: str, unsafe_schemes: frozenset = UNSAFE_URL_SCHEMES) -> bool:
    """True if `url` names a scheme that must not survive sanitisation.

    The comparison is against a whole scheme, never a prefix: 'javascriptic:'
    and a path segment spelt 'javascript:' inside an https URL are both safe and
    must keep working.

    `unsafe_schemes` selects WHICH set to compare against; it does not change
    how the URL is read. There is deliberately one implementation of the
    normalisation and one implementation of the comparison, with href and src
    differing only in the set they pass (see UNSAFE_SRC_SCHEMES). Two
    implementations of one control is exactly what produced the back()/referrer()
    divergence this branch had to unpick.
    """
    return url_scheme(url) in unsafe_schemes


def html_to_text(html) -> str:
    if html is None or html == '':
        return ''
    soup = BeautifulSoup(html, 'html.parser')
    return soup.get_text()


def mastodon_extra_field_link(extra_field: str) -> str:
    """The href of the first anchor in a Mastodon PropertyValue field.

    Returns `extra_field` unchanged when the value carries no anchor with an
    href. A str in every path, so a caller may .strip() the result without
    checking it -- which is what app/activitypub/util.py:648 and :1157 do.

    Both of those call sites reach this function whenever the literal '<a '
    appears in a remote actor's attachment value, which is a substring test and
    not HTML validation. Two remote-controlled inputs used to get past it and
    crash:

      '<a class="x">link</a>'  -> KeyError('href') on tag['href'] here
      'text <a '               -> None here, then AttributeError on the
                                  caller's .strip()

    An anchor without an href does not hide a later one that has it: the first
    href found wins, which is what the callers want from a profile field.
    """
    soup = BeautifulSoup(extra_field, 'html.parser')
    for tag in soup.find_all('a'):
        href = tag.get('href')
        if href is not None:
            return href
    return extra_field


def boost_cache_entries(rows) -> list:
    """Shape (user_id, ap_id, display_name, created_at) rows into the post_boosts cache.

    Kept separate from the query so the stored JSON shape can be tested without
    a database. Input order is preserved; the caller chooses the ordering.
    """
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
    # D1435. An `if content_type is None:` arm stood above this, duplicating the
    # fallback below it, and it was unreachable: `mimetypes.guess_type` returns a
    # (type, encoding) TUPLE and never None, so the tuple's own `[0] is None` was
    # always the live test. The duplicate is gone rather than both being kept in
    # step by hand.
    try:
        guessed_type = mimetypes.guess_type(file_path)[0]
    except ValueError:
        # mimetypes urlparses its argument, which refuses an unbalanced IPv6 bracket ('https://[x/e.png'). A peer's
        # custom emoji url is one such argument; its type is then guessed from the extension, as for an unknown one.
        guessed_type = None
    if guessed_type is None:
        ext = os.path.splitext(file_path)[1].lower().lstrip('.')  # get extension without dot
        return f'image/{ext}' if ext else 'application/octet-stream'
    return guessed_type


def wilson_confidence_lower_bound(ups, downs, z = 1.281551565545) -> float:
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
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=600)
def recently_downvoted_posts(user_id) -> List[int]:
    post_ids = db.session.execute(
        text('SELECT post_id FROM "post_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
        {'user_id': user_id}).scalars()
    return sorted(post_ids)


@cache.memoize(timeout=600)
def recently_upvoted_post_replies(user_id) -> List[int]:
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect > 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)  # sorted so that in_sorted_list can be used


@cache.memoize(timeout=600)
def recently_downvoted_post_replies(user_id) -> List[int]:
    reply_ids = db.session.execute(text(
        'SELECT post_reply_id FROM "post_reply_vote" WHERE user_id = :user_id AND effect < 0 ORDER BY id DESC LIMIT 3000'),
                                   {'user_id': user_id}).scalars()
    return sorted(reply_ids)
