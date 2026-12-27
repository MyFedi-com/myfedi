"""The customizer's preview: a real page rendered with a draft token set applied, for the customizer to frame.

- **Signed** for one owner's one draft on one domain, and short-lived (LIFETIME): the set's id, the owner, the draft's
  timestamp and the domain's instance are in the signature; another domain or an expired link is a plain 404, as is a
  site with no customizer set. A newer draft is one for the page; what the page loads follows the newest draft while the
  signer may still edit it.
- **As nobody:** `DropPreviewCookies` removes the request's cookies before the app sees them, so no session is read,
  and the response carries no Set-Cookie. The page is rendered by a nested request for the owner's page, which
  inherits nothing of the visitor.
- **Framed only by the customizer:** `frame-ancestors <its origin>`, no X-Frame-Options; `Referrer-Policy:
  no-referrer`, `X-Robots-Tag: noindex`, `Cache-Control: no-store`.
- The draft is compiled by the same generator as a published set, into the owner's layer, at `.../draft.css`; the
  bridge (static/js/token_preview.js) sends live patches to `.../compile`, which answers CSS for a set checked for
  types and bounds, so the preview matches what publishing produces.
"""
from __future__ import annotations

import app.extensions as app_pkg

from flask import abort, current_app, g, has_request_context, jsonify, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.test import EnvironBuilder

from app.extensions import db
import app.models as models
import app.storefront as storefront
import app.tokens as tokens_pkg
from app.tokens.compile import compile_css
from app.tokens.customizer import customizer_origin
from app.preview_cookies import ENVIRON, PREFIX, DropPreviewCookies  # noqa: F401 (DropPreviewCookies: create_app's)
from app.tokens.validate import parse
import secrets
from app.tokens.sets import may_edit
import hashlib
from app.utils import login_required_here
from app.tokens.assets import asset_kinds, asset_urls
from app.tokens.bodies import _body
from app.tables import themes

LIFETIME = 15 * 60
_SALT = 'modern-ui-token-preview'
_INT_MAX = 2 ** 31 - 1


def _serializer() -> URLSafeTimedSerializer:
    """Signs preview links, under a salt of its own."""
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=_SALT)


def _stamp(row) -> str:
    """The draft's time as signed; it changes with every save."""
    return row.draft_updated_at.isoformat() if row.draft_updated_at is not None else ''


def sign(row, signer=None) -> str:
    """A preview link's signature for `row`'s current draft on this domain, made for `signer` (who may edit it)."""
    # 'n': a nonce, so a use is remembered by what was signed, never by how the link is spelt
    return _serializer().dumps({'s': row.id, 'k': row.owner_kind, 'o': row.owner_id, 'd': _stamp(row),
                                'h': storefront.current_storefront().instance_id, 'n': secrets.token_hex(16),
                                'u': signer.id if signer is not None else None})


def grant_for(signed: str, same_draft: bool = True):
    """The TokenSet a signature names, if it still names its current draft on this domain and a customizer is set
    (with `same_draft` False, any current draft of that set: see _grant); None for anything else."""
    return _grant(signed, same_draft)[0]


def _grant(signed: str, same_draft: bool = True):
    """grant_for's answer, with the signature's nonce. With `same_draft` False (a preview's stylesheets, live
    patches and uploads), the set's current draft is accepted whatever its timestamp: a customizer saves drafts as
    it goes, and the page it framed keeps working for the link's life."""
    if customizer_origin() is None or not isinstance(signed, str) or len(signed) > 1024:
        return None, None
    try:
        claims = _serializer().loads(signed, max_age=LIFETIME)
    except BadSignature:   # an expired signature is one too
        return None, None
    if not isinstance(claims, dict) or claims.get('h') != storefront.current_storefront().instance_id or \
            not isinstance(claims.get('n'), str):
        return None, None
    row = db.session.get(themes.TokenSet, claims.get('s')) if isinstance(claims.get('s'), int) else None
    if row is None or row.draft is None or (row.owner_kind, row.owner_id) != (claims.get('k'), claims.get('o')) or \
            (same_draft and _stamp(row) != claims.get('d')):
        return None, None
    if not same_draft and _stamp(row) != claims.get('d') and not _signer_may_edit(claims.get('u'), row):
        return None, None
    return row, claims['n']


def _signer_may_edit(user_id, row) -> bool:
    """Whether the person who asked for the link may still edit the set, needed to show a draft newer than the one
    signed."""
    signer = db.session.get(models.User, user_id) if isinstance(user_id, int) and not isinstance(user_id, bool) \
        else None
    return signer is not None and not signer.access_has_lapsed() and \
        may_edit(row.owner_kind, row.owner_id, signer)


def preview_url(row, signer=None) -> str:
    """The full address of a signed preview of `row`'s draft, for the customizer to frame."""
    return url_for('tokens.preview', signed=sign(row, signer), _external=True)


def _layer(kind: str) -> str:
    """The layer the draft compiles into, as the published set would."""
    return tokens_pkg._layer(kind)


def _target(row) -> str | None:
    """The owner's page: a community's (or one of its posts, `?post=<id>`), a profile, or the home page (a domain's,
    a user's own and a custom theme's counterpart)."""
    if row.owner_kind == 'community':
        community = db.session.get(models.Community, row.owner_id)
        if community is None:
            return None
        post_id = request.args.get('post', '')
        if post_id:
            post = db.session.get(models.Post, int(post_id)) \
                if post_id.isascii() and post_id.isdigit() and int(post_id) <= _INT_MAX else None
            return f'/post/{post.id}' if post is not None and post.community_id == community.id else None
        return f'/c/{community.link()}'
    if row.owner_kind == 'profile':
        person = db.session.get(models.User, row.owner_id)
        return f'/u/{person.link()}' if person is not None else None
    return '/'


def stylesheet_for(context, domain: list[str]) -> list[str] | None:
    """In a preview's nested request, the token stylesheets with the draft in its owner's layer (token_stylesheets asks
    first); None outside a preview. `domain` is the domain's published layer, kept unless it is the one shown, and
    linked by the signature so that a private instance's gate lets it load. Nobody is signed in here, so there is no
    viewer's own layer but a previewed one."""
    grant = request.environ.get(ENVIRON) if has_request_context() else None
    if grant is None:
        return None
    row, signed = grant
    draft = url_for('tokens.preview_css', signed=signed) + '#m-token-preview'
    hrefs = [draft] if row.owner_kind in ('domain', 'theme') else \
        [url_for('tokens.preview_domain_css', signed=signed)] if domain else []
    if row.owner_kind in tokens_pkg.CONTEXT_KINDS and isinstance(context, (tuple, list)) and \
            tuple(context) == (row.owner_kind, row.owner_id):
        hrefs.append(draft)
    if row.owner_kind == 'user':
        hrefs.append(draft)
    return hrefs


def framed_policy(existing: str | None, nonce: str, origin: str) -> str:
    """The preview's policy: the page's own kept whole (an onion's backstop above all), framing by the customizer added;
    a script policy when the page had none."""
    policy = existing or f"script-src 'self' 'nonce-{nonce}' 'strict-dynamic'; object-src 'none'; base-uri 'none'"
    return f"{policy.rstrip('; ')}; frame-ancestors {origin}"


def _first_use(nonce: str) -> bool:
    """On a site that requires login to read, a preview's page renders once: the link is a credential for what the page
    shows, so one copied out of the customizer (a log, a history) reads nothing. The customizer asks for a new link to
    show it again. Without Redis to remember a use, it is refused."""
    redis_client = app_pkg.redis_client   # read when called: create_app rebinds it
    if redis_client is None:
        return False
    key = 'token-preview-used:' + hashlib.sha256(nonce.encode()).hexdigest()[:32]
    return bool(redis_client.set(key, 1, nx=True, ex=LIFETIME + 60))


def render(signed: str):
    """The owner's page as a visitor sees it with the draft applied, framable by the customizer alone. 404 for a dead
    link, for one already used on a site that requires login, and for a page that a visitor could not open."""
    row, nonce = _grant(signed)
    if row is None or (login_required_here() and not _first_use(nonce)):
        abort(404)
    path = _target(row)
    if path is None:
        abort(404)
    builder = EnvironBuilder(path=path, base_url=request.host_url, headers={'Accept': 'text/html'})
    environ = builder.get_environ()
    environ.update({'REMOTE_ADDR': request.remote_addr or '', ENVIRON: (row, signed), 'pyfedi.ui': 'modern'})
    app = current_app._get_current_object()
    with app.request_context(environ):
        inner = app.full_dispatch_request()
    if inner.status_code != 200 or not inner.mimetype.startswith('text/html'):
        abort(404)
    origin = customizer_origin()
    nonce = g.get('nonce') or ''
    inner.headers.pop('Set-Cookie', None)
    inner.headers.pop('X-Frame-Options', None)
    inner.headers['Content-Security-Policy'] = framed_policy(inner.headers.get('Content-Security-Policy'), nonce,
                                                             origin)
    inner.headers['Referrer-Policy'] = 'no-referrer'
    inner.headers['X-Robots-Tag'] = 'noindex'
    inner.headers['Cache-Control'] = 'no-store'
    return inner


def draft_css(signed: str) -> str:
    """The draft compiled for the preview's page, contrast unchecked; an empty layer when it does not validate."""
    row = grant_for(signed, same_draft=False)
    if row is None:
        abort(404)
    tokens, _failures = parse(row.draft, contrast=False, assets=asset_kinds(row.owner_kind, row.owner_id))
    return compile_css(tokens, _layer(row.owner_kind), asset_urls(row.owner_kind, row.owner_id, signed)) \
        if tokens is not None else \
        f'@layer tokens.{_layer(row.owner_kind)} {{}}\n'


def domain_css(signed: str) -> str:
    """The domain's published layer, for a preview of another owner's set (a private instance's gate)."""
    row = grant_for(signed, same_draft=False)
    if row is None or row.owner_kind in ('domain', 'theme'):
        abort(404)
    published = tokens_pkg.find('domain', storefront.current_storefront().instance_id)
    if published is None or published.published is None:
        abort(404)
    return tokens_pkg.stylesheet(published)


def compiled(signed: str):
    """CSS for a set the bridge sends (a live patch), checked for types and bounds; 422 with the failures."""
    row = grant_for(signed, same_draft=False)
    if row is None:
        abort(404)
    data, refused = _body()
    if refused is not None:
        return refused
    tokens, failures = parse(data, contrast=False, assets=asset_kinds(row.owner_kind, row.owner_id))
    if tokens is None:
        return jsonify({'failures': failures}), 422
    return compile_css(tokens, _layer(row.owner_kind), asset_urls(row.owner_kind, row.owner_id, signed))


def bridge() -> dict | None:
    """For the page template: on a preview, the customizer's origin the bridge talks to; None elsewhere."""
    if not has_request_context() or ENVIRON not in request.environ:
        return None
    return {'origin': customizer_origin()}
