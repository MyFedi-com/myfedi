"""The token set format (modern UI spec §5.1, plan P0 task 6): a subset of the W3C Design Tokens Community Group format,
version 2025.10, so a set exports to and imports from design tools.

A set is a JSON object of groups. Every token is `{"$type": ..., "$value": ...}` at a path this module names; any
other key, path or type is refused. The groups:

- `color.<role>.light` and `color.<role>.dark`: DTCG colours in sRGB, `{"colorSpace": "srgb", "components": [r, g, b]}`
  with each component in 0..1 (`alpha`, if present, must be 1; `hex` is ignored, the components decide). A set that
  sets any colour sets every role in both schemes, so its contrast is checked whole (§5.2).
- `type.body`, `type.heading`: `fontFamily`, one of FONTS' names or `asset:<id>`, a font uploaded for the set's owner
  (never a family string: the CSS is ours).
- `type.scale` (0.875 to 1.25) and `type.line-height` (1.3 to 1.8): `number`.
- `shape.radius` (0 to 24 px) and `shape.border` (0 to 2 px): `dimension`, `{"value": n, "unit": "px"}`.
- `density`: `number`, 0.85 to 1.15.
- `motion.reduce`: `number`, 0 or 1. An author can only turn decorative motion off, never on against the viewer.
- `imagery.banner`: `image`, one of the owner's uploaded images, with its alt text or marked decorative.
"""
from __future__ import annotations
import json
import os

SCHEMA_VERSION = 1

# Colour roles. `border` is decorative (a card's hairline: WCAG 1.4.11 does not ask for contrast); `control-border` is
# the boundary that identifies a form control, and is checked.
ROLES = ('surface', 'surface-raised', 'text', 'text-muted', 'accent', 'accent-text', 'link', 'border',
         'control-border', 'focus', 'danger', 'success', *(f'flair-{n}' for n in range(1, 9)))
SCHEMES = ('light', 'dark')

# (foreground, background, minimum ratio): WCAG 2.2 AA, 4.5:1 for text and 3:1 for UI components and focus
PAIRS = (
    *((fg, bg, 4.5) for fg in ('text', 'text-muted', 'link', 'danger', 'success') for bg in ('surface', 'surface-raised')),
    ('accent-text', 'accent', 4.5),
    *((fg, bg, 3.0) for fg in ('control-border', 'focus', 'accent') for bg in ('surface', 'surface-raised')),
    *(('text', f'flair-{n}', 4.5) for n in range(1, 9)),
)

# The fonts a set may name, and the stacks they compile to. The modern UI's own three are served from this site.
FONTS = {
    'inter': "'Inter', system-ui, sans-serif",
    'source-serif': "'Source Serif 4', Georgia, serif",
    'fraunces': "'Fraunces', Georgia, serif",
    'system-sans': 'system-ui, sans-serif',
    'system-serif': "Georgia, 'Times New Roman', serif",
}

# path -> (DTCG $type, bounds or allowed values)
NUMBERS = {
    ('type', 'scale'): (0.875, 1.25),
    ('type', 'line-height'): (1.3, 1.8),
    ('density',): (0.85, 1.15),
}
DIMENSIONS = {
    ('shape', 'radius'): (0, 24),
    ('shape', 'border'): (0, 2),
}
FAMILIES = (('type', 'body'), ('type', 'heading'))
FLAGS = (('motion', 'reduce'),)


def _defaults() -> dict:
    with open(os.path.join(os.path.dirname(__file__), 'default.tokens.json'), encoding='utf-8') as handle:
        data = json.load(handle)
    data.pop('$description', None)
    return data


def json_schema() -> dict:
    """The format as JSON Schema (draft 2020-12), published at /tokens/schema/v1.json for the customizer and for
    design tools. The server's own validator (app.tokens.validate) is the authority; this describes the same rules."""
    srgb = {'type': 'object', 'additionalProperties': False, 'required': ['colorSpace', 'components'],
            'properties': {'colorSpace': {'const': 'srgb'},
                           'components': {'type': 'array', 'minItems': 3, 'maxItems': 3,
                                          'items': {'type': 'number', 'minimum': 0, 'maximum': 1}},
                           'alpha': {'const': 1}, 'hex': {'type': 'string'}}}
    colour = {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
              'properties': {'$type': {'const': 'color'}, '$value': srgb}}
    role = {'type': 'object', 'additionalProperties': False, 'required': list(SCHEMES),
            'properties': {scheme: colour for scheme in SCHEMES}}

    def number(low, high):
        return {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
                'properties': {'$type': {'const': 'number'}, '$value': {'type': 'number', 'minimum': low,
                                                                       'maximum': high}}}

    def dimension(low, high):
        return {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
                'properties': {'$type': {'const': 'dimension'},
                               '$value': {'type': 'object', 'additionalProperties': False,
                                          'required': ['value', 'unit'],
                                          'properties': {'value': {'type': 'number', 'minimum': low, 'maximum': high},
                                                         'unit': {'const': 'px'}}}}}
    # a shipped font, or one uploaded for the set's owner (P8: `asset:<id>`, checked against their uploads)
    family = {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
              'properties': {'$type': {'const': 'fontFamily'},
                             '$value': {'anyOf': [{'enum': sorted(FONTS)},
                                                  {'type': 'string', 'pattern': '^asset:[0-9]{1,12}$'}]}}}
    banner = {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
              'properties': {'$type': {'const': 'image'},
                             '$value': {'type': 'object', 'additionalProperties': False, 'required': ['asset'],
                                        'properties': {
                                            'asset': {'type': 'integer', 'minimum': 1},
                                            'alt': {'type': 'string', 'maxLength': 500},
                                            'decorative': {'type': 'boolean'},
                                            'focus': {'type': 'array', 'minItems': 2, 'maxItems': 2,
                                                      'items': {'type': 'integer', 'minimum': 0, 'maximum': 100}}},
                                        'description': 'One of the owner\'s uploaded images. alt is required '
                                                       'unless decorative is true.'}}}
    flag = {'type': 'object', 'additionalProperties': False, 'required': ['$type', '$value'],
            'properties': {'$type': {'const': 'number'}, '$value': {'enum': [0, 1]}}}
    return {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        '$id': f'/tokens/schema/v{SCHEMA_VERSION}.json',
        'title': 'Modern UI token set', 'type': 'object', 'additionalProperties': False,
        'properties': {
            'color': {'type': 'object', 'additionalProperties': False, 'required': list(ROLES),
                      'properties': {name: role for name in ROLES}},
            'type': {'type': 'object', 'additionalProperties': False,
                     'properties': {'body': family, 'heading': family, 'scale': number(*NUMBERS[('type', 'scale')]),
                                    'line-height': number(*NUMBERS[('type', 'line-height')])}},
            'shape': {'type': 'object', 'additionalProperties': False,
                      'properties': {'radius': dimension(*DIMENSIONS[('shape', 'radius')]),
                                     'border': dimension(*DIMENSIONS[('shape', 'border')])}},
            'density': number(*NUMBERS[('density',)]),
            'motion': {'type': 'object', 'additionalProperties': False, 'properties': {'reduce': flag}},
            'imagery': {'type': 'object', 'additionalProperties': False, 'properties': {'banner': banner}},
        },
        # The modern UI's defaults, the layer beneath every set: what a set that leaves a token unset shows
        'x-defaults': _defaults(),
        # What publishing checks beyond the shapes above (§5.2), so a client's check matches the server's at every
        # threshold: each pair in both schemes
        'x-contrast': {
            'algorithm': 'WCAG 2.x relative luminance of 8-bit sRGB (components rounded to the nearest 1/255); '
                         'ratio (L1 + 0.05) / (L2 + 0.05), floored to two decimals before comparing',
            'schemes': list(SCHEMES),
            'pairs': [{'foreground': fg, 'background': bg, 'minimum': minimum} for fg, bg, minimum in PAIRS],
        },
    }
