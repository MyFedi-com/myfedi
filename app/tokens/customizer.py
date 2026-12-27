"""The customizer: the separate application that edits token sets through this site's API. One admin setting names it,
`customizer_url`: an https origin. Unset, nothing links to it and no preview may be framed by anyone.

The value is checked when it is saved and again when it is read, so a value stored some other way never reaches a header
or a link unless it is a plain origin.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode, urlsplit
from app.utils import get_setting
from app.storefront import storefront_url

# A host name only: no wildcard, and no character a CSP source would read differently
_HOST = re.compile(r'(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*')

SETTING = 'customizer_url'


def origin_of(value) -> str | None:
    """`value` as an https origin (scheme, host, optional port; nothing else), or None when it is not one."""
    if not isinstance(value, str) or not value.isascii() or any(char in value for char in ' \t\r\n;,\'"<>\\'):
        return None
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or \
            parts.path not in ('', '/') or parts.query or parts.fragment:
        return None
    host = parts.hostname.lower()
    if not _HOST.fullmatch(host):
        return None
    return f'https://{host}{f":{port}" if port and port != 443 else ""}'   # as a browser names the origin


def customizer_origin() -> str | None:
    """The customizer's origin, or None when none is set or the stored value is not a plain https origin."""
    return origin_of(get_setting(SETTING, ''))


def customize_link(kind: str, owner_id: int) -> str | None:
    """Where "Customize" goes for owner (`kind`, `owner_id`): the customizer, told which site and which set; None
    when no customizer is set."""
    origin = customizer_origin()
    if origin is None:
        return None
    return f'{origin}/?' + urlencode({'site': storefront_url(), 'kind': kind, 'owner': owner_id})
