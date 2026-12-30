"""Each domain's configuration: the site is multitenant, each domain it answers on a tenant
(docs/superpowers/specs/2026-11-20-multitenant-domain-config-design.md).

A domain's `DomainConfig` row holds what it sets. A value a sister domain leaves NULL or '' is the default domain's,
except the versions of a logo it has set itself. `effective` resolves that and `site_view` lays it over `Site`'s
instance-wide columns as the request's `g.site`. The default domain is the primary domain until the admin chooses
another (`make_default`).
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import NamedTuple

from flask_babel import _
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.extensions import cache, db, shaped_memo_name
import app.models as models
from app.tables.member_sites import MemberSite

# A domain with a logo of its own shows only its own sized copies: a blank size is PieFed's default, never the default
# domain's icon beside the domain's own logo
ICON_COLUMNS = frozenset({'logo_180', 'logo_152', 'logo_32', 'logo_16'})
# A domain with a logo or a dark logo of its own never shows the default domain's dark logo: a blank one is its own logo
DARK_COLUMNS = frozenset({'logo_dark', 'logo_dark_152'})


def own_config(site_domain_id: int | None) -> models.DomainConfig | None:
    """The row sister domain `site_domain_id` stores its own values in, or None: for the default domain, which has no
    sister's row, as for a sister that has set nothing yet. Not memoised: admin forms and federation read it."""
    row = db.session.get(models.SiteDomain, site_domain_id) if site_domain_id is not None else None
    return None if row is None or row.is_default else row.own_config


def own_row(domain) -> models.DomainConfig | None:
    """The row `domain` (a DomainInfo or a SiteDomain row) stores its own values in: the row with no domain for the
    default domain, a sister's own row or None. What a domain publishes as its own is read here."""
    return models.default_config() if domain.is_default else own_config(domain.id)


def _inherits(value) -> bool:
    """Whether a sister's stored value means "as the default domain has it"."""
    return value is None or value == ''


def resolve(row: models.DomainConfig | None, default: models.DomainConfig) -> dict:
    """Sister row `row`'s values over the default domain's row `default`; `default`'s own when `row` is None. Its
    logo's sized copies and its dark logo are its own alone once it has a logo (or dark logo) of its own."""
    own_logo = row is not None and not _inherits(row.logo)
    own_dark = own_logo or (row is not None and not _inherits(row.logo_dark))

    def value(name):
        if (own_logo and name in ICON_COLUMNS) or (own_dark and name in DARK_COLUMNS):
            return getattr(row, name) or ''
        mine = getattr(row, name) if row is not None else None
        return getattr(default, name) if _inherits(mine) else mine
    return {name: value(name) for name in models.TENANT_COLUMNS}


@cache.memoize(timeout=300, make_name=shaped_memo_name)
def _effective(site_domain_id: int | None, is_default: bool) -> dict:
    """The memoised part of `effective`, keyed by plain values."""
    return resolve(None if is_default else own_config(site_domain_id), models.default_config())


def effective(domain) -> dict:
    """What domain `domain` (a DomainInfo or a SiteDomain row) is configured with: every TENANT_COLUMNS value,
    inherited ones filled in. Memoised per domain; `storefront.clear_domain_cache` clears it."""
    return _effective(domain.id, domain.is_default)


def checks_addresses(domain) -> bool:
    """Whether members of `domain` must prove their email address. Ask it of a member's home domain, never of the one the
    request is on, or using a laxer domain would be a way round it."""
    return effective(domain)['email_verification'] is not False


def clear() -> None:
    """Forget every domain's memoised configuration. `storefront.clear_domain_cache` calls it; use that instead."""
    cache.delete_memoized(_effective)


def here(name: str):
    """`name` as the domain the request is on has it; outside a request (a Celery task), as the primary domain has it,
    the storefront outside a request. For code that reads a setting about what the user in front of it does or sees, and
    may run without `g.site`.
    """
    import app.storefront as storefront   # cycle: storefront imports this module
    return effective(storefront.current_storefront())[name]


def every_domains(name: str) -> list:
    """`name` as each domain has it: the default domain's, then each sister's."""
    import app.storefront as storefront   # cycle: storefront imports this module
    return [getattr(models.default_config(), name),
            *(effective(row)[name] for row in storefront.domain_rows() if not row.is_default)]


def any_domain(name: str) -> bool:
    """The storage rule for content that switch `name` lets a domain show (NSFW, NSFL): it is stored when any domain
    shows it. Each domain then shows it, or hides it, by its own switch.
    """
    return any(bool(value) for value in every_domains(name))


def every_domain(name: str) -> bool:
    """The storage rule for a filter that drops incoming content (a gif reply, a "this" comment, a chan image): it is
    dropped only when every domain has the filter on, as a domain without it would show what was dropped."""
    return all(bool(value) for value in every_domains(name))


class DefaultChange(NamedTuple):
    """What making `new` the default domain in place of `old` would do. `refusal` says why it cannot be done, or is
    None. `blanks` are the old default's settings it cannot keep: blank there, they become the new one's. `changes`
    pairs each other domain whose inherited settings change with those settings' names.
    """
    old: models.SiteDomain | None
    new: models.SiteDomain
    refusal: str | None
    blanks: list[str]
    changes: list[tuple[str, list[str]]]


def _differing(before: dict, after: dict) -> list[str]:
    """The names of the settings that differ between two resolved configurations."""
    return [name for name in models.TENANT_COLUMNS if before[name] != after[name]]


def default_change(new: models.SiteDomain) -> DefaultChange:
    """Making `new` the default domain, worked out and not done: its values (its own over the default domain's)
    become the row with no domain, the old default's become its own row, and every other domain's blank settings are
    then the new default's. A text the old default leaves blank has no way to stay blank on a sister, and is
    listed in `blanks`."""
    rows = db.session.query(models.SiteDomain).order_by(models.SiteDomain.id).all()
    old = next((row for row in rows if row.is_default), None)
    default = models.default_config()
    before = resolve(None, default)
    after = resolve(new.own_config, default)
    new_default = SimpleNamespace(**after)
    others = [row for row in rows if row is not old and row is not new]
    changes = [(row.domain, names) for row in others
               if (names := _differing(resolve(row.own_config, default), resolve(row.own_config, new_default)))]
    blanks = _differing(before, resolve(SimpleNamespace(**before), new_default))
    return DefaultChange(old, new, _refusal(old, new, others, new_default), blanks, changes)


def _refusal(old, new, others, new_default) -> str | None:
    """Why `new` may not become the default domain, or None when it may."""
    if old is None or db.session.get(models.Site, 1) is None:
        return _('No domain is the default domain yet: the site has no primary domain row.')
    if new is old:
        return _('%(domain)s is already the default domain.', domain=new.domain)
    if new.is_onion:
        return _('An onion domain cannot be the default domain: off the onion it is invisible, admins included, so its '
                 'settings could not be changed from anywhere else.')
    if db.session.query(MemberSite.id).filter_by(site_domain_id=new.id).first() is not None:
        return _('%(domain)s is a member site, so it cannot be the default domain. Unlink it from its member first.',
                 domain=new.domain)
    # A federating domain may not come to require login, by its own value or the default domain's
    locked = [row.domain for row in others if row.federates and not effective(row)['private_instance'] and
              resolve(row.own_config, new_default)['private_instance']]
    if locked:
        return _('%(new)s requires login, and %(domains)s would inherit that: a domain that federates cannot come to '
                 'require login. Set who may read on those domains first.', new=new.domain, domains=', '.join(locked))
    return None


def make_default(new: models.SiteDomain) -> DefaultChange:
    """Make `new` the default domain: the row with no domain takes its values, the old default's values become
    the old default's own row, `new`'s own row goes, and Site names `new` (None when it is the primary). Every domain
    keeps what it showed except where `blanks` and `changes` say. Raises ValueError when it is refused; the caller
    commits, which clears every domain's memoised values."""
    change = default_change(new)
    if change.refusal is not None:
        raise ValueError(change.refusal)
    default = models.default_config()
    kept = change.old.own_config or models.DomainConfig()
    for name in (*models.TENANT_COLUMNS, *models.OWN_COLUMNS):
        setattr(kept, name, getattr(default, name))
    values = resolve(new.own_config, default)
    for name in models.TENANT_COLUMNS:
        setattr(default, name, values[name])
    for name, unset in models.OWN_COLUMNS.items():
        own = getattr(new.own_config, name) if new.own_config is not None else None
        setattr(default, name, unset if own is None else own)
    new.own_config = None   # deleted with the flush (delete-orphan)
    change.old.own_config = kept
    db.session.get(models.Site, 1).default_domain_id = None if new.is_primary else new.id
    db.session.flush()
    return change


class SiteView:
    """The request's `g.site`: `Site`'s instance-wide columns with the request's domain's configuration over them, read
    by the names `Site` had. A plain object, never in the session: writing to it changes this request alone."""

    def __init__(self, instance: dict, tenant: dict):
        self.__dict__.update(instance)
        self.__dict__.update(tenant)

    def __getattr__(self, name):
        """Site's methods (its admins, its activity counts): looked up when called, as app.models imports this module
        before it defines Site. None of them reads a column.
        """
        if name in _SITE_METHODS:
            method = getattr(models.Site, name)
            return method if name in _STATIC_METHODS else method.__get__(self)
        raise AttributeError(name)


_STATIC_METHODS = frozenset({'admins', 'listed_role_holders'})
_SITE_METHODS = _STATIC_METHODS | frozenset({
    'active_now', 'active_daily', 'active_weekly', 'active_monthly', 'active_6monthly', 'all_active_6monthly',
    'all_active_monthly', 'all_active_weekly', 'all_active_daily'})


def site_view(instance: dict, domain) -> SiteView:
    """`g.site` for a request on `domain`: `instance`, `Site`'s columns as `get_site_as_dict` gives them, with
    `domain`'s configuration over them. Registration is closed while joining the domain is stopped."""
    view = SiteView(instance, effective(domain))
    if domain.joining_stopped:
        view.registration_mode = 'Closed'
    return view


_CHANGED = 'domain_config_changed'


@event.listens_for(Session, 'after_flush')
def _note_a_change(session, flush_context):
    """A flush that writes a domain's configuration, a domain row or a member site: its memoised values go when it
    commits."""
    if any(isinstance(row, (models.DomainConfig, models.SiteDomain, MemberSite))
           for row in (*session.new, *session.dirty, *session.deleted)):
        session.info[_CHANGED] = True


@event.listens_for(Session, 'after_commit')
def _clear_after_a_change(session):
    """Clears the memoised values only once the change is committed, so no other worker can memoise the old ones again.
    """
    if session.info.pop(_CHANGED, False):
        import app.storefront as storefront   # cycle: storefront imports this module
        storefront.clear_domain_cache()


@event.listens_for(Session, 'after_rollback')
def _forget_a_change(session):
    """A rolled back change left the memoised values right."""
    session.info.pop(_CHANGED, None)
