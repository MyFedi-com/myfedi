"""What becomes of a member site when its owner stops paying: active, frozen, then kept.

`flask send-queue` runs `advance_member_sites` beside the removal of expired roles, so a site freezes when its owner's
role ends, not a day later. A freeze takes the site's administration alone: the domain's other members read, post and
renew as before, and nobody new joins (`DomainInfo.joining_stopped`). An owner who subscribes again has it back. One who
does not by its last day loses it, and the instance's own admins run it (KEPT); but the name is the member's where they
cancelled or brought it themselves, so that site stays frozen and staff are told. Linking a site is app.member_sites'.
"""
from datetime import datetime, timedelta
from typing import NamedTuple

from flask import current_app
from flask_babel import _, force_locale
from sqlalchemy import select

from app.constants import NOTIF_DEFAULT
from app.email import send_member_site_email
from app.extensions import db
from app.models import ModLog, Notification, RoleGrant, SiteDomain, User, utcnow
from app.permission_cache import permissions_changed
from app.permissions import user_access
from app.tables.domain_check import is_proved
from app.tables.member_sites import ACTIVE, CANCELLED, FROZEN, KEPT, UNPAID, MemberSite, SiteRefused
from app.tables.payments import MemberSubscription, Offer
from app.tier_roles import role_names_changed, sync_tier_roles
from app.utils import add_to_modlog, get_recipient_language, get_setting, recipients_for

FREEZE_SETTING = 'member_site_freeze_days'
DEFAULT_FREEZE_DAYS = 30
ENDING_DAYS = 7
SUBSCRIPTION_PAGE = '/user/settings/subscription'
DOMAINS_PAGE = '/admin/domains'
# The stages of a freeze that its owner is told of, and what staff alone are told of besides
STARTED, ENDING, ENDED, RESTORED = 'started', 'ending', 'ended', 'restored'


def freeze_days() -> int:
    """How many days a site stays frozen before the instance keeps it, from the instance's setting."""
    value = get_setting(FREEZE_SETTING, DEFAULT_FREEZE_DAYS)
    return value if isinstance(value, int) and value > 0 else DEFAULT_FREEZE_DAYS


def _pays_for_site(owner: User) -> bool:
    """Whether the owner's subscriptions give them a site now."""
    return not owner.banned and not owner.deleted and db.session.execute(
        select(MemberSubscription.id).join(Offer, Offer.id == MemberSubscription.offer_id)
        .where(MemberSubscription.user_id == owner.id, MemberSubscription.status == 'active', Offer.includes_site)
        .limit(1)).first() is not None


def _reason(owner: User | None) -> str:
    """Why the site has ended. Somebody banned, or deleted by an admin, counts as not paying. A member who closed their
    own account cancelled; so did one whose last subscription with a site was ended by their own choice, or who has none
    because the offer itself lost its site, which is no fault of theirs."""
    if owner is None:
        return UNPAID
    if owner.banned or owner.deleted:
        return CANCELLED if owner.deleted_by == owner.id else UNPAID
    last = db.session.execute(
        select(MemberSubscription).join(Offer, Offer.id == MemberSubscription.offer_id)
        .where(MemberSubscription.user_id == owner.id, MemberSubscription.status == 'ended', Offer.includes_site)
        .order_by(MemberSubscription.ended_at.desc(), MemberSubscription.id.desc()).limit(1)).scalar()
    return CANCELLED if last is None or last.cancelled_at is not None else UNPAID


def _stage(site: MemberSite, now: datetime) -> str:
    """The stage a frozen site has reached. A freeze no longer than ENDING_DAYS has no warning of its own: its first
    notice is one."""
    today = now.date()
    if today > site.last_day:
        return ENDED
    warns = (site.last_day - site.frozen_at.date()).days > ENDING_DAYS
    return ENDING if warns and today >= site.last_day - timedelta(days=ENDING_DAYS) else STARTED


class News(NamedTuple):
    """What the owner is told: a notification's title, and the text of the email that says it in full."""
    title: str
    paragraphs: list[str]


def _afterwards(site: MemberSite) -> str:
    """What happens to the site if its owner does not subscribe again by the last day, for its owner."""
    if site.own_name:
        return _('After that our admins run the site for its members, for as long as the name points here. The name '
                 'stays yours.')
    if site.ended_because == CANCELLED:
        return _('After that we hand the name over to you.')
    return _('After that we keep the name, and our admins run the site.')


def owner_news(site: MemberSite, domain: str, owner: User, stage: str) -> News:
    """What `owner` is told when the site reaches `stage`, in the locale the caller has forced."""
    date = site.last_day.isoformat()
    recorded = _('We have recorded that you cancelled your subscription.') if site.ended_because == CANCELLED else \
        _('We have recorded that your subscription was not paid.')
    if stage == ENDED:
        if site.own_name:
            what = _('Our admins run %(domain)s now, for as long as the name points here. The name stays yours.',
                     domain=domain)
        elif site.ended_because == CANCELLED:
            what = _('The name %(domain)s is to be handed over to you. We will be in touch about it.', domain=domain)
        else:
            what = _('We keep the name %(domain)s now, and our admins run the site.', domain=domain)
        return News(_('The time to take %(domain)s back has passed.', domain=domain), [
            _('%(date)s was the last day to subscribe again and go on running %(domain)s.', date=date, domain=domain),
            what])
    if owner.banned:
        return News(_('%(domain)s is frozen, because your account is banned.', domain=domain), [
            _('Your account is banned, so you no longer administer %(domain)s. If the ban is lifted by %(date)s and '
              'your subscription goes on, you administer it again.', domain=domain, date=date), _afterwards(site)])
    if stage == ENDING:
        title = _('%(date)s is the last day to renew and go on running %(domain)s.', date=date, domain=domain)
    else:
        title = _('%(domain)s is frozen. Renew by %(date)s to run it again.', domain=domain, date=date)
    return News(title, [
        _('Your subscription has ended, so you no longer administer %(domain)s. Its members carry on as before, and '
          'nobody new can join.', domain=domain),
        _('Subscribe again by %(date)s and you administer it again.', date=date), _afterwards(site),
        recorded + ' ' + _('If that is wrong, tell us before then.')])


def _staff_title(site: MemberSite, domain: str, owner: User | None, stage: str) -> str:
    """What the holders of `manage domains` are told, in the locale the caller has forced."""
    name = owner.user_name if owner is not None else _('somebody whose account is gone')
    if stage == RESTORED:
        return _('%(domain)s is run by %(name)s again.', domain=domain, name=name)
    if stage == STARTED:
        why = _('cancelled') if site.ended_because == CANCELLED else _('not paid')
        return _('%(domain)s, run by %(name)s, is frozen until %(date)s: %(why)s.', domain=domain, name=name,
                 date=site.last_day.isoformat(), why=why)
    if site.own_name:
        return _('%(domain)s is yours to run while the name points here: it belongs to %(name)s.', domain=domain,
                 name=name)
    if site.ended_because == CANCELLED:
        return _('%(domain)s is to be handed over to %(name)s, who cancelled.', domain=domain, name=name)
    return _('%(domain)s is yours to run and to keep: %(name)s did not renew.', domain=domain, name=name)


def _notify(user: User, author_id: int, title: str, url: str, site: MemberSite, stage: str) -> None:
    """One notification, in the caller's transaction."""
    db.session.add(Notification(title=title[:150], url=url, user_id=user.id, author_id=author_id,
                                notif_type=NOTIF_DEFAULT, subtype=f'member_site_{stage}',
                                targets={'gen': '0', 'site_domain_id': site.site_domain_id}))
    user.unread_notifications = (user.unread_notifications or 0) + 1


def _tell(site: MemberSite, domain: str, owner: User | None, stage: str) -> News | None:
    """The notifications of `stage`, in the caller's transaction, so that no site changes unannounced. What the owner's
    email is to say, or None when they get none: they closed their account, or only staff are told of this stage."""
    if stage != ENDING:
        for staff in recipients_for('manage domains'):
            if owner is None or staff.id != owner.id:
                with force_locale(get_recipient_language(staff.id)):
                    title = _staff_title(site, domain, owner, stage)
                    _notify(staff, owner.id if owner is not None else staff.id, title, DOMAINS_PAGE, site, stage)
    if stage == RESTORED or owner is None or owner.deleted or owner.deleted_by == owner.id:
        return None
    with force_locale(get_recipient_language(owner.id)):
        news = owner_news(site, domain, owner, stage)
    _notify(owner, owner.id, news.title, SUBSCRIPTION_PAGE, site, stage)
    return news


def _record(action: str, site: MemberSite, domain: str, owner: User | None) -> None:
    """A modlog entry naming no actor, as nobody did it."""
    db.session.add(ModLog(type='admin', action=action, target_user_id=owner.id if owner is not None else None,
                          reason=f'{domain}: {site.ended_because}' if site.ended_because else domain,
                          link=f'u/{owner.link()}' if owner is not None else 'admin/domains',
                          link_text=owner.display_name() if owner is not None else domain, public=False,
                          site_domain_id=site.site_domain_id))


def _role_grants(site: MemberSite):
    """The unexpired grants of the site's role."""
    return [grant for grant in RoleGrant.query.filter_by(role_id=site.role_id)
            if grant.expires_at is None or grant.expires_at > utcnow()]


def _move(site: MemberSite, domain: str, owner: User | None, now: datetime) -> tuple[str | None, News | None]:
    """Take one site to the state it belongs in: the stage reached, or None when nothing changed, and what the owner's
    email is to say. The caller holds the row's lock, and commits."""
    good = owner is not None and not owner.banned and not owner.deleted
    if good:
        sync_tier_roles(owner)
        db.session.flush()
    if good and _pays_for_site(owner):
        if site.state == ACTIVE:
            return None, None
        site.state, site.ended_because, site.frozen_at, site.last_day, site.told = ACTIVE, None, None, None, None
        _record('restore_site', site, domain, owner)
        return RESTORED, _tell(site, domain, owner, RESTORED)
    if site.state == ACTIVE:
        grants = _role_grants(site)
        if good and grants:   # the grace after their subscription
            return None, None
        for grant in grants:
            db.session.delete(grant)
        site.state, site.frozen_at, site.ended_because = FROZEN, now, _reason(owner)
        site.last_day = now.date() + timedelta(days=freeze_days())
        _record('freeze_site', site, domain, owner)
    stage = _stage(site, now)
    keeps = stage == ENDED and site.ended_because == UNPAID and not site.own_name
    if site.told == stage and not keeps:
        return None, None
    news = _tell(site, domain, owner, stage)
    site.told = stage
    if keeps:
        site.state, site.kept_at, site.owner_id = KEPT, now, None
        _record('keep_site', site, domain, owner)
    return stage, news


def advance_site(site_id: int) -> bool:
    """`_move` one site in a transaction of its own, then send its owner's email. Whether its state changed. For a site
    whose owner's role may have to follow at once; advance_member_sites does them all every minute."""
    site = MemberSite.query.filter_by(id=site_id).with_for_update().populate_existing().first()
    if site is None or site.state == KEPT:
        db.session.rollback()
        return False
    owner = db.session.get(User, site.owner_id) if site.owner_id is not None else None
    domain = db.session.get(SiteDomain, site.site_domain_id).domain
    stage, news = _move(site, domain, owner, utcnow())
    last_day = site.last_day
    db.session.commit()
    if stage is None:
        return False
    if owner is not None:
        permissions_changed(owner.id)
        role_names_changed.send(owner)
    if news is not None and owner.email:
        try:
            with force_locale(get_recipient_language(owner.id)):
                send_member_site_email(owner, domain, news.title, news.paragraphs, last_day)
        except Exception as error:
            current_app.logger.error(f'member site {site_id}: no mail for account {owner.id}: {type(error).__name__}')
    return True


def advance_member_sites() -> int:
    """Freeze, warn about, restore and keep the member sites whose time has come, and answer how many changed. Safe to
    run twice. One site's failure is logged, and leaves the others to go ahead."""
    changed = 0
    ids = db.session.execute(
        select(MemberSite.id).where(MemberSite.state != KEPT).order_by(MemberSite.id)).scalars().all()
    for site_id in ids:
        try:
            changed += advance_site(site_id)
        except Exception as error:
            db.session.rollback()
            current_app.logger.error(f'member site {site_id} not advanced: {type(error).__name__}: {error}')
    return changed


def correct_reason(actor: User, site: MemberSite, reason: str) -> None:
    """Record that a frozen site ended for `reason` instead, which decides whose the name is: a member who cancels at
    their payment provider looks to us like one whose payment failed. The owner is told again, by the next
    `advance_member_sites`. For holders of `manage domains`. Raises SiteRefused, and commits."""
    if not user_access('manage domains', actor.id):
        raise SiteRefused(_('You may not change why a site is frozen.'))
    if site.state != FROZEN:
        raise SiteRefused(_('This site is not frozen.'))
    if site.ended_because == reason:
        return
    site.ended_because, site.told = reason, None
    db.session.commit()
    owner = db.session.get(User, site.owner_id) if site.owner_id is not None else None
    domain = db.session.get(SiteDomain, site.site_domain_id).domain
    add_to_modlog('correct_site_reason', actor=actor, target_user=owner, reason=f'{domain}: {reason}',
                  link=f'u/{owner.link()}' if owner else 'admin/domains',
                  link_text=owner.display_name() if owner else domain)


class OwnSite(NamedTuple):
    """A member's site as their Subscription page shows it. `ends` is when their role ends, while the grace after their
    subscription runs; `afterwards` what happens after `last_day`, while the site is frozen. `proved` is False while they
    still have to show that the name they brought is theirs, and do not administer it yet."""
    domain_id: int
    domain: str
    frozen: bool
    ends: datetime | None
    last_day: str | None
    passed: bool
    afterwards: str | None
    proved: bool = True


def own_site(user: User) -> OwnSite | None:
    """The site `user` runs, or ran until it froze; None for a member without one."""
    site = MemberSite.query.filter_by(owner_id=user.id).first()
    if site is None:
        return None
    domain = db.session.get(SiteDomain, site.site_domain_id).domain
    if site.state != FROZEN:
        grant = RoleGrant.query.filter_by(user_id=user.id, role_id=site.role_id).first()
        return OwnSite(site.site_domain_id, domain, False, grant.expires_at if grant else None, None, False, None,
                       is_proved(site.site_domain_id))
    return OwnSite(site.site_domain_id, domain, True, None, site.last_day.isoformat(), utcnow().date() > site.last_day,
                   _afterwards(site))
