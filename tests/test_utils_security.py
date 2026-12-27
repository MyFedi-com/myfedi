"""The XML and SVG input filters in app/utils.py and app/svg_guard.py, and the uploads, avatars, banners and remote
thumbnails that go through them.

The filters' expectations come from the standards, not from the implementation: XML 1.0 (Fifth Edition) sections 2.2
(`Char`), 2.4, 2.5, 2.7 and 2.8; RFC 3629 sections 3 and 10; and OWASP's cheat sheets on XXE and on evading XSS filters.
"""

import os
from io import BytesIO

import httpx
import pytest
from py_svg_hush import filter_svg
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import BadRequest

from app.community.util import save_banner_file, save_icon_file
from app.shared.upload import process_upload
from app.utils import gibberish, is_valid_xml_utf8, sanitize_svg, sanitize_svg_bytes, url_to_thumbnail_file
from app.svg_guard import MAX_SVG_SIZE, refuse_svg_entity_declarations

from tests.image_samples import MALFORMED_EXIF, assert_no_metadata, jpeg_with_gps_exif, jpeg_with_malformed_exif

KEEP_DATA_URL_MIME_TYPES = {"image": ["jpeg", "png", "gif", "webp", "avif"]}

MEDIA_ROOT = 'app/static'

pytestmark = pytest.mark.usefixtures('private_static_tree')


def files_under(root: str) -> list:
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            found.append(os.path.join(dirpath, name))
    return found

# A quoted entity value may contain '>' (XML 1.0 section 2.8), so the declaration does not end at the first one. A
# browser would render this and run the script.
DOCTYPE_GT_IN_QUOTED_VALUE = (
    b'<!DOCTYPE svg [<!ENTITY greater "x>y">]>'
    b'<svg xmlns="http://www.w3.org/2000/svg">'
    b'<script>alert(1)</script></svg>'
)


class TestIsValidXmlUtf8:
    """bytes must decode as strict UTF-8. Every code point must then match the XML 1.0 `Char` production."""

    def test_plain_ascii_is_valid(self):
        assert is_valid_xml_utf8(b'hello world') is True

    def test_a_str_is_accepted_as_well_as_bytes(self):
        """The RSS builders pass str."""
        assert is_valid_xml_utf8('hello world') is True

    def test_permitted_whitespace_is_valid(self):
        assert is_valid_xml_utf8(b'a\tb\nc\rd') is True

    def test_nul_is_rejected(self):
        assert is_valid_xml_utf8(b'\x00') is False

    def test_vertical_tab_and_form_feed_are_rejected(self):
        assert is_valid_xml_utf8(b'\x0b') is False
        assert is_valid_xml_utf8(b'\x0c') is False

    def test_control_range_14_to_31_is_rejected(self):
        assert is_valid_xml_utf8(b'\x0e') is False
        assert is_valid_xml_utf8(b'\x1f') is False

    def test_delete_is_permitted_by_the_char_production(self):
        """XML 1.0 only discourages #x7F; `Char` includes it. Refusing it would drop a post containing a DEL from the
        RSS feeds.
        """
        assert is_valid_xml_utf8(b'\x7f') is True

    def test_a_control_char_early_in_a_long_string_is_rejected(self):
        assert is_valid_xml_utf8(b'aaaaaaaaaa\x00aaaaaaaaaa') is False

    def test_a_control_char_at_the_very_end_of_a_string_is_rejected(self):
        assert is_valid_xml_utf8(b'aaaaaaaaaa\x00') is False

    def test_forbidden_fffe_is_rejected(self):
        """U+FFFE is in the gap between `Char`'s [#xE000-#xFFFD] and [#x10000-#x10FFFF]."""
        assert is_valid_xml_utf8(b'\xef\xbf\xbe') is False

    def test_forbidden_ffff_is_rejected(self):
        assert is_valid_xml_utf8(b'\xef\xbf\xbf') is False

    def test_fffd_the_replacement_character_is_valid(self):
        """The boundary on the other side: `Char`'s range ends at U+FFFD."""
        assert is_valid_xml_utf8(b'\xef\xbf\xbd') is True

    def test_surrogate_range_is_rejected(self):
        """`Char` leaves out D800-DFFF. As bytes they are invalid UTF-8 too, so the decode refuses them."""
        assert is_valid_xml_utf8(b'\xed\xa0\x80') is False   # U+D800, low end
        assert is_valid_xml_utf8(b'\xed\xbf\xbf') is False   # U+DFFF, high end

    def test_the_code_points_around_the_surrogate_block_are_valid(self):
        assert is_valid_xml_utf8('퟿') is True
        assert is_valid_xml_utf8('') is True

    def test_astral_plane_text_is_valid(self):
        assert is_valid_xml_utf8('\U00010000') is True
        assert is_valid_xml_utf8('\U0010ffff') is True

    def test_legitimate_multibyte_text_is_valid(self):
        assert is_valid_xml_utf8('日本語のテキスト'.encode('utf-8')) is True

    def test_empty_input_is_valid(self):
        assert is_valid_xml_utf8(b'') is True

    def test_short_inputs_do_not_raise(self):
        for raw in [b'', b'a', b'ab', b'\xef', b'\xef\xbf']:
            assert isinstance(is_valid_xml_utf8(raw), bool)

    @pytest.mark.parametrize('forbidden', [
        pytest.param(b'\xef\xbf\xbe', id='U+FFFE'),
        pytest.param(b'\xef\xbf\xbf', id='U+FFFF'),
        pytest.param(b'\xed\xa0\x80', id='U+D800'),
        pytest.param(b'\xed\xbf\xbf', id='U+DFFF'),
    ])
    @pytest.mark.parametrize('total_length', range(3, 13))
    def test_a_forbidden_sequence_is_caught_at_every_position(self, forbidden, total_length):
        """A scan of the raw bytes could miss a sequence at some offset, so every offset is tried."""
        for pos in range(total_length - 2):
            raw = b'a' * pos + forbidden + b'a' * (total_length - pos - 3)
            assert len(raw) == total_length
            assert is_valid_xml_utf8(raw) is False, f'escaped at offset {pos}'


class TestIsValidXmlUtf8EncodingValidity:
    """Byte sequences that are not UTF-8 at all (RFC 3629 section 3)."""

    @pytest.mark.parametrize('raw', [
        pytest.param(b'\xc0\x80', id='overlong-2-byte-NUL'),
        pytest.param(b'\xe0\x80\x80', id='overlong-3-byte-NUL'),
        pytest.param(b'\xf0\x80\x80\x80', id='overlong-4-byte-NUL'),
        pytest.param(b'\xc1\xaf', id='overlong-2-byte-solidus'),
    ])
    def test_overlong_forms_are_rejected(self, raw):
        r"""Overlong forms must be refused: b'\xc0\x80' is another spelling of NUL, which the filter forbids."""
        assert is_valid_xml_utf8(raw) is False

    @pytest.mark.parametrize('raw', [
        pytest.param(b'\x80', id='lone-continuation'),
        pytest.param(b'ab\x80cd', id='continuation-mid-string'),
    ])
    def test_lone_continuation_bytes_are_rejected(self, raw):
        """80-BF may appear only after a lead byte."""
        assert is_valid_xml_utf8(raw) is False

    @pytest.mark.parametrize('raw', [
        pytest.param(b'\xe2\x82', id='truncated-3-byte'),
        pytest.param(b'\xf0\x9f\x98', id='truncated-4-byte'),
    ])
    def test_truncated_sequences_are_rejected(self, raw):
        assert is_valid_xml_utf8(raw) is False

    @pytest.mark.parametrize('raw', [
        pytest.param(b'\xf5\x80\x80\x80', id='above-U+10FFFF'),
        pytest.param(b'\xfe', id='byte-FE'),
        pytest.param(b'\xff', id='byte-FF'),
    ])
    def test_bytes_that_can_never_appear_in_utf8_are_rejected(self, raw):
        assert is_valid_xml_utf8(raw) is False

    @pytest.mark.parametrize('raw', [
        pytest.param(b'\xf0\x8f\xbf\xbe', id='overlong-U+FFFE'),
        pytest.param(b'\xf0\x8f\xbf\xbf', id='overlong-U+FFFF'),
        pytest.param(b'\xf0\x8d\xa0\x80', id='overlong-U+D800'),
    ])
    def test_forbidden_code_points_are_rejected_in_their_overlong_spelling(self, raw):
        """A search for byte patterns would know only the shortest spelling of a forbidden code point, and an overlong
        one would pass it (RFC 3629 section 10).
        """
        assert is_valid_xml_utf8(raw) is False

    def test_a_lone_surrogate_str_is_rejected(self):
        """The callers give the str to feedgen, which cannot serialise a lone surrogate. Encoding it first with
        errors='ignore' would delete the surrogate and hide it.
        """
        assert is_valid_xml_utf8('\ud800') is False

    def test_a_lone_surrogate_is_rejected_inside_otherwise_valid_text(self):
        assert is_valid_xml_utf8('before\ud800after') is False


# Illustrator and Inkscape put this at the top of an SVG 1.1 export. It declares no entity, so it is accepted.
ILLUSTRATOR_DOCTYPE = (
    b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
    b'"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">'
)

# The same document in both UTF-16 byte orders. py-svg-hush refuses UTF-16 without a byte order mark, so these are the
# only two forms that reach it. A thousand references to a 1 KB entity turn about 6 KB into 1 MB.
_UTF16_ENTITY_SOURCE = ('<!DOCTYPE svg [<!ENTITY a "' + 'A' * 1000 + '">]>'
                        '<svg xmlns="http://www.w3.org/2000/svg"><text>' +
                        '&a;' * 1000 + '</text></svg>')
UTF16_ENTITY_SVG_LE = b'\xff\xfe' + _UTF16_ENTITY_SOURCE.encode('utf-16-le')
UTF16_ENTITY_SVG_BE = b'\xfe\xff' + _UTF16_ENTITY_SOURCE.encode('utf-16-be')


class TestRefuseSvgEntityDeclarations:
    """An uploaded SVG that declares an XML entity is refused, whatever the entity holds. Stripping the declaration
    instead would be bypassed by a quoted '>' and would damage valid comments and CDATA. A DOCTYPE that declares no
    entity is harmless.
    """

    def test_a_plain_svg_is_accepted(self):
        assert refuse_svg_entity_declarations(
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>') is None

    def test_a_doctype_that_declares_no_entities_is_accepted(self):
        """Refusing every DOCTYPE would reject Illustrator and Inkscape exports for no gain: filter_svg never fetches
        the DTD.
        """
        assert refuse_svg_entity_declarations(
            ILLUSTRATOR_DOCTYPE + b'<svg xmlns="http://www.w3.org/2000/svg"/>') is None

    def test_an_entity_declaration_is_refused(self):
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                b'<svg xmlns="http://www.w3.org/2000/svg"/>')

    @pytest.mark.parametrize('spelling', [
        pytest.param(b'<!ENTITY', id='canonical-uppercase'),
        pytest.param(b'<!entity', id='lowercase'),
        pytest.param(b'<!EnTiTy', id='mixed-case'),
    ])
    def test_the_entity_match_is_case_insensitive(self, spelling):
        """Only the uppercase spelling is valid XML. Matching the others errs on the side of refusing."""
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<!DOCTYPE svg [' + spelling + b' e "x">]>'
                b'<svg xmlns="http://www.w3.org/2000/svg"/>')

    @pytest.mark.parametrize('declaration', [
        pytest.param(b'<!ELEMENT svg ANY>', id='ELEMENT'),
        pytest.param(b'<!ATTLIST svg x CDATA #IMPLIED>', id='ATTLIST'),
        pytest.param(b'<!ATTLIST svg onload CDATA "alert(1)">', id='ATTLIST-with-default'),
        pytest.param(b'<!NOTATION gif SYSTEM "gif">', id='NOTATION'),
    ])
    def test_a_non_entity_declaration_is_accepted(self, declaration):
        """None of these declares an entity. `test_an_attlist_default_does_not_inject_an_attribute` shows the ATTLIST
        default does nothing.
        """
        assert refuse_svg_entity_declarations(
            b'<!DOCTYPE svg [' + declaration + b']>'
            b'<svg xmlns="http://www.w3.org/2000/svg"/>') is None

    def test_an_entity_inside_a_conditional_section_is_still_refused(self):
        """`<![INCLUDE[` is neither a comment nor a CDATA section, so its body must be scanned."""
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<![INCLUDE[<!ENTITY e "x">]]>'
                b'<svg xmlns="http://www.w3.org/2000/svg"/>')

    def test_an_entity_declared_alongside_other_declarations_is_still_found(self):
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<!DOCTYPE svg [<!ELEMENT svg ANY><!ENTITY e "x">]>'
                b'<svg xmlns="http://www.w3.org/2000/svg"/>')

    def test_an_entity_declaration_after_the_root_element_is_refused(self):
        """A check of the prolog alone would miss it."""
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<svg xmlns="http://www.w3.org/2000/svg">'
                b'<!ENTITY e "x"></svg>')

    def test_a_comment_is_not_mistaken_for_a_declaration(self):
        """A comment also begins with '<!', and must be skipped."""
        assert refuse_svg_entity_declarations(
            b'<svg xmlns="http://www.w3.org/2000/svg"><!-- hello --><rect/></svg>') is None

    def test_a_comment_containing_an_entity_declaration_is_not_refused(self):
        """A plain search for '<!ENTITY' would refuse this valid document."""
        assert refuse_svg_entity_declarations(
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<!-- <!ENTITY e "x"> --><rect/></svg>') is None

    def test_a_cdata_section_containing_an_entity_declaration_is_not_refused(self):
        assert refuse_svg_entity_declarations(
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<text><![CDATA[<!ENTITY e "x">]]></text></svg>') is None

    def test_a_comment_containing_gt_is_not_refused(self):
        """'>' is legal inside a comment and ends nothing."""
        assert refuse_svg_entity_declarations(
            b'<svg xmlns="http://www.w3.org/2000/svg"><!-- a > b --><rect/></svg>') is None

    def test_an_unterminated_comment_is_refused(self):
        """It is not well-formed XML, and the open comment could hide the rest of the file."""
        with pytest.raises(ValueError, match='unterminated comment'):
            refuse_svg_entity_declarations(
                b'<svg xmlns="http://www.w3.org/2000/svg"><!-- <rect/></svg>')

    def test_an_unterminated_cdata_section_is_refused(self):
        with pytest.raises(ValueError, match='unterminated CDATA'):
            refuse_svg_entity_declarations(
                b'<svg xmlns="http://www.w3.org/2000/svg"><text><![CDATA[x</text></svg>')

    def test_an_entity_declaration_after_a_comment_is_still_found(self):
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<svg xmlns="http://www.w3.org/2000/svg"><!-- x -->'
                b'<!ENTITY e "y"><rect/></svg>')

    def test_an_entity_declaration_after_a_cdata_section_is_still_found(self):
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(
                b'<svg xmlns="http://www.w3.org/2000/svg"><text><![CDATA[x]]></text>'
                b'<!ENTITY e "y"><rect/></svg>')

    def test_an_entity_declaration_quoting_a_gt_is_refused(self):
        """The closing '>' is not the first one, which is why the document is refused and not stripped."""
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(DOCTYPE_GT_IN_QUOTED_VALUE)

    @pytest.mark.parametrize('encoded', [
        pytest.param(UTF16_ENTITY_SVG_LE, id='utf-16-le-bom'),
        pytest.param(UTF16_ENTITY_SVG_BE, id='utf-16-be-bom'),
    ])
    def test_a_utf16_svg_is_refused(self, encoded):
        """The scan reads ASCII bytes, so it cannot see `<!ENTITY` in UTF-16, which filter_svg accepts and expands. The
        encoding itself is refused: no one needs an SVG in UTF-16.
        """
        assert b'<!ENTITY' not in encoded, 'the ASCII scan cannot see this declaration'
        with pytest.raises(ValueError, match='UTF-16'):
            refuse_svg_entity_declarations(encoded)

    def test_a_clean_utf16_svg_is_refused_too(self):
        """The refusal is of the encoding, not of the content."""
        clean = ('<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>').encode('utf-16')
        with pytest.raises(ValueError, match='UTF-16'):
            refuse_svg_entity_declarations(clean)

    def test_a_utf8_bom_is_not_mistaken_for_a_utf16_one(self):
        """After a UTF-8 byte order mark the text is ASCII-compatible, so the scan works."""
        assert refuse_svg_entity_declarations(
            b'\xef\xbb\xbf<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>') is None

    def test_a_legacy_eight_bit_encoding_is_still_accepted(self):
        """Every ASCII-compatible encoding spells `<!ENTITY` with the same bytes, so the scan is sound and the document
        need not be UTF-8.
        """
        latin1 = ('<?xml version="1.0" encoding="ISO-8859-1"?>'
                  '<svg xmlns="http://www.w3.org/2000/svg"><text>caf\xe9</text></svg>'
                  ).encode('latin-1')
        assert refuse_svg_entity_declarations(latin1) is None

    def test_an_entity_in_a_legacy_eight_bit_encoding_is_still_refused(self):
        latin1 = ('<!DOCTYPE svg [<!ENTITY e "caf\xe9">]>'
                  '<svg xmlns="http://www.w3.org/2000/svg"><text>&e;</text></svg>'
                  ).encode('latin-1')
        with pytest.raises(ValueError, match='entity declarations'):
            refuse_svg_entity_declarations(latin1)


class TestFilterSvgIsSafeWithoutPreStripping:
    """py-svg-hush's own behaviour, called directly. `sanitize_svg_bytes` hands it the document unchanged, so a release
    that started to resolve external entities must fail here.
    """

    def test_an_external_entity_naming_a_local_file_is_never_dereferenced(self):
        raw = (b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><text>&xxe;</text></svg>')
        result = filter_svg(raw, KEEP_DATA_URL_MIME_TYPES)
        assert b'root:' not in result
        assert b'/bin/' not in result
        assert b'<text/>' in result

    def test_an_external_dtd_is_never_fetched(self):
        """Port 9 (discard) would refuse or hang if the DTD were fetched."""
        raw = (b'<!DOCTYPE svg SYSTEM "http://127.0.0.1:9/evil.dtd">'
               b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
        assert b'<rect/>' in filter_svg(raw, KEEP_DATA_URL_MIME_TYPES)

    def test_a_parameter_entity_naming_a_local_file_is_never_dereferenced(self):
        raw = (b'<!DOCTYPE svg [<!ENTITY % pe SYSTEM "file:///etc/passwd">%pe;]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
        result = filter_svg(raw, KEEP_DATA_URL_MIME_TYPES)
        assert b'root:' not in result

    def test_a_nested_entity_reference_expands_within_a_budget(self):
        """Nested entities are allowed within a budget: expanding one entity's value may cause at most two more
        expansions, counted through the whole chain.
        """
        expands = (b'<!DOCTYPE svg [<!ENTITY a "AAAA"><!ENTITY b "&a;&a;">]>'
                   b'<svg xmlns="http://www.w3.org/2000/svg"><text>&b;</text></svg>')
        assert b'AAAAAAAA' in filter_svg(expands, KEEP_DATA_URL_MIME_TYPES)

        chain_of_three = (b'<!DOCTYPE svg [<!ENTITY a "AAAA"><!ENTITY b "&a;">'
                          b'<!ENTITY c "&b;">]>'
                          b'<svg xmlns="http://www.w3.org/2000/svg"><text>&c;</text></svg>')
        assert b'AAAA' in filter_svg(chain_of_three, KEEP_DATA_URL_MIME_TYPES)

        over_budget = (b'<!DOCTYPE svg [<!ENTITY a "AAAA"><!ENTITY b "&a;&a;&a;">]>'
                       b'<svg xmlns="http://www.w3.org/2000/svg"><text>&b;</text></svg>')
        with pytest.raises(ValueError, match='XML parsing error'):
            filter_svg(over_budget, KEEP_DATA_URL_MIME_TYPES)

        chain_of_four = (b'<!DOCTYPE svg [<!ENTITY a "AAAA"><!ENTITY b "&a;">'
                         b'<!ENTITY c "&b;"><!ENTITY d "&c;">]>'
                         b'<svg xmlns="http://www.w3.org/2000/svg"><text>&d;</text></svg>')
        with pytest.raises(ValueError, match='XML parsing error'):
            filter_svg(chain_of_four, KEEP_DATA_URL_MIME_TYPES)

    def test_billion_laughs_exceeds_the_budget_rather_than_being_banned(self):
        """Ten references exceed that budget at the first nested entity."""
        depth2 = (b'<!DOCTYPE lolz [<!ENTITY lol "lol">'
                  b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
                  b'<svg xmlns="http://www.w3.org/2000/svg"><text>&lol2;</text></svg>')
        with pytest.raises(ValueError, match='XML parsing error'):
            filter_svg(depth2, KEEP_DATA_URL_MIME_TYPES)

    def test_a_flat_expansion_amplifies_and_is_bounded_only_by_a_total_budget(self):
        """The nesting budget does not cover references in element content. Only a total of 256 MiB limits those, and a
        document far below MAX_SVG_SIZE reaches it. This is why `refuse_svg_entity_declarations` must have no blind
        spot. The total itself is measured in `TestFilterSvgExpansionBudgetIsExpensive`, which is skipped by default.
        """
        raw = (b'<!DOCTYPE svg [<!ENTITY a "' + b'A' * 1000 + b'">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><text>' +
               b'&a;' * 1000 + b'</text></svg>')
        result = filter_svg(raw, KEEP_DATA_URL_MIME_TYPES)

        assert len(raw) < 5 * 1024, 'the input for this test must stay small'
        assert len(result) > 1000 * 1000
        assert len(result) > 200 * len(raw)

    def test_an_entity_cannot_smuggle_a_script_element(self):
        """Entities are expanded before the filter runs, so the script is seen and removed."""
        raw = (b'<!DOCTYPE svg [<!ENTITY e "<script>alert(1)</script>">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg">&e;</svg>')
        result = filter_svg(raw, KEEP_DATA_URL_MIME_TYPES).lower()
        assert b'script' not in result
        assert b'alert' not in result

    def test_an_entity_cannot_smuggle_a_javascript_url(self):
        raw = (b'<!DOCTYPE svg [<!ENTITY js "javascript:alert(1)">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg" '
               b'xmlns:xlink="http://www.w3.org/1999/xlink">'
               b'<a xlink:href="&js;"><rect/></a></svg>')
        assert b'javascript' not in filter_svg(raw, KEEP_DATA_URL_MIME_TYPES).lower()

    def test_an_attlist_default_does_not_inject_an_attribute(self):
        """XML lets a DTD give an attribute a default value. If the parser applied it, a DTD with no entity could add
        onload.
        """
        raw = (b'<!DOCTYPE svg [<!ATTLIST svg onload CDATA "alert(1)">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
        result = filter_svg(raw, KEEP_DATA_URL_MIME_TYPES).lower()
        assert b'onload' not in result
        assert b'alert' not in result

    def test_a_doctype_alone_does_not_stop_filter_svg_sanitising(self):
        result = filter_svg(DOCTYPE_GT_IN_QUOTED_VALUE, KEEP_DATA_URL_MIME_TYPES)
        assert b'script' not in result.lower()
        assert b'<svg' in result


@pytest.mark.skipif(
    not os.environ.get('PIEFED_EXPENSIVE_SVG_TESTS'),
    reason='allocates ~500 MB of RSS; set PIEFED_EXPENSIVE_SVG_TESTS=1 to run',
)
class TestFilterSvgExpansionBudgetIsExpensive:
    """The 256 MiB total, measured. Skipped by default, since it takes about 500 MB of memory. To run it:

    PIEFED_EXPENSIVE_SVG_TESTS=1 ./scripts/run_tests.sh tests/test_utils_security.py -q
    """

    EXPANSION_BUDGET = 256 * 1024 * 1024

    @staticmethod
    def _document(expanded_bytes: int, unit: int = 1024) -> bytes:
        return (b'<!DOCTYPE svg [<!ENTITY a "' + b'A' * unit + b'">]>'
                b'<svg xmlns="http://www.w3.org/2000/svg"><text>' +
                b'&a;' * (expanded_bytes // unit) + b'</text></svg>')

    def test_the_total_expansion_budget_is_256_mib(self):
        under = self._document(self.EXPANSION_BUDGET - 10 * 1024)
        assert len(under) < 1024 * 1024, 'the INPUT is under 1 MB; only the output is huge'
        assert len(filter_svg(under, KEEP_DATA_URL_MIME_TYPES)) > 255 * 1024 * 1024

        over = self._document(self.EXPANSION_BUDGET + 10 * 1024)
        with pytest.raises(ValueError, match='XML parsing error'):
            filter_svg(over, KEEP_DATA_URL_MIME_TYPES)


class TestSanitizeSvgBytes:
    """The boundary for SVG content: a size limit and the refusal of entity declarations, then `filter_svg` from
    py-svg-hush. Nothing rewrites the bytes in between.
    """

    def test_a_plain_svg_survives(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
        assert b'<rect' in sanitize_svg_bytes(svg)

    def test_a_doctype_entity_declaration_is_refused(self):
        svg = (b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"/>')
        with pytest.raises(ValueError, match='entity declarations'):
            sanitize_svg_bytes(svg)

    def test_a_reference_to_a_declared_entity_is_refused(self):
        svg = (b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><text>&xxe;</text></svg>')
        with pytest.raises(ValueError, match='entity declarations'):
            sanitize_svg_bytes(svg)

    def test_billion_laughs_is_refused(self):
        svg = (b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><text>&lol2;</text></svg>')
        with pytest.raises(ValueError, match='entity declarations'):
            sanitize_svg_bytes(svg)

    def test_a_processing_instruction_does_not_survive(self):
        """An xml-stylesheet instruction can load remote XSLT."""
        svg = b'<?xml-stylesheet href="evil.xsl"?><svg xmlns="http://www.w3.org/2000/svg"/>'
        assert b'<?xml-stylesheet' not in sanitize_svg_bytes(svg)

    def test_an_illustrator_doctype_is_sanitized_rather_than_refused(self):
        """The script goes and the drawing stays: these are the most common SVG exports."""
        svg = (ILLUSTRATOR_DOCTYPE +
               b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
               b'<script>alert(1)</script><rect width="1" height="1"/></svg>')
        result = sanitize_svg_bytes(svg)
        assert b'script' not in result.lower()
        assert b'<rect' in result
        assert b'width="10"' in result

    def test_an_xml_declaration_is_accepted(self):
        """Almost every real SVG starts with one."""
        svg = (b'<?xml version="1.0" encoding="UTF-8"?>'
               b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
        assert b'<rect/>' in sanitize_svg_bytes(svg)

    @pytest.mark.parametrize('encoded', [
        pytest.param(UTF16_ENTITY_SVG_LE, id='utf-16-le-bom'),
        pytest.param(UTF16_ENTITY_SVG_BE, id='utf-16-be-bom'),
    ])
    def test_a_utf16_entity_svg_is_refused_rather_than_expanded(self, encoded):
        """Without the refusal filter_svg would expand 6 KB of input to about 1 MB."""
        with pytest.raises(ValueError, match='UTF-16'):
            sanitize_svg_bytes(encoded)

    def test_script_element_does_not_survive(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<script>alert(1)</script></svg>')
        assert b'<script' not in sanitize_svg_bytes(svg).lower()

    def test_uppercase_script_element_does_not_survive(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<SCRIPT>alert(1)</SCRIPT></svg>')
        assert b'script' not in sanitize_svg_bytes(svg).lower()

    def test_script_body_wrapped_in_cdata_does_not_survive(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<script><![CDATA[alert(1)]]></script></svg>')
        result = sanitize_svg_bytes(svg).lower()
        assert b'script' not in result
        assert b'alert' not in result

    def test_event_handler_attribute_does_not_survive(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
               b'<rect onclick="alert(2)"/></svg>')
        result = sanitize_svg_bytes(svg).lower()
        assert b'onload' not in result
        assert b'onclick' not in result

    def test_smil_animation_event_handler_does_not_survive(self):
        """SVG animation elements have event attributes of their own."""
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg"><rect>'
               b'<animate attributeName="x" onbegin="alert(1)"/></rect></svg>')
        assert b'onbegin' not in sanitize_svg_bytes(svg).lower()

    def test_javascript_url_in_an_xlink_href_does_not_survive(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg" '
               b'xmlns:xlink="http://www.w3.org/1999/xlink">'
               b'<a xlink:href="javascript:alert(1)"><rect width="1" height="1"/></a>'
               b'</svg>')
        assert b'javascript' not in sanitize_svg_bytes(svg).lower()

    def test_a_remote_url_is_not_left_pointing_off_site(self):
        """Otherwise the picture would send a request to the attacker when it loads."""
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<image href="http://evil.example/t.png"/></svg>')
        assert b'evil.example' not in sanitize_svg_bytes(svg)

    def test_a_data_url_with_a_disallowed_mime_type_is_dropped(self):
        """An SVG inside a data URL can itself hold a script, so `svg+xml` is not in the allowed list."""
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<image href="data:image/svg+xml;base64,YQ=="/></svg>')
        assert b'data:image/svg' not in sanitize_svg_bytes(svg)

    def test_a_data_url_with_an_allowed_mime_type_is_kept(self):
        svg = (b'<svg xmlns="http://www.w3.org/2000/svg">'
               b'<image href="data:image/png;base64,YQ=="/></svg>')
        assert b'data:image/png;base64,YQ==' in sanitize_svg_bytes(svg)

    def test_input_that_is_not_xml_fails_closed(self):
        with pytest.raises(ValueError):
            sanitize_svg_bytes(b'hello')

    def test_empty_input_fails_closed(self):
        with pytest.raises(ValueError):
            sanitize_svg_bytes(b'')

    def test_oversize_input_is_refused(self):
        with pytest.raises(ValueError, match='SVG file too large'):
            sanitize_svg_bytes(b'a' * (MAX_SVG_SIZE + 1))

    def test_exactly_the_limit_is_allowed(self):
        """Padded with trailing whitespace, which XML allows after the root element."""
        root = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
        payload = root + b' ' * (MAX_SVG_SIZE - len(root))
        assert len(payload) == MAX_SVG_SIZE
        assert b'<svg' in sanitize_svg_bytes(payload)

    def test_a_doctype_quoting_a_gt_is_refused(self):
        """The quoted '>' must make no difference: the document is refused for declaring an entity at all."""
        with pytest.raises(ValueError, match='entity declarations'):
            sanitize_svg_bytes(DOCTYPE_GT_IN_QUOTED_VALUE)

    def test_a_comment_containing_gt_does_not_corrupt_the_document(self):
        """A filter that cut at the first '>' would leave the rest of the comment as visible text in the picture."""
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><!-- a > b --><rect/></svg>'
        result = sanitize_svg_bytes(svg)
        assert b'b --&gt;' not in result, 'comment tail leaked into the document as text'
        assert b'&gt;' not in result
        assert b'<rect/>' in result

    def test_a_cdata_section_containing_gt_survives_intact(self):
        """'>' is ordinary data inside CDATA, and the text must not change."""
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text><![CDATA[a > b]]></text></svg>'
        result = sanitize_svg_bytes(svg)
        assert b'<text>a &gt; b</text>' in result
        assert b'<text> b]</text>' not in result

    def test_a_close_bracket_gt_in_text_is_not_eaten(self):
        """`]>` in ordinary text is not the end of a DOCTYPE."""
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><text>a]&gt;b</text></svg>'
        assert b'<text>a]&gt;b</text>' in sanitize_svg_bytes(svg)


class TestSanitizeSvgFile:
    """sanitize_svg_file, which rewrites a file on disk or removes one it cannot clean."""

    def test_a_clean_file_is_left_alone_and_reports_success(self, app, tmp_path):
        path = tmp_path / 'clean.svg'
        original = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
        path.write_bytes(original)

        assert sanitize_svg(str(path)) is True
        assert b'<rect' in path.read_bytes()

    def test_a_hostile_file_that_can_be_sanitized_is_rewritten_in_place(self, app, tmp_path):
        path = tmp_path / 'hostile.svg'
        path.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
                         b'<script>alert(2)</script><rect/></svg>')

        assert sanitize_svg(str(path)) is True
        result = path.read_bytes()
        assert b'script' not in result.lower()
        assert b'onload' not in result.lower()
        assert b'<rect/>' in result

    def test_an_already_sanitized_file_is_not_rewritten(self, app, tmp_path):
        """The modification time is set to the epoch first, so any rewrite would move it."""
        path = tmp_path / 'already-clean.svg'
        canonical = sanitize_svg_bytes(
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
        path.write_bytes(canonical)
        os.utime(path, (0, 0))

        assert sanitize_svg(str(path)) is True
        assert path.read_bytes() == canonical
        assert os.stat(path).st_mtime == 0, 'file was rewritten despite being unchanged'

    def test_a_missing_file_reports_failure_rather_than_raising(self, app, tmp_path):
        """Callers rely on False, not on an exception. The missing file must not be created either."""
        missing = tmp_path / 'does-not-exist.svg'
        assert sanitize_svg(str(missing)) is False
        assert not missing.exists()

    def test_a_directory_path_reports_failure_without_removing_it(self, app, tmp_path):
        """Only a regular file may be destroyed on failure."""
        assert sanitize_svg(str(tmp_path)) is False
        assert tmp_path.is_dir()

    def test_a_file_the_sanitizer_rejects_does_not_survive_on_disk(self, app, tmp_path):
        """A browser would render these bytes and run the script. The file is destroyed before False is returned, so
        even a caller that ignores the answer cannot publish it.
        """
        path = tmp_path / 'quoted-gt.svg'
        path.write_bytes(DOCTYPE_GT_IN_QUOTED_VALUE)

        assert sanitize_svg(str(path)) is False
        assert not path.exists()

    def test_an_oversize_file_does_not_survive_on_disk(self, app, tmp_path):
        """The size limit stops it before the filter runs. The padding is a comment, so the document stays renderable.
        """
        path = tmp_path / 'huge-hostile.svg'
        payload = (b'<svg xmlns="http://www.w3.org/2000/svg">'
                   b'<script>alert(1)</script>'
                   b'<!--' + b'A' * MAX_SVG_SIZE + b'--></svg>')
        path.write_bytes(payload)

        assert sanitize_svg(str(path)) is False
        assert not path.exists()

    def test_a_file_that_is_not_xml_at_all_does_not_survive(self, app, tmp_path):
        """An HTML file renamed to .svg."""
        path = tmp_path / 'not-really.svg'
        path.write_bytes(b'<html><body><script>alert(1)</script></body></html>')

        assert sanitize_svg(str(path)) is False
        assert not path.exists()

    def test_a_utf16_file_does_not_survive_on_disk(self, app, tmp_path):
        """filter_svg alone would accept this file and expand its entity."""
        path = tmp_path / 'utf16.svg'
        path.write_bytes(UTF16_ENTITY_SVG_LE)

        assert sanitize_svg(str(path)) is False
        assert not path.exists()


class TestProcessUploadRejectsUnsanitizableSvg:
    """`process_upload` in app/shared/upload.py. An SVG skips the Pillow re-encode, so nothing after `sanitize_svg`
    would catch a bad one. user=None writes no database rows. Files land under app/static/media/, in the test's private
    tree.
    """

    @staticmethod
    def _upload(payload: bytes, filename: str = 'x.svg') -> FileStorage:
        return FileStorage(stream=BytesIO(payload), filename=filename)

    @staticmethod
    def _stored_path(url: str) -> str:
        """The path on disk of the URL that `process_upload` returned."""
        return 'app/static/' + url.split('/static/', 1)[1]

    def test_an_svg_that_cannot_be_sanitized_is_rejected(self, app):
        with app.app_context():
            with pytest.raises(Exception, match='could not be sanitized'):
                process_upload(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE))

    def test_the_rejected_svg_is_not_left_anywhere_under_the_media_root(self, app):
        media_root = 'app/static'
        before = self._snapshot(media_root)
        with app.app_context():
            with pytest.raises(Exception, match='could not be sanitized'):
                process_upload(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE))
        after = self._snapshot(media_root)

        new_files = sorted(set(after) - set(before))
        try:
            for path in new_files:
                assert b'<script' not in open(path, 'rb').read().lower(), \
                    f'hostile payload survived at {path}'
            assert new_files == [], f'rejected upload left files behind: {new_files}'
        finally:
            for path in new_files:
                os.remove(path)

    def test_an_illustrator_doctype_svg_uploads_and_is_sanitized(self, app):
        """A DOCTYPE without entity declarations, as Illustrator writes, is no reason to refuse the file. It is stored
        with its drawing kept and its script removed.
        """
        payload = (ILLUSTRATOR_DOCTYPE +
                   b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
                   b'<script>alert(1)</script><rect width="1" height="1"/></svg>')
        with app.app_context():
            url = process_upload(self._upload(payload, filename='logo.svg'))
            stored = self._stored_path(url)
            try:
                content = open(stored, 'rb').read()
                assert b'script' not in content.lower()
                assert b'<rect' in content
                assert b'width="10"' in content
            finally:
                os.remove(stored)

    def test_a_clean_svg_still_uploads_and_is_sanitized(self, app):
        payload = (b'<svg xmlns="http://www.w3.org/2000/svg">'
                   b'<script>alert(1)</script><rect width="1" height="1"/></svg>')
        with app.app_context():
            url = process_upload(self._upload(payload))
            stored = self._stored_path(url)
            try:
                content = open(stored, 'rb').read()
                assert b'script' not in content.lower()
                assert b'<rect' in content
            finally:
                os.remove(stored)

    @staticmethod
    def _snapshot(root: str) -> list:
        return files_under(root)


class TestSaveIconFileRejectsUnsanitizableSvg:
    """`save_icon_file` in app/community/util.py, which any member reaches by uploading an avatar. An SVG skips the
    Pillow re-encode, so one stored unsanitized would run script on this site's own origin. abort(400) is how the
    function refuses any upload.
    """

    @staticmethod
    def _upload(payload: bytes, filename: str = 'avatar.svg') -> FileStorage:
        return FileStorage(stream=BytesIO(payload), filename=filename)

    def test_a_hostile_svg_avatar_is_rejected(self, app):
        with app.app_context():
            with pytest.raises(BadRequest):
                save_icon_file(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE), 'users')

    def test_a_utf16_svg_avatar_is_rejected(self, app):
        with app.app_context():
            with pytest.raises(BadRequest):
                save_icon_file(self._upload(UTF16_ENTITY_SVG_LE), 'users')

    def test_the_rejected_avatar_is_not_left_anywhere_under_the_media_root(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            with pytest.raises(BadRequest):
                save_icon_file(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE), 'users')
        new_files = sorted(set(files_under(MEDIA_ROOT)) - set(before))

        try:
            for path in new_files:
                with open(path, 'rb') as f:
                    assert b'<script' not in f.read().lower(), \
                        f'hostile payload survived at {path}'
            assert new_files == [], f'rejected upload left files behind: {new_files}'
        finally:
            for path in new_files:
                os.remove(path)

    def test_a_clean_svg_avatar_is_stored_and_sanitized(self, app, db_session):
        """`db_session` is needed because the File row is added to the session on success."""
        payload = (b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
                   b'<script>alert(1)</script><rect width="1" height="1"/></svg>')
        with app.app_context():
            file = save_icon_file(self._upload(payload), 'users')
            try:
                with open(file.file_path, 'rb') as f:
                    content = f.read()
                assert b'script' not in content.lower()
                assert b'<rect' in content
            finally:
                os.remove(file.file_path)


class TestSaveBannerFileRejectsUnsanitizableSvg:
    """`save_banner_file` in app/community/util.py. It shares the icon's list of extensions, but Pillow cannot open an
    SVG, so every SVG banner is refused with a 400. The uploaded bytes must not stay on disk.
    """

    @staticmethod
    def _upload(payload: bytes, filename: str = 'cover.svg') -> FileStorage:
        return FileStorage(stream=BytesIO(payload), filename=filename)

    def test_a_hostile_svg_banner_is_rejected(self, app):
        with app.app_context():
            with pytest.raises(BadRequest):
                save_banner_file(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE), 'users')

    def test_the_rejected_banner_is_not_left_anywhere_under_the_media_root(self, app):
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            with pytest.raises(BadRequest):
                save_banner_file(self._upload(DOCTYPE_GT_IN_QUOTED_VALUE), 'users')
        new_files = sorted(set(files_under(MEDIA_ROOT)) - set(before))

        try:
            for path in new_files:
                with open(path, 'rb') as f:
                    assert b'<script' not in f.read().lower(), \
                        f'hostile payload survived at {path}'
            assert new_files == [], f'rejected upload left files behind: {new_files}'
        finally:
            for path in new_files:
                os.remove(path)


class TestUrlToThumbnailFileDropsUnsanitizableSvg:
    """The fetch of a remote thumbnail, in app/utils.py. `sanitize_svg_bytes` raises ValueError and `edit_post` catches
    nothing, so an SVG it refuses must give None, like a thumbnail that could not be fetched.
    """

    URL = 'https://thumbnails.example/hostile.svg'

    @staticmethod
    def _svg_response(payload: bytes) -> httpx.Response:
        return httpx.Response(200, content=payload,
                              headers={'content-type': 'image/svg+xml'})

    def test_an_entity_bearing_remote_svg_is_dropped_rather_than_raising(self, app, http_mock):
        http_mock.get(self.URL).mock(return_value=self._svg_response(DOCTYPE_GT_IN_QUOTED_VALUE))
        with app.app_context():
            assert url_to_thumbnail_file(self.URL) is None

    def test_a_utf16_remote_svg_is_dropped_rather_than_raising(self, app, http_mock):
        http_mock.get(self.URL).mock(return_value=self._svg_response(UTF16_ENTITY_SVG_LE))
        with app.app_context():
            assert url_to_thumbnail_file(self.URL) is None

    def test_an_oversize_remote_svg_is_dropped_rather_than_raising(self, app, http_mock):
        """The other ValueError. The padding is a comment, so the document stays well-formed."""
        payload = (b'<svg xmlns="http://www.w3.org/2000/svg">'
                   b'<!--' + b'A' * MAX_SVG_SIZE + b'--></svg>')
        http_mock.get(self.URL).mock(return_value=self._svg_response(payload))
        with app.app_context():
            assert url_to_thumbnail_file(self.URL) is None

    def test_the_dropped_svg_is_not_left_anywhere_under_the_media_root(self, app, http_mock):
        http_mock.get(self.URL).mock(return_value=self._svg_response(DOCTYPE_GT_IN_QUOTED_VALUE))
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            assert url_to_thumbnail_file(self.URL) is None
        new_files = sorted(set(files_under(MEDIA_ROOT)) - set(before))

        try:
            assert new_files == [], f'dropped thumbnail left files behind: {new_files}'
        finally:
            for path in new_files:
                os.remove(path)

    def test_a_clean_remote_svg_still_becomes_a_thumbnail(self, app, http_mock):
        payload = (b'<svg xmlns="http://www.w3.org/2000/svg">'
                   b'<script>alert(1)</script><rect width="1" height="1"/></svg>')
        http_mock.get(self.URL).mock(return_value=self._svg_response(payload))
        with app.app_context():
            file = url_to_thumbnail_file(self.URL)
            assert file is not None
            try:
                with open(file.thumbnail_path, 'rb') as f:
                    content = f.read()
                assert b'script' not in content.lower()
                assert b'<rect' in content
            finally:
                os.remove(file.thumbnail_path)


class TestARemoteServerDoesNotChooseTheFileExtension:
    """A peer chooses the Content-Type, and `url_to_thumbnail_file` writes the body where this instance serves it.
    'image/html' must not become an .html file: that would be stored XSS, reached by federating a post. Known image
    extensions are kept and anything else becomes `.img`, which Pillow can still read by its content.
    """

    HOSTILE = b'<html><script>alert(document.domain)</script></html>'

    @staticmethod
    def _response(content: bytes, content_type: str) -> httpx.Response:
        return httpx.Response(200, content=content,
                              headers={'content-type': content_type})

    def _fetch(self, app, http_mock, content_type, content=None, url=None):
        """Fetch one thumbnail; return the result and the files left on disk."""
        url = url or f'https://thumbnails.example/{gibberish(8)}.img'
        http_mock.get(url).mock(return_value=self._response(
            content if content is not None else self.HOSTILE, content_type))
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            result = url_to_thumbnail_file(url)
        left = sorted(set(files_under(MEDIA_ROOT)) - set(before))
        return result, left

    @pytest.mark.parametrize('content_type', [
        'image/html',
        'image/xhtml+xml',
        'image/php',
        'image/javascript',
        'image/svg',  # not svg+xml, so the sanitiser is not reached
        'image/png x',
        'image/',
        'image/' + 'a' * 200,
    ])
    def test_a_content_type_that_is_not_an_image_is_dropped(self, app, http_mock,
                                                            content_type):
        result, left = self._fetch(app, http_mock, content_type)
        try:
            assert result is None
            assert left == [], f'left behind: {left}'
        finally:
            for path in left:
                os.remove(path)

    def test_nothing_is_written_with_a_scriptable_extension(self, app, http_mock):
        forbidden = ('.html', '.htm', '.xhtml', '.xhtml+xml', '.php', '.js',
                     '.javascript', '.phtml')
        for content_type in ('image/html', 'image/php', 'image/js',
                             'image/javascript', 'image/xhtml+xml'):
            result, left = self._fetch(app, http_mock, content_type)
            try:
                assert result is None
                for path in left:
                    assert not path.lower().endswith(forbidden), path
            finally:
                for path in left:
                    os.remove(path)

    def test_a_body_pillow_refuses_leaves_nothing_behind(self, app, http_mock):
        """The content type is one we accept, but the body is not an image."""
        result, left = self._fetch(app, http_mock, 'image/png',
                                   content=b'not a png at all')
        try:
            assert result is None
            assert left == [], f'left behind: {left}'
        finally:
            for path in left:
                os.remove(path)

    @pytest.mark.parametrize('size', [(7072, 7072), (10000, 10000)],
                             ids=['just_over_the_cap', 'pillow_warning_band'])
    def test_an_image_over_the_pixel_cap_leaves_nothing_behind(self, app, http_mock, size):
        """A PNG of a few KB can declare 50 megapixels. Pillow must refuse it at its header, before decoding it."""
        import io

        from PIL import Image as PILImage

        from app.constants import IMAGE_PIXEL_CAP

        assert size[0] * size[1] > IMAGE_PIXEL_CAP
        buffer = io.BytesIO()
        PILImage.new('1', size).save(buffer, format='PNG')
        result, left = self._fetch(app, http_mock, 'image/png', content=buffer.getvalue())
        try:
            assert result is None
            assert left == [], f'left behind: {left}'
        finally:
            for path in left:
                os.remove(path)

    @staticmethod
    def _gif_screen(width, height, frames=1):
        """A GIF of one-pixel frames on a width x height screen: under 60 bytes, but Pillow decodes each frame onto a
        full-screen canvas.
        """
        import struct

        out = b'GIF89a' + struct.pack('<HHBBB', width, height, 0, 0, 0)
        for _ in range(frames):
            out += b',' + struct.pack('<HHHHB', 0, 0, 1, 1, 0) + b'\x02\x02\x44\x01\x00'
        return out + b';'

    @pytest.mark.parametrize('width, height, frames', [(6144, 6144, 1), (4001, 4000, 1), (2400, 2400, 3)],
                             ids=['gif_37_7_mp', 'just_over_the_remote_cap', 'three_frames_over_it_together'])
    def test_an_image_over_the_remote_cap_is_refused_before_it_is_decoded(self, app, http_mock, monkeypatch,
                                                                          width, height, frames):
        """A GIF of a few dozen bytes can declare enough pixels, within IMAGE_PIXEL_CAP, to cost seconds of CPU for two
        small thumbnails. The cap counts width x height x frames, so many smaller frames are bounded too.
        """
        from PIL import ImageFile

        from app.constants import IMAGE_PIXEL_CAP, REMOTE_THUMBNAIL_PIXEL_CAP

        assert REMOTE_THUMBNAIL_PIXEL_CAP < width * height * frames <= IMAGE_PIXEL_CAP
        loads = []
        real_load = ImageFile.ImageFile.load
        monkeypatch.setattr(ImageFile.ImageFile, 'load', lambda img: loads.append(img) or real_load(img))
        result, left = self._fetch(app, http_mock, 'image/gif', content=self._gif_screen(width, height, frames))
        try:
            assert result is None
            assert left == [], f'left behind: {left}'
            assert loads == []
        finally:
            for path in left:
                os.remove(path)

    def test_a_later_frame_reaching_past_the_screen_is_not_decoded_at_that_size(self, app, http_mock, monkeypatch):
        """Pillow grows a GIF's size for a frame that reaches past the screen, but only on seeking to it, so the cap
        check counts this one as 2 pixels. That is enough only because frame 0 alone is decoded.
        """
        import struct

        from PIL import ImageFile

        def frame(x, y):
            return b',' + struct.pack('<HHHHB', x, y, 1, 1, 0) + b'\x02\x02\x44\x01\x00'

        gif = b'GIF89a' + struct.pack('<HHBBB', 1, 1, 0, 0, 0) + frame(0, 0) + frame(5999, 5999) + b';'
        decoded = []
        real_load = ImageFile.ImageFile.load
        monkeypatch.setattr(ImageFile.ImageFile, 'load', lambda img: decoded.append(img.size) or real_load(img))
        result, left = self._fetch(app, http_mock, 'image/gif', content=gif)
        try:
            assert result is not None
            assert set(decoded) == {(1, 1)}
            assert (result.thumbnail_width, result.thumbnail_height) == (1, 1)
        finally:
            for path in left:
                os.remove(path)

    @pytest.mark.parametrize('width, height, frames', [(4000, 4000, 1), (2000, 2000, 4)],
                             ids=['at_the_remote_cap', 'four_frames_at_it_together'])
    def test_an_image_at_the_remote_cap_is_still_thumbnailed(self, app, http_mock, width, height, frames):
        from app.constants import REMOTE_THUMBNAIL_PIXEL_CAP

        assert width * height * frames == REMOTE_THUMBNAIL_PIXEL_CAP
        result, left = self._fetch(app, http_mock, 'image/gif', content=self._gif_screen(width, height, frames))
        try:
            assert result is not None
            assert result.thumbnail_width <= 170
        finally:
            for path in left:
                os.remove(path)

    def test_it_returns_none_rather_than_raising(self, app, http_mock):
        """`edit_post` calls this and catches nothing."""
        url = 'https://thumbnails.example/notanimage.png'
        http_mock.get(url).mock(return_value=self._response(b'nope', 'image/png'))
        with app.app_context():
            assert url_to_thumbnail_file(url) is None

    def test_a_real_png_is_still_thumbnailed(self, app, http_mock):
        import io

        from PIL import Image as PILImage

        buffer = io.BytesIO()
        PILImage.new('RGB', (400, 300), (10, 20, 30)).save(buffer, format='PNG')
        result, left = self._fetch(app, http_mock, 'image/png',
                                   content=buffer.getvalue())
        try:
            assert result is not None
            assert result.thumbnail_path
            assert result.thumbnail_width <= 170
        finally:
            for path in left:
                if os.path.isfile(path):
                    os.remove(path)

    def test_a_jpeg_keeps_the_jpg_spelling(self, app, http_mock):
        import io

        from PIL import Image as PILImage

        buffer = io.BytesIO()
        PILImage.new('RGB', (200, 200), (1, 2, 3)).save(buffer, format='JPEG')
        result, left = self._fetch(app, http_mock, 'image/jpeg',
                                   content=buffer.getvalue())
        try:
            assert result is not None
        finally:
            for path in left:
                if os.path.isfile(path):
                    os.remove(path)

    def test_the_allowlist_holds_only_image_extensions(self):
        from app.utils import allowed_thumbnail_extensions

        for extension in allowed_thumbnail_extensions:
            assert extension.startswith('.')
            assert extension == extension.lower()
            assert extension not in ('.html', '.htm', '.php', '.js', '.xhtml')

    def test_the_extension_is_never_taken_from_the_content_type_verbatim(self):
        from pathlib import Path

        import app.utils
        source = Path(app.utils.__file__).read_text(encoding='utf8')
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith('#'):
                continue
            assert "file_extension = '.' + content_type_parts[-1]" not in stripped

    def test_the_name_the_bytes_are_written_under(self, app, http_mock, monkeypatch):
        """The clean-up would hide a wrong extension by removing the file. The path given to `Image.open` shows the
        name the bytes really had on disk.
        """
        recorded = []

        class _Image:
            """Stands in for PIL.Image, recording each path it is asked to open."""

            MAX_IMAGE_PIXELS = None
            LANCZOS = 1

            @staticmethod
            def open(path, *args, **keywords):
                recorded.append(path)
                raise OSError('cannot identify image file')

        monkeypatch.setattr('app.utils.Image', _Image)

        for content_type, expected in (('image/html', '.img'),
                                       ('image/php', '.img'),
                                       ('image/' + 'a' * 200, '.img'),
                                       ('image/jpeg', '.jpg'),
                                       ('image/png', '.png'),
                                       ('image/webp', '.webp')):
            recorded.clear()
            result, left = self._fetch(app, http_mock, content_type)
            try:
                assert result is None
                assert recorded, f'Image.open was never reached for {content_type}'
                assert recorded[0].endswith(expected), \
                    f'{content_type} was written as {recorded[0]}'
            finally:
                for path in left:
                    if os.path.isfile(path):
                        os.remove(path)


class TestARemoteThumbnailCarriesNoMetadata:
    """pillow_avif copies EXIF and XMP from `img.info`, so a peer's GPS position could end up in both thumbnails.
    Malformed EXIF makes that writer raise, or write an AVIF that Pillow cannot reopen.
    """

    @pytest.mark.parametrize('name', ['gps_exif_and_xmp', *MALFORMED_EXIF])
    def test_neither_thumbnail_carries_it(self, app, http_mock, monkeypatch, name):
        content = jpeg_with_gps_exif((600, 400)) if name == 'gps_exif_and_xmp' else jpeg_with_malformed_exif(name)
        url = f'https://thumbnails.example/{gibberish(8)}.jpg'
        http_mock.get(url).mock(return_value=httpx.Response(200, content=content,
                                                            headers={'content-type': 'image/jpeg'}))
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            monkeypatch.setitem(app.config, 'MEDIA_IMAGE_MEDIUM_FORMAT', 'AVIF')
            result = url_to_thumbnail_file(url)
        left = sorted(set(files_under(MEDIA_ROOT)) - set(before))
        try:
            assert result is not None
            assert sorted(left) == sorted([result.file_path, result.thumbnail_path])
            for path in left:
                assert_no_metadata(path, 'AVIF')
        finally:
            for path in left:
                os.remove(path)


class TestTheOriginalDownloadIsNotLeftBehind:
    """The peer's body is written under its own extension and then resized into the configured format. The first file
    is named by no column, so `File.delete_from_disk` could never remove it, and it has to go at once.
    tests/test_utils_thumbnail_s3.py covers the same for S3.
    """

    URL = 'https://thumbnails.example/original.png'

    @staticmethod
    def a_png(size=(600, 400)):
        """A PNG as bytes, in the format a peer would send."""
        import io

        from PIL import Image

        buffer = io.BytesIO()
        Image.new('RGB', size, (10, 120, 200)).save(buffer, format='PNG')
        return buffer.getvalue()

    def fetch(self, app, http_mock, content_type='image/png', content=None):
        """Fetch the thumbnail; return the result and the files written."""
        http_mock.get(self.URL).mock(return_value=httpx.Response(
            200, content=content if content is not None else self.a_png(),
            headers={'content-type': content_type}))
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            result = url_to_thumbnail_file(self.URL)
        written = sorted(set(files_under(MEDIA_ROOT)) - set(before))
        return result, written

    def test_only_the_two_files_the_row_names_are_left(self, app, http_mock):
        result, written = self.fetch(app, http_mock)
        try:
            assert written == sorted([result.thumbnail_path, result.file_path])
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def test_no_file_keeps_the_fetched_extension(self, app, http_mock):
        result, written = self.fetch(app, http_mock)
        try:
            assert [path for path in written if path.endswith('.png')] == []
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def test_a_format_that_matches_the_fetch_keeps_its_one_file(self, app, http_mock,
                                                               monkeypatch):
        """When the configured format is the fetched one, the resize writes over the same path. Deleting the original
        there would delete the thumbnail.
        """
        monkeypatch.setitem(app.config, 'MEDIA_IMAGE_MEDIUM_FORMAT', 'PNG')

        result, written = self.fetch(app, http_mock)
        try:
            assert result is not None
            assert os.path.isfile(result.thumbnail_path)
            assert os.path.isfile(result.file_path)
            assert written == sorted([result.thumbnail_path, result.file_path])
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def test_a_body_pillow_refuses_leaves_neither_name(self, app, http_mock):
        result, written = self.fetch(app, http_mock, content=b'<html>not an image')
        try:
            assert result is None
            assert written == []
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def failing_save(self, monkeypatch, fail_on):
        """Make Pillow's save raise on the Nth call. A body Pillow refuses fails before the format changes, while the
        fetched file and the thumbnail still share a name, so it could not show that both are removed.
        """
        from PIL import Image

        calls = []
        real_save = Image.Image.save

        def save(self, fp, *arguments, **keywords):
            calls.append(fp)
            if len(calls) == fail_on:
                raise OSError('encoder blew up')
            return real_save(self, fp, *arguments, **keywords)

        monkeypatch.setattr(Image.Image, 'save', save)
        return calls

    def test_the_170_save_failing_still_removes_the_fetched_file(self, app, http_mock,
                                                                monkeypatch):
        """By the first save the thumbnail has its new extension, and the fetched file must still be removed."""
        payload = self.a_png()  # built before the patch: a_png saves too
        self.failing_save(monkeypatch, fail_on=1)

        result, written = self.fetch(app, http_mock, content=payload)
        try:
            assert result is None
            assert written == []
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def test_the_512_save_failing_removes_the_170_it_had_already_written(
            self, app, http_mock, monkeypatch):
        """By the second save the small thumbnail is on disk, so there are three names to clear."""
        payload = self.a_png()
        self.failing_save(monkeypatch, fail_on=2)

        result, written = self.fetch(app, http_mock, content=payload)
        try:
            assert result is None
            assert written == []
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)

    def test_an_svg_has_no_original_to_remove(self, app, http_mock):
        """An SVG skips Pillow, so its one file is both the download and the thumbnail."""
        http_mock.get(self.URL).mock(return_value=httpx.Response(
            200, content=b'<svg xmlns="http://www.w3.org/2000/svg">'
                        b'<rect width="1" height="1"/></svg>',
            headers={'content-type': 'image/svg+xml'}))
        before = files_under(MEDIA_ROOT)
        with app.app_context():
            result = url_to_thumbnail_file(self.URL)
        written = sorted(set(files_under(MEDIA_ROOT)) - set(before))

        try:
            assert result is not None
            assert written == [result.thumbnail_path]
            assert os.path.isfile(result.thumbnail_path)
        finally:
            for path in written:
                if os.path.isfile(path):
                    os.remove(path)
