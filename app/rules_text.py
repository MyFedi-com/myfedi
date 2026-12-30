"""Finds a community's rules in its description.

No server publishes a community's rules apart from its description. Mbin appends them to it under a `### Rules` heading,
and moderators elsewhere write such a heading by hand, so the heading is what this looks for. Pure text work: it reads
the HTML `allowlist_html` or `markdown_to_html` made, and nothing else.
"""
import re
import unicodedata

from bs4 import BeautifulSoup, NavigableString

# "Rules" in each language of app/translations, by its directory: a description's language is not the reader's, so all
# of them are looked for at once.
RULE_WORDS = {
    'en': ('rules', 'rule'),
    'ar': ('قواعد', 'القواعد', 'قوانين', 'القوانين'),
    'bn': ('নিয়ম', 'নিয়মাবলী'),
    'ca': ('normes', 'regles'),
    'ceb': ('mga lagda',),
    'de': ('regeln', 'regelwerk'),
    'es': ('reglas', 'normas', 'reglamento'),
    'eu': ('arauak',),
    'fa': ('قواعد', 'قوانین'),
    'fi': ('säännöt',),
    'fil': ('panuntunan', 'mga patakaran'),
    'fr': ('règles', 'règlement'),
    'hi': ('नियम',),
    'id': ('aturan', 'peraturan'),
    'it': ('regole', 'regolamento'),
    'ja': ('ルール', '規則'),
    'lt': ('taisyklės',),
    'nl': ('regels',),
    'pl': ('zasady', 'regulamin'),
    'pt': ('regras',),
    'uk': ('правила',),
    'vi': ('quy tắc', 'nội quy'),
    'zh': ('规则', '規則', '版规', '版規'),
}
_UNSPACED = ('ja', 'zh')   # written without spaces between words, so a word has no edges to look for


def _folded(text: str) -> str:
    """`text` as it is compared: one form of each letter, no case, single spaces."""
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


_RULES_RE = re.compile('|'.join(
    [rf'(?<!\w){re.escape(_folded(word))}(?!\w)'
     for language, words in RULE_WORDS.items() if language not in _UNSPACED for word in words]
    + [re.escape(_folded(word)) for language in _UNSPACED for word in RULE_WORDS[language]]))
_HEADINGS = {f'h{level}': level for level in range(1, 7)}
_BOLD_LEVEL = 7   # below every heading
_AROUND_BOLD = ' \t\r\n:：.'


def _is_bold_line(paragraph) -> bool:
    """Whether all the text of `paragraph` is bold, a colon after it aside. One walk down the tree: asking each string
    for its parents would take quadratic time on deep nesting."""
    bold = False
    pending = [(child, False) for child in paragraph.children]
    while pending:
        node, inside = pending.pop()
        if isinstance(node, NavigableString):
            if inside:
                bold = bold or bool(node.strip())
            elif node.strip(_AROUND_BOLD):
                return False
        else:
            inside = inside or node.name in ('strong', 'b')
            pending.extend((child, inside) for child in node.children)
    return bold


def _level(block) -> int | None:
    """The heading level of a top-level block, or None for one that is no heading."""
    if block.name in _HEADINGS:
        return _HEADINGS[block.name]
    return _BOLD_LEVEL if block.name == 'p' and _is_bold_line(block) else None


def _blocks(html: str) -> list:
    """The top-level nodes of `html`, looking into a wrapper that holds everything."""
    nodes = BeautifulSoup(html, 'html.parser')
    while True:
        blocks = list(nodes.children)
        written = [block for block in blocks if block.name is not None or block.strip()]
        if len(written) != 1 or written[0].name != 'div':
            return blocks
        nodes = written[0]


def _has_content(blocks) -> bool:
    """Whether `blocks` say or show anything."""
    return any(block.strip() if block.name is None
               else block.get_text(strip=True) or block.name == 'img' or block.find('img') for block in blocks)


def _sections(blocks: list) -> list[tuple[int, int]]:
    """Where the rules are in `blocks`: each (index of its heading, index after its last block), in order. A section
    ends at the next heading of its own level or a higher one; a heading with nothing under it has none."""
    levels = [_level(block) for block in blocks]
    sections = []
    index = 0
    while index < len(blocks):
        level = levels[index]
        if level is None or not _RULES_RE.search(_folded(blocks[index].get_text())):
            index += 1
            continue
        end = index + 1
        while end < len(blocks) and (levels[end] is None or levels[end] > level):
            end += 1
        if _has_content(blocks[index + 1:end]):
            sections.append((index, end))
        index = end
    return sections


def rules_section(html: str | None) -> str | None:
    """The rules written in the cleaned description `html`, or None when no heading names any. One section comes
    without its heading, as the page showing it has its own; several keep theirs."""
    if not html:
        return None
    blocks = _blocks(html)
    sections = _sections(blocks)
    if not sections:
        return None
    skipped = 1 if len(sections) == 1 else 0
    return ''.join(_html(block) for start, end in sections for block in blocks[start + skipped:end]).strip()


def without_rules(html: str | None) -> str:
    """The cleaned description `html` without what `rules_section` finds in it, for a page that shows the two apart.
    Unchanged when it finds nothing."""
    if not html:
        return ''
    blocks = _blocks(html)
    sections = _sections(blocks)
    if not sections:
        return html
    dropped = {index for start, end in sections for index in range(start, end)}
    return ''.join(_html(block) for index, block in enumerate(blocks) if index not in dropped).strip()


def _html(block) -> str:
    """A parsed node as HTML again. A bare string's own str() is unescaped text, which would turn `&lt;b&gt;` into a
    tag."""
    return block.output_ready() if isinstance(block, NavigableString) else str(block)
