"""Defuses Markdown that would take the renderer quadratic time, before it is rendered: anybody can post, so a crafted
text must not hold a worker. app/utils.py calls
`limit_quote_depth` and `neutralise_quadratic_markdown`. Each limit below matches one slow spot
in markdown2, and is set well past what ordinary text reaches; re-check them when markdown2 is upgraded.
"""
from __future__ import annotations

import re



# markdown2's link reader scans from each '[' for its balancing ']' (at most 3000 characters) and from the '(' after a
# ']' for its balancing ')' (to the end of the text), in Python. Past this many characters scanned in all, every '[' is
# written '&#91;'.
MARKDOWN_LINK_SCAN_LIMIT = 1_000_000
_MARKDOWN_LINK_TEXT_SENTINEL = 3000   # markdown2's MAX_LINK_TEXT_SENTINEL

# markdown2 rebuilds the whole text for every link and image it makes. Only as many as keep that under this many
# characters copied are given to it; the '[' of each later one is written '&#91;'.
MARKDOWN_LINK_COPY_LIMIT = 50_000_000

# A backtick run longer than this is written as '&#96;' characters: markdown2's code-span regex backtracks over a
# run in time quadratic in its length, and no fence or code span needs more than a handful.
MARKDOWN_MAX_BACKTICK_RUN = 32

# markdown2 tokenises HTML with lazy regexes that, from a '<' they cannot end, run to the end of the line: a '<tag'
# or '<https:' with another '<' before any '>' ('<tag(?:.*?)>' and the autolink regex), a '<!--' with no '-->' and
# a '<?' with no '?>' after it on the line. Past this many characters scanned that way in all, each such '<' is
# written '&lt;', as markdown2 writes a '<' that opens no tag.
MARKDOWN_TAG_SCAN_LIMIT = 1_000_000

# markdown2's table regex backtracks over a line in time proportional to its '|' count times its length. When the
# lines' products add up past the first limit, each line whose product is past the second has its '|' written '&#124;'.
# A table row with long cells is about 100,000, so a whole document of them stays far under 20,000,000.
MARKDOWN_PIPE_SCAN_LIMIT = 20_000_000
MARKDOWN_LINE_PIPE_LIMIT = 100_000

# Quote levels past this have their '>' written '&gt;'; markdown2's cost grows faster than the square of the depth.
MARKDOWN_MAX_QUOTE_DEPTH = 32
_MARKDOWN_QUOTE_MARKERS_RE = re.compile(r'^[ \t>]+', re.M)
_MARKDOWN_LONG_BACKTICK_RUN_RE = re.compile('`{%d,}' % (MARKDOWN_MAX_BACKTICK_RUN + 1))

# markdown2's markdown-in-html extra splits the first line of a block tag carrying markdown="1" (handle_blockquotes
# writes <blockquote markdown="1">) with a regex that is quadratic in what follows the tag. When more than this many
# characters follow it on its line, the rest goes on the next line first: the split markdown2 makes itself.
MARKDOWN_IN_HTML_LINE_LIMIT = 2000

# markdown2's breaks extra looks for a hard break with '(?: *\\| {2,})\n', quadratic in a run of spaces no newline ends.
# In such a run, the spaces past this many are written '&#32;' (each still a space to a browser).
MARKDOWN_MAX_SPACE_RUN = 64
_MARKDOWN_LONG_SPACE_RUN_RE = re.compile(' {%d,}' % (MARKDOWN_MAX_SPACE_RUN + 1))

# markdown2's block tags (Markdown._block_tags_a), at the start of a line.
_MARKDOWN_BLOCK_TAG_RE = re.compile(
    r'^<(?:blockquote|body|dd|del|div|dl|dt|fieldset|form|h[1-6]|head|hr|html|iframe|ins|li|math|noscript|ol|p|pre|'
    r'script|style|table|tfoot|ul|address|article|aside|canvas|figcaption|figure|footer|header|main|nav|section|'
    r'video)\b[^<>\n]*>', re.M)
_MARKDOWN_IN_HTML_ATTR_RE = re.compile(r'\s+markdown=("1"|\'1\')')   # markdown2's _html_markdown_attr_re


def limit_quote_depth(text: str) -> str:
    """`text` with the '>' that would open a quote level past MARKDOWN_MAX_QUOTE_DEPTH written '&gt;'. A line's
    depth is the number of '>' in its leading run of spaces, tabs and '>', as handle_blockquotes reads it."""
    def limit(match):
        markers, depth = match.group(), 0
        for index, char in enumerate(markers):
            if char == '>':
                depth += 1
                if depth > MARKDOWN_MAX_QUOTE_DEPTH:
                    return markers[:index] + '&gt;' + markers[index + 1:]
        return markers
    return _MARKDOWN_QUOTE_MARKERS_RE.sub(limit, text)


def _neutralise_links(text: str) -> str:
    """`text` with '[' written '&#91;' where markdown2's link reader would be slow on it: every '[' when its scans would
    pass MARKDOWN_LINK_SCAN_LIMIT characters, else the '[' of each link (one whose ']' is followed by '(' or '[') past
    those MARKDOWN_LINK_COPY_LIMIT allows."""
    cost, opened, links = 0, [], []
    for match in re.finditer(r'[\[\]]', text):
        if match.group() == '[':
            opened.append(match.start())
        elif opened:
            start = opened.pop()
            cost += min(_MARKDOWN_LINK_TEXT_SENTINEL, match.start() - start)
            if text[match.end():match.end() + 1] in ('(', '['):
                links.append(start)
    cost += sum(min(_MARKDOWN_LINK_TEXT_SENTINEL, len(text) - start) for start in opened)
    opened = []
    for match in re.finditer(r'[()]', text):
        if match.group() == '(':
            opened.append(match.start() if text[match.start() - 1:match.start()] == ']' else None)
        elif opened:
            start = opened.pop()
            cost += 0 if start is None else match.start() - start
    cost += sum(len(text) - start for start in opened if start is not None)
    if cost > MARKDOWN_LINK_SCAN_LIMIT:
        return text.replace('[', '&#91;')
    allowed = MARKDOWN_LINK_COPY_LIMIT // len(text)
    if len(links) <= allowed:
        return text
    pieces, last = [], 0
    for start in sorted(links)[allowed:]:
        pieces += [text[last:start], '&#91;']
        last = start + 1
    return ''.join(pieces) + text[last:]


def _unended_tag_openers(line: str) -> list:
    """The positions in `line` of each '<' markdown2's HTML tokenising scans to the end of the line from (see
    MARKDOWN_TAG_SCAN_LIMIT)."""
    found = []
    next_lt = next_gt = len(line)
    for match in reversed(list(re.finditer(r'[<>]', line))):
        position = match.start()
        if match.group() == '>':
            next_gt = position
            continue
        following = line[position + 1:position + 2]
        if following == '!':
            if line.startswith('<!--', position) and line.find('-->', position + 4) == -1:
                found.append(position)
        elif following == '?':
            if line.find('?>', position + 2) == -1:
                found.append(position)
        elif (following == '/' or following.isascii() and following.isalpha()) and next_lt < next_gt:
            found.append(position)
        next_lt = position
    return found


def _neutralise_tag_scans(text: str) -> str:
    """`text` with each '<' that starts a scan to the end of its line written '&lt;', once those scans add up past
    MARKDOWN_TAG_SCAN_LIMIT.
    """
    lines = text.split('\n')
    cost, openers = 0, []
    for index, line in enumerate(lines):
        if '<' in line:
            found = _unended_tag_openers(line)
            cost += sum(len(line) - position for position in found)
            openers.append((index, found))
    if cost <= MARKDOWN_TAG_SCAN_LIMIT:
        return text
    for index, found in openers:
        line, pieces, last = lines[index], [], 0
        for position in reversed(found):   # found runs right to left
            pieces += [line[last:position], '&lt;']
            last = position + 1
        lines[index] = ''.join(pieces) + line[last:]
    return '\n'.join(lines)


def _neutralise_pipes(text: str) -> str:
    """`text` with the '|' of its costliest lines written '&#124;', once its lines add up past MARKDOWN_PIPE_SCAN_LIMIT.
    """
    lines = text.split('\n')
    costs = [line.count('|') * len(line) for line in lines]
    if sum(costs) <= MARKDOWN_PIPE_SCAN_LIMIT:
        return text
    return '\n'.join(line.replace('|', '&#124;') if cost > MARKDOWN_LINE_PIPE_LIMIT else line
                     for line, cost in zip(lines, costs))


def _split_markdown_in_html(match: re.Match, text: str) -> str:
    """The block tag `match` found in `text`, with a newline after it when it carries markdown="1" and more than
    MARKDOWN_IN_HTML_LINE_LIMIT characters follow on its line.
    """
    tag = match.group()
    line_end = text.find('\n', match.end())
    rest = (len(text) if line_end == -1 else line_end) - match.end()
    return tag + '\n' if rest > MARKDOWN_IN_HTML_LINE_LIMIT and _MARKDOWN_IN_HTML_ATTR_RE.search(tag) else tag


def _neutralise_space_runs(text: str) -> str:
    """`text` with the spaces of a run past MARKDOWN_MAX_SPACE_RUN written '&#32;'."""
    def shorten(match):
        run = match.group()
        if text[match.end():match.end() + 1] in ('\n', '\\', ''):
            return run   # a hard break ends it, and markdown2 reads it in one step
        return run[:MARKDOWN_MAX_SPACE_RUN] + '&#32;' * (len(run) - MARKDOWN_MAX_SPACE_RUN)
    return _MARKDOWN_LONG_SPACE_RUN_RE.sub(shorten, text)


def neutralise_quadratic_markdown(text: str) -> str:
    """`text`, about to be given to markdown2, with each construct markdown2 reads in super-linear time written as
    character references when the text holds enough of it to be slow (see MARKDOWN_RENDER_CAP in app/utils.py), and a
    long line after a markdown="1" block tag moved to the next line. The identity on ordinary markdown."""
    if '[' in text:
        text = _neutralise_links(text)
    text = _MARKDOWN_LONG_BACKTICK_RUN_RE.sub(lambda match: '&#96;' * len(match.group()), text)
    if '<' in text:
        text = _neutralise_tag_scans(text)
        text = _MARKDOWN_BLOCK_TAG_RE.sub(lambda match: _split_markdown_in_html(match, text), text)
    if '|' in text:
        text = _neutralise_pipes(text)
    return _neutralise_space_runs(text)
