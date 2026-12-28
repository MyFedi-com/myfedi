"""Validating a token set: types and bounds for every token, then WCAG contrast for every pair.

`parse(data)` returns the set in a normalised form, or none, and a list of named failures. Of the input only numbers
this module checked, names it looked up and a banner's alt text survive; the compiler (app.tokens.compile) uses no
string an author wrote.

Contrast is the WCAG 2.x relative-luminance ratio, computed by coloraide (`wcag21`) on the colour as it is served: each
component rounded to 8 bits, as the compiled stylesheet's hex has it. A pair passes when its unrounded ratio is at least
the threshold; failures report the ratio rounded down to two decimals, so a reported 4.49 never passed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from coloraide import Color

from app.tokens.schema import DIMENSIONS, FAMILIES, FLAGS, FONTS, NUMBERS, PAIRS, ROLES, SCHEMES

MAX_BYTES = 64 * 1024   # a real set is a few kilobytes


@dataclass
class ParsedTokens:
    """A validated set: colours as 8-bit (r, g, b) per role and scheme, the rest by path."""
    colors: dict = field(default_factory=dict)      # role -> {scheme: (r, g, b)}
    families: dict = field(default_factory=dict)    # path -> FONTS name
    numbers: dict = field(default_factory=dict)     # path -> float
    dimensions: dict = field(default_factory=dict)  # path -> float (px)
    flags: dict = field(default_factory=dict)       # path -> bool
    banner: dict | None = None                      # {'asset', 'alt', 'decorative', 'focus'}


def _number(value) -> float | None:
    """`value` as a finite number, or None: JSON true and false are not numbers here, and neither are NaN, infinity or an
    integer too large for a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _token(node, path: str, kind: str, failures: list):
    """The `$value` of the token at `path` if it is `{"$type": kind, "$value": ...}` with nothing else, else None."""
    if not isinstance(node, dict) or set(node) - {'$type', '$value', '$description'} or '$value' not in node:
        failures.append(f'{path}: not a token')
        return None
    if node.get('$type') != kind:
        failures.append(f'{path}: $type must be {kind}')
        return None
    return node['$value']


def _colour(node, path: str, failures: list):
    """A colour token as 8-bit (r, g, b), or None with its failure named."""
    value = _token(node, path, 'color', failures)
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {'colorSpace', 'components', 'alpha', 'hex'}:
        failures.append(f'{path}: not a colour')
        return None
    if value.get('colorSpace') != 'srgb':
        failures.append(f'{path}: colorSpace must be srgb')
        return None
    if 'alpha' in value and _number(value['alpha']) != 1:
        failures.append(f'{path}: alpha must be 1')
        return None
    components = value.get('components')
    if not isinstance(components, list) or len(components) != 3:
        failures.append(f'{path}: components must be three numbers')
        return None
    numbers = [_number(c) for c in components]
    if any(n is None or not 0 <= n <= 1 for n in numbers):
        failures.append(f'{path}: each component must be between 0 and 1')
        return None
    return tuple(round(n * 255) for n in numbers)


def _group(data, path: tuple, failures: list):
    """The object at `path` in `data`, or None if absent; a failure if it is there and not an object."""
    node = data
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    if node is not None and not isinstance(node, dict):
        failures.append(f'{".".join(path)}: must be a group')
        return None
    return node


def _unknown(data: dict, failures: list) -> None:
    """Names every group and token the format does not have."""
    allowed = {'color': set(ROLES), 'type': {'body', 'heading', 'scale', 'line-height'},
               'shape': {'radius', 'border'}, 'density': None, 'motion': {'reduce'}, 'imagery': {'banner'},
               '$schema': None,
               '$description': None}
    for key in data:
        if key not in allowed:
            failures.append(f'{key}: unknown group')
        elif allowed[key] is not None and isinstance(data[key], dict):
            failures.extend(f'{key}.{name}: unknown token' for name in data[key] if name not in allowed[key])


ALT_MAX = 500


def _asset_id(value) -> int | None:
    """The upload id in `asset:<id>`, or None for anything else."""
    if isinstance(value, str) and value.startswith('asset:') and value[6:].isascii() and value[6:].isdigit() and \
            len(value) < 20:
        return int(value[6:])
    return None


def _banner(node, assets: dict, failures: list) -> dict | None:
    """imagery.banner: one of the owner's uploaded images, its alt text (required unless decorative) and focus."""
    value = _token(node, 'imagery.banner', 'image', failures)
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {'asset', 'alt', 'decorative', 'focus'}:
        failures.append('imagery.banner: not an image')
        return None
    asset, alt = value.get('asset'), value.get('alt', '')
    decorative, focus = value.get('decorative', False), value.get('focus', [50, 50])
    if not isinstance(asset, int) or isinstance(asset, bool) or assets.get(asset) != 'image':
        failures.append('imagery.banner: must be one of the images uploaded for this theme')
        return None
    if not isinstance(decorative, bool):
        failures.append('imagery.banner: decorative must be true or false')
        return None
    if not isinstance(alt, str) or len(alt) > ALT_MAX or (not alt.strip() and not decorative):
        failures.append(f'imagery.banner: describe the banner in at most {ALT_MAX} characters, or mark it decorative')
        return None
    if not isinstance(focus, list) or len(focus) != 2 or \
            any(not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 100 for n in focus):
        failures.append('imagery.banner: focus must be two whole numbers from 0 to 100')
        return None
    return {'asset': asset, 'alt': alt.strip(), 'decorative': decorative, 'focus': list(focus)}


def parse(data, contrast: bool = True, assets: dict | None = None) -> tuple[ParsedTokens | None, list[str]]:
    """`data` (parsed JSON) as a ParsedTokens, with every failure named; None when anything failed. A draft is parsed
    with `contrast` False: types and bounds only (saving a draft does not need contrast). `assets` is the owner's
    uploads (id to 'font' or 'image'), which a set may name; without it, none may be named."""
    assets = assets or {}
    failures: list[str] = []
    if not isinstance(data, dict):
        return None, ['the set must be a JSON object']
    _unknown(data, failures)
    tokens = ParsedTokens()

    colours = _group(data, ('color',), failures)
    if colours is not None:
        for role in ROLES:
            node = colours.get(role)
            if not isinstance(node, dict) or set(node) != set(SCHEMES):
                failures.append(f'color.{role}: must have light and dark')
                continue
            parsed = {scheme: _colour(node[scheme], f'color.{role}.{scheme}', failures) for scheme in SCHEMES}
            if None not in parsed.values():
                tokens.colors[role] = parsed

    for path in FAMILIES:
        node = _group(data, path[:-1], failures)
        if node is not None and path[-1] in node:
            value = _token(node[path[-1]], '.'.join(path), 'fontFamily', failures)
            if value is not None:
                if isinstance(value, str) and value in FONTS:
                    tokens.families[path] = value
                elif assets.get(_asset_id(value)) == 'font':
                    tokens.families[path] = value
                else:
                    failures.append(f'{".".join(path)}: must be one of {", ".join(sorted(FONTS))}, or a font '
                                    'uploaded for this theme')

    for path, (low, high) in NUMBERS.items():
        node = _group(data, path[:-1], failures) if len(path) > 1 else data
        if node is not None and path[-1] in node:
            value = _token(node[path[-1]], '.'.join(path), 'number', failures)
            if value is not None:
                number = _number(value)
                if number is None or not low <= number <= high:
                    failures.append(f'{".".join(path)}: must be a number from {low} to {high}')
                else:
                    tokens.numbers[path] = number

    for path, (low, high) in DIMENSIONS.items():
        node = _group(data, path[:-1], failures)
        if node is not None and path[-1] in node:
            value = _token(node[path[-1]], '.'.join(path), 'dimension', failures)
            if value is not None:
                number = _number(value.get('value')) if isinstance(value, dict) else None
                if not isinstance(value, dict) or set(value) != {'value', 'unit'} or value.get('unit') != 'px' \
                        or number is None or not low <= number <= high:
                    failures.append(f'{".".join(path)}: must be from {low}px to {high}px')
                else:
                    tokens.dimensions[path] = number

    for path in FLAGS:
        node = _group(data, path[:-1], failures)
        if node is not None and path[-1] in node:
            value = _token(node[path[-1]], '.'.join(path), 'number', failures)
            if value is not None:
                number = _number(value)
                if number not in (0, 1):
                    failures.append(f'{".".join(path)}: must be 0 or 1')
                else:
                    tokens.flags[path] = number == 1

    imagery = _group(data, ('imagery',), failures)
    if imagery is not None and 'banner' in imagery:
        tokens.banner = _banner(imagery['banner'], assets, failures)

    if contrast and not failures and tokens.colors:
        failures.extend(contrast_failures(tokens.colors))
    return (None, failures) if failures else (tokens, [])


def ratio(foreground: tuple, background: tuple) -> float:
    """The WCAG 2.x contrast ratio of two 8-bit sRGB colours."""
    return Color('srgb', [c / 255 for c in foreground]).contrast(Color('srgb', [c / 255 for c in background]),
                                                                 method='wcag21')


def contrast_failures(colors: dict) -> list[str]:
    """Every pair of PAIRS, in both schemes, whose ratio is under its threshold."""
    failures = []
    for scheme in SCHEMES:
        for foreground, background, minimum in PAIRS:
            found = ratio(colors[foreground][scheme], colors[background][scheme])
            if found < minimum:
                shown = math.floor(found * 100) / 100
                failures.append(f'{scheme}: {foreground} on {background} is {shown:.2f}:1, needs {minimum:g}:1')
    return failures
