"""Reads an HTTP Accept header as RFC 9110 defines it, for the code that decides whether a request asks for ActivityPub
or another machine format.
"""
from __future__ import annotations

import re



def _split_outside_quotes(text: str, separator: str) -> list:
    """text split at each separator that is not inside a double-quoted string (a backslash escapes in one)."""
    pieces, current, quoted, escaped = [], [], False, False
    for char in text:
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            pieces.append(''.join(current))
            current = []
            continue
        current.append(char)
    pieces.append(''.join(current))
    return pieces


def _parameter_value(value: str) -> str:
    """A parameter value as RFC 9110 section 5.6.6 reads it: a quoted-string loses its quotes and each quoted-pair its
    backslash (section 5.6.4, `\\"` is `"`). Any other value only has '"' stripped from its ends."""
    inner = value[1:-1]
    escaped_close = (len(inner) - len(inner.rstrip('\\'))) % 2 == 1   # an odd run of backslashes escapes the last "
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"' and not escaped_close:
        return re.sub(r'\\(.)', r'\1', inner)
    return value.strip('"')


def accepted_media_ranges(accept_header: str) -> list:
    """(media type, parameters, q) for each media range of an Accept header, in order. The media type and the parameter
    names are lowercased and a quoted value is unquoted; an absent or unreadable q is 1, and q is clamped to 0..1 (RFC
    9110 section 12.4.2)."""
    ranges = []
    for part in _split_outside_quotes(accept_header, ','):
        pieces = [piece.strip() for piece in _split_outside_quotes(part, ';')]
        media_type = pieces[0].lower()
        if not media_type:
            continue
        params, quality = {}, 1.0
        for piece in pieces[1:]:
            name, _, value = piece.partition('=')
            name, value = name.strip().lower(), _parameter_value(value.strip())
            if name == 'q':
                try:
                    quality = float(value)
                except ValueError:
                    quality = 1.0
                # NaN is unreadable too: it compares false with everything, so clamping would leave it NaN
                quality = 1.0 if quality != quality else min(max(quality, 0.0), 1.0)
            else:
                params[name] = value
        ranges.append((media_type, params, quality))
    return ranges
