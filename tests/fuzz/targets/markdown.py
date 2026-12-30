"""Property checks for markdown rendering, the HTML text helpers and the regexes they run.

Text a peer or a user writes goes through this code. Each check asserts the function's contract: safe HTML out,
code spans intact, no link created inside a link or code span, length caps. A raise is a finding.

The targets with a budget_ms are the ReDoS gate: their seeds include pump inputs built for each regex's backtracking
shape, at 64 KiB.

No database and no network, and no app context. test_env, server_name_override and ap_json._no_db_lookups keep the
functions off the database. Multi-argument inputs use signatures._fields.
"""

import re
from urllib.parse import urlsplit

import markdown2
from bs4 import BeautifulSoup
from bs4.element import PreformattedString
from furl import furl

from app.activitypub.castopod_episodes import castopod_episode_url
from app.discovery.credits import _document_urls, _normal_url, _urls_in
from app.discovery.sources import is_hostname
from app.instance.util import is_fedi_handle
from app.markdown_extras import EnhancedImages, apply_enhanced_image_attributes
from app.rules_text import rules_section, without_rules
from app.storefront_links import canonicalise_text
from app.utils import (COMMUNITY_PATTERN, FEED_PATTERN, LINK_PATTERN, PERSON_PATTERN, allowlist_html,
                       community_link_to_href, escape_img, escape_non_html_angle_brackets, feed_link_to_href,
                       first_paragraph, fix_www_links, handle_better_lists, handle_blockquotes, handle_bold_em,
                       handle_lemmy_autocomplete, handle_lemmy_spoilers, handle_naked_spoilers, handle_reddit_spoilers,
                       handle_spoiler_spacing, handle_video_embeds, html_to_text, links_with_parens, make_quotes_straight,
                       markdown_to_html, markdown_to_text, mastodon_extra_field_link, microblog_content_to_link,
                       microblog_content_to_title, person_link_to_href, piefed_markdown_to_lemmy_markdown, pop_code,
                       pop_link, remove_images, sanitise_posting_warning, shorten_string, shorten_url,
                       stash_code_html, stash_code_md, stash_link_html, strip_quote_fallback, validate_email)
from app.visibility import MENTION_PATTERN
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.ap_json import _no_db_lookups
from tests.fuzz.targets.sanitizers import assert_allowlisted
from tests.fuzz.targets.signatures import _fields, _json_or_text, _text

# The size a federated body reaches, with room to spare.
MAX_INPUT = 64 * 1024
TEST_ENV = {'fn_string': 'fn-test'}
SERVER = 'fuzz-server.example'
# Chosen here so that a round trip can be compared; an input that carries it is skipped.
PLACEHOLDER = 'Qq7FUZZSTASH7qQ'


def _input_text(data: bytes) -> str:
    """The input as text, cut to MAX_INPUT."""
    return _text(data[:MAX_INPUT])


def _code_spans_md(text: str) -> list[str]:
    """The fenced and inline code spans that stash_code_md lifts out, read without its regexes.

    An inline span can hold a fenced block, which is then part of it. Linear, so that a pump seed times the function
    under test and not this. `text` must not contain PLACEHOLDER.
    """
    fenced, rest, position = [], [], 0
    while True:
        start = text.find('```', position)
        end = text.find('```', start + 3) if start != -1 else -1
        if end == -1:
            rest.append(text[position:])
            break
        fenced.append(text[start:end + 3])
        rest.append(text[position:start] + f'{PLACEHOLDER}{len(fenced) - 1}$')
        position = end + 3
    marker = re.compile(re.escape(PLACEHOLDER) + r'([0-9]+)\$')
    inline = [marker.sub(lambda m: fenced[int(m.group(1))], span) for span in re.findall(r'`[^`\n]+`', ''.join(rest))]
    return fenced + inline


def _code_spans_html(text: str) -> list[str]:
    """The <code>...</code> spans that stash_code_html lifts out, read without its regex."""
    spans, position = [], 0
    while True:
        start = text.find('<code>', position)
        end = text.find('</code>', start + 6) if start != -1 else -1
        if end == -1:
            return spans
        spans.append(text[start:end + 7])
        position = end + 7


def _added(before: str, after: str, token: str) -> int:
    """How many more times `token` occurs after than before."""
    return after.count(token) - before.count(token)


def _only_escapes_brackets(source: str, result: str) -> bool:
    """Whether `result` is `source` with only some '<' and '>' escaped."""
    i = j = 0
    while i < len(source):
        char = source[i]
        if char == '<' and result.startswith('&lt;', j):
            j += 4
        elif char == '>' and result.startswith('&gt;', j):
            j += 4
        elif j < len(result) and result[j] == char:
            j += 1
        else:
            return False
        i += 1
    return j == len(result)


_CURLY = {'&#8220;': '"', '&#8221;': '"', '&#8216;': "'", '&#8217;': "'"}


def _only_straightens_quotes(source: str, result: str) -> bool:
    """Whether `result` is `source` with only some of smarty-pants' curly-quote entities made straight."""
    i = j = 0
    while i < len(source):
        for entity, straight in _CURLY.items():
            if source.startswith(entity, i) and result.startswith(straight, j) and not source.startswith(straight, i):
                i += len(entity)
                j += 1
                break
        else:
            if j < len(result) and result[j] == source[i]:
                i += 1
                j += 1
            else:
                return False
    return j == len(result)


def _loaded_images(html: str) -> list:
    """The <img> elements that load something: one with no src shows nothing."""
    return [img for img in BeautifulSoup(html, 'html.parser').find_all('img') if img.get('src')]


def _hrefs(html: str) -> list:
    """Every anchor's href, in document order."""
    return [a.get('href') for a in BeautifulSoup(html, 'html.parser').find_all('a')]


def check_markdown_to_html(data: bytes) -> None:
    """The HTML satisfies the allowlist property, and with allow_img=False (the notification pages) loads no image.

    The first byte picks the options. The pump_* seeds are the constructs markdown2 is quadratic in.
    """
    control = data[0] if data else 0
    text = _input_text(data[1:])
    html = markdown_to_html(text, anchors_new_tab=not control & 1, allow_img=not control & 2, test_env=TEST_ENV)
    assert_allowlisted(html)
    if control & 2:
        assert not _loaded_images(html), 'markdown_to_html(allow_img=False) loads an image'
    if not text:
        assert html == ''


def _markdown_stashing(function):
    """For a preprocessor that stashes markdown code: every code span comes back out verbatim."""
    def check(text, result):
        for span in _code_spans_md(text):
            assert span in result, f'{function.__name__} lost the code span {span[:80]!r}'
    check.function = function
    return check


def _html_stashing(function, *pairs):
    """For a preprocessor that stashes <code> spans: they come back verbatim, and tags are added only in pairs."""
    def check(text, result):
        for span in _code_spans_html(text):
            assert span in result, f'{function.__name__} lost the code span {span[:80]!r}'
        for opening, closing in pairs:
            assert _added(text, result, opening) == _added(text, result, closing), (
                f'{function.__name__} added {opening!r} and {closing!r} unequally')
    check.function = function
    return check


def _check_escape_angle_brackets(text, result):
    _markdown_stashing(escape_non_html_angle_brackets)(text, result)
    assert _only_escapes_brackets(text, result), 'escape_non_html_angle_brackets changed more than brackets'


def _check_bold_em(text, result):
    _markdown_stashing(handle_bold_em)(text, result)
    for opening, closing in (('<strong>', '</strong>'), ('<em>', '</em>')):
        assert _added(text, result, opening) == _added(text, result, closing), (
            f'handle_bold_em added {opening!r} and {closing!r} unequally')


def _check_lemmy_autocomplete(text, result):
    """It only replaces a [!c@host](url) link by its bracket text. A code span inside the dropped url goes with it, by
    design.
    """
    assert len(result) <= len(text), 'handle_lemmy_autocomplete lengthened the text'


def _check_make_quotes_straight(text, result):
    _html_stashing(make_quotes_straight)(text, result)
    assert _only_straightens_quotes(text, result), 'make_quotes_straight changed more than curly quotes'


def _check_lemmy_spoilers(text, result):
    _html_stashing(handle_lemmy_spoilers, ('<div class="spoiler_block symmetric">', '</div></details>'))(text, result)


def _anchors(html: str) -> list:
    """(href, names of the elements inside, text) of every anchor, in document order."""
    return [(a.get('href'), [e.name for e in a.find_all(True)], a.get_text())
            for a in BeautifulSoup(html, 'html.parser').find_all('a')]


def _unrendered(html):
    """The comments, CDATA, declarations and processing instructions in `html`, in order."""
    soup = BeautifulSoup(html, 'html.parser')
    return [(type(node).__name__, str(node))
            for node in soup.find_all(string=lambda string: isinstance(string, PreformattedString))]


def _check_links_with_parens(text, result):
    """At most one ')' moves into or out of a link's end; no other text, markup or anchor changes.

    A comment is never read as the text after a link, so none is made visible.
    """
    assert _unrendered(result) == _unrendered(text), 'links_with_parens changed a comment'
    before, after = _anchors(text), _anchors(result)
    assert len(before) == len(after), 'links_with_parens changed the number of anchors'
    for (old_href, old_inner, old_text), (new_href, new_inner, new_text) in zip(before, after):
        assert new_inner == old_inner, f'links_with_parens changed the markup inside a link: {old_inner} {new_inner}'
        assert new_text in (old_text, old_text + ')') or (old_text.endswith(')') and new_text == old_text[:-1]), (
            f'links_with_parens changed link text {old_text[-80:]!r} to {new_text[-80:]!r}')
        if old_href is None or new_href == old_href:
            continue
        assert new_href + ')' == old_href or old_href + ')' == new_href, (
            f'links_with_parens changed href {old_href!r} to {new_href!r}')


def _check_fix_www_links(text, result):
    before, after = _hrefs(text), _hrefs(result)
    assert len(before) == len(after)
    for old, new in zip(before, after):
        expected = 'https://' + old if old and old.startswith('www.') else old
        assert new == expected, f'fix_www_links changed href {old!r} to {new!r}'


def _check_lemmy_markdown(text, result):
    """Only two spaces before a CRLF are added, and links to this site's other hosts canonicalised.

    Without an app context canonicalise_text passes the text through.
    """
    text = canonicalise_text(text)
    assert result.replace('  \r\n', '\r\n') == text.replace('  \r\n', '\r\n')
    assert len(result) == len(text) + 2 * len(re.findall(r'\S\r\n', text))


PREPROCESSORS = [
    (escape_non_html_angle_brackets, _check_escape_angle_brackets),
    (handle_bold_em, _check_bold_em),
    (handle_better_lists, _html_stashing(handle_better_lists)),
    (handle_lemmy_autocomplete, _check_lemmy_autocomplete),
    (handle_naked_spoilers, _markdown_stashing(handle_naked_spoilers)),
    (handle_spoiler_spacing, _markdown_stashing(handle_spoiler_spacing)),
    (handle_video_embeds, _markdown_stashing(handle_video_embeds)),
    (handle_reddit_spoilers, _html_stashing(handle_reddit_spoilers, ('<tg-spoiler>', '</tg-spoiler>'))),
    (handle_blockquotes, _html_stashing(handle_blockquotes, ('<blockquote markdown="1">', '</blockquote>'))),
    (handle_lemmy_spoilers, _check_lemmy_spoilers),
    (make_quotes_straight, _check_make_quotes_straight),
    (escape_img, lambda text, result: None),  # asserted on its own below
    (links_with_parens, _check_links_with_parens),
    (fix_www_links, _check_fix_www_links),
    (piefed_markdown_to_lemmy_markdown, _check_lemmy_markdown),
]


def check_markdown_preprocessors(data: bytes) -> None:
    """One preprocessor, picked by the first byte, keeps the code spans and changes only what it is for.

    The seeds include a pump for each regex with a backtracking shape.
    """
    function, check = PREPROCESSORS[(data[0] if data else 0) % len(PREPROCESSORS)]
    text = _input_text(data[1:])
    if PLACEHOLDER in text:
        return
    result = function(text)
    assert isinstance(result, str), f'{function.__name__} returned {type(result).__name__}'
    check(text, result)
    if function is escape_img:
        assert not _loaded_images(result), 'escape_img left an image to load'


def check_markdown_code_stash(data: bytes) -> None:
    """Stashing then popping code or links is the identity; otherwise what the author wrote would change.

    A placeholder may sit inside another snippet: an inline span can hold a fenced block.
    """
    text = _input_text(data)
    if PLACEHOLDER in text:
        return
    for stash, pop in ((stash_code_html, pop_code), (stash_code_md, pop_code), (stash_link_html, pop_link)):
        snippets, stashed = stash(text, PLACEHOLDER)
        placeholders = stashed.count(PLACEHOLDER) + sum(snippet.count(PLACEHOLDER) for snippet in snippets)
        assert placeholders == len(snippets), f'{stash.__name__} placeholders != snippets'
        restored = pop(snippets, stashed, PLACEHOLDER)
        assert restored == text, f'{stash.__name__} then {pop.__name__} changed the text'


_CREATED = re.compile(r'^https://' + re.escape(SERVER) + r'/(?:community|feed|user)/lookup/')
_ACTOR_FILTERS = (community_link_to_href, feed_link_to_href, person_link_to_href)
_ACTOR_PATTERNS = (COMMUNITY_PATTERN, FEED_PATTERN, PERSON_PATTERN, MENTION_PATTERN)
_HANDLE_CHARS = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-')


def _rendered(soup):
    """`soup` without the nodes a browser renders nothing for. Changes `soup`."""
    for node in soup.find_all(string=lambda string: isinstance(string, PreformattedString)):
        node.extract()
    return soup


def check_markdown_actor_links(data: bytes) -> None:
    """The actor-link filters only wrap handles in text: never inside a link, a <code> or a tag.

    They are given allowlist_html output, as in production. Comments are left out of the comparison: the filters
    rewrite handles there too, but nothing renders and a created link cannot end the comment.
    """
    html = allowlist_html(_input_text(data), test_env=TEST_ENV)
    if SERVER in html or PLACEHOLDER in html:
        return
    original = _rendered(BeautifulSoup(html, 'html.parser'))
    attributes = [(tag.name, tag.attrs) for tag in original.find_all(True)]
    images, anchors = len(original.find_all('img')), len(original.find_all('a'))
    # html.parser nests an <a> inside an <a>; a browser closes the first at the second. The two then disagree on what
    # is inside a link, so only <code> is asserted.
    containers = ['code'] if any(a.find_parent('a') for a in original.find_all('a')) else ['a', 'code']
    for function in _ACTOR_FILTERS:
        result = function(html, server_name_override=SERVER)
        assert isinstance(result, str)
        soup = BeautifulSoup(result, 'html.parser')
        for anchor in soup.find_all('a', href=_CREATED):
            assert anchor.find_parent(containers) is None, (
                f'{function.__name__} created a link inside an existing <a> or <code>: {anchor}')
        created = soup.find_all('a', href=_CREATED)
        assert len(soup.find_all('img')) == images, f'{function.__name__} changed the number of <img> elements'
        assert len(soup.find_all('a')) == anchors + len(created), f'{function.__name__} broke an <a> element'
        for anchor in created:
            anchor.unwrap()
        assert [(tag.name, tag.attrs) for tag in _rendered(soup).find_all(True)] == attributes, (
            f'{function.__name__} rewrote inside a tag')
        assert str(_rendered(soup)) == str(original), f'{function.__name__} changed more than wrapping handles in links'


_CREATED_MARKUP = re.compile(r'<a href="https://' + re.escape(SERVER) + r'/(?:community|feed|user)/lookup/'
                             r'[A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*"(?: rel="nofollow noindex")?>([!~@][^<]*)</a>')


def check_redos_actor_patterns(data: bytes) -> None:
    """The handle patterns, timed over raw text through their filters: only links are added, only to handles."""
    text = _input_text(data)
    if SERVER in text or PLACEHOLDER in text:
        return
    for function in _ACTOR_FILTERS:
        result = function(text, server_name_override=SERVER)
        assert _CREATED_MARKUP.sub(r'\1', result) == text, f'{function.__name__} changed more than adding links'
    for pattern in _ACTOR_PATTERNS:
        for match in pattern.finditer(text):
            assert set(match.group(1)) <= _HANDLE_CHARS and set(match.group(2)) <= _HANDLE_CHARS


def check_html_text_helpers(data: bytes) -> None:
    """The plain-text helpers keep to their length caps and lose nothing but markup.

    The first byte sets shorten_string's and shorten_url's limit. BeautifulSoup may turn a document of only
    whitespace into one space or newline, so html_to_text is only the identity on other text.
    """
    control, text = _fields(data[:MAX_INPUT], 2)
    text = _text(text)
    max_length = 3 + (control[0] if control else 0)

    plain = html_to_text(text)
    assert isinstance(plain, str) and len(plain) <= len(text), 'html_to_text lengthened its input'
    if '<' not in text and '&' not in text:
        if text.strip():
            assert plain == text, 'html_to_text changed text that holds no markup'
        else:
            assert not plain.strip(), 'html_to_text turned whitespace into text'

    stripped = markdown_to_text(text)
    assert len(stripped) == len(text) - 2 * text.count('# ')

    short = shorten_string(text, max_length)
    assert len(short) <= max_length
    assert short == (text if len(text) <= max_length else text[:max_length - 3] + '…')

    bare = text.replace('https://', '').replace('http://', '')
    assert shorten_url(text, max_length) == (bare if len(bare) <= max_length else bare[:max_length - 3] + '…')
    assert len(shorten_url(text)) <= 20

    without = BeautifulSoup(remove_images(text), 'html.parser')
    assert not without.find_all(['img', 'video']), 'remove_images left an image or a video'

    link = mastodon_extra_field_link(text)
    assert isinstance(link, str)
    assert link == text or link in _hrefs(text)


EXCLUDED_HOST = 'excluded.example'


def _compact(text: str) -> str:
    """`text` without whitespace."""
    return ''.join(text.split())


def _host_or_none(href):
    """An href's host as furl reads it, or None when it cannot."""
    try:
        return furl(href).host
    except ValueError:
        return None


def check_microblog_html(data: bytes) -> None:
    """A microblog post's title and link come from its own HTML, and strip_quote_fallback removes only the fallback.

    The fallback is .quote-inline elements and one final "RE: <a href=quote_id>".
    """
    first, second = _fields(data[:MAX_INPUT], 2)
    quote_id, html = _text(first), _text(second)

    title, link = microblog_content_to_title(html)
    assert isinstance(title, str) and len(title) <= 197, f'title of {len(title)} characters'
    soup = BeautifulSoup(html, 'html.parser')
    assert link == '' or link in [a.get('href') for h1 in soup.find_all('h1') for a in h1.find_all('a')]

    found = microblog_content_to_link(html, EXCLUDED_HOST, quote_id or None)
    if found is not None:
        assert found in _hrefs(html) and found != (quote_id or None)
        assert _host_or_none(found) != EXCLUDED_HOST

    result = strip_quote_fallback(html, quote_id)
    if result is html:
        return
    before = BeautifulSoup(html, 'html.parser')
    for element in before.select('.quote-inline'):
        element.decompose()
    kept, given = _compact(BeautifulSoup(result, 'html.parser').get_text()), _compact(before.get_text())
    assert given.startswith(kept), 'strip_quote_fallback removed text the author wrote'
    removed = given[len(kept):]
    quote_texts = {_compact(a.get_text()) for a in before.find_all('a') if a.get('href') == quote_id}
    assert removed == '' or (removed.startswith('RE:') and removed[3:] in quote_texts), (
        f'strip_quote_fallback removed {removed[:80]!r}')


def check_posting_warning_html(data: bytes) -> None:
    """Both are rendered |safe, so the allowlist property must hold; the warning must fit its String(512) column."""
    text = _input_text(data)
    with _no_db_lookups():
        paragraph = first_paragraph(text)
        warning = sanitise_posting_warning(text)
    assert_allowlisted(paragraph)
    assert_allowlisted(warning)
    assert len(warning) <= 512, f'posting warning of {len(warning)} characters'


_IMG_ATTRS = frozenset({'src', 'alt', 'title', 'data-enhanced-img'})
_APPLIED_ATTRS = frozenset({'src', 'alt', 'title', 'align', 'width', 'height', 'class'})


def check_enhanced_images(data: bytes) -> None:
    """A value taken from the markdown cannot add an attribute or an element to the image it builds.

    apply_enhanced_image_attributes runs on the whole text, as it does on a rendered body, so its regex is timed too.
    """
    text = _input_text(data)
    md = markdown2.Markdown(extras={'enhanced-images': True})
    md.reset()  # convert() would; the extra is driven directly so no other stage touches the text
    extra = EnhancedImages(md, None)
    hashed = extra.run(text) if extra.test(text) else text
    assert isinstance(apply_enhanced_image_attributes(md._unhash_html_spans(hashed), md), str)
    spans = list(md.html_spans.values())
    for span in spans:
        elements = BeautifulSoup(span, 'html.parser').find_all(True)
        assert [e.name for e in elements] == ['img'], f'the extra built {span[:120]!r}'
        assert set(elements[0].attrs) <= _IMG_ATTRS, f'unexpected attributes in {span[:120]!r}'
    applied = BeautifulSoup(apply_enhanced_image_attributes(''.join(spans), md), 'html.parser')
    for element in applied.find_all(True):
        if element.name == 'a':
            assert set(element.attrs) <= {'href'} and [e.name for e in element.find_all(True)] == ['img']
        else:
            assert element.name == 'img', f'apply_enhanced_image_attributes built a <{element.name}>'
            assert set(element.attrs) <= _APPLIED_ATTRS, f'unexpected attributes {sorted(element.attrs)}'


def _is_normal(url) -> bool:
    """Whether `url` is http(s) and already in _normal_url's form."""
    return isinstance(url, str) and url.startswith(('http://', 'https://')) and _normal_url(url) == url


def check_credit_urls(data: bytes) -> None:
    """Podcast credits are matched by these URLs, so every one out must be http(s), with a host, and normal already."""
    value = _json_or_text(data[:MAX_INPUT])
    texts = [value] if isinstance(value, str) else []
    if isinstance(value, (dict, list)):
        texts.extend(item for item in (value.values() if isinstance(value, dict) else value) if isinstance(item, str))
    for text in texts:
        normal = _normal_url(text)
        if normal is not None:
            assert normal.startswith(('http://', 'https://')) and urlsplit(normal).hostname, (
                f'_normal_url gave {normal!r}')
        for url in _urls_in(text):
            assert _is_normal(url), f'_urls_in gave {url!r}'
    document = value if isinstance(value, dict) else {'url': value, 'attachment': [{'value': value, 'href': value}]}
    for url in _document_urls(document):
        assert _is_normal(url), f'_document_urls gave {url!r}'


_LINK_REFUSED = frozenset('<>"\'')
_LINK_TRAILING = tuple('?!.,:*_~;')


def _assert_link_match(text: str, match) -> None:
    """Assert one LINK_PATTERN match is a clean URL that ends where a link may end."""
    link = match.group(1)
    assert link.startswith(('http://', 'https://', 'www.')), f'link {link[:80]!r}'
    assert not (set(link) & _LINK_REFUSED) and not any(char.isspace() for char in link), f'link {link[:80]!r}'
    assert not link.endswith(_LINK_TRAILING) and not link.endswith('))'), f'link {link[-80:]!r}'
    after = text[match.end():match.end() + 2]
    if after[:1] and after[0] in '?!.,:*_~);':
        after = after[1:]
    assert after == '' or after[0] == '<' or after[0].isspace(), f'link followed by {after!r}'


def check_redos_link_pattern(data: bytes) -> None:
    """LINK_PATTERN, the auto-link regex, timed: it never takes in quotes, brackets or trailing punctuation."""
    text = _input_text(data)
    for match in LINK_PATTERN.finditer(text):
        _assert_link_match(text, match)
    match = LINK_PATTERN.match(text)
    if match:
        _assert_link_match(text, match)


def check_redos_allowlist_html(data: bytes) -> None:
    """allowlist_html, timed over its regexes and stashes; sanitizers.py asserts the same property untimed."""
    assert_allowlisted(allowlist_html(_input_text(data), test_env=TEST_ENV))


_EPISODE_PATH = re.compile(r'/@[^/]+/episodes/[^/]+/?')


def check_redos_castopod(data: bytes) -> None:
    """castopod_episode_url, timed: None or an episode page on the actor's own host."""
    note = {'type': 'Note', 'content': _input_text(data)}
    url = castopod_episode_url(note, 'https://pod.example/@show')
    if url is None:
        return
    parts = urlsplit(url)
    assert parts.scheme in ('http', 'https') and parts.hostname == 'pod.example', f'episode url {url!r}'
    assert _EPISODE_PATH.fullmatch(parts.path) and not parts.query, f'episode url {url!r}'


_LABEL = frozenset('abcdefghijklmnopqrstuvwxyz0123456789-')
_EMAIL_LOCAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.!#$%&'*+/=?^_`{|}~-")
_EMAIL_LABEL = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-')


def _reference_hostname(value: str) -> bool:
    """The reference for is_hostname: a lower-case DNS name of two or more labels, the last not a number.

    A browser reads a numeric last label as an IPv4 address ('0x7f.0x1' is 127.0.0.1).
    """
    labels = value.split('.')
    last = labels[-1]
    if last.isdigit() or (last.startswith('0x') and set(last[2:]) <= set('0123456789abcdef')):
        return False
    return len(labels) >= 2 and all(
        1 <= len(label) <= 63 and set(label) <= _LABEL and label[0] != '-' and label[-1] != '-' for label in labels)


def _reference_email(value: str) -> bool:
    """The reference for validate_email."""
    local, at, domain = value.partition('@')
    labels = domain.split('.')
    return bool(at and local and set(local) <= _EMAIL_LOCAL and len(labels) >= 2
                and all(label and set(label) <= _EMAIL_LABEL for label in labels))


def check_rules_text(data: bytes) -> None:
    """Taking the rules out of a cleaned description leaves two pieces as clean as the whole: re-serialising it must not
    turn escaped text into markup. Without a rules section the description is returned untouched."""
    cleaned = allowlist_html(_input_text(data), test_env={'fn_string': 'fn-test'})
    rules, rest = rules_section(cleaned), without_rules(cleaned)
    assert_allowlisted(rest)
    if rules is None:
        assert rest == cleaned, 'a description without rules was changed'
    else:
        assert_allowlisted(rules)
        assert rules.strip(), 'an empty rules section was found'


def check_redos_hostnames(data: bytes) -> None:
    """is_hostname, validate_email and is_fedi_handle, timed, each against an independent reading of its grammar."""
    text = _input_text(data)
    assert is_hostname(text) is _reference_hostname(text), f'is_hostname disagrees about {text[:80]!r}'
    assert validate_email(text) is _reference_email(text.strip()), f'validate_email disagrees about {text[:80]!r}'
    expected = _reference_email(text.strip()) or _reference_email(text[1:].strip())
    assert bool(is_fedi_handle(text)) is expected, f'is_fedi_handle disagrees about {text[:80]!r}'


# Budgets are about ten times the slowest committed seed; every pump seed took seconds or more on the regex it was
# built for. The untimed targets' cost is BeautifulSoup's or markdown2's, not a regex's.
TARGETS = [
    Target(name='markdown_to_html', check=check_markdown_to_html, surface='markdown', budget_ms=2000,
           needs_app=False),
    Target(name='markdown_preprocessors', check=check_markdown_preprocessors, surface='markdown', budget_ms=2000,
           needs_app=False),
    Target(name='markdown_code_stash', check=check_markdown_code_stash, surface='markdown', budget_ms=200,
           needs_app=False),
    Target(name='markdown_actor_links', check=check_markdown_actor_links, surface='markdown', budget_ms=None,
           needs_app=False),
    Target(name='html_text_helpers', check=check_html_text_helpers, surface='markdown', budget_ms=None,
           needs_app=False),
    Target(name='microblog_html', check=check_microblog_html, surface='markdown', budget_ms=None, needs_app=False),
    Target(name='posting_warning_html', check=check_posting_warning_html, surface='markdown', budget_ms=None,
           needs_app=False),
    Target(name='rules_text', check=check_rules_text, surface='markdown', budget_ms=None, needs_app=False),
    Target(name='enhanced_images', check=check_enhanced_images, surface='markdown', budget_ms=50,
           needs_app=False),
    Target(name='credit_urls', check=check_credit_urls, surface='text_patterns', budget_ms=None, needs_app=False),
    Target(name='redos_link_pattern', check=check_redos_link_pattern, surface='markdown', budget_ms=150,
           needs_app=False),
    Target(name='redos_allowlist_html', check=check_redos_allowlist_html, surface='markdown', budget_ms=600,
           needs_app=False),
    Target(name='redos_actor_patterns', check=check_redos_actor_patterns, surface='markdown', budget_ms=500,
           needs_app=False),
    Target(name='redos_castopod', check=check_redos_castopod, surface='ap_json', budget_ms=50, needs_app=False),
    Target(name='redos_hostnames', check=check_redos_hostnames, surface='text_patterns', budget_ms=250,
           needs_app=False),
]
