"""The modern UI's design tokens (modern UI spec §5, plan P0 task 6).

- `app.tokens.schema`: the format, and its JSON Schema.
- `app.tokens.validate`: parsing untrusted JSON into checked values, with WCAG contrast.
- `app.tokens.compile`: checked values as a CSS layer.
- Here: storing a set, and which sets a page links, in the precedence of §5.3:
  1. the defaults (`tokens.default.css`, part of modern.css);
  2. the domain's set;
  3. the context's: the community or profile the page is about. Logged-out visitors see it (MU28); a signed-in viewer
     sees it unless they turned community themes off, or this community's;
  4. the viewer's own set.
  The viewer's settings (the `viewer` layer) come after all of them.

Each of layers 2-4 falls back to a theme choice's counterpart when its owner has no published set of its own
(custom theme tokens spec §3.2, CM3): the domain's default theme, a local community's `theme`, the viewer's `theme`.
A shipped theme's counterpart is its file in `classic/`; a custom theme's is the set of owner kind `theme` (§3.1).
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

from flask import has_request_context, request, url_for
from flask_login import current_user

from app.extensions import db
import app.models as models
import app.storefront as storefront
from app.clock import utcnow
from app.tokens.access import owner_visible
from app.tokens.compile import compile_css
from app.tokens.validate import MAX_BYTES, ParsedTokens, parse
import hashlib
from app.custom_themes import custom_theme_here, received_theme
from app.local_only import hidden_here
from app.utils import community_membership_private, domain_default_theme, get_setting, theme_preview
import app.tokens.assets as token_assets
import app.tokens.sets as token_sets
import app.tokens.preview as token_preview
from app.preview_cookies import ENVIRON
from app.tables import themes

# A profile's set is what visitors to that profile see (MU7); a user's is that user's own theme, over every page they
# view (§5.3 layer 4). Both are owned by the user's id. A theme's is a custom theme's counterpart (custom theme tokens
# spec §3.1), owned by the CustomTheme's id: it has no layer of its own, but fills whichever chose it.
KINDS = ('domain', 'community', 'profile', 'user', 'theme')
# The layers a counterpart may be linked into (the stylesheet's `layer`); `context` when none is named
COUNTERPART_LAYERS = ('domain', 'context', 'user')
_MEMO = 'pyfedi.token_sets'   # in the request's environ, one lookup per owner per request
CONTEXT_KINDS = ('community', 'profile')
DEFAULT_PATH = os.path.join(os.path.dirname(__file__), 'default.tokens.json')
# Counterparts of the shipped classic themes (spec §7.2, plan P5 task 6): a remote community whose federated `theme`
# names one is shown in it when the admin allows remote communities' themes (MU9, MU18)
CLASSIC_DIR = os.path.join(os.path.dirname(__file__), 'classic')
DEFAULT_CSS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'css', 'modern',
                                'tokens.default.css')


@lru_cache(maxsize=1)
def default_tokens() -> ParsedTokens:
    with open(DEFAULT_PATH, encoding='utf-8') as handle:
        tokens, failures = parse(json.load(handle))
    if failures:   # the shipped defaults are checked by the suite; a broken file must never serve
        raise ValueError('default token set: ' + '; '.join(failures))
    return tokens


@lru_cache(maxsize=1)
def classic_names() -> frozenset[str]:
    return frozenset(name.removesuffix('.tokens.json') for name in os.listdir(CLASSIC_DIR)
                     if name.endswith('.tokens.json'))


@lru_cache(maxsize=32)
def classic_set(name: str) -> tuple[ParsedTokens | None, str]:
    """Shipped counterpart `name` parsed, and a version (its content's digest, the stylesheet URL's cache key). One
    that does not pass publication's checks is None: the suite keeps every one passing, and a broken file never
    serves."""
    if name not in classic_names():
        return None, ''
    with open(os.path.join(CLASSIC_DIR, f'{name}.tokens.json'), 'rb') as handle:
        raw = handle.read()
    tokens, _failures = parse(json.loads(raw))
    return tokens, hashlib.sha256(raw).hexdigest()[:12]


def remote_theme(community_id: int) -> str | None:
    """The shipped counterpart a remote community's page takes (§5.3 layer 3 for a remote community; MU9, MU18): only
    when the admin allows remote communities' themes, for a community this request could open, whose federated theme
    names a shipped one."""
    if not get_setting('remote_community_themes', False):
        return None
    community = db.session.get(models.Community, community_id)
    if community is None or community.is_local() or community.banned or hidden_here(community):
        return None
    if community.private and not (current_user.is_authenticated and
                                  community.id in community_membership_private(current_user.id)):
        return None
    name = received_theme(community.theme)
    return name if name in classic_names() and classic_set(name)[0] is not None else None


def default_css() -> str:
    return compile_css(default_tokens(), 'default')


def load(raw: str | bytes) -> tuple[dict | None, list[str]]:
    """Text a person supplied (a file, a request body), as a JSON object ready to `store`, or the reasons it is not."""
    if len(raw) > MAX_BYTES:
        return None, [f'a token set is at most {MAX_BYTES // 1024} KB']
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, ['not JSON']
    tokens, failures = parse(data)
    return (data, []) if tokens is not None else (None, failures)


def find(kind: str, owner_id: int):
    """The stored set of owner (`kind`, `owner_id`), or None. Memoised for the request."""
    if kind not in KINDS or not isinstance(owner_id, int) or isinstance(owner_id, bool):
        return None
    memo = request.environ.setdefault(_MEMO, {}) if has_request_context() else {}
    if (kind, owner_id) not in memo:
        memo[(kind, owner_id)] = db.session.query(themes.TokenSet).filter_by(owner_kind=kind, owner_id=owner_id).first()
    return memo[(kind, owner_id)]


def store(kind: str, owner_id: int, data) -> list[str]:
    """Validate `data` and make it owner (`kind`, `owner_id`)'s published set; the failures, and nothing stored, when
    it is not valid. The caller commits."""
    if kind not in KINDS:
        return [f'unknown owner kind {kind!r}']
    tokens, failures = parse(data, assets=token_assets.asset_kinds(kind, owner_id))
    if tokens is None:
        return failures
    return token_sets.publish(kind, owner_id, None, data=data)


def stylesheet(row, layer: str | None = None) -> str:
    """Stored set `row` compiled into its layer, or `layer` (a counterpart's, linked into another). A stored set that
    no longer validates (the rules got stricter since) serves as an empty layer, never unchecked."""
    layer = layer or _layer(row.owner_kind)
    tokens, _failures = parse(row.published, assets=token_assets.asset_kinds(row.owner_kind, row.owner_id))
    if tokens is None:
        return f'/* this token set no longer validates */\n@layer tokens.{layer} {{}}\n'
    return compile_css(tokens, layer, token_assets.asset_urls(row.owner_kind, row.owner_id))


def _layer(kind: str) -> str:
    """The layer a set of owner kind `kind` compiles into: a theme's, unless linked into another, is a site's look."""
    return 'context' if kind in CONTEXT_KINDS else 'domain' if kind == 'theme' else kind   # domain, user


def _href(row, layer: str = 'context') -> str:
    extra = {'layer': layer} if row.owner_kind == 'theme' and layer != 'context' else {}
    return url_for('tokens.stylesheet', kind=row.owner_kind, owner_id=row.owner_id, v=row.version, **extra)


def counterpart_href(identifier: str | None, layer: str) -> str | None:
    """The stylesheet of theme choice `identifier`'s counterpart in `layer`, or None: for a custom theme that counts on
    this domain, its published set; for a shipped theme, its file; for piefed, nothing, or anything else (§3.2)."""
    if not isinstance(identifier, str) or not identifier:
        return None
    custom = custom_theme_here(identifier, storefront.current_storefront())
    if custom is not None:
        row = find('theme', custom.id)
        return _href(row, layer) if _shown(row) else None
    if identifier in classic_names() and classic_set(identifier)[0] is not None:
        extra = {'layer': layer} if layer != 'context' else {}
        return url_for('tokens.classic', name=identifier, v=classic_set(identifier)[1], **extra)
    return None


def _context_choice(kind: str, owner_id: int) -> str | None:
    """A local community's theme choice; a profile has none of its own (its owner's `theme` is their view's)."""
    if kind != 'community':
        return None
    community = db.session.get(models.Community, owner_id)
    return community.theme if community is not None else None


def context_allowed(kind: str, owner_id: int) -> bool:
    """Whether this viewer is shown a community's or profile's set (§5.3 layer 3; MU28 for logged-out visitors)."""
    if not current_user.is_authenticated:
        return True
    if not current_user.allow_community_themes:
        return False
    return kind != 'community' or current_user.community_theme_allowed(owner_id)


def token_stylesheets(context=None) -> list[str]:
    """The URLs of the token stylesheets this page links after the defaults, in precedence order. `context` is the
    page's (kind, owner id): a community's or a profile's, or None. Whether the owner may be seen at all is the
    `app.tokens.access`'s to decide, so a link here never shows what the stylesheet would refuse."""
    domain = storefront.current_storefront()
    row = find('domain', domain.instance_id)
    if _shown(row):
        hrefs = [_href(row)]
    else:
        fallback = counterpart_href(domain_default_theme(domain), 'domain')
        hrefs = [fallback] if fallback is not None else []
    previewed = token_preview.stylesheet_for(context, hrefs)   # a customizer's preview: the draft in its owner's layer (P6)
    if previewed is not None:
        return previewed
    if isinstance(context, (tuple, list)) and len(context) == 2 and context[0] in CONTEXT_KINDS:
        kind, owner_id = context
        if isinstance(owner_id, int) and not isinstance(owner_id, bool) and context_allowed(kind, owner_id):
            if owner_visible(kind, owner_id):
                row = find(kind, owner_id)
                fallback = None if _shown(row) else counterpart_href(_context_choice(kind, owner_id), 'context')
                hrefs += [_href(row)] if _shown(row) else [fallback] if fallback is not None else []
            elif kind == 'community' and (name := remote_theme(owner_id)) is not None:
                hrefs.append(url_for('tokens.classic', name=name, v=classic_set(name)[1]))
    if current_user.is_authenticated:
        row = find('user', current_user.id)
        fallback = None if _shown(row) else counterpart_href(current_user.theme, 'user')
        hrefs += [_href(row)] if _shown(row) else [fallback] if fallback is not None else []
        # a theme holder previewing a theme (custom themes spec §3.5) sees it here too, over their own
        previewing = counterpart_href(theme_preview(domain), 'user')
        hrefs += [previewing] if previewing is not None and previewing not in hrefs else []
    return hrefs


def community_styled(community_id: int) -> bool:
    """Whether community `community_id` gives its page a look of its own that this request may see, whether or not this
    viewer has turned it off: so the page can offer to turn it off, and on again."""
    if owner_visible('community', community_id):
        return _shown(find('community', community_id)) or \
            counterpart_href(_context_choice('community', community_id), 'context') is not None
    return remote_theme(community_id) is not None


SWATCH_ROLES = ('surface', 'text', 'accent')


def theme_swatch(identifier: str | None) -> dict[str, list[str]]:
    """What a theme picker shows of theme choice `identifier` (custom theme tokens spec §3.3, CM4): its counterpart's
    surface, text and accent colours, as hex, in each scheme; the modern defaults' for piefed, for anything that has
    no counterpart, and for any role a counterpart leaves out."""
    tokens = None
    custom = custom_theme_here(identifier, storefront.current_storefront()) if isinstance(identifier, str) else None
    if custom is not None:
        row = find('theme', custom.id)
        if _shown(row):
            tokens = parse(row.published, assets=token_assets.asset_kinds('theme', custom.id))[0]
    elif identifier in classic_names():
        tokens = classic_set(identifier)[0]
    colours = default_tokens().colors | (tokens.colors if tokens is not None else {})
    return {scheme: ['#' + ''.join(f'{part:02x}' for part in colours[role][scheme]) for role in SWATCH_ROLES]
            for scheme in ('light', 'dark')}


def own_set_shown(kind: str, owner_id) -> bool:
    """Whether owner (`kind`, `owner_id`) has a published set of its own, which wins over its theme choice (§3.2)."""
    return isinstance(owner_id, int) and not isinstance(owner_id, bool) and _shown(find(kind, owner_id))


def context_banner(context) -> dict | None:
    """The banner a community's or profile's token set gives its page (P8): {'url', 'alt', 'focus'}, alt empty for a
    decorative one; None when its set gives none, or would not be linked for this reader (the same rules as its
    stylesheet: the viewer's community themes setting, the owner's visibility). In a preview, the draft's."""
    if not (isinstance(context, (tuple, list)) and len(context) == 2 and context[0] in CONTEXT_KINDS and
            isinstance(context[1], int) and not isinstance(context[1], bool)):
        return None
    kind, owner_id = context
    grant = request.environ.get(ENVIRON) if has_request_context() else None
    if grant is not None and (grant[0].owner_kind, grant[0].owner_id) == (kind, owner_id):
        data = grant[0].draft
    elif context_allowed(kind, owner_id) and owner_visible(kind, owner_id):
        row = find(kind, owner_id)
        data = row.published if row is not None else None
    else:
        return None
    if data is None:
        return None
    tokens, _failures = parse(data, contrast=grant is None, assets=token_assets.asset_kinds(kind, owner_id))
    if tokens is None or tokens.banner is None:
        return None
    asset = db.session.get(themes.TokenAsset, tokens.banner['asset'])
    if asset is None:   # removed since the set was read
        return None
    banner = tokens.banner
    url = token_assets.asset_url(asset, grant[1] if grant is not None else None)   # a draft's, under the preview's signature
    return {'url': url, 'alt': '' if banner['decorative'] else banner['alt'], 'focus': banner['focus']}


def _shown(row) -> bool:
    return row is not None and row.published is not None   # a draft alone is never linked
