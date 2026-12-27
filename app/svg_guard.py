"""Refuses SVG files that declare entities or whose markup it cannot read plainly, and drops those the sanitizer did not
pass."""
from __future__ import annotations

import os

from flask import current_app


MAX_SVG_SIZE = 10 * 1024 * 1024


def refuse_svg_entity_declarations(svg_bytes: bytes) -> None:
    """Raise ValueError if an uploaded SVG declares an XML entity, is UTF-16, or leaves a comment or CDATA section open.

    Entities are the threat in an SVG's DTD, since filter_svg expands them; a DOCTYPE that declares none, as Illustrator
    and Inkscape write, is accepted. UTF-16 is refused because this scan reads ASCII bytes, and it is the only encoding
    filter_svg accepts in which '<!ENTITY' is spelt otherwise; filter_svg refuses one with no byte order mark, so
    testing for the mark is enough.

    In well-formed XML a raw '<!' begins only a declaration, a comment or a CDATA section (XML 1.0 section 2.4). The
    last two are skipped by their terminators. A declaration is never skipped to its '>', which a quoted value may hold,
    and so a DOCTYPE's internal subset is scanned too. The svg is only inspected, never changed."""
    if svg_bytes[:2] in (b'\xff\xfe', b'\xfe\xff'):
        raise ValueError('SVG must not be UTF-16: this scan reads ASCII bytes')

    i = 0
    while True:
        i = svg_bytes.find(b'<!', i)
        if i == -1:
            return
        if svg_bytes.startswith(b'<!--', i):
            end = svg_bytes.find(b'-->', i + 4)
            if end == -1:
                raise ValueError('SVG contains an unterminated comment')
            i = end + 3
        elif svg_bytes.startswith(b'<![CDATA[', i):
            end = svg_bytes.find(b']]>', i + 9)
            if end == -1:
                raise ValueError('SVG contains an unterminated CDATA section')
            i = end + 3
        elif svg_bytes[i:i + 8].upper() == b'<!ENTITY':
            raise ValueError('SVG entity declarations are not allowed')
        else:
            i += 2


def discard_unsanitized_svg(filepath: str) -> None:
    """Destroy an SVG that could not be sanitized. Truncated first, so its content is gone even if the unlink then
    fails. A missing path or a directory is left alone, and an OSError is only logged."""
    if not os.path.isfile(filepath):
        return
    try:
        with open(filepath, 'wb'):
            pass
        os.remove(filepath)
    except OSError as e:
        current_app.logger.error(f"Could not discard unsanitized SVG {filepath}: {e}")
