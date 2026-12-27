r"""Icon-only links and buttons have a name, and icon glyphs are not read out (WCAG 4.1.2, 1.1.1).

The classic interface's icons are a font: each `.fe-*::before` puts one private-use character on the page. Browsers
expose that character as text, so without a name of its own an icon-only link is named with an unpronounceable symbol.
The rules:

  * every glyph's `content` has an empty alternative text, `content: "\\e91e" / ""`, after the plain declaration,
    which a browser without the syntax keeps;
  * every link or button whose content is only icons has a name, from `aria-label`, `aria-labelledby`, visually hidden
    text or an image's `alt` (or is hidden as a duplicate);
  * links inside the teasers' `aria-hidden` thumbnails are out of the tab order, and a thumbnail that holds the
    teaser's only link to the article is not hidden.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / 'app' / 'templates'
STYLES = [ROOT / 'app' / 'static' / 'scss' / '_typography.scss', ROOT / 'app' / 'static' / 'styles.css']
TEASERS = [TEMPLATES / 'post' / 'post_teaser' / '_macros.html',
           TEMPLATES / 'themes' / 'dillo' / 'post' / 'post_teaser' / '_macros.html']

CONTROL = re.compile(r'<(a|button)\b((?:[^>"\']|"[^"]*"|\'[^\']*\')*)>(.*?)</\1>', re.S)
GLYPH = re.compile(r'content: "(\\[ef][0-9a-f]{3})";', re.I)


def _visible_text(inner):
    text = re.sub(r'\{#.*?#\}|\{%.*?%\}', '', inner, flags=re.S)
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'&nbsp;|&#\w+;', '', text).strip()


def unnamed_icon_controls(source):
    """The links and buttons in `source` whose content is icons alone, with no name of their own."""
    found = []
    for match in CONTROL.finditer(source):
        _tag, attrs, inner = match.groups()
        if re.search(r'aria-label(ledby)?=|aria-hidden="true"', attrs):
            continue
        if 'visually-hidden' in inner or 'aria-label' in inner or re.search(r'<img[^>]*alt="[^"]+', inner):
            continue
        if _visible_text(inner) or not re.search(r'class="[^"]*\bfe\b|<svg|<i\b|<span', inner):
            continue
        found.append(' '.join(match.group(0).split())[:120])
    return found


def test_the_check_finds_what_it_should():
    assert unnamed_icon_controls('<a href="#"><span class="fe fe-rss"></span></a>')
    assert unnamed_icon_controls('<button title="Delete"><span class="fe fe-delete"></span></button>'), \
        'a title alone is a tooltip, not a dependable name'
    assert not unnamed_icon_controls('<a aria-label="RSS feed" href="#"><span class="fe fe-rss"></span></a>')
    assert not unnamed_icon_controls('<a href="#"><span class="fe fe-rss"></span> RSS</a>')
    assert not unnamed_icon_controls('<a href="#"><span class="fe fe-rss"></span>{{ _("RSS") }}</a>')
    assert not unnamed_icon_controls('<a href="#"><span class="visually-hidden">RSS</span><span class="fe"></span></a>')
    assert not unnamed_icon_controls('<a href="#" tabindex="-1" aria-hidden="true"><span class="fe"></span></a>')


@pytest.mark.parametrize('template', sorted(TEMPLATES.rglob('*.html')), ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_no_icon_only_control_is_unnamed(template):
    assert unnamed_icon_controls(template.read_text(errors='replace')) == []


@pytest.mark.parametrize('stylesheet', STYLES, ids=lambda p: p.name)
def test_every_glyph_has_an_empty_alternative_after_its_fallback(stylesheet):
    lines = stylesheet.read_text().splitlines()
    glyphs = 0
    for number, line in enumerate(lines):
        plain = GLYPH.search(line)
        if plain:
            glyphs += 1
            assert lines[number + 1].strip() == f'content: "{plain.group(1)}" / "";', (stylesheet.name, number + 1)
    assert glyphs > 90


def _hidden_blocks(source):
    for match in re.finditer(r'<div [^>]*aria-hidden="true"[^>]*>', source):
        depth, end = 1, match.end()
        while depth:
            tag = re.compile(r'<(/?)div\b').search(source, end)
            depth += -1 if tag.group(1) else 1
            end = tag.end()
        yield source[match.start():end]


@pytest.mark.parametrize('teaser', TEASERS, ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_links_in_hidden_thumbnails_are_out_of_the_tab_order(teaser):
    source = teaser.read_text()
    blocks = list(_hidden_blocks(source))
    assert len(blocks) >= 4
    for block in blocks:
        for opening in re.findall(r'<(?:a|button)\b[^>]*>', block):
            assert 'tabindex="-1"' in opening, opening
        assert 'href="{{ post.url }}"' not in block, 'the link to the article must not be hidden'


@pytest.mark.parametrize('teaser', TEASERS, ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_the_article_link_in_the_thumbnail_is_reachable_and_named(teaser):
    links = re.findall(r'<a href="\{\{ post\.url \}\}"[^>]*class="post_link"[^>]*>', teaser.read_text())
    assert len(links) == 3
    for link in links:
        assert 'tabindex' not in link and 'aria-label=' in link


def test_the_people_page_avatar_link_is_a_hidden_duplicate_of_the_name():
    source = (TEMPLATES / 'instance' / 'people.html').read_text()
    assert '<a href="/u/{{ person.link() }}" class="text-decoration-none" tabindex="-1" aria-hidden="true">' in source


@pytest.mark.parametrize('template', sorted(TEMPLATES.rglob('*.html')), ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_a_hidden_link_is_not_focusable(template):
    """A link marked aria-hidden, or straight inside an element that is, still takes focus unless taken out of the tab
    order: a keyboard user would land on something a screen reader says nothing about.
    """
    source = re.sub(r'<!--.*?-->', '', template.read_text(errors='replace'), flags=re.S)
    for opening in re.findall(r'<a\b[^>]*aria-hidden="true"[^>]*>', source):
        assert 'tabindex="-1"' in opening, opening
    for wrapper in re.finditer(r'aria-hidden="true"[^>]*>[^<]*(<a\b[^>]*>)', source):
        assert 'tabindex="-1"' in wrapper.group(1), wrapper.group(1)
