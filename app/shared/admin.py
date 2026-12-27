"""What an admin does, for the web's admin pages and every API that maps an admin endpoint onto them (owner
instruction 2026-11-30: one write, one permission check, whichever way it is asked).

Each function takes the acting person (`actor`) instead of reading the session, so a token's person acts as the
signed-in admin does. Each list is what the web's admin page lists the person: the RBAC permission the page asks
(app/permissions.py), narrowed to the domains they hold it on, with nothing hidden on this storefront
(app/local_only.py)."""
from urllib.parse import urlsplit

from sqlalchemy import desc, or_, select

from app.extensions import db
from app.admin.audit import allowlist_text, blocklist_text, log_settings_changes, parse_list, row_changes, \
    row_snapshot, settings_snapshot, sync_allowlist, sync_blocklist
from app.admin.util import switch_to_silenced, switch_to_unsilenced
from app.admin.scope import Scope
from app.auth.util import random_token
from app.constants import POST_STATUS_PUBLISHED, REPORT_STATUS_FILTERS
from app.local_only import found_here, reporter_hidden_here, without_hidden_reports, without_local_only, \
    without_local_only_actors
from app.visibility import visible_to_clause
from app.models import AllowedInstances, BannedInstances, DefederationSubscription, Instance, Post, PostReply, Report, User, UserRegistration
from app.permissions import domains_for, may_act_on_user, user_access
from app.shared.registration import pending_application
from app.storefront import primary_domain, domain_by_id, federating_base, instance_id_of
from app.storefront_links import canonicalise_text
from app.utils import add_to_modlog, download_defeds, finalize_user_setup, markdown_to_html



def scope_of(permission: str, actor: User) -> Scope | None:
    """`actor`'s reach for `permission`, as the admin pages filter their lists by it (app.admin.scope); None when they
    hold it nowhere, which the page refuses."""
    scope = Scope(domains_for(permission, actor.id), [], None)
    return scope if scope.held else None


# Registration applications (the approve registrations page; 'approve registrations' on the applicant's home): the
# decisions themselves are app.shared.registration's

def applications(actor: User):
    """The applications `actor` approves, of accounts homed on the domains they approve for, none hidden here; None
    when they approve none."""
    scope = scope_of('approve registrations', actor)
    if scope is None:
        return None
    return without_local_only_actors(UserRegistration.query.join(User, User.id == UserRegistration.user_id)
                                     .filter(scope.clause(User.site_domain_id)), User, True)


def may_decide_application(actor: User, applicant: User) -> bool:
    return user_access('approve registrations', actor.id, on=applicant)


# Accounts (the admin users page; 'administer all users', 'ban users')

def accounts(actor: User):
    """The accounts the admin users page lists `actor` (not deleted, homed where they administer users, none hidden
    here); None when they administer none."""
    scope = scope_of('administer all users', actor)
    if scope is None:
        return None
    return without_local_only_actors(User.query.filter(User.deleted.is_(False))
                                     .filter(scope.clause(User.site_domain_id)), User, True)


def may_administer(actor: User, person: User) -> bool:
    """Whether `actor` administers `person` as the users page lets them: 'administer all users' on the person's home
    domain, and only an admin acts on an admin (RB6)."""
    return may_act_on_user(actor, person, 'administer all users')


def shows_email(actor: User, person: User, held: set[str]) -> bool:
    """Whether an admin view shows `actor` the e-mail address of `person` and the answer of their application, as
    the web's admin pages do: to whoever administers the account ('administer all users' on the person's home domain:
    the users page and its edit page), among `held`, the permissions the asking token may use. A report's reporter
    may be homed where the actor administers nobody, so it is asked of each person shown."""
    return person.is_local() and 'administer all users' in held and \
        user_access('administer all users', actor.id, on=person)


def shows_address(actor: User, person: User, held: set[str]) -> bool:
    """Whether an admin view shows `actor` the address `person` signed in from: to whoever may see account details
    on the person's home domain ('view user details', the page listing the accounts sharing it), among `held`."""
    return person.is_local() and bool(person.ip_address) and 'view user details' in held and \
        user_access('view user details', actor.id, on=person)


def may_delete_account(actor: User, person: User) -> bool:
    """The users page's delete: never the first account, and only by someone who administers this one."""
    return person.id != 1 and may_administer(actor, person)


# Reports (the admin reports queue; 'administer all users')

def reports(actor: User, status: str = 'open'):
    """The reports the admin queue lists `actor` in `status` (REPORT_STATUS_FILTERS, 'closed': resolved or ignored,
    or 'any'), newest first, none about a row hidden here; None when they administer users nowhere."""
    closed = REPORT_STATUS_FILTERS['resolved'] + REPORT_STATUS_FILTERS['ignored']
    states = {'closed': closed, 'any': REPORT_STATUS_FILTERS['open'] + closed}.get(status) or \
        REPORT_STATUS_FILTERS.get(status)
    scope = scope_of('administer all users', actor)
    if scope is None or states is None:
        return None
    return without_hidden_reports(Report.query.filter(Report.status.in_(states), scope.report_clause())) \
        .order_by(desc(Report.id))


def report_of(actor: User, report_id: int, status: str | None = None) -> Report | None:
    """One report the queue shows `actor` (of any state, or of `status`), or None: one outside their reach, about a
    row hidden here, or none at all, alike. One filed by an account hidden here is shown, without its reporter
    (`shown_reporter`)."""
    found = None
    for state in ([status] if status else REPORT_STATUS_FILTERS):
        listed = reports(actor, state)
        if listed is not None and (found := listed.filter(Report.id == report_id).first()) is not None:
            break
    return found


def account_named(raw) -> User | None:
    """The account an admin list's id filter names (a reporter, a report's target, ...), or None: an id that is no
    id, names nobody, or names an account hidden here, alike, so a filter by a hidden account's id answers as one by
    an id nobody holds (security review 2026-11-30). A list filtered by None is empty."""
    raw = str(raw if raw is not None else '')
    if not raw.isdigit() or int(raw) > 2 ** 31 - 1:
        return None
    return found_here(User, int(raw))


def about_account(account_id: int):
    """A report about the account `account_id`: of the account itself, or of a post or comment of theirs (0 for
    nobody's, which no report is about)."""
    return or_(Report.suspect_user_id == account_id,
               Report.suspect_post_id.in_(select(Post.id).where(Post.user_id == account_id)),
               Report.suspect_post_reply_id.in_(select(PostReply.id).where(PostReply.user_id == account_id)))


def shown_reporter(report: Report) -> User | None:
    """The account a report view names as its reporter: None for none, or for one hidden here, which the web's queue
    shows as the note alone (app.local_names.reporter_link) and alpha's views as a neutral person. The report itself
    stays listed, as on the web."""
    if not report.reporter_id or reporter_hidden_here(report):
        return None
    return db.session.get(User, report.reporter_id)


# The federation page's lists ('change instance settings'): the blocklist and the allowlist

def may_change_federation(actor: User) -> bool:
    return user_access('change instance settings', actor.id)


def instance_blocks():
    """The blocks the federation page lists, made by a local admin (a subscription's are its own), as a query."""
    return BannedInstances.query.filter(BannedInstances.subscription_id.is_(None))


def instance_allows():
    return AllowedInstances.query


def _as_text(listed: dict) -> str:
    return '\n'.join(f'{domain}  # {reason}' if reason else domain for domain, reason in listed.items())


def normalised_domain(raw) -> str | None:
    """A domain as the federation page keeps it, or None for anything that is not one domain."""
    if not isinstance(raw, str) or not raw.strip() or any(mark in raw.strip() for mark in ' \t\n#'):
        return None
    return next(iter(parse_list(raw.strip())))


def block_instance(actor: User, domain: str, reason: str = '') -> None:
    """`domain` on the blocklist with `reason` (a new block, or a block given a new reason), as the federation page's
    save makes it (sync_blocklist: its modlog entry and its cache)."""
    listed = parse_list(blocklist_text())
    listed[domain] = reason.strip().replace('\n', ' ')
    sync_blocklist(_as_text(listed), actor)


def unblock_instance(actor: User, domain: str) -> None:
    listed = parse_list(blocklist_text())
    listed.pop(domain, None)
    sync_blocklist(_as_text(listed), actor)


def allow_instance(actor: User, domain: str) -> None:
    listed = parse_list(allowlist_text())
    listed[domain] = ''
    sync_allowlist(_as_text(listed), actor)


def disallow_instance(actor: User, domain: str) -> None:
    listed = parse_list(allowlist_text())
    listed.pop(domain, None)
    sync_allowlist(_as_text(listed), actor)


# Adding an account (the admin's add user page; 'administer all users' on the domain, app.admin.scope)

def fill_new_account(user: User, form) -> None:
    """The add user form's (AddUserForm, validated) name, password, address, bio and flags on a new `user`, before the
    page adds its pictures. Every way an admin adds an account comes through here and `save_new_account`."""
    user.user_name = form.user_name.data
    user.title = form.user_name.data
    user.set_password(form.password.data)
    user.verification_token = random_token(16)
    link_base = federating_base(domain_by_id(form.site_domain.data) if form.site_domain.data else primary_domain())
    user.about = canonicalise_text(form.about.data, link_base)   # on the new account's federating base (C3)
    user.email = form.email.data
    user.about_html = markdown_to_html(form.about.data, link_base=link_base)
    user.matrix_user_id = form.matrix_user_id.data
    user.bot = form.bot.data
    user.reposter = form.reposter.data


def save_new_account(user: User, form) -> User:
    """The rest of the form's settings, the account homed on the form's domain, saved and set up."""
    user.newsletter = form.newsletter.data
    user.ignore_bots = form.ignore_bots.data
    user.hide_nsfw = form.hide_nsfw.data
    user.hide_nsfl = form.hide_nsfl.data
    # AddUserForm has declared both of these since it was written and the page set neither, so an admin who ticked
    # "Banned" got an active account and an admin who ticked "Email address is verified" got an unverified one.
    user.banned = form.banned.data
    user.verified = form.verified.data
    home = domain_by_id(form.site_domain.data) if form.site_domain.data else primary_domain()
    user.instance_id = instance_id_of(home)
    user.site_domain_id = home.id
    db.session.add(user)
    db.session.commit()
    finalize_user_setup(user)
    return user


# Defederation subscriptions: another server's list of the servers it blocks, whose bans this site takes on (the
# federation page's field; PeerTube's server blocklist subscriptions) -------------------------------------------------

def subscription_domain(raw) -> str | None:
    """The server a subscription names, from its domain or an http(s) URL on it, in the federation page's one normal
    form (`normalised_domain`); None for anything else."""
    if isinstance(raw, str) and '://' in raw:
        try:
            parts = urlsplit(raw.strip())
            host = parts.hostname
        except ValueError:   # an unclosed IPv6 bracket
            return None
        if parts.scheme not in ('http', 'https') or not host:
            return None
        raw = host
    return normalised_domain(raw)


def defederation_subscriptions():
    return DefederationSubscription.query.order_by(DefederationSubscription.id)


def _drop_subscription(row: DefederationSubscription) -> None:
    BannedInstances.query.filter(BannedInstances.subscription_id == row.id).delete()
    db.session.delete(row)


def subscribe_defederation(actor: User, domain: str) -> DefederationSubscription:
    """A subscription to `domain`'s list (normalised; the caller has refused one held already), its bans downloaded
    as the federation page's save downloads them, and the save's modlog entry."""
    before = settings_snapshot()
    row = DefederationSubscription(domain=domain)
    db.session.add(row)
    db.session.commit()
    log_settings_changes(actor, 'Federation', 'admin/federation', before)
    download_defeds(row.id, row.domain)
    return row


def unsubscribe_defederation(actor: User, row: DefederationSubscription) -> None:
    """The subscription gone, and every ban it brought with it."""
    before = settings_snapshot()
    _drop_subscription(row)
    db.session.commit()
    log_settings_changes(actor, 'Federation', 'admin/federation', before)


def sync_defederation_subscriptions(text: str) -> list[str]:
    """The federation page's field saved: one subscription per line. A line no longer listed loses its subscription
    and its bans, a new one is added, and every list is downloaded again (each replacing its own bans). The lines that
    name no server are returned, and nothing is subscribed for them."""
    wanted, refused = [], []
    for line in (text or '').split('\n'):
        if line.strip():
            domain = subscription_domain(line.strip())
            if domain is None:
                refused.append(line.strip())
            elif domain not in wanted:
                wanted.append(domain)
    held = {}
    for row in defederation_subscriptions().all():
        domain = subscription_domain(row.domain)
        if domain in wanted and domain not in held:
            row.domain = domain
            held[domain] = row
        else:
            _drop_subscription(row)
    added = []
    for domain in wanted:
        if domain not in held:
            row = DefederationSubscription(domain=domain)
            db.session.add(row)
            added.append(row)
    db.session.commit()
    for row in held.values():
        download_defeds(row.id, row.domain, replace=True)
    for row in added:
        download_defeds(row.id, row.domain)
    return refused


# An instance silenced, and an address marked checked: the instance and user edit pages' writes ----------------------

def set_instance_silenced(instance: Instance, silenced: bool, trusted: bool | None = None) -> None:
    """The instance edit page's silencing, uncommitted: silenced, its communities leave All and Popular (and their
    topic); lifted, they come back to All, and to Popular when the instance is trusted (`trusted`, by default its
    own)."""
    trusted = instance.trusted if trusted is None else trusted
    if silenced and not instance.silenced:
        switch_to_silenced(instance.id)
    elif not silenced and instance.silenced:
        switch_to_unsilenced(instance.id, trusted)
    instance.silenced = silenced


def silence_instance(actor: User, instance: Instance, silenced: bool) -> None:
    """`set_instance_silenced`, committed, with the edit page's modlog entry for what changed."""
    before = row_snapshot(instance)
    set_instance_silenced(instance, silenced)
    db.session.commit()
    changes = row_changes(before, instance)
    if changes:
        add_to_modlog('edit_instance', actor=actor, reason='; '.join(changes),
                      link=f'admin/instance/{instance.id}/edit', link_text=instance.domain)


APPLICATION_WAITING = 'Its registration application is still waiting for a decision'


class VerifyRefused(Exception):
    pass


def set_verified(person: User, verified: bool) -> None:
    """The user edit page's "Email address is verified", uncommitted: an account checked for the first time is set up
    as a confirmed sign-up is (`finalize_user_setup`). Never while its registration application waits: setting it up
    would skip the queue (VerifyRefused). Every admin path checks an address through here."""
    if verified and not person.verified:
        if pending_application(person):
            raise VerifyRefused(APPLICATION_WAITING)
        finalize_user_setup(person)
    person.verified = verified


# Posts: what the content page reads ('administer communities pages', on the posts' communities' domains) ----------

def content_posts(actor: User):
    """The posts the content page could list `actor`: published, not deleted, open to anyone (followers-only and
    direct ones are their readers' alone, as the page leaves them out), none hidden here, in the communities of the
    domains they hold the page's permission on; None when they hold it nowhere."""
    scope = scope_of('administer communities pages', actor)
    if scope is None:
        return None
    posts = Post.query.filter(Post.deleted.is_(False), Post.status == POST_STATUS_PUBLISHED,
                              visible_to_clause(Post, None), scope.community_clause(Post.community_id))
    return without_local_only(posts, Post, True)
