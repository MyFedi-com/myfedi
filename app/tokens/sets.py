"""Token sets as people edit them: drafts, publishing, history and rollback, removal, and who
may do each.

- A **draft** is checked for types and bounds only, so a set can be worked on while its colours still fail contrast.
- **Publishing** checks it whole, contrast included, and changes nothing when it fails: the failures name each pair.
- Every publish keeps a version (the last HISTORY_KEPT); **rollback** publishes one again, checked again as a publish
  is, since the rules may have grown stricter since.
- Each publish and rollback raises `TokenSet.version`, which is in the stylesheet's URL (`TokenSet.cache_key`).
- A community's publish, rollback and removal are entered in its moderation log.

Who may edit is `may_edit`'s to answer, and the routes ask it on every request: the functions that change a set do not.
"""
from __future__ import annotations

from flask import has_request_context, request

from app.extensions import db
import app.models as models
from app.clock import utcnow
import app.tokens as tokens_pkg
from app.tokens.assets import asset_kinds
from app.tokens.validate import parse
import app.storefront as storefront
from app.utils import can_moderate, user_access
from sqlalchemy.dialects.postgresql import insert
from app.utils import add_to_modlog
from app.custom_themes import manages_themes
from app.tables import themes

HISTORY_KEPT = 10
MODLOG = {'publish': 'publish_community_look', 'rollback': 'rollback_community_look',
          'remove': 'remove_community_look'}
# for admins only
THEME_MODLOG = {'publish': 'publish_theme_look', 'rollback': 'rollback_theme_look', 'remove': 'remove_theme_look'}


def may_edit(kind: str, owner_id, user) -> bool:
    """Whether `user` may edit owner (`kind`, `owner_id`)'s set: a local community's, its moderators and the admins who
    may moderate it (the people who may edit its settings); a profile's or a person's own, that local person; a
    domain's, an admin who may change the site's settings, on that domain; a custom theme's counterpart, the theme's
    holders, from any domain, as its other changes are."""
    if user is None or not getattr(user, 'is_authenticated', False) or user.banned or kind not in tokens_pkg.KINDS or \
            not isinstance(owner_id, int) or isinstance(owner_id, bool):
        return False
    if kind == 'community':
        community = db.session.get(models.Community, owner_id)
        return community is not None and community.is_local() and not community.banned and \
            can_moderate(community, user)
    if kind in ('profile', 'user'):
        return owner_id == user.id and user.is_local() and not user.deleted
    if kind == 'theme':
        theme = db.session.get(themes.CustomTheme, owner_id)
        domain = db.session.get(models.SiteDomain, theme.site_domain_id) if theme is not None else None
        return domain is not None and manages_themes(user.id, domain)
    return owner_id == storefront.current_storefront().instance_id and \
        user_access('change instance settings', user.id)


def row_of(kind: str, owner_id: int, create: bool = False, lock: bool = False):
    """The owner's row; made when `create`; locked until the transaction ends when `lock`, so two people publishing at
    once take turns (each version number is used once). A created or locked row is read afresh, as a copy loaded earlier
    could hold an old version. Two first saves at once make one row."""
    db.session.flush()   # sessions here do not autoflush: find a row made earlier in the request
    if create:
        db.session.execute(insert(themes.TokenSet).values(owner_kind=kind, owner_id=owner_id, published=None, version=0,
                                                          updated_at=utcnow())
                           .on_conflict_do_nothing(constraint='uq_token_set_owner'))
    query = db.session.query(themes.TokenSet).filter_by(owner_kind=kind, owner_id=owner_id)
    return (query.with_for_update().populate_existing() if lock or create else query).first()


def forget() -> None:
    """Forget this request's memo of stored sets, after a change made outside this module (app.tokens.seed)."""
    _forget()


def _forget() -> None:
    """Drop the request's memo, so that a page rendered after a change shows it."""
    if has_request_context():
        request.environ.pop(tokens_pkg._MEMO, None)


def save_draft(kind: str, owner_id: int, data) -> list[str]:
    """Keep `data` as the owner's draft, when its types and bounds are right; the failures otherwise."""
    tokens, failures = parse(data, contrast=False, assets=asset_kinds(kind, owner_id))
    if tokens is None:
        return failures
    row = row_of(kind, owner_id, create=True, lock=True)
    row.draft, row.draft_updated_at = data, utcnow()
    return []


def discard_draft(kind: str, owner_id: int) -> None:
    """Drop the owner's draft, and the row with it when nothing was ever published. The caller commits."""
    row = row_of(kind, owner_id, lock=True)
    if row is None:
        return
    if row.published is None:
        db.session.delete(row)
    else:
        row.draft, row.draft_updated_at = None, None


def _published(row, data, by, action: str) -> None:
    """Make `data` the row's next version, keep it in the history (the last HISTORY_KEPT) and log it. Pass a locked row
    and a set already checked."""
    row.published, row.version, row.updated_at = data, row.version + 1, utcnow()
    row.published_by_id = by.id if by is not None else None
    db.session.add(themes.TokenSetVersion(token_set_id=row.id, version=row.version, data=data,
                                          published_at=row.updated_at, published_by_id=row.published_by_id))
    db.session.flush()
    kept = [version.id for version in db.session.query(themes.TokenSetVersion.id).filter_by(token_set_id=row.id)
            .order_by(themes.TokenSetVersion.version.desc()).limit(HISTORY_KEPT)]
    db.session.query(themes.TokenSetVersion).filter(themes.TokenSetVersion.token_set_id == row.id,
                                                    themes.TokenSetVersion.id.notin_(kept)) \
        .delete(synchronize_session=False)
    _logged(row, by, action)
    _forget()


def _logged(row, by, action: str) -> None:
    """Enter a change in the moderation log: a community's publicly unless the community is private, a theme's as its
    other changes are. A change by nobody (`by` None) and any other kind is not logged. add_to_modlog commits."""
    if row.owner_kind == 'theme' and by is not None:
        theme = db.session.get(themes.CustomTheme, row.owner_id)
        if theme is not None:
            add_to_modlog(THEME_MODLOG[action], actor=by, link_text=theme.name,
                          link=f'admin/domains/{theme.site_domain_id}/themes', site_domain_id=theme.site_domain_id)
        return
    if row.owner_kind != 'community' or by is None:
        return
    community = db.session.get(models.Community, row.owner_id)
    if community is not None:
        add_to_modlog(MODLOG[action], actor=by, community=community, link=f'c/{community.link()}',
                      link_text=community.display_name(), public=not community.private)


def publish(kind: str, owner_id: int, by, data=None) -> list[str]:
    """Publish `data`, or the owner's draft when `data` is None, checked whole; the failures, and nothing changed,
    when it does not pass. A published draft is gone."""
    if data is not None:
        tokens, failures = parse(data, assets=asset_kinds(kind, owner_id))
        if tokens is None:
            return failures
    row = row_of(kind, owner_id, create=data is not None, lock=True)
    if data is None:
        if row is None or row.draft is None:
            return ['there is no draft to publish']
        data = row.draft
        tokens, failures = parse(data, assets=asset_kinds(kind, owner_id))
        if tokens is None:
            return failures
    row.draft, row.draft_updated_at = None, None
    _published(row, data, by, 'publish')
    return []


def history(kind: str, owner_id: int) -> list:
    """The owner's kept versions, newest first."""
    row = row_of(kind, owner_id)
    if row is None:
        return []
    return db.session.query(themes.TokenSetVersion).filter_by(token_set_id=row.id) \
        .order_by(themes.TokenSetVersion.version.desc()).limit(HISTORY_KEPT).all()


def rollback(kind: str, owner_id: int, version: int, by) -> list[str]:
    """Publish kept version `version` again, checked as any publish is."""
    row = row_of(kind, owner_id, lock=True)
    kept = db.session.query(themes.TokenSetVersion).filter_by(token_set_id=row.id, version=version).first() \
        if row is not None and isinstance(version, int) else None
    if kept is None:
        return ['there is no such version']
    tokens, failures = parse(kept.data, assets=asset_kinds(kind, owner_id))
    if tokens is None:
        return failures
    _published(row, kept.data, by, 'rollback')
    return []


def remove(kind: str, owner_id: int, by) -> bool:
    """Remove the owner's set, its draft and history: its pages go back to the layers beneath. Whether one existed."""
    row = row_of(kind, owner_id, lock=True)
    if row is None:
        return False
    db.session.query(themes.TokenSetVersion).filter_by(token_set_id=row.id).delete(synchronize_session=False)
    db.session.delete(row)
    # last: add_to_modlog commits, which would release the lock before the removal
    _logged(row, by, 'remove')
    _forget()
    return True
