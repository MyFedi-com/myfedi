"""The token routes: the stylesheets of stored sets and of the shipped classic counterparts, uploaded fonts and images,
the customizer's previews and the schema. The token set API (app.tokens.api) registers on the same blueprint.

`GET /tokens/<kind>/<owner_id>.css?v=<version>` is a stored set compiled into its cascade layer. The version is the
cache key: the current one is cached for good, and any other value (or none) redirects to it.

Who may load a set is app.tokens.access's to decide (its editors may also load uploads not yet published), and every
refusal is the same 404, so a probe cannot tell "no such owner" from "not for you".
"""
from __future__ import annotations

from app.extensions import db, limiter
from flask import Blueprint, Response, abort, jsonify, redirect, request, url_for
from app.tokens import COUNTERPART_LAYERS, KINDS, classic_names, classic_set, find, stylesheet as compiled
from app.tokens.compile import compile_css
from app.tokens.access import owner_visible
from app.tokens.schema import SCHEMA_VERSION, json_schema
from app.tables.themes import TokenAsset
from app.tokens.assets import EXTENSIONS
from flask_login import current_user
from app.tokens.assets import used_by_published
from app.tokens.sets import may_edit
from app.tokens.assets import read
from app.tokens.assets import referenced
from app.tokens.preview import grant_for
from app.tokens.preview import render
from app.tokens.preview import draft_css
from app.tokens.preview import domain_css
from app.tokens.preview import compiled as compiled_patch

bp = Blueprint('tokens', __name__)

LONG_CACHE = 'public, max-age=31536000, immutable'
# A domain's or theme's set is the same for everyone on its domain and refused on every other. Who may see any other set
# depends on the reader, so no shared cache may keep one answer for everyone.
PRIVATE_CACHE = 'private, max-age=31536000, immutable'


@bp.route('/tokens/<kind>/<int:owner_id>.css', methods=['GET'])
def stylesheet(kind, owner_id):
    """A stored set's stylesheet; only a published one is served. Anything but the current version redirects to it."""
    if kind not in KINDS or not owner_visible(kind, owner_id):
        abort(404)
    row = find(kind, owner_id)
    if row is None or row.published is None:
        abort(404)
    layer = _counterpart_layer() if kind == 'theme' else None
    if request.args.get('v') != str(row.version):
        return redirect(url_for('tokens.stylesheet', kind=kind, owner_id=owner_id, v=row.version,
                                **({'layer': layer} if layer not in (None, 'context') else {})))
    response = Response(compiled(row, layer), mimetype='text/css')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    if kind in ('domain', 'theme'):
        response.headers['Cache-Control'] = LONG_CACHE
    else:
        response.headers['Cache-Control'] = PRIVATE_CACHE
        response.vary.add('Cookie')
    return response


def _counterpart_layer() -> str:
    """The layer a counterpart is linked into: `layer`, `context` when none is named; any other value is a 404, as a
    stylesheet that does not exist is."""
    layer = request.args.get('layer', 'context')
    if layer not in COUNTERPART_LAYERS:
        abort(404)
    return layer


@bp.route('/tokens/classic/<name>.css', methods=['GET'])
def classic(name):
    """A shipped classic theme's counterpart: shipped content, the same for everyone, so cached for good under its
    digest, in the layer it is linked into. Which pages link it is token_stylesheets' to decide."""
    tokens, version = classic_set(name) if name in classic_names() else (None, '')
    if tokens is None:
        abort(404)
    layer = _counterpart_layer()
    if request.args.get('v') != version:
        return redirect(url_for('tokens.classic', name=name, v=version,
                                **({'layer': layer} if layer != 'context' else {})))
    response = Response(compile_css(tokens, layer), mimetype='text/css')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = LONG_CACHE
    return response


@bp.route('/tokens/assets/<int:asset_id>.<extension>', methods=['GET'])
def asset(asset_id, extension):
    """An uploaded font or image of a token set's owner, with its checked type and the owner's visibility: the same 404
    for one this reader may not see as for none. Whoever may see the owner gets only what the published set uses; the
    rest is for its editors. Cached as the owner's stylesheet is."""
    row = db.session.get(TokenAsset, asset_id) if 0 < asset_id < 2 ** 31 else None
    if row is None or EXTENSIONS.get(row.kind) != extension or request.args.get('v') != row.digest[:12]:
        abort(404)   # a wrong version is no hint to the right one
    public = owner_visible(row.owner_kind, row.owner_id) and used_by_published(row)
    if not public and not may_edit(row.owner_kind, row.owner_id, current_user):
        abort(404)
    response = _asset_response(row, cached=public)
    return response


def _asset_response(row, cached: bool) -> Response:
    """An upload's bytes with its checked type, inert as a document (nosniff and a CSP that loads nothing). Pass
    cached=False for anything a visitor may not see."""
    response = Response(read(row), mimetype=row.mime_type)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "default-src 'none'"
    if not cached:
        response.headers['Cache-Control'] = 'no-store'
    elif row.owner_kind in ('domain', 'theme'):
        response.headers['Cache-Control'] = LONG_CACHE
    else:
        response.headers['Cache-Control'] = PRIVATE_CACHE
        response.vary.add('Cookie')
    return response


@bp.route('/tokens/preview/<signed>/assets/<int:asset_id>.<extension>', methods=['GET'])
def preview_asset(signed, asset_id, extension):
    """An upload the preview's draft names, by the preview's signature: only those, and only for an owner a visitor
    could see, as the preview's page itself."""
    grant = grant_for(signed, same_draft=False)
    row = db.session.get(TokenAsset, asset_id) if grant is not None and 0 < asset_id < 2 ** 31 else None
    if row is None or (row.owner_kind, row.owner_id) != (grant.owner_kind, grant.owner_id) or \
            row.id not in referenced(grant.draft) or not owner_visible(row.owner_kind, row.owner_id) or \
            EXTENSIONS.get(row.kind) != extension or request.args.get('v') != row.digest[:12]:
        abort(404)
    return _asset_response(row, cached=False)


@bp.route('/tokens/preview/<signed>', methods=['GET'])
@limiter.limit('120 per 5 minutes')   # a full page render each, never cached
def preview(signed):
    """The customizer's preview of a draft (app.tokens.preview)."""
    return render(signed)


@bp.route('/tokens/preview/<signed>/draft.css', methods=['GET'])
def preview_css(signed):
    """The stylesheet of a preview's draft; the signature is the authority."""
    response = Response(draft_css(signed), mimetype='text/css')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/tokens/preview/<signed>/domain.css', methods=['GET'])
def preview_domain_css(signed):
    """The domain's published layer for a preview's page; the signature is the authority."""
    response = Response(domain_css(signed), mimetype='text/css')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/tokens/preview/<signed>/compile', methods=['POST'])
@limiter.limit('300 per 5 minutes')   # a parse and compile each
def preview_compile(signed):
    """A live patch from the bridge, compiled. The signature is the authority: no cookie is read here."""
    answer = compiled_patch(signed)
    if isinstance(answer, str):
        answer = Response(answer, mimetype='text/css')
        answer.headers['X-Content-Type-Options'] = 'nosniff'
        answer.headers['Cache-Control'] = 'no-store'
    return answer


@bp.route(f'/tokens/schema/v{SCHEMA_VERSION}.json', methods=['GET'])
def schema():
    """The token set format as JSON Schema."""
    response = jsonify(json_schema())
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response

import app.tokens.api  # noqa: E402,F401  (registers the token set API on bp)
