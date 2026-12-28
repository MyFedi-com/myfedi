"""The HTML and markdown helpers around markdown_to_html in app/utils.py: images, links with parentheses, links to
actors, autocompleted handles, spoilers, videos, emphasis, and the stash that keeps code and links out of the way.

Remote servers and members write this text, so the helpers with a regex must read it in linear time: `pump` repeats a
fragment that made an earlier regex backtrack. Where a regex was replaced, random and corpus texts check that the new
code finds what the old one found.
"""
import re

from app import utils
from app.utils import (allowlist_html, community_link_to_href, escape_img, feed_link_to_href,
                       handle_lemmy_autocomplete, links_with_parens,
                       mastodon_extra_field_link, person_link_to_href,
                       piefed_markdown_to_lemmy_markdown, pop_code, pop_link, remove_images, sub_skipping, stash_code_html, stash_code_md,
                       stash_link_html, escape_non_html_angle_brackets, handle_bold_em, handle_reddit_spoilers,
                       handle_video_embeds)
from tests.linear_time import grows_linearly
from tests.test_allowlist_html import assert_linear, pump
from tests.test_markdown_to_html import corpus_texts, random_texts


def old_stash(pattern, text, placeholder):
    """A stash made with re.sub over `pattern`, numbering each snippet: what the linear stashes are compared with."""
    snippets = []

    def store(match):
        snippets.append(match.group(0))
        return f'{placeholder}{len(snippets) - 1}$'

    return snippets, re.sub(pattern, store, text)


class TestRemoveImages:
    """Images and videos go, and everything else stays."""

    def test_img_tags_are_removed(self):
        assert '<img' not in remove_images('<p>text</p><img src="x.png">')

    def test_video_tags_are_removed(self):
        assert '<video' not in remove_images('<p>text</p><video src="x.mp4"></video>')

    def test_surrounding_text_survives(self):
        assert 'keep me' in remove_images('<p>keep me</p><img src="x.png">')

    def test_html_without_media_is_unchanged(self):
        assert remove_images('<p>plain</p>') == '<p>plain</p>'


class TestEscapeImg:
    """Where images are not allowed, each img tag becomes a placeholder."""

    def test_img_becomes_a_placeholder(self):
        result = escape_img('before <img src="x.png"> after')
        assert '<img' not in result
        assert 'image placeholder' in result

    def test_text_without_images_is_unchanged(self):
        assert escape_img('no images here') == 'no images here'

    def test_matches_what_it_matched(self):
        """Compared on single-line, lower-case tags only, which is all the old pattern handled."""
        old = re.compile(r"<img.+?>")
        fragments = ['<img', '<img src=x>', '>', 'a', ' ', '<']
        for text in random_texts(fragments, 3000, 12, seed=9) + corpus_texts('markdown_preprocessors', 300):
            if '\n' not in text and not re.search(r'<(?!img)(?i:img)', text):
                assert escape_img(text) == old.sub(r"<code><image placeholder></code>", text), repr(text)

    def test_an_upper_case_or_multi_line_img_tag_is_escaped_too(self):
        """The notification pages render markdown without images, and a raw tag in either form would load one."""
        assert escape_img('a <IMG src="x.png"> b') == 'a <code><image placeholder></code> b'
        assert escape_img('a <img\nsrc="x.png"> b') == 'a <code><image placeholder></code> b'

    def test_an_unclosed_line_is_read_in_linear_time(self):
        assert_linear(self, [pump('<img')], escape_img)


class TestPiefedMarkdownToLemmyMarkdown:
    """Lemmy needs two spaces before a line break."""

    def test_soft_break_gains_two_spaces(self):
        assert piefed_markdown_to_lemmy_markdown('a\r\nb') == 'a  \r\nb'

    def test_text_without_breaks_is_unchanged(self):
        assert piefed_markdown_to_lemmy_markdown('one line') == 'one line'


class TestMastodonExtraFieldLink:
    """The link in a remote profile's extra field. The value is whatever the remote server sent, and the callers use the
    answer as a str, so every input must give one.
    """

    def test_returns_the_first_href(self):
        html = '<a href="https://example.com/">example</a>'
        assert mastodon_extra_field_link(html) == 'https://example.com/'

    def test_no_anchor_returns_the_input_unchanged(self):
        """The callers check only for the text '<a ', so input without a real anchor does get here."""
        assert mastodon_extra_field_link('<p>no link</p>') == '<p>no link</p>'

    def test_unclosed_anchor_returns_the_input_unchanged(self):
        assert mastodon_extra_field_link('text <a ') == 'text <a '

    def test_anchor_without_an_href_returns_the_input_unchanged(self):
        assert mastodon_extra_field_link('<a class="x">link</a>') == '<a class="x">link</a>'
        assert mastodon_extra_field_link('<a name="anchor">y</a>') == '<a name="anchor">y</a>'

    def test_an_href_less_anchor_does_not_hide_a_later_link(self):
        html = '<a class="x">label</a> <a href="https://example.com/">example</a>'
        assert mastodon_extra_field_link(html) == 'https://example.com/'

    def test_an_empty_href_is_returned_as_the_empty_string(self):
        assert mastodon_extra_field_link('<a href="">e</a>') == ''

    def test_the_return_is_always_a_str(self):
        for value in ['<p>no link</p>', 'text <a ', '<a class="x">l</a>', '',
                      '<a href="https://example.com/">e</a>', '<a href="">e</a>']:
            assert isinstance(mastodon_extra_field_link(value), str), value


class TestLinksWithParens:
    """An unbalanced ')' at the end of a link is moved into or out of it, in the href and in the text."""

    def test_trailing_paren_outside_the_link_is_pulled_in(self):
        html = '<a href="https://wiki.example/wiki/Foo_(bar">Foo_(bar</a>)'
        result = links_with_parens(html)
        assert 'Foo_(bar)"' in result or 'Foo_(bar)' in result

    def test_trailing_paren_inside_the_link_is_pushed_out(self):
        html = '<a href="https://example.com/x)">x)</a>'
        result = links_with_parens(html)
        assert 'href="https://example.com/x"' in result

    def test_an_anchor_without_an_href_is_left_alone(self):
        """There is no URL to balance."""
        html = '<a name="x">y)</a>)'
        assert links_with_parens(html) == html

    def test_a_link_nested_in_a_moved_link_is_kept(self):
        """The inner markup stays. The outer link's ')' is the one in the inner link's text; the inner href still loses
        its unbalanced ')'.
        """
        assert links_with_parens('<a href="x)">a<a href="y)">b)</a></a>') == '<a href="x">a<a href="y">b</a></a>)'

    def test_markup_inside_a_link_survives_a_pulled_in_paren(self):
        html = '<a href="https://x.example/a_(b"><em>A</em> (b</a>) after'
        assert links_with_parens(html) == '<a href="https://x.example/a_(b)"><em>A</em> (b)</a> after'

    def test_markup_inside_a_link_survives_a_pushed_out_paren(self):
        html = '<a href="https://x.example/c)"><strong>c)</strong></a>'
        assert links_with_parens(html) == '<a href="https://x.example/c"><strong>c</strong></a>)'

    def test_link_text_without_a_trailing_paren_keeps_its_last_character(self):
        """The href's unbalanced ')' is dropped, but the text shows none, so nothing is moved."""
        html = '<a href="https://x.example/a)">label</a>'
        assert links_with_parens(html) == '<a href="https://x.example/a">label</a>'

    def test_balanced_link_is_untouched(self):
        html = '<a href="https://example.com/(x)">(x)</a>'
        assert links_with_parens(html) == html

    def test_a_pushed_out_paren_leaves_a_following_comment_a_comment(self):
        """bs4's Comment is a kind of string, and adding the ')' to it would turn the comment into visible text.
        Ordinary text after the link is the next test.
        """
        html = '<a href="https://example.com/x)">x)</a><!-- note -->'
        assert links_with_parens(html) == '<a href="https://example.com/x">x</a>)<!-- note -->'

    def test_a_pushed_out_paren_goes_in_front_of_following_text(self):
        html = '<a href="https://example.com/x)">x)</a> after'
        assert links_with_parens(html) == '<a href="https://example.com/x">x</a>) after'

    def test_a_comment_after_a_link_is_not_read_as_its_dropped_paren(self):
        """A link whose href lost its trailing ')' takes it back from the text after it. A comment is not that text, and
        cutting its first character would make the rest visible.
        """
        html = '<a href="https://example.com/(x">x</a><!--) note -->'
        assert links_with_parens(html) == html


class TestActorLinkHelpers:
    """Handles become links to this server's lookup pages. The host comes from the configuration unless
    `server_name_override` is given.
    """

    def test_community_link_uses_the_configured_server_name(self, app):
        result = community_link_to_href('!news@lemmy.example')
        assert 'test.piefed.local/community/lookup/news/lemmy.example' in result

    def test_community_link_honours_the_override(self, app):
        result = community_link_to_href('!news@lemmy.example', server_name_override='other.example')
        assert 'other.example/community/lookup/' in result

    def test_feed_link_uses_the_configured_server_name(self, app):
        result = feed_link_to_href('~tech@lemmy.example')
        assert 'test.piefed.local/feed/lookup/tech/lemmy.example' in result

    def test_person_link_uses_the_configured_server_name(self, app):
        result = person_link_to_href('@bob@lemmy.example')
        assert 'test.piefed.local/user/lookup/bob/lemmy.example' in result


class TestActorLinksLeaveTagsAlone:
    """markdown2 puts a picture's description into `alt`, and a handle linked in there would break the tag open. A
    handle in the text beside the tag is still linked.
    """

    HTML = ('<p><img alt="shot of @u@h.example !c@h.example ~f@h.example" src="https://x.example/i.png" '
            'title="@t@h.example"></p>')

    def test_no_filter_rewrites_an_attribute_value(self):
        for function in (community_link_to_href, feed_link_to_href, person_link_to_href):
            assert function(self.HTML, server_name_override='s.example') == self.HTML

    def test_a_handle_beside_the_tag_is_still_linked(self):
        result = person_link_to_href(self.HTML + '<p>@bob@lemmy.example</p>', server_name_override='s.example')
        assert result == self.HTML + ('<p><a href="https://s.example/user/lookup/bob/lemmy.example" '
                                      'rel="nofollow noindex">@bob@lemmy.example</a></p>')
        result = community_link_to_href('<b>!c@h.example</b>', server_name_override='s.example')
        assert result == '<b><a href="https://s.example/community/lookup/c/h.example">!c@h.example</a></b>'
        result = feed_link_to_href('<i title="~g@h.example">~f@h.example</i>', server_name_override='s.example')
        assert result == '<i title="~g@h.example"><a href="https://s.example/feed/lookup/f/h.example">~f@h.example</a></i>'

    def test_open_tags_are_read_in_linear_time(self):
        assert_linear(self, [pump('<'), pump('<img alt="@u@h '), pump('< @u@h.example ')],
                      lambda text: person_link_to_href(text, server_name_override='s.example'))


class TestActorLinksNeverNestALink:
    """The filters run on allowlist_html's output, where a link or code may have other attributes, or a link no href. A
    handle inside any of them must not be linked again.
    """

    HTML = ('<p><a class="m" href="https://x.example/@p">@p@q.example</a> <a id="z">!c@t.example</a> '
            '<a>~f@u.example</a></p><pre><code class="x">@a@b.example</code></pre>')

    def test_no_filter_links_inside_a_link_or_code(self):
        for function in (community_link_to_href, feed_link_to_href, person_link_to_href):
            assert function(self.HTML, server_name_override='s.example') == self.HTML

    def test_handles_outside_them_are_still_linked(self):
        result = person_link_to_href(self.HTML + '<p>@bob@lemmy.example</p>', server_name_override='s.example')
        assert result.endswith('<p><a href="https://s.example/user/lookup/bob/lemmy.example" '
                               'rel="nofollow noindex">@bob@lemmy.example</a></p>')

    def test_a_handle_right_before_a_link_or_code_keeps_both(self):
        """A stashed link or code is replaced by letters and digits, which must not be read as the end of the handle's
        host.
        """
        result = person_link_to_href('<p>@bob@lemmy.example<code>x</code></p>', server_name_override='s.example')
        assert result == ('<p><a href="https://s.example/user/lookup/bob/lemmy.example" rel="nofollow noindex">'
                          '@bob@lemmy.example</a><code>x</code></p>')
        result = community_link_to_href('<p>!c@h.example<a href="https://x.example/">y</a></p>',
                                        server_name_override='s.example')
        assert result == ('<p><a href="https://s.example/community/lookup/c/h.example">!c@h.example</a>'
                          '<a href="https://x.example/">y</a></p>')

    def test_a_comment_opener_is_not_a_community_handle(self):
        """The '!' of '<!--' looks like the start of a community's handle, and linking it would show the comment's text.
        """
        html = '<p>x</p><!--@dd@ex-->'
        assert community_link_to_href(html, server_name_override='s.example') == html

    def test_an_unclosed_anchor_or_code_is_read_in_linear_time(self):
        assert_linear(self, [pump('<a '), pump('<a>'), pump('<code '), pump('<code>')],
                      lambda text: person_link_to_href(text, server_name_override='s.example'))


class TestHandleLemmyAutocomplete:
    """Lemmy's autocomplete writes a markdown link, which becomes the bare handle."""

    def test_autocompleted_community_link_becomes_bare_handle(self):
        text = '[!news@lemmy.example](https://lemmy.example/c/news)'
        assert handle_lemmy_autocomplete(text) == '!news@lemmy.example'

    def test_autocompleted_person_link_becomes_bare_handle(self):
        text = '[@bob@lemmy.example](https://lemmy.example/u/bob)'
        assert handle_lemmy_autocomplete(text) == '@bob@lemmy.example'

    def test_an_ordinary_markdown_link_is_left_alone(self):
        text = '[example](https://example.com)'
        assert handle_lemmy_autocomplete(text) == text


class TestLemmyAutocompleteIsLinear:
    """An unclosed '[!' must not be searched to the end of the line from each one."""

    def test_matches_what_it_matched(self):
        old = re.compile(r"\[((!|@|~).*?)\]\(.*?\)")
        fragments = ['[!a@b](x)', '[', '!', '@', '~', ']', '(', ')', '](', 'a', ' ', '\n', '`c`']
        for text in random_texts(fragments, 4000, 12, seed=7) + corpus_texts('markdown_preprocessors', 300):
            expected = old.sub(lambda m: '<' + m.group(1) + '>', text)
            assert utils._LEMMY_AUTOCOMPLETE_RE.sub(
                lambda m: m.group(0) if m.lastindex is None else '<' + m.group(1) + '>', text) == expected, text

    def test_an_unclosed_line_is_read_in_linear_time(self):
        assert_linear(self, [pump('[!'), pump('[!a](')], handle_lemmy_autocomplete)


class TestRedditSpoilersAreLinear:
    """An unclosed '>!' must not be searched to the end of the line from each one."""

    def test_matches_what_it_matched(self):
        old = re.compile(r'>!\s?(.+?)\s?!<', re.M)
        fragments = ['>!', '!<', '>!a!<', 'a', ' ', '\n', '\t', '!', '<', '>']
        for text in random_texts(fragments, 6000, 12, seed=8) + corpus_texts('markdown_preprocessors', 300):
            assert sub_skipping(utils._REDDIT_SPOILER_RE, r'[\1]', text) == old.sub(r'[\1]', text), repr(text)

    def test_a_spoiler_opened_at_the_end_of_a_line_can_close_on_the_next(self):
        assert handle_reddit_spoilers('x >!y >!\nz!<') == 'x >!y <tg-spoiler>z</tg-spoiler>'

    def test_an_unclosed_line_is_read_in_linear_time(self):
        assert_linear(self, [pump('>!'), pump('>! a')], handle_reddit_spoilers)


class TestVideoEmbedsAreLinear:
    """Unclosed images must not each search the rest of the line."""

    def test_finds_the_images_the_regex_found(self):
        old = re.compile(r'!\[(.*?)\]\((\S*?)\)', re.M)
        fragments = ['![a](b)', '![', '](', ')', ']', '(', 'a', ' ', '\n', '\t', '!', '\u00a0', '](x)']
        for text in random_texts(fragments, 6000, 12, seed=10) + corpus_texts('markdown_preprocessors', 300):
            expected = [(m.start(), m.end(), m.group(1), m.group(2)) for m in old.finditer(text)]
            assert utils._markdown_images(text) == expected, repr(text)

    def test_a_video_link_still_becomes_a_video(self):
        result = handle_video_embeds('see ![clip](https://x.example/a.mp4) and ![pic](https://x.example/b.png)')
        assert '<source type="video/mp4" src="https://x.example/a.mp4">' in result
        assert '![pic](https://x.example/b.png)' in result

    def test_unclosed_images_are_read_in_linear_time(self):
        assert_linear(self, [pump('![]('), pump('!['), pump('![a](b ')], handle_video_embeds)


class TestBoldAndEmphasisAreLinear:
    """An unclosed delimiter must not be searched to the end of the text from each one."""

    OLD_EM_BOLD = re.compile(r"(\*\*\*|___)(?=\S)(.+?)(?<=\S)\1", re.S | re.X)
    OLD_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S | re.X)

    def test_wraps_what_the_regexes_wrapped(self):
        fragments = ['**', '__', '***', '___', '*', '_', 'a', ' ', '\n', '**a**', '__b__', '\u00a0']
        for text in random_texts(fragments, 8000, 12, seed=11) + corpus_texts('markdown_preprocessors', 300):
            assert utils._wrap_emphasis(text, 3, '<E>', '</E>') == self.OLD_EM_BOLD.sub(r'<E>\2</E>', text), repr(text)
            assert utils._wrap_emphasis(text, 2, '<B>', '</B>') == self.OLD_BOLD.sub(r'<B>\2</B>', text), repr(text)

    def test_unclosed_runs_are_read_in_linear_time(self):
        assert_linear(self, [pump('**x '), pump('***x '), pump('__x **y ')], handle_bold_em)


class TestAllowlistHtmlResidue:
    """Branches of allowlist_html that tests/test_allowlist_html.py does not reach. `test_env` keeps the emoji and
    domain lookups away from the database, so the emoji replacement and the rewriting of instance domains are not
    covered here.
    """

    def test_empty_angle_brackets_are_escaped(self):
        html = '<p>a < > b</p>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        assert '&lt; &gt;' in result

    def test_mastodon_invisible_span_is_stripped(self):
        """Mastodon shortens a link by hiding part of it in such a span, which goes with its text."""
        html = '<a href="https://example.com/"><span class="invisible">https://</span>example.com</a>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        assert '<span' not in result
        assert 'invisible' not in result

    def test_table_gets_table_class(self):
        """The class is Bootstrap's styling."""
        html = '<table><tr><td>x</td></tr></table>'
        result = allowlist_html(html, test_env={'fn_string': 'fn-test'})
        assert '<table class="table">' in result


class TestCodeAndLinkStashesAreLinear:
    """The stashes run several times on every rendered body, so an unclosed tag must not be searched to the end of the
    text from each one.
    """

    def test_the_code_stash_stashes_what_it_stashed(self):
        fragments = ['<code>', '</code>', '<code>x</code>', 'a', ' ', '\n', '<', '>']
        for text in random_texts(fragments, 3000, 12, seed=5) + corpus_texts('markdown_code_stash', 300):
            assert stash_code_html(text, 'PH') == old_stash(r'<code>[\s\S]*?<\/code>', text, 'PH'), text

    def test_unclosed_code_is_stashed_in_linear_time(self):
        assert_linear(self, [pump('<code>')], lambda text: stash_code_html(text, 'PH'))

    def test_the_link_stash_stashes_what_it_stashed(self):
        fragments = ['<a href=', '</a>', '<a href=x>y</a>', 'a', ' ', '\n', '<', '>']
        for text in random_texts(fragments, 3000, 12, seed=6) + corpus_texts('markdown_code_stash', 300):
            assert stash_link_html(text, 'PH') == old_stash(r'<a href=[\s\S]*?<\/a>', text, 'PH'), text

    def test_unclosed_links_are_stashed_in_linear_time(self):
        assert_linear(self, [pump('<a href=')], lambda text: stash_link_html(text, 'PH'))


class TestCodeStashRoundTrip:
    """Fenced blocks are stashed before inline code, so an inline span can hold a fenced block's placeholder. pop_code
    must restore that one too, or the placeholder reaches the rendered post.
    """

    def test_inline_code_around_a_fenced_block_round_trips(self):
        text = '`x ```y``` z`'
        snippets, stashed = stash_code_md(text, 'PH')
        assert pop_code(snippets, stashed, 'PH') == text

    def test_a_preprocessor_gives_the_code_back(self):
        assert escape_non_html_angle_brackets('`x ```<y>``` z`') == '`x ```<y>``` z`'
        assert handle_bold_em('`a ```**b**``` c`') == '`a ```**b**``` c`'

    def test_thousands_of_snippets_are_restored_in_linear_time(self):
        """Replacing one snippet at a time over the whole text would take seconds."""
        assert_linear(self, [pump('`a` ')], handle_bold_em)
        assert grows_linearly(lambda stash: pop_link(*stash, 'PH'),
                              lambda size: stash_link_html(pump('<a href=x>y</a> ', size), 'PH'), small=16 * 1024)
        text = pump('<a href=x>y</a> ')
        snippets, stashed = stash_link_html(text, 'PH')
        assert pop_link(snippets, stashed, 'PH') == text

    def test_an_index_no_snippet_has_is_left_as_it_is(self):
        assert pop_code(['a'], 'PH0$ PH1$ PH01$', 'PH') == 'a PH1$ PH01$'
