import html as html_module
import re
import unittest

import pytest
from bs4 import BeautifulSoup

from app import utils
from app.utils import allowlist_html, community_link_to_href, feed_link_to_href, html_to_text, markdown_to_html, \
    person_link_to_href, sub_skipping
from app.url_checks import url_host
from tests.linear_time import grows_linearly
from tests.test_markdown_to_html import corpus_texts, random_texts


class TestAllowlistHtml(unittest.TestCase):

    def test_basic_html(self):
        """Test basic HTML with allowed tags is preserved"""
        html = "<p>Basic paragraph</p>"
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertEqual(result, html)

    def test_disallowed_tags(self):
        """Test that disallowed tags are removed"""
        html = "<p>Paragraph with <script>alert('xss')</script> script</p>"
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertEqual(result, "<p>Paragraph with  script</p>")

    def test_nested_tags(self):
        """Test that allowed nested tags are preserved"""
        html = "<blockquote><p>Nested content</p></blockquote>"
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertEqual(result, html)

    def test_attributes(self):
        """Test that allowed attributes are preserved and others removed"""
        html = '<a href="https://example.com" onclick="alert(\'xss\')" style="color:red">Link</a>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertEqual(result, '<a href="https://example.com" rel="nofollow ugc" target="_blank">Link</a>')

    def test_empty_input(self):
        """Test empty input"""
        self.assertEqual(allowlist_html(""), "")
        self.assertEqual(allowlist_html(None), "")

    def test_plain_text_urls(self):
        """Test that plain text URLs are converted to links"""
        markdown = "Visit https://example.com for more info."
        result = allowlist_html(markdown_to_html(markdown, test_env={'fn_string': 'fn-test'}), test_env={'fn_string': 'fn-test'})
        self.assertEqual(result,
                         '<p>Visit <a href="https://example.com" rel="nofollow ugc" target="_blank">https://example.com</a> for more info.</p>\n')

    def test_truncated_mastodon_link_keeps_hidden_url_fragments(self):
        """See https://codeberg.org/rimu/pyfedi/issues/2026"""
        url = 'https://www.example.org/a-long-url'
        html = ('<a href="' + url + '"><span class="invisible">https://www.</span>'
                '<span class="ellipsis">example.org/a-long</span>'
                '<span class="invisible">-url</span></a>')

        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertNotIn('<span class="invisible">', result)
        self.assertNotIn('<span class="ellipsis">', result)
        self.assertEqual(html_to_text(result), url)

    def test_empty_markdown_link_uses_href_as_text(self):
        """Test that empty Markdown links do not produce empty anchors"""
        markdown = "[](https://google.com)"
        result = markdown_to_html(markdown, test_env={'fn_string': 'fn-test'})
        correct_html = '<p><a href="https://google.com" rel="nofollow ugc" target="_blank">https://google.com</a></p>\n'
        self.assertEqual(result, correct_html)

    def test_empty_markdown_fragment_link_stays_empty(self):
        """Test that empty links to same-page anchors stay empty"""
        markdown = '[](#section)'
        correct_html = '<p><a href="#section-fn-test"></a></p>\n'
        result = markdown_to_html(markdown, test_env={'fn_string': 'fn-test'})
        self.assertEqual(result, correct_html)

    def test_angle_brackets_in_text(self):
        """Test that angle brackets in plain text are escaped"""
        html = "<p>Text with <Book Title and Volume> needs escaping</p>"
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        print(f"Original: {html}")
        print(f"Result: {result}")
        self.assertTrue("&lt;Book Title and Volume&gt;" in result)

    def test_angle_brackets_in_blockquote(self):
        """Test that angle brackets in blockquote are escaped"""
        html = "<blockquote><p><Book Title and Volume> Review Goes Here [5/10]</p></blockquote>"
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        print(f"Original: {html}")
        print(f"Result: {result}")
        self.assertTrue("&lt;Book Title and Volume&gt;" in result)
    
    def test_community_link_basic_html(self):
        """Test link creation of !community@instance.tld"""
        text = "!community@instance.tld"
        correct_html = '<a href="https://instance.tld/community/lookup/community/instance.tld">!community@instance.tld</a>'
        result = community_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_community_link_markdown_link(self):
        """
        Ignore link creation inside a markdown-created link

        Test input came from parsing markdown: [Link to !community@instance.tld is not here](https://other_site.tld)
        """
        text = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                'Link to !community@instance.tld is not here</a>')
        correct_html = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                        'Link to !community@instance.tld is not here</a>')
        result = community_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_community_link_code_block(self):
        """Ignore link creation if in a <code> block"""
        text = "<code>!community@instance.tld</code>"
        correct_html = "<code>!community@instance.tld</code>"
        result = community_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)

    def test_community_link_masto_link(self):
        """
        Ignore link creation if preceded by a / (mastodon links are sometimes like this, more often for people links)
        """
        text = "https://masto.tld/!community@instance.tld/12345"
        correct_html = "https://masto.tld/!community@instance.tld/12345"
        result = community_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_feed_link_basic_html(self):
        """Test link creation of ~feed@instance.tld"""
        text = "~feed@instance.tld"
        correct_html = '<a href="https://instance.tld/feed/lookup/feed/instance.tld">~feed@instance.tld</a>'
        result = feed_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_feed_link_markdown_link(self):
        """
        Ignore link creation inside a markdown-created link

        Test input came from parsing markdown: [Link to ~feed@instance.tld is not here](https://other_site.tld)
        """
        text = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                'Link to ~feed@instance.tld is not here</a>')
        correct_html = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                        'Link to ~feed@instance.tld is not here</a>')
        result = feed_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_feed_link_code_block(self):
        """Ignore link creation if in a <code> block"""
        text = "<code>~feed@instance.tld</code>"
        correct_html = "<code>~feed@instance.tld</code>"
        result = feed_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)

    def test_feed_link_masto_link(self):
        """
        Ignore link creation if preceded by a / (mastodon links are sometimes like this, more often for people links)
        """
        text = "https://masto.tld/~feed@instance.tld/12345"
        correct_html = "https://masto.tld/~feed@instance.tld/12345"
        result = feed_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_person_link_basic_html(self):
        """Test link creation of @person@instance.tld"""
        text = "@person@instance.tld"
        correct_html = ('<a href="https://instance.tld/user/lookup/person/instance.tld" '
                        'rel="nofollow noindex">@person@instance.tld</a>')
        result = person_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_person_link_markdown_link(self):
        """
        Ignore link creation inside a markdown-created link

        Test input came from parsing markdown: [Link to @person@instance.tld is not here](https://other_site.tld)
        """
        text = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                'Link to @person@instance.tld is not here</a>')
        correct_html = ('<a href="https://other_site.tld" rel="nofollow ugc" target="_blank">'
                        'Link to @person@instance.tld is not here</a>')
        result = person_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)
    
    def test_person_link_code_block(self):
        """Ignore link creation if in a <code> block"""
        text = "<code>@person@instance.tld</code>"
        correct_html = "<code>@person@instance.tld</code>"
        result = person_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)

    def test_person_link_masto_link(self):
        """
        Ignore link creation if preceded by a / (mastodon links are sometimes like this, more often for people links)
        """
        text = "https://masto.tld/@person@instance.tld/12345"
        correct_html = "https://masto.tld/@person@instance.tld/12345"
        result = person_link_to_href(text, server_name_override="instance.tld")
        self.assertEqual(result, correct_html)

    def test_enhanced_image_width_attribute(self):
        """Test that width attribute on img tag is preserved"""
        html = '<img src="cat.jpg" alt="Cat" width="200px"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('width="200px"', result)
        self.assertIn('src="cat.jpg"', result)
        self.assertIn('alt="Cat"', result)

    def test_enhanced_image_height_attribute(self):
        """Test that height attribute on img tag is preserved"""
        html = '<img src="cat.jpg" alt="Cat" height="150px"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('height="150px"', result)
        self.assertIn('src="cat.jpg"', result)

    def test_enhanced_image_align_attribute(self):
        """Test that align attribute on img tag is preserved"""
        html = '<img src="cat.jpg" alt="Cat" align="left"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('align="left"', result)
        self.assertIn('src="cat.jpg"', result)

    def test_enhanced_image_all_attributes(self):
        """Test that all enhanced image attributes are preserved"""
        html = '<img src="cat.jpg" alt="Cat" width="200px" height="150px" align="right" class="thumbnail"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('width="200px"', result)
        self.assertIn('height="150px"', result)
        self.assertIn('align="right"', result)
        self.assertIn('class="thumbnail"', result)
        self.assertIn('src="cat.jpg"', result)
        self.assertIn('alt="Cat"', result)

    def test_enhanced_image_title_attribute(self):
        """Test that title attribute on img tag is preserved"""
        html = '<img src="cat.jpg" alt="Cat" title="A cute cat"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('title="A cute cat"', result)
        self.assertIn('src="cat.jpg"', result)

    def test_enhanced_image_with_anchor(self):
        """Test that thumbnail wrapped in anchor preserves all attributes"""
        html = '<a href="full.jpg"><img src="thumb.jpg" alt="Cat" width="200px" align="left"/></a>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('<a href="full.jpg"', result)
        self.assertIn('width="200px"', result)
        self.assertIn('align="left"', result)
        self.assertIn('src="thumb.jpg"', result)
        # Anchor should have nofollow and target
        self.assertIn('rel="nofollow ugc"', result)
        self.assertIn('target="_blank"', result)

    def test_enhanced_image_disallowed_attributes_removed(self):
        """Test that disallowed attributes on img are removed"""
        html = '<img src="cat.jpg" alt="Cat" width="200px" onclick="alert(\'xss\')" style="border:1px"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('width="200px"', result)
        self.assertIn('src="cat.jpg"', result)
        # Dangerous attributes should be removed
        self.assertNotIn('onclick', result)
        self.assertNotIn('style', result)

    def test_enhanced_image_loading_lazy_added(self):
        """Test that loading=lazy is added to images"""
        html = '<img src="cat.jpg" alt="Cat" width="200px"/>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        self.assertIn('loading="lazy"', result)
        self.assertIn('width="200px"', result)

    def test_ordered_list_start_attribute(self):
        """Test that the start attribute is preserved in ordered lists if present."""
        html = '<ol start="2"><li>first item</li><li>second item</li></ol>'
        result = allowlist_html(html, test_env={"fn_string": "fn-test"})
        self.assertIn('start="2"', result)

    def test_table_align_attributes(self):
        """Test that style attributes are preserved in tables to allow for alignment."""
        html = '<table><thead><tr><th style="text-align:center;">Heading</th><th style="text-align:center;">Heading</th></tr></thead><tbody><tr><td style="text-align:center;">1</td><td style="text-align:center;">2</td></tr></tbody></table>'
        result = allowlist_html(html, test_env={"fn_string": "fn-test"})
        self.assertIn('style="text-align:center;"', result)

    def test_checkbox_input_allowed(self):
        """Test that task-list checkbox inputs survive sanitization"""
        html = '<ul><li><input type="checkbox" disabled class="task-list-item-checkbox"/> item</li></ul>'
        result = allowlist_html(html, test_env={"fn_string": "fn-test"})
        self.assertIn('type="checkbox"', result)
        self.assertIn('disabled', result)

    def test_checked_checkbox_input_allowed(self):
        """Test that checked checkbox inputs survive sanitization"""
        html = '<ul><li><input type="checkbox" checked disabled class="task-list-item-checkbox"/> item</li></ul>'
        result = allowlist_html(html, test_env={"fn_string": "fn-test"})
        self.assertIn('checked', result)

    def test_non_checkbox_input_removed(self):
        """Test that non-checkbox input tags are removed"""
        html = '<p>hi <input type="text" value="x"/> there</p>'
        result = allowlist_html(html, test_env={"fn_string": "fn-test"})
        self.assertNotIn('<input', result)


def href_of(result: str) -> str:
    """The href a parser reads back out of allowlist_html's output.

    Parsed, not matched as a substring: a value can look harmless in the raw markup and still be a script URL."""
    anchor = BeautifulSoup(result, 'html.parser').find('a')
    assert anchor is not None, f'no anchor survived: {result!r}'
    return anchor.get('href')


class TestAnchorSchemeIsDecidedTheWayABrowserDecidesIt:
    """Padded and case-varied script URLs must not survive the allowlist, which cleans every remote post, comment,
    profile field and community description.

    A browser normalises a URL before it reads the scheme (https://url.spec.whatwg.org/#concept-basic-url-parser): it
    strips leading and trailing control characters and spaces, removes tabs and newlines from anywhere inside, and
    lowercases the scheme. Other spellings come from the OWASP XSS Filter Evasion Cheat Sheet."""

    # (id, href). The entities are deliberate: that is how they arrive, and the HTML parser turns them into the
    # character.
    BLOCKED = [
        ('plain', 'javascript:alert(1)'),
        ('uppercase', 'JAVASCRIPT:alert(1)'),
        ('mixed_case', 'JaVaScRiPt:alert(1)'),
        ('leading_space', ' javascript:alert(1)'),
        ('trailing_space', 'javascript:alert(1) '),
        ('leading_tab_entity', '&#9;javascript:alert(1)'),
        ('leading_lf_entity', '&#10;javascript:alert(1)'),
        ('leading_cr_entity', '&#13;javascript:alert(1)'),
        ('leading_nul', '\x00javascript:alert(1)'),
        ('leading_c0_unit_separator', '\x1fjavascript:alert(1)'),
        ('embedded_tab_in_scheme', 'jav\tascript:alert(1)'),
        ('embedded_lf_in_scheme', 'java\nscript:alert(1)'),
        ('embedded_cr_in_scheme', 'java\rscript:alert(1)'),
        ('embedded_tab_entity_in_scheme', 'jav&#9;ascript:alert(1)'),
        ('embedded_lf_entity_in_scheme', 'java&#10;script:alert(1)'),
        ('every_trick_at_once', ' \t\n\rJaVa\tScRiPt&#10;:alert(1) '),
        ('colon_entity', 'javascript&#58;alert(1)'),
    ]

    @pytest.mark.parametrize('href', [h for _, h in BLOCKED], ids=[i for i, _ in BLOCKED])
    def test_a_javascript_url_is_blanked(self, href):
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == '', f'javascript: URL survived: {result!r}'

    @pytest.mark.parametrize('href', [
        'vbscript:msgbox(1)',
        'VBScript:msgbox(1)',
        ' vbscript:msgbox(1)',
        'vb&#9;script:msgbox(1)',
    ])
    def test_a_vbscript_url_is_blanked(self, href):
        """vbscript: runs script wherever it is still supported, and federated content has no legitimate use for it."""
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == '', f'vbscript: URL survived: {result!r}'

    @pytest.mark.parametrize('href', [
        'data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;',
        'data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==',
        'DATA:text/html,x',
        ' data:text/html,x',
        'da&#9;ta:text/html,x',
        'data:image/svg+xml;base64,PHN2Zz48c2NyaXB0Lz48L3N2Zz4=',
    ])
    def test_a_data_url_is_blanked(self, href):
        """A data: document linked to can run script its author wrote. Browsers now block such navigation, so this is
        defence in depth. It covers <a href> only; a data: URL in src is allowed."""
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == '', f'data: URL survived: {result!r}'

    LEGACY_SCRIPT_SCHEMES = [
        ('livescript_plain', 'livescript:alert(1)'),
        ('livescript_uppercase', 'LIVESCRIPT:alert(1)'),
        ('livescript_mixed_case', 'LiVeScRiPt:alert(1)'),
        ('livescript_leading_space', ' livescript:alert(1)'),
        ('livescript_embedded_tab', 'live\tscript:alert(1)'),
        ('livescript_embedded_lf_entity', 'live&#10;script:alert(1)'),
        ('livescript_every_trick', ' \t\n\rLiVe\tScRiPt&#10;:alert(1) '),
        ('mocha_plain', 'mocha:alert(1)'),
        ('mocha_uppercase', 'MOCHA:alert(1)'),
        ('mocha_mixed_case', 'MoChA:alert(1)'),
        ('mocha_leading_space', ' mocha:alert(1)'),
        ('mocha_embedded_tab', 'mo\tcha:alert(1)'),
        ('mocha_embedded_lf_entity', 'mo&#10;cha:alert(1)'),
        ('mocha_every_trick', ' \t\n\rMo\tChA&#10;:alert(1) '),
    ]

    @pytest.mark.parametrize('href', [h for _, h in LEGACY_SCRIPT_SCHEMES],
                             ids=[i for i, _ in LEGACY_SCRIPT_SCHEMES])
    def test_a_legacy_script_url_is_blanked(self, href):
        """livescript: and mocha: are old Netscape spellings of javascript:. No current browser runs them; they are here
        because a blocklist is only as good as the entries somebody remembered."""
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == '', f'legacy script URL survived: {result!r}'

    @pytest.mark.parametrize('href', [
        'https://example.com/',
        'http://example.com/path?a=b&amp;c=d#frag',
        'https://example.com/javascript:alert(1)',
        'https://example.com/?q=data:text/html',
        'https://user:pw@example.com:8443/x',
        '/relative/path',
        '//example.com/protocol-relative',
        'relative.html',
        'mailto:someone@example.com',
        'tel:+15550100',
        'ftp://example.com/file.txt',
        'magnet:?xt=urn:btih:abc',
        'gemini://example.com/',
        'data-sheet.html',
        'javascriptic://example.com/',
        'livescriptic://example.com/',
        'mochaccino://example.com/',
        'mocha-latte.html',
    ])
    def test_an_ordinary_href_is_preserved_byte_for_byte(self, href):
        """The last entries only begin with an unsafe name, which is why whole schemes are compared and not prefixes."""
        result = allowlist_html(f'<a href="{href}">ok</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == html_module.unescape(href)

    @pytest.mark.parametrize('href', [
        ' https://example.com/ ',
        '\thttps://example.com/',
        'https://example.com/a\tb',
        '\x01https://example.com/',
    ])
    def test_an_accepted_href_is_not_rewritten_to_its_normalised_form(self, href):
        """Normalising decides the scheme and must not change what is stored: a browser does the same when it follows
        the link."""
        result = allowlist_html(f'<a href="{href}">ok</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == href

    def test_a_same_page_anchor_still_gets_its_footnote_suffix(self):
        result = allowlist_html('<a href="#fn-1">1</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == '#fn-1-fn-test'

    def test_a_blanked_anchor_keeps_its_text_and_its_rel(self):
        """The link text stays visible and the anchor goes nowhere."""
        result = allowlist_html('<a href=" javascript:alert(1)">click me</a>',
                                test_env={'fn_string': 'fn-test'})
        assert 'click me' in result
        assert 'rel="nofollow ugc"' in result

    def test_a_markdown_link_still_round_trips(self):
        result = markdown_to_html('[a link](https://example.com/x)', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == 'https://example.com/x'

    def test_a_markdown_javascript_link_is_blanked(self):
        result = markdown_to_html('[click](javascript:alert%281%29)', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == ''


def src_of(result: str, tag_name: str = 'img') -> str:
    """The src a parser reads back out of allowlist_html's output, for the reason href_of gives."""
    tag = BeautifulSoup(result, 'html.parser').find(tag_name)
    assert tag is not None, f'no <{tag_name}> survived: {result!r}'
    return tag.get('src')


class TestSrcSchemeIsFilteredTheSameWayHrefIs:
    """`src` gets the same scheme check as `href`. It loads something on img, video and source; no current browser runs
    a script URL there, but the filter should not depend on that."""

    SCRIPT_SCHEMES = [
        ('javascript_plain', 'javascript:alert(1)'),
        ('javascript_uppercase', 'JAVASCRIPT:alert(1)'),
        ('javascript_leading_space', ' javascript:alert(1)'),
        ('javascript_embedded_tab', 'jav\tascript:alert(1)'),
        ('javascript_embedded_lf_entity', 'java&#10;script:alert(1)'),
        ('javascript_every_trick', ' \t\n\rJaVa\tScRiPt&#10;:alert(1) '),
        ('vbscript', 'vbscript:msgbox(1)'),
        ('livescript', 'livescript:alert(1)'),
        ('mocha', 'mocha:alert(1)'),
    ]

    @pytest.mark.parametrize('tag_name', ['img', 'video', 'source'])
    @pytest.mark.parametrize('src', [s for _, s in SCRIPT_SCHEMES],
                             ids=[i for i, _ in SCRIPT_SCHEMES])
    def test_a_script_scheme_in_src_is_blanked(self, tag_name, src):
        result = allowlist_html(f'<{tag_name} src="{src}">', test_env={'fn_string': 'fn-test'})
        assert src_of(result, tag_name) == '', f'script scheme survived in src: {result!r}'

    LEGITIMATE = [
        'https://example.com/cat.png',
        'http://example.com/cat.png?a=b#frag',
        '//example.com/protocol-relative.png',
        '/relative/path/cat.png',
        'cat.png',
        'https://example.com/javascript:alert(1)/cat.png',
        'https://example.com/?q=javascript:alert(1)',
        'javascriptic://example.com/cat.png',
    ]

    @pytest.mark.parametrize('src', LEGITIMATE)
    def test_a_legitimate_src_is_preserved_byte_for_byte(self, src):
        """The last three only mention the scheme, in a path or a query, or start with its name."""
        result = allowlist_html(f'<img src="{src}">', test_env={'fn_string': 'fn-test'})
        assert src_of(result) == src

    @pytest.mark.parametrize('src', [
        ' https://example.com/cat.png ',
        '\thttps://example.com/cat.png',
        'https://example.com/a\tb.png',
        '\x01https://example.com/cat.png',
    ])
    def test_an_accepted_src_is_not_rewritten_to_its_normalised_form(self, src):
        """Normalising decides the scheme and must not change what is stored."""
        result = allowlist_html(f'<img src="{src}">', test_env={'fn_string': 'fn-test'})
        assert src_of(result) == src

    DATA_IMAGES = [
        'data:image/png;base64,iVBORw0KGgo=',
        'data:image/jpeg;base64,/9j/4AAQ',
        'data:image/gif;base64,R0lGODlh',
        'data:image/webp;base64,UklGRg==',
        'data:image/avif;base64,AAAAIGZ0',
        'DATA:image/png;base64,iVBORw0KGgo=',
        ' data:image/png;base64,iVBORw0KGgo=',
    ]

    @pytest.mark.parametrize('src', DATA_IMAGES)
    def test_a_data_url_in_src_is_PERMITTED(self, src):
        """`data:` is blocked in href and allowed in src, on purpose. An image or media element never runs script from a
        data: URL, and small inline images are ordinary content that blanking would destroy. sanitize_svg_bytes keeps
        them too."""
        result = allowlist_html(f'<img src="{src}">', test_env={'fn_string': 'fn-test'})
        assert src_of(result) == src

    def test_a_data_url_is_still_blanked_in_href(self):
        """Without this, dropping `data` from UNSAFE_URL_SCHEMES would still pass every src test above."""
        result = allowlist_html('<a href="data:text/html,x">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == ''

    def test_an_img_keeps_its_other_attributes_when_src_is_blanked(self):
        result = allowlist_html('<img src="javascript:alert(1)" alt="a cat" class="x">',
                                test_env={'fn_string': 'fn-test'})
        img = BeautifulSoup(result, 'html.parser').find('img')
        assert img.get('src') == ''
        assert img.get('alt') == 'a cat'
        assert img.get('loading') == 'lazy'

    def test_a_markdown_image_still_round_trips(self):
        result = markdown_to_html('![a cat](https://example.com/cat.png)',
                                  test_env={'fn_string': 'fn-test'})
        assert src_of(result) == 'https://example.com/cat.png'

    def test_a_markdown_javascript_image_is_blanked(self):
        result = markdown_to_html('![x](javascript:alert%281%29)',
                                  test_env={'fn_string': 'fn-test'})
        assert src_of(result) == ''

    def test_an_mp4_img_still_becomes_a_video_with_a_working_source(self):
        """The rewrite of an mp4 <img> into a <video> runs before the attribute filter, so the filter sees the src it
        made."""
        result = allowlist_html('<img src="https://example.com/clip.mp4" />',
                                test_env={'fn_string': 'fn-test'})
        assert src_of(result, 'source') == 'https://example.com/clip.mp4'

    def test_a_src_on_a_non_media_element_is_also_checked(self):
        """`src` is allowed on every element, so it is checked on every element."""
        result = allowlist_html('<p src="javascript:alert(1)">x</p>',
                                test_env={'fn_string': 'fn-test'})
        assert src_of(result, 'p') == ''


class TestDegenerateAngleBrackets:
    """Angle brackets that name no tag must be treated as text: typed into a comment or sent by a peer, they must not
    raise."""

    DEGENERATE = ['</>', '<>', '< >', '</ >', '< / >', '<//>', '< />', '<\t>', '<  />', '</\t>',
                  '</  >', '<\x0b>']

    @pytest.mark.parametrize('text', DEGENERATE)
    def test_allowlist_html_treats_it_as_text(self, text):
        result = allowlist_html(text, test_env={'fn_string': 'fn-test'})
        assert '&lt;' in result and '&gt;' in result, (
            f'{text!r} was not escaped as text: {result!r}')

    @pytest.mark.parametrize('text', DEGENERATE)
    def test_markdown_to_html_treats_it_as_text(self, text):
        result = markdown_to_html(text, test_env={'fn_string': 'fn-test'})
        assert '&lt;' in result and '&gt;' in result, (
            f'{text!r} was not escaped as text: {result!r}')

    @pytest.mark.parametrize('text', ['<p>a</>b</p>', 'x </> y', '```\n</>\n```'])
    def test_degenerate_brackets_do_not_destroy_their_surroundings(self, text):
        assert allowlist_html(text, test_env={'fn_string': 'fn-test'})
        assert markdown_to_html(text, test_env={'fn_string': 'fn-test'})

    @pytest.mark.parametrize('text,tag', [('<p>ok</p>', 'p'), ('<strong>ok</strong>', 'strong'),
                                          ('<br/>', 'br'), ('<em>ok</em>', 'em')])
    def test_real_tags_are_still_recognised(self, text, tag):
        result = allowlist_html(text, test_env={'fn_string': 'fn-test'})
        assert BeautifulSoup(result, 'html.parser').find(tag) is not None, result


class TestAMalformedHrefDoesNotDestroyTheDocument:
    """furl raises ValueError for some URLs, and one such link must not take the whole document with it.

    A URL whose host cannot be parsed is not one of our instances, so it is left alone like any other remote link. It is
    not blanked: the scheme test has already passed by then."""

    # Grouped by the reason furl gives, as each is a different code path inside it.
    MALFORMED = [
        # an unterminated or misplaced bracket
        'http://[',
        'http://[::1',
        'http://[:80',
        'https://[',
        '//[',
        'http://user@[/',
        'http://[::1]x/',
        'http://a[b]c/',
        'http://[[]]/',
        'ftp://[',
        # bracketed, but not an address
        'http://[]',
        'http://[]:80',
        'http://[zzz]',
        'http://[1:2:3:4:5:6:7:8:9]',
        # an invalid port
        'http://example.com:notaport/',
        'http://example.com:99999999999/',
        # characters furl will not accept in a host
        'http://%zz/',
        # A lone surrogate, which a JSON escape from a peer can produce. It raises UnicodeEncodeError, a kind of
        # ValueError.
        'http://\ud800/',
        'http://\udfff.example.com/',
    ]

    @pytest.mark.parametrize('href', MALFORMED)
    def test_the_href_is_left_alone(self, href):
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == href

    @pytest.mark.parametrize('href', MALFORMED)
    def test_the_rest_of_the_document_still_renders(self, href):
        html = f'<p>before</p><a href="{href}">x</a><p>after</p>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        assert 'before' in result and 'after' in result

    @pytest.mark.parametrize('href', MALFORMED)
    def test_markdown_survives_it_too(self, href):
        result = markdown_to_html(f'text <a href="{href}">x</a> more',
                                  test_env={'fn_string': 'fn-test'})
        assert 'text' in result and 'more' in result

    @pytest.mark.parametrize('href', [
        'javascript://[',
        ' javascript://[::1',
        'vbscript://[',
        'data://[',
        'jav\tascript://[',
    ])
    def test_an_unsafe_scheme_is_still_blanked_when_the_host_is_unparseable(self, href):
        """A script scheme is blanked whatever its host looks like."""
        result = allowlist_html(f'<a href="{href}">x</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == ''

    @pytest.mark.parametrize('href', [
        'http://[::1]:80/',
        'http://[::1]/',
        'http://[fe80::1%25eth0]/',
        'http://[::ffff:1.2.3.4]/',
        'https://example.com:8443/',
    ])
    def test_a_well_formed_authority_is_still_parsed_and_kept(self, href):
        """The guard must catch furl's refusal without losing its answer."""
        result = allowlist_html(f'<a href="{href}">ok</a>', test_env={'fn_string': 'fn-test'})
        assert href_of(result) == href


class TestUrlHost:
    """url_host turns furl's refusal into None and passes on its answer. Tested directly, because under test_env
    allowlist_html has no instance domains to compare a host with, so a url_host that always answered None would go
    unnoticed there."""

    @pytest.mark.parametrize('url,host', [
        ('https://example.com/path', 'example.com'),
        ('http://sub.example.com:8443/x', 'sub.example.com'),
        ('https://user:pw@example.com/', 'example.com'),
        ('http://[::1]:80/', '[::1]'),
        ('http://[::ffff:1.2.3.4]/', '[::ffff:1.2.3.4]'),
    ])
    def test_a_parseable_host_is_returned(self, url, host):
        assert url_host(url) == host

    @pytest.mark.parametrize('url', TestAMalformedHrefDoesNotDestroyTheDocument.MALFORMED)
    def test_a_host_furl_refuses_becomes_none(self, url):
        assert url_host(url) is None

    @pytest.mark.parametrize('url', ['mailto:someone@example.com', '/relative/path',
                                     'relative.html', '#fragment', ''])
    def test_a_url_with_no_authority_has_no_host(self, url):
        assert url_host(url) is None



class Pump(str):
    """A repeated string of a given size that remembers its unit and suffix, so it can be built again at another
    size."""

    def __new__(cls, unit, size, suffix):
        text = super().__new__(cls, (unit * (size // len(unit) + 1))[:size - len(suffix)] + suffix)
        text.unit, text.suffix = unit, suffix
        return text


def assert_linear(test, texts, function):
    """Times `function` on each pump shape at 16 KiB and at 64 KiB: linear work grows about 4 times, quadratic work 16.
    Sizes are compared with each other, not with a clock, so a busy machine cannot fail it."""
    for text in texts:
        assert grows_linearly(function, lambda size: pump(text.unit, size, text.suffix), small=16 * 1024), \
            f'{text[:40]!r}... grows faster than its size'


def pump(unit: str, size: int = 64 * 1024, suffix: str = '') -> str:
    return Pump(unit, size, suffix)


class TestAllowlistRegexesAreLinear:
    """The regexes allowlist_html runs over every remote body read text full of unclosed openers in linear time. Each is
    also compared with the simple lazy regex it stands for, on random and fuzz-corpus texts."""

    @staticmethod
    def assert_same_subs(old, new_sub, fragments, target='redos_allowlist_html', count=4000, longest=16):
        for text in random_texts(fragments, count, longest, seed=3) + corpus_texts(target, 300):
            assert new_sub(text) == old(text), text

    def test_ruby_matches_what_it_matched(self):
        old = re.compile(r'\{(.+?)\|(.+?)\}')
        template = r'<ruby>\1<rp>(</rp><rt>\2</rt><rp>)</rp></ruby>'
        self.assert_same_subs(lambda text: old.sub(template, text),
                              lambda text: sub_skipping(utils._RUBY_RE, template, text),
                              ['{', '|', '}', 'a', '\n', ' ', '{|', '}|{'])

    def test_unclosed_ruby_is_read_in_linear_time(self):
        """fuzz: redos_allowlist_html/ruby_pump, ruby_open_pump, ruby_letter_pump."""
        assert_linear(self, [pump('{|'), pump('{', suffix='|'), pump('{a|')],
                      lambda text: allowlist_html(text, test_env={'fn_string': 'fn-test'}))

    def test_embedded_media_match_what_they_matched(self):
        fragments = ['<img src="https://a.mp4" />', '<img ', 'src="https://', '.mp4"', '.webm"', '.mp3"', '/>', ' ',
                     '\n', 'a', '"']
        for extension in ('mp4', 'webm', 'mp3'):
            old = re.compile(r'<img .*?src="(https://.*?\.' + extension + r')".*?/>')
            self.assert_same_subs(lambda text: old.sub(r'[\1]', text),
                                  lambda text: sub_skipping(utils._embedded_media_re(extension), r'[\1]', text),
                                  fragments, count=3000, longest=12)

    def test_unclosed_embedded_media_are_read_in_linear_time(self):
        """fuzz: redos_allowlist_html/embedded_mp4_pump, embedded_img_pump."""
        assert_linear(self, [pump('<img src="https://'), pump('<img ')],
                      lambda text: allowlist_html(text, test_env={'fn_string': 'fn-test'}))

    def test_an_embedded_mp4_still_becomes_a_video(self):
        result = allowlist_html('<p><img alt="x" src="https://x.example/a.mp4" /></p>', test_env={'fn_string': 'fn-test'})
        assert '<source src="https://x.example/a.mp4" type="video/mp4"/>' in result

    def test_fandom_hotlinks_match_what_they_matched(self):
        old = re.compile(r'<img alt="(.*?)" loading="lazy" src="https://static.wikia.nocookie.net')
        self.assert_same_subs(lambda text: old.sub(r'[\1]', text),
                              lambda text: sub_skipping(utils._FANDOM_HOTLINK_RE, r'[\1]', text),
                              ['<img alt="x" loading="lazy" src="https://static.wikia.nocookie.net', '<img alt="',
                               '" loading="lazy" src="https://static.wikia.nocookie.net', 'a', '"', ' ', '\n'],
                              count=3000, longest=10)

    def test_unclosed_fandom_hotlinks_are_read_in_linear_time(self):
        """fuzz: redos_allowlist_html/fandom_pump."""
        assert_linear(self, [pump('<img alt="')], lambda text: allowlist_html(text, test_env={'fn_string': 'fn-test'}))

    def test_an_empty_anchor_shows_its_address_and_any_other_is_left_alone(self):
        def shown(text):
            return utils._EMPTY_ANCHOR_RE.sub(r'\1\2</a>', text)
        for rest in ('', ' rel="nofollow ugc" target="_blank"'):
            assert shown(f'a <a href="x"{rest}></a> b') == f'a <a href="x"{rest}>x</a> b'
        for text in ('<a href="x">y</a>', '<a href="#top"></a>', '<a href="x"', '<a href="x"></b></a>'):
            assert shown(text) == text

    def test_unclosed_empty_anchors_are_read_in_linear_time(self):
        """fuzz: redos_allowlist_html/empty_anchor_one_close_pump. The one '</a>' at the end closes the whole line for
        the link stash, so only the empty-anchor regex sees openers with no end, and BeautifulSoup builds one element,
        not thousands."""
        assert_linear(self, [pump('<a href="', suffix='</a>')],
                      lambda text: allowlist_html(text, test_env={'fn_string': 'fn-test'}))

    def test_spoilers_match_what_they_matched(self):
        old = re.compile(r':{3}\s*?spoiler\s+?(\S.+?)(?:\n|</p>)(.+?)(?:\n|<p>):{3}', re.S)
        self.assert_same_subs(lambda text: old.sub(r'[\1|\2]', text),
                              lambda text: sub_skipping(utils._SPOILER_RE, r'[\1|\2]', text),
                              [':::', ' spoiler ', 'spoiler', ':::spoiler t\nb\n:::', 'x', '\n', '</p>', '<p>', ' '],
                              count=4000, longest=10)

    def test_unclosed_spoilers_are_read_in_linear_time(self):
        """fuzz: redos_allowlist_html/spoiler_pump."""
        assert_linear(self, [pump(':::spoiler x</p>'), pump(':::spoiler x ')],
                      lambda text: allowlist_html(text, test_env={'fn_string': 'fn-test'}))

    def test_ruby_still_renders(self):
        result = allowlist_html('<p>{漢字|かんじ}</p>', test_env={'fn_string': 'fn-test'})
        assert result == '<p><ruby>漢字<rp>(</rp><rt>かんじ</rt><rp>)</rp></ruby></p>'

    def test_what_a_browser_reads_as_a_tag_is_never_hidden_from_the_filter(self):
        """A browser ends '<![CDATA[' and other such openings at the first '>', where the parser reads on: a tag inside
        would reach the page with every attribute it came with."""
        for text in ('<![CDATA[<b><img src=x onerror=alert(1)>]]>', '<![cdata[<b><iframe src="//e"></iframe>]]>',
                     '<p>a</p><![CDATA[><form action="//e"><input name=password></form>]]>',
                     '<!--<b>--!><img src=x onerror=alert(1)>-->', '<!foo <b><img src=x onerror=alert(1)>>',
                     '<?php <b> ><img src=x onerror=alert(1)>?>', '<!DOCTYPE x "<b>" ><img src=x onerror=alert(1)>'):
            for result in (allowlist_html(text, test_env={'fn_string': 'fn-test'}),
                           markdown_to_html(text, test_env={'fn_string': 'fn-test'})):
                for hostile in ('onerror=alert(1)>', '<iframe', '<form', '<![', '<?', '<!'):
                    assert hostile not in result, (text, result)

if __name__ == '__main__':
    unittest.main()
