"""What admins change, written to the modlog for admins only.

Settings: a page takes `settings_snapshot()` before it saves and passes it to `log_settings_changes()` after, which
writes one entry naming each value that changed, old → new; for a secret or a long value it says only that it changed. A
snapshot is plain values, so it holds across the commits `set_setting` makes on the way.

Rows: `row_snapshot()` and `row_changes()` do the same for one row, for an instance's or a CMS page's edit.

The federation page's lists: `sync_blocklist()` and `sync_allowlist()` change only what the text changed, so the other
blocks keep their reason, author and date, and log each domain added or removed. A blocklist line may carry its reason
after a `#`.
"""
from __future__ import annotations

import json

from flask_babel import _
from sqlalchemy import inspect as sa_inspect

from app.extensions import cache, db
from app.models import AllowedInstances, BannedInstances, DefederationSubscription, DomainConfig, Settings, Site, \
    SiteDomain, User
from app.utils import add_to_modlog, inbox_domain, instance_allowed, instance_banned

SHOWN_LENGTH = 60
REASON_LENGTH = 256    # BannedInstances.reason
NOT_SHOWN = ('key', 'secret', 'password', 'token')   # columns whose values never go into the log
IGNORED = {('site', 'updated')}


def _row(obj) -> dict:
    """A row's column values by attribute name, relationships left out."""
    return {attr.key: getattr(obj, attr.key) for attr in sa_inspect(obj).mapper.column_attrs}


def _decoded(value):
    """A stored setting's value, decoded from JSON when it is JSON."""
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def settings_snapshot() -> dict:
    """Every stored setting as {(where, name): value}."""
    snapshot = {}
    site = db.session.get(Site, 1)
    if site is not None:
        snapshot.update({('site', name): value for name, value in _row(site).items()})
    rows = SiteDomain.query.all()
    domains = {row.id: row.domain for row in rows}
    for row in rows:
        snapshot.update({(f'domain {row.domain}', name): value for name, value in _row(row).items()})
    for config in DomainConfig.query.all():
        where = 'default domain' if config.site_domain_id is None else f'domain {domains.get(config.site_domain_id)}'
        snapshot.update({(where, name): value for name, value in _row(config).items()
                         if name not in ('id', 'site_domain_id')})
    for setting in Settings.query.all():
        snapshot[('setting', setting.name)] = _decoded(setting.value)
    snapshot[('federation', 'defederation subscriptions')] = \
        sorted(row.domain for row in DefederationSubscription.query.all())
    return snapshot


def _blank(value) -> bool:
    """Whether a value counts as unset: None and '' are the same to an admin."""
    return value is None or value == ''


def _shown(name: str, value) -> str:
    """`value` as the log shows it, or '' for one too long to show."""
    if _blank(value):
        return _('(blank)')
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if len(text) > SHOWN_LENGTH:
        return ''
    return text


def setting_changes(before: dict, after: dict) -> list[str]:
    """Each value that differs, as 'where name: old → new', or 'where name changed' for a secret or a long one."""
    changes = []
    for key in sorted(set(before) | set(after), key=str):
        old_value, new_value = before.get(key), after.get(key)
        if key in IGNORED or old_value == new_value or (_blank(old_value) and _blank(new_value)):
            continue   # a setting stored for the first time as blank was blank before
        where, name = key
        label = name if where in ('site', 'default domain', 'setting', 'federation', 'row') else f'{where} {name}'
        old, new = _shown(name, old_value), _shown(name, new_value)
        if any(word in name.lower() for word in NOT_SHOWN) or not old or not new:
            changes.append(_('%(name)s changed', name=label))
        else:
            changes.append(f'{label}: {old} → {new}')
    return changes


def log_settings_changes(actor: User, page: str, link: str, before: dict, site_domain_id: int | None = None) -> list:
    """One admin-only modlog entry for what a save of `page` changed since `before`; none when nothing did."""
    changes = setting_changes(before, settings_snapshot())
    if changes:
        add_to_modlog('edit_settings', actor=actor, reason='; '.join(changes), link=link, link_text=page,
                      site_domain_id=site_domain_id)
    return changes


def row_snapshot(obj) -> dict:
    """One row's values, keyed for `row_changes`."""
    return {('row', name): value for name, value in _row(obj).items()}


def row_changes(before: dict, obj, ignored=()) -> list[str]:
    """What changed on `obj` since `row_snapshot` took `before`, as `setting_changes` says it; `ignored` columns
    (bookkeeping, or a copy of another column) are left out."""
    after = row_snapshot(obj)
    return [change for change in setting_changes(before, after)
            if change.split(':')[0].removesuffix(' changed') not in ignored]


def parse_list(text: str) -> dict[str, str]:
    """A textarea's domains, normalised as the lookups normalise them, each with the reason after its `#` (or '').
    A domain listed twice keeps its first line."""
    listed = {}
    for line in (text or '').split('\n'):
        domain, _hash, reason = line.partition('#')
        if domain.strip():
            listed.setdefault(inbox_domain(domain.strip()), reason.strip()[:REASON_LENGTH])
    return listed


def blocklist_text() -> str:
    """The local blocks as the federation page shows them: one per line, a reason after `#`."""
    rows = BannedInstances.query.filter(BannedInstances.subscription_id == None).order_by(BannedInstances.id)
    return '\n'.join(f'{row.domain}  # {row.reason}' if row.reason else row.domain for row in rows)


def allowlist_text() -> str:
    """The allowed instances as the federation page shows them, one per line."""
    return '\n'.join(row.domain for row in AllowedInstances.query.order_by(AllowedInstances.id))


def sync_blocklist(text: str, actor: User) -> tuple[list, list, list]:
    """Make the local blocks what `text` lists; returns the domains (added, removed, given a new reason)."""
    listed = parse_list(text)
    rows = BannedInstances.query.filter(BannedInstances.subscription_id == None).order_by(BannedInstances.id).all()
    kept, added, removed, changed = set(), [], [], []
    for row in rows:
        if row.domain not in listed or row.domain in kept:
            db.session.delete(row)
            if row.domain not in listed and row.domain not in removed:
                removed.append(row.domain)
            continue
        kept.add(row.domain)
        if listed[row.domain] != (row.reason or ''):
            row.reason = listed[row.domain] or None
            changed.append(row.domain)
    for domain, reason in listed.items():
        if domain not in kept:
            db.session.add(BannedInstances(domain=domain, reason=reason or None, initiator=actor.user_name))
            added.append(domain)
    db.session.commit()
    for domain in added + removed:
        cache.delete_memoized(instance_banned, domain)
    for domain in added:
        add_to_modlog('defederate', actor=actor, reason=listed[domain], link_text=domain)
    for domain in removed:
        add_to_modlog('undo_defederate', actor=actor, link_text=domain)
    for domain in changed:
        add_to_modlog('edit_defederation', actor=actor, reason=listed[domain], link_text=domain)
    return added, removed, changed


def sync_allowlist(text: str, actor: User) -> tuple[list, list]:
    """Make the allowlist what `text` lists; returns the domains (added, removed)."""
    listed = parse_list(text)
    kept, added, removed = set(), [], []
    for row in AllowedInstances.query.order_by(AllowedInstances.id).all():
        if row.domain not in listed or row.domain in kept:
            db.session.delete(row)
            if row.domain not in listed and row.domain not in removed:
                removed.append(row.domain)
            continue
        kept.add(row.domain)
    for domain in listed:
        if domain not in kept:
            db.session.add(AllowedInstances(domain=domain))
            added.append(domain)
    db.session.commit()
    for domain in added + removed:
        cache.delete_memoized(instance_allowed, domain)
    for domain in added:
        add_to_modlog('allow_instance', actor=actor, link_text=domain)
    for domain in removed:
        add_to_modlog('disallow_instance', actor=actor, link_text=domain)
    return added, removed
