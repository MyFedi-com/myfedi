"""The token set API, on the tokens blueprint: what the customizer reads and writes.

Every route needs an OAuth token acting for a person, with `tokens:read` or `tokens:write` (the `tokens` scope covers
both, `read` and `write` neither), and asks `app.tokens.sets.may_edit` for that person on every call. An owner the
person may not edit is the same 404 as one that does not exist. Every set is validated by the server: a draft for types
and bounds, a publish and a check for contrast too. Failures come back as `failures`, with a 422 except from a check.
"""
from __future__ import annotations

import json

from flask import abort, g, jsonify, request

from app.rfc3339 import utc_z
from app.extensions import db
import app.models as models
import app.storefront as storefront
from app.oauth_server.protect import require_oauth
from app.tokens import KINDS
from app.custom_themes import custom_themes_for
from app.tokens import sets
from app.tokens.routes import bp
from app.tokens.bodies import _body, _failed
from app.tokens.validate import MAX_BYTES, parse  # noqa: F401 (MAX_BYTES: callers read it here)
from app.tokens.assets import asset_kinds
from datetime import timedelta
from app.clock import utcnow
from app.tokens.customizer import customizer_origin
from app.tokens.preview import LIFETIME, preview_url
from app.tokens.assets import assets_of
from app.tokens.assets import asset_url
from app.tokens.assets import IMAGE_BYTES, AssetError, add
from app.tokens.assets import remove
from app.tables import themes

PREFIX = '/api/tokens/v1'
_INT_MAX = 2 ** 31 - 1


def _owner(kind: str, owner_id: int) -> tuple[str, int]:
    """Every route's authorization: 404 unless the token's person may edit this set, so a probe learns nothing, and 403
    for a member whose access has lapsed."""
    if kind not in KINDS or not 0 < owner_id <= _INT_MAX or not sets.may_edit(kind, owner_id, g.oauth_user):
        abort(404)
    if g.oauth_user.access_has_lapsed():
        abort(403)
    return kind, owner_id


def _time(value) -> str | None:
    """A stored time as an RFC 3339 string, or None."""
    return utc_z(value) if value is not None else None


def describe(kind: str, owner_id: int) -> dict:
    """A set as the API answers it: the published set and its version, the draft, and the kept versions. Checks no
    permission."""
    row = sets.row_of(kind, owner_id)
    return {'kind': kind, 'owner': owner_id,
            'published': row.published if row is not None else None,
            'version': row.version if row is not None and row.published is not None else None,
            'updated_at': _time(row.updated_at) if row is not None and row.published is not None else None,
            'draft': row.draft if row is not None else None,
            'draft_updated_at': _time(row.draft_updated_at) if row is not None else None,
            'history': [{'version': kept.version, 'published_at': _time(kept.published_at)}
                        for kept in sets.history(kind, owner_id)]}


@bp.route(f'{PREFIX}/owners', methods=['GET'])
@require_oauth('tokens:read')
def api_owners():
    """The sets this person may edit: their profile's and own, their local communities', the domain's, and the
    counterparts of this domain's custom themes."""
    person = g.oauth_user
    owners = [{'kind': 'profile', 'owner': person.id, 'name': person.display_name()},
              {'kind': 'user', 'owner': person.id, 'name': person.display_name()}]
    moderated = db.session.query(models.Community).join(
        models.CommunityMember, models.CommunityMember.community_id == models.Community.id).filter(
        models.CommunityMember.user_id == person.id, models.CommunityMember.is_moderator.is_(True),
        models.Community.ap_id.is_(None)).order_by(models.Community.id).limit(500).all()
    owners += [{'kind': 'community', 'owner': community.id, 'name': community.display_name()}
               for community in moderated]
    domain = storefront.current_storefront().instance_id
    if sets.may_edit('domain', domain, person):
        owners.append({'kind': 'domain', 'owner': domain, 'name': storefront.current_storefront().domain})
    owners += [{'kind': 'theme', 'owner': theme.id, 'name': theme.name}
               for theme in custom_themes_for(storefront.current_storefront().id, include_retired=True)]
    return jsonify([owner for owner in owners if sets.may_edit(owner['kind'], owner['owner'], person)])


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>', methods=['GET'])
@require_oauth('tokens:read')
def api_set(kind, owner_id):
    """The set's published version, draft and history."""
    return jsonify(describe(*_owner(kind, owner_id)))


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/draft', methods=['PUT'])
@require_oauth('tokens:write')
def api_save_draft(kind, owner_id):
    """Store the body as the draft, checked for types and bounds only."""
    kind, owner_id = _owner(kind, owner_id)
    data, refused = _body()
    if refused is not None:
        return refused
    failures = sets.save_draft(kind, owner_id, data)
    if failures:
        return _failed(failures)
    db.session.commit()
    return jsonify(describe(kind, owner_id))


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/draft', methods=['DELETE'])
@require_oauth('tokens:write')
def api_discard_draft(kind, owner_id):
    """Drop the draft; the published set stays."""
    kind, owner_id = _owner(kind, owner_id)
    sets.discard_draft(kind, owner_id)
    db.session.commit()
    return jsonify(describe(kind, owner_id))


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/check', methods=['POST'])
@require_oauth('tokens:read')
def api_check(kind, owner_id):
    """The server's check of a set as publishing would make it, without storing anything."""
    kind, owner_id = _owner(kind, owner_id)
    data, refused = _body()
    if refused is not None:
        return refused
    return jsonify({'failures': parse(data, assets=asset_kinds(kind, owner_id))[1]})


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/publish', methods=['POST'])
@require_oauth('tokens:write')
def api_publish(kind, owner_id):
    """Publish the draft, or the body's set when there is one."""
    kind, owner_id = _owner(kind, owner_id)
    data = None
    if request.content_length:
        data, refused = _body()
        if refused is not None:
            return refused
    failures = sets.publish(kind, owner_id, g.oauth_user, data=data)
    if failures:
        return _failed(failures)
    db.session.commit()
    return jsonify(describe(kind, owner_id))


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/rollback', methods=['POST'])
@require_oauth('tokens:write')
def api_rollback(kind, owner_id):
    """Publish a kept version again, checked as any publish is."""
    kind, owner_id = _owner(kind, owner_id)
    data, refused = _body()
    if refused is not None:
        return refused
    version = data.get('version') if isinstance(data, dict) else None
    if not isinstance(version, int) or isinstance(version, bool) or not 0 < version <= _INT_MAX:
        return _failed(['version must be a version number'])
    failures = sets.rollback(kind, owner_id, version, g.oauth_user)
    if failures:
        return _failed(failures)
    db.session.commit()
    return jsonify(describe(kind, owner_id))


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/preview', methods=['POST'])
@require_oauth('tokens:write')
def api_preview(kind, owner_id):
    """A signed link to the owner's page with its current draft applied, for the customizer to frame."""
    kind, owner_id = _owner(kind, owner_id)
    row = sets.row_of(kind, owner_id)
    if customizer_origin() is None:
        return _failed(['no customizer is set on this site'])
    if row is None or row.draft is None:
        return _failed(['there is no draft to preview'])
    return jsonify({'url': preview_url(row, g.oauth_user), 'expires_at': _time(utcnow() + timedelta(seconds=LIFETIME))})


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/assets', methods=['GET'])
@require_oauth('tokens:read')
def api_assets(kind, owner_id):
    """The uploads the owner's set may name."""
    kind, owner_id = _owner(kind, owner_id)
    return jsonify([describe_asset(row) for row in assets_of(kind, owner_id)])


def describe_asset(row) -> dict:
    """An upload as the API answers it; `reference` is what a set names it by."""
    return {'id': row.id, 'kind': row.kind, 'name': row.name, 'url': asset_url(row), 'size': row.size,
            'width': row.width, 'height': row.height, 'reference': f'asset:{row.id}' if row.kind == 'font' else row.id}


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/assets', methods=['POST'])
@require_oauth('tokens:write')
def api_upload_asset(kind, owner_id):
    """One file, as the multipart field `file`: a WOFF2 font or a PNG, JPEG or WebP image."""
    kind, owner_id = _owner(kind, owner_id)
    request.max_content_length = IMAGE_BYTES + 64 * 1024   # so that a larger body is refused before it is spooled
    upload = request.files.get('file')
    if upload is None:
        return _failed(['send the file as the multipart field "file"'])
    data = upload.stream.read(IMAGE_BYTES + 1)
    try:
        row = add(kind, owner_id, upload.filename or '', data)
    except AssetError as refused:
        return _failed([str(refused)])
    db.session.commit()
    return jsonify(describe_asset(row)), 201


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>/assets/<int:asset_id>', methods=['DELETE'])
@require_oauth('tokens:write')
def api_remove_asset(kind, owner_id, asset_id):
    """Remove an upload. 409 while the published set uses it."""
    kind, owner_id = _owner(kind, owner_id)
    row = db.session.get(themes.TokenAsset, asset_id) if 0 < asset_id <= _INT_MAX else None
    if row is None or (row.owner_kind, row.owner_id) != (kind, owner_id):
        abort(404)
    try:
        remove(row)
    except AssetError as refused:
        return jsonify({'failures': [str(refused)]}), 409
    db.session.commit()
    return '', 204


@bp.route(f'{PREFIX}/sets/<kind>/<int:owner_id>', methods=['DELETE'])
@require_oauth('tokens:write')
def api_remove(kind, owner_id):
    """Remove the owner's set with its draft and history."""
    kind, owner_id = _owner(kind, owner_id)
    sets.remove(kind, owner_id, g.oauth_user)
    db.session.commit()
    return jsonify(describe(kind, owner_id))
