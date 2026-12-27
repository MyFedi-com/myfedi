"""A validated token set as CSS.

Everything written out is made here from numbers and names app.tokens.validate checked: a hex built from 8-bit integers,
numbers formatted by this module, font stacks from schema.FONTS, and uploaded fonts under names and URLs of our own. No
string from the set's author reaches the stylesheet, so no value can close a rule, open a url() of its own or end a
<style>.
"""
from __future__ import annotations

import re

from app.tokens.schema import FONTS, ROLES
from app.tokens.validate import ParsedTokens

LAYERS = ('default', 'domain', 'context', 'user')


def _hex(rgb: tuple) -> str:
    """A colour of 8-bit numbers as #rrggbb."""
    return '#' + ''.join(f'{int(c):02x}' for c in rgb)


def _num(value: float) -> str:
    """A number as CSS: at most four decimals, no trailing zeros."""
    text = f'{float(value):.4f}'.rstrip('0').rstrip('.')
    return text or '0'


def _scheme(tokens: ParsedTokens, scheme: str) -> list[str]:
    """The colour declarations of one scheme, for the roles the set gives."""
    return [f'--m-color-{role}: {_hex(tokens.colors[role][scheme])};' for role in ROLES if role in tokens.colors]


_URL = re.compile(r'/tokens/(preview/[A-Za-z0-9_.-]+/)?assets/[0-9]+\.woff2\?v=[0-9a-f]+')


def _family(name: str, urls: dict) -> str | None:
    """A family's stack: a shipped font's, or an uploaded one's under its own name, with a fallback."""
    if name in FONTS:
        return FONTS[name]
    asset = int(name[6:])
    return f"'pf-font-{asset}', system-ui, sans-serif" if asset in urls else None


def font_faces(tokens: ParsedTokens, urls: dict) -> list[str]:
    """@font-face for each uploaded font the set names. The URL is the site's own, made by url_for from an id and a
    digest, and checked against its shape before it is written: nothing of the author's reaches url()."""
    out = []
    for asset in sorted({int(name[6:]) for name in tokens.families.values() if name not in FONTS}):
        url = urls.get(asset)
        if url and _URL.fullmatch(url):
            out.append(f"@font-face {{ font-family: 'pf-font-{asset}'; src: url('{url}') format('woff2'); "
                       "font-display: swap; }")
    return out


def declarations(tokens: ParsedTokens, urls: dict | None = None) -> list[str]:
    """The declarations that do not depend on the colour scheme."""
    lines = []
    for path, name in sorted(tokens.families.items()):
        stack = _family(name, urls or {})
        if stack is not None:
            lines.append(f'--m-font-{path[-1]}: {stack};')
    names = {('type', 'scale'): 'type-scale', ('type', 'line-height'): 'line-height', ('density',): 'density'}
    for path, value in sorted(tokens.numbers.items()):
        lines.append(f'--m-{names[path]}: {_num(value)};')
    for path, value in sorted(tokens.dimensions.items()):
        lines.append(f'--m-{path[-1]}: {_num(value)}px;')
    for path, value in sorted(tokens.flags.items()):
        lines.append(f'--m-motion: {0 if value else 1};')
    return lines


def compile_css(tokens: ParsedTokens, layer: str, urls: dict | None = None) -> str:
    """`tokens` as a stylesheet in cascade layer `tokens.<layer>`. Light colours on :root; dark ones when the browser
    prefers dark and the page has not been set to light, and whenever it has been set to dark (`data-scheme`). `urls`
    are the owner's uploaded fonts' addresses (id to URL)."""
    if layer not in LAYERS:
        raise ValueError(layer)
    light = declarations(tokens, urls) + _scheme(tokens, 'light')
    dark = _scheme(tokens, 'dark')
    out = [*font_faces(tokens, urls or {}), f'@layer tokens.{layer} {{', '  :root {',
           *(f'    {line}' for line in light), '  }']
    if dark:
        out += ['  @media (prefers-color-scheme: dark) {', '    :root:not([data-scheme="light"]) {',
                *(f'      {line}' for line in dark), '    }', '  }',
                '  :root[data-scheme="dark"] {', *(f'    {line}' for line in dark), '  }']
    out.append('}')
    return '\n'.join(out) + '\n'
