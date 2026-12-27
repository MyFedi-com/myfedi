"""Refuses SVG files whose entity declarations could expand, and drops those the sanitizer did not pass."""
from __future__ import annotations

import os

from flask import current_app


MAX_SVG_SIZE = 10 * 1024 * 1024  # 10 MB


def refuse_svg_entity_declarations(svg_bytes: bytes) -> None:
    """Raise ValueError if an uploaded SVG declares an XML entity.

    Entity declarations are the actual threat in an SVG's DTD, and they are what
    the `<!DOCTYPE svg [<!ENTITY greater "x>y">]>` bypass exploited. A DOCTYPE
    that declares none -- the `<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" ...>`
    that Illustrator and Inkscape emit -- is accepted, because refusing it buys
    nothing: filter_svg never fetches an external DTD, never dereferences a SYSTEM
    or parameter entity, and an ELEMENT/ATTLIST/NOTATION declaration is inert
    (attribute defaults declared in an internal subset are not applied). All of
    that was established by execution against the installed py-svg-hush and is
    pinned by TestFilterSvgIsSafeWithoutPreStripping.

    ENCODING ASSUMPTION, and why UTF-16 is refused outright. The scan below reads
    ASCII bytes, so it is sound only over an ASCII-compatible encoding. Every
    encoding XML permits is ASCII-compatible except UTF-16 and UTF-32 -- the
    others have to be, because the XML declaration naming them must itself be
    readable -- and py-svg-hush accepts UTF-16 but not UTF-32. A UTF-16 document
    therefore carried `<!ENTITY` straight past this scan: the literal bytes
    simply are not present, and filter_svg went on to transcode the document and
    expand the entity. XML 1.0 section 4.3.3 requires a UTF-16 entity to begin
    with a byte order mark, and py-svg-hush refuses UTF-16 without one, so
    refusing FF FE / FE FF closes the whole of that surface.

    Refusing rather than decoding first is deliberate. Nothing in PieFed produces
    or expects a UTF-16 SVG; filter_svg's output is UTF-8 whatever it is given,
    so a UTF-16 upload was never stored as UTF-16 even when it was accepted; and
    decoding attacker-chosen bytes before scanning them would make this function
    correct only as long as its decode agreed with py-svg-hush's on every input,
    which is a much harder property to hold than "we do not accept UTF-16".

    The refusal is on the encoding, not on the content, so a harmless UTF-16 SVG
    is refused too. That is the cost, and it is why the guard is kept as narrow
    as it can be: a UTF-8 BOM is not a UTF-16 BOM, and a legacy 8-bit encoding
    such as ISO-8859-1 -- which filter_svg accepts and which spells `<!ENTITY`
    with exactly those bytes -- is not affected. Refusing everything that fails a
    UTF-8 decode would have caught ISO-8859-1 as well, for no gain.

    This refuses rather than strips. A regex hunting for a declaration's closing
    '>' is defeated by quoting -- XML 1.0 section 2.8 permits '>' inside a quoted
    EntityValue, so `<!ENTITY g "x>y">` ends a non-greedy `<\\!.*?>` match early
    and hands the parser a broken document -- and stripping also destroys valid
    comments and CDATA sections that contain '>'. Refusal can do neither.

    The scan is exact rather than a substring search. XML 1.0 section 2.4 forbids
    a literal '<' in character data and in attribute values, so in a well-formed
    document a raw '<!' can only begin a markup declaration, a comment or a CDATA
    section. Comments and CDATA sections are skipped by their terminators, '-->'
    and ']]>', neither of which can be quoted away the way a declaration's '>'
    can, so `<!-- <!ENTITY x "y"> -->` is correctly accepted. Any other '<!'
    advances by two rather than to its own '>', which is what lets a DOCTYPE's
    internal subset be scanned for the entity declarations it may contain.

    The ENTITY match is case-insensitive. XML is case-sensitive and only
    `<!ENTITY` is a real declaration, so this is deliberate slack in the
    refusing direction; the comment and CDATA terminators are matched exactly,
    because being lenient about those would mean skipping over bytes unexamined.

    An unterminated comment or CDATA section is refused: their contents cannot be
    skipped safely if the terminator is missing, and the document is not
    well-formed XML anyway.

    Nothing is modified -- this only inspects -- so no valid SVG can be damaged by
    it. Its false positives are all in the safe direction: the literal text
    '<!ENTITY' inside a processing instruction or inside a DOCTYPE's system
    literal is refused rather than accepted, and no real SVG contains one.
    """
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
    """Destroy an SVG that could not be sanitized.

    Truncate first, then unlink: truncation is what actually destroys the
    payload, and it has already happened if the unlink then fails for a reason
    of its own (a read-only directory, say).

    Only a regular file is touched. A missing path or a directory is left alone
    rather than being created or removed, so sanitize_svg's failure cases stay
    side-effect-free apart from the one file it was asked to clean.
    """
    if not os.path.isfile(filepath):
        return
    try:
        with open(filepath, 'wb'):
            pass
        os.remove(filepath)
    except OSError as e:
        current_app.logger.error(f"Could not discard unsanitized SVG {filepath}: {e}")
