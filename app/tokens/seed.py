"""A custom theme's counterpart (custom theme tokens spec §3.1, CM2): made with its theme, removed with it.

- A theme copied from a shipped theme starts with that theme's counterpart (`classic/<name>.tokens.json`); one copied
  from piefed, or from a base theme that has none, with the modern defaults.
- A theme copied from a custom theme starts with that theme's published counterpart and copies of its uploads (the
  copy's own, as its files are), the set's references moved to the copies. A source whose set no longer validates
  seeds from the base theme instead.
- An imported theme starts with its archive's `tokens.json` when that passes publication's checks, else from its base.

Seeding is never logged: it is part of the theme's creation, which is. It changes nothing for a theme that already
has a set, so a re-import keeps the look its holders made.
"""
from __future__ import annotations

import copy
import json
import os

from flask import current_app

from app.extensions import db
import app.models as models
import app.tokens as tokens_pkg
from app.tokens import assets as token_assets
from app.tokens import sets
from app.tokens.validate import parse
from app.tables import themes


def base_data(base_theme: str | None) -> dict:
    """The set a theme copied from `base_theme` starts with: its counterpart, else the modern defaults."""
    name = base_theme if base_theme in tokens_pkg.classic_names() and \
        tokens_pkg.classic_set(base_theme)[0] is not None else None
    path = os.path.join(tokens_pkg.CLASSIC_DIR, f'{name}.tokens.json') if name else tokens_pkg.DEFAULT_PATH
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def _remapped(data: dict, moved: dict[int, int]) -> dict:
    """`data` with each upload it names moved to its copy's id."""
    data = copy.deepcopy(data)
    for name in ('body', 'heading'):
        node = data.get('type', {}).get(name)
        value = node.get('$value') if isinstance(node, dict) else None
        if isinstance(value, str) and value.startswith('asset:') and value[6:].isdigit() and int(value[6:]) in moved:
            node['$value'] = f'asset:{moved[int(value[6:])]}'
    banner = data.get('imagery', {}).get('banner')
    value = banner.get('$value') if isinstance(banner, dict) else None
    if isinstance(value, dict) and value.get('asset') in moved:
        value['asset'] = moved[value['asset']]
    return data


def _copied_uploads(source_id: int, theme_id: int) -> dict[int, int]:
    """A copy, owned by theme `theme_id`, of each of theme `source_id`'s uploads; {old id: new id}. One whose stored
    file is gone is left out, and so is any set's reference to it, which then fails and seeds from the base."""
    moved = {}
    for asset in token_assets.assets_of('theme', source_id):
        try:
            moved[asset.id] = token_assets.copy_of(asset, 'theme', theme_id).id
        except OSError:
            current_app.logger.warning('theme tokens: upload %s of theme %s is missing: not copied', asset.id, source_id)
    return moved


def seed_theme(theme, source=None, data=None) -> None:
    """Give custom theme `theme` its counterpart, unless it has one: `data` (an imported archive's), else custom
    theme `source`'s published set, else its base theme's (CM2). Commits."""
    if sets.row_of('theme', theme.id) is not None:
        return
    candidates = []
    if data is not None:
        candidates.append(data)
    if source is not None:
        row = sets.row_of('theme', source.id)
        if row is not None and row.published is not None:
            candidates.append(_remapped(row.published, _copied_uploads(source.id, theme.id)))
    candidates.append(base_data(theme.base_theme))
    for candidate in candidates:
        if parse(candidate, assets=token_assets.asset_kinds('theme', theme.id))[0] is not None:
            sets.publish('theme', theme.id, None, data=candidate)
            break
    db.session.commit()


def remove_theme_looks(theme_ids) -> None:
    """The counterparts of themes `theme_ids`, being deleted: each set, its history and its uploads (whose files go
    once this commits). The caller commits."""
    theme_ids = list(theme_ids)
    if not theme_ids:
        return
    sets_of = db.session.query(themes.TokenSet.id).filter(themes.TokenSet.owner_kind == 'theme',
                                                          themes.TokenSet.owner_id.in_(theme_ids))
    db.session.query(themes.TokenSetVersion).filter(themes.TokenSetVersion.token_set_id.in_(sets_of.scalar_subquery())) \
        .delete(synchronize_session=False)
    db.session.query(themes.TokenSet).filter(themes.TokenSet.owner_kind == 'theme',
                                             themes.TokenSet.owner_id.in_(theme_ids)).delete(synchronize_session=False)
    for asset in db.session.query(themes.TokenAsset).filter(themes.TokenAsset.owner_kind == 'theme',
                                                            themes.TokenAsset.owner_id.in_(theme_ids)):
        db.session.delete(asset)
    sets.forget()
