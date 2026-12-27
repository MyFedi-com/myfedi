"""The plain-form token editor's conversions: a token set as form values, and posted form values as a token set.

The form is plain HTML, so it works without scripts: a colour input per role and scheme, behind "Set colours" (a set
that sets colours sets them all), a select per font, a number per numeric token, a checkbox for motion, and the banner
image with its alt text and focus. A blank field leaves its token unset, so the layers beneath decide it. The set made
here goes through `app.tokens.sets`, which validates it as it would any other: nothing in this module is trusted to have
done so.
"""
from __future__ import annotations

import re
from dataclasses import replace

from flask_babel import lazy_gettext as _l

from app.tokens.schema import DIMENSIONS, FAMILIES, FLAGS, FONTS, NUMBERS, ROLES, SCHEMES
from app.tokens.validate import ParsedTokens, parse

_HEX = re.compile(r'#[0-9a-fA-F]{6}')

ROLE_LABELS = {
    'surface': _l('Page background'), 'surface-raised': _l('Card background'), 'text': _l('Text'),
    'text-muted': _l('Quieter text'), 'accent': _l('Accent'), 'accent-text': _l('Text on the accent'),
    'link': _l('Links'), 'border': _l('Card edges'), 'control-border': _l('Form control edges'),
    'focus': _l('Focus ring'), 'danger': _l('Warnings'), 'success': _l('Confirmations'),
    **{f'flair-{n}': _l('Flair %(number)d', number=n) for n in range(1, 9)},
}
SCHEME_LABELS = {'light': _l('Light'), 'dark': _l('Dark')}
FONT_LABELS = {'inter': 'Inter', 'source-serif': 'Source Serif', 'fraunces': 'Fraunces',
               'system-sans': _l('The device\'s sans-serif'), 'system-serif': _l('The device\'s serif')}
FIELD_LABELS = {
    ('type', 'body'): _l('Body text font'), ('type', 'heading'): _l('Heading font'),
    ('type', 'scale'): _l('Text size'), ('type', 'line-height'): _l('Line height'),
    ('density',): _l('Spacing'), ('shape', 'radius'): _l('Corner rounding (px)'),
    ('shape', 'border'): _l('Edge thickness (px)'), ('motion', 'reduce'): _l('Turn decorative motion off'),
}


def name(path: tuple) -> str:
    """The form field's name for a token path: `type-scale`, `density`."""
    return '-'.join(path)


def colour_name(role: str, scheme: str) -> str:
    """The form field's name for a role's colour in a scheme."""
    return f'color-{role}-{scheme}'


def _hex(rgb: tuple) -> str:
    """A colour as #rrggbb, the only form a colour input takes."""
    return '#' + ''.join(f'{part:02x}' for part in rgb)


def overlaid(beneath: ParsedTokens, above: ParsedTokens | None) -> ParsedTokens:
    """`above`'s tokens over `beneath`'s, as the cascade would show them."""
    if above is None:
        return beneath
    return replace(beneath, colors={**beneath.colors, **above.colors}, families={**beneath.families, **above.families},
                   numbers={**beneath.numbers, **above.numbers},
                   dimensions={**beneath.dimensions, **above.dimensions}, flags={**beneath.flags, **above.flags})


def form_values(data, beneath: ParsedTokens, assets: dict | None = None) -> dict:
    """The form's values for set `data` (a draft or a published set, possibly no longer valid): what it sets shown as
    set, and the rest blank, with `beneath` (the layers under it) filling the colour inputs, which cannot be blank.
    `colours` says whether the set sets colours."""
    own, _failures = parse(data, contrast=False, assets=assets) if data is not None else (None, [])
    own = own or ParsedTokens()
    shown = overlaid(beneath, own)
    values = {'colours': bool(own.colors)}
    for role in ROLES:
        for scheme in SCHEMES:
            rgb = shown.colors.get(role, {}).get(scheme)
            values[colour_name(role, scheme)] = _hex(rgb) if rgb else '#000000'
    for path in FAMILIES:
        values[name(path)] = own.families.get(path, '')
    for path in NUMBERS:
        values[name(path)] = f'{own.numbers[path]:g}' if path in own.numbers else ''
    for path in DIMENSIONS:
        values[name(path)] = f'{own.dimensions[path]:g}' if path in own.dimensions else ''
    for path in FLAGS:
        values[name(path)] = bool(own.flags.get(path))
    banner = own.banner or {}
    values.update({'banner-asset': str(banner.get('asset', '')), 'banner-alt': banner.get('alt', ''),
                   'banner-decorative': bool(banner.get('decorative')),
                   'banner-focus-x': str(banner.get('focus', [50, 50])[0]),
                   'banner-focus-y': str(banner.get('focus', [50, 50])[1])})
    return values


def _colour_token(value: str) -> dict:
    """#rrggbb as a design token. Check the string before calling."""
    parts = [int(value[index:index + 2], 16) for index in (1, 3, 5)]
    return {'$type': 'color', '$value': {'colorSpace': 'srgb', 'components': [round(p / 255, 6) for p in parts],
                                         'hex': value.lower()}}


def _put(data: dict, path: tuple, node: dict) -> None:
    """Set `node` at `path` in the set, making the groups on the way."""
    for key in path[:-1]:
        data = data.setdefault(key, {})
    data[path[-1]] = node


def _number(raw: str):
    """A field's number, an int when whole, or None when it is no number."""
    try:
        number = float(raw)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def data_from(form) -> tuple[dict, list[str]]:
    """Posted form values as a token set, and what could not be read (a colour that is no #rrggbb, a number that is no
    number); bounds, font names and whose image a banner is are left to validation, which names them."""
    data, failures = {}, []
    if form.get('colours'):
        for role in ROLES:
            for scheme in SCHEMES:
                value = (form.get(colour_name(role, scheme)) or '').strip()
                if not _HEX.fullmatch(value):
                    failures.append(f'color.{role}.{scheme}: not a colour')
                    continue
                data.setdefault('color', {}).setdefault(role, {})[scheme] = _colour_token(value)
    for path in FAMILIES:
        value = form.get(name(path)) or ''
        if value:
            _put(data, path, {'$type': 'fontFamily', '$value': value})
    for path, kind in [*((path, 'number') for path in NUMBERS), *((path, 'dimension') for path in DIMENSIONS)]:
        raw = (form.get(name(path)) or '').strip()
        if not raw:
            continue
        number = _number(raw)
        if number is None:
            failures.append(f'{".".join(path)}: not a number')
            continue
        _put(data, path, {'$type': kind, '$value': {'value': number, 'unit': 'px'} if kind == 'dimension' else number})
    for path in FLAGS:
        if form.get(name(path)):
            _put(data, path, {'$type': 'number', '$value': 1})
    asset = (form.get('banner-asset') or '').strip()
    if asset:
        focus = [(form.get(f'banner-focus-{axis}') or '50').strip() for axis in ('x', 'y')]
        if not asset.isascii() or not asset.isdigit() or len(asset) > 10 or \
                not all(part.isascii() and part.isdigit() and len(part) <= 3 for part in focus):
            failures.append('imagery.banner: not a number')
        else:
            data['imagery'] = {'banner': {'$type': 'image', '$value': {
                'asset': int(asset), 'alt': (form.get('banner-alt') or '').strip(),
                'decorative': bool(form.get('banner-decorative')), 'focus': [int(part) for part in focus]}}}
    return data, failures


def font_choices() -> list[tuple[str, str]]:
    """The shipped fonts as (name, label) for the form's selects."""
    return [(key, str(FONT_LABELS.get(key, key))) for key in FONTS]
