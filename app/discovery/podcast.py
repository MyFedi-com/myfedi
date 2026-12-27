"""Castopod's Podcast actor as a community (interop D24, spec D4 and decision 5).

A podcast actor is a person-like author (G1: it gets a User row, the technical owner, so Post.user_id and
the per-author machinery keep working) and the thing a reader subscribes to (a Community row). Both rows
carry the same ap_profile_id; that column is unique per table, not across tables. Imports only models and
app.discovery.filters (models and app.utils), so app/activitypub/* can import this at module top without
a cycle.
"""
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session

from app.extensions import db
from app.discovery.filters import clean_https_url
from app.domain_config import any_domain
from app.models import Community, CommunityJoinRequest, Instance, User, markdown_source, utcnow
from app.ap_values import _as_text, actor_name_from_ap
from app.utils import allowlist_html, html_to_text, markdown_to_html

RSS_URL_LIMIT = 2048   # Community.rss_url is String(2048)
AP_URL_LIMIT = 255     # Community.ap_outbox_url is String(255)

# podcast_route_for's answer for a Note to drop: a sentinel, not False, so no caller can mistake it for None.
PODCAST_DROP = object()


def _refused(user) -> bool:
    return user is None or user.is_local() or not user.ap_profile_id or user.banned or user.deleted


def podcast_community_for(user) -> Community | None:
    """The Community sharing a remote podcast user's ap_profile_id. None for a local, banned or deleted user,
    and None when that Community is banned: an admin's ban on either row hides the podcast."""
    if _refused(user):
        return None
    return db.session.query(Community).filter(Community.ap_profile_id == user.ap_profile_id,
                                              Community.banned == False).first()


def podcast_twin_user(community) -> User | None:
    """The podcast User sharing this Community's ap_profile_id, when the Community is a podcast twin; else None.
    A remote Group community carries no user_id, so it pays no query. A local community stores its creator in
    user_id (A15.1), so it pays one; the ap_profile_id match then tells a twin from a creator."""
    if community is None or not community.user_id or not community.ap_profile_id:
        return None
    owner = db.session.get(User, community.user_id)
    return owner if owner is not None and owner.ap_profile_id == community.ap_profile_id else None


def podcast_person_follow_target(community, requestor) -> User | None:
    """R2: an Accept/Reject from a podcast that answers a follow of the podcast as a PERSON. The twin User, when
    `community` is a podcast twin and `requestor` has no join request for it; else None (the community path)."""
    twin = podcast_twin_user(community)
    if twin is None or requestor is None:
        return None
    joining = db.session.query(CommunityJoinRequest).filter_by(user_id=requestor.id,
                                                               community_id=community.id).first()
    return None if joining else twin


def podcast_twin_named_by_other(community, author) -> bool:
    """R2: True when `community` is a podcast twin found in an activity's addressing and the activity's VERIFIED
    author -- the signed sender the inbox resolved (a User), or the actor id of an object fetched from its own
    host -- is not the podcast itself: a third party mentioning the podcast as a person keeps the microblogs
    routing. The activity's own actor/attributedTo fields are never consulted: anyone can write the podcast's id
    there. No verified author counts as someone else."""
    twin = podcast_twin_user(community)
    if twin is None:
        return False
    author_id = author.ap_profile_id if isinstance(author, User) else author
    return not (isinstance(author_id, str) and author_id.lower() == twin.ap_profile_id.lower())


def podcast_route_for(user) -> Community | None | object:
    """Where a top-level Note from `user` with no community goes: the podcast's Community; None when the user has
    no Community twin at all (a person, so the caller keeps its microblogs routing); PODCAST_DROP when a twin
    exists but is banned or its User is banned or deleted (the caller drops the Note rather than leak it into
    microblogs)."""
    if user is None or user.is_local() or not user.ap_profile_id:
        return None
    twin = db.session.query(Community).filter(Community.ap_profile_id == user.ap_profile_id).first()
    if twin is None:
        return None
    if twin.banned or user.banned or user.deleted:
        return PODCAST_DROP
    return twin


def _own_host_feed(user, value) -> str | None:
    """The podcast's rssFeed, only when it is an https URL on the podcast actor's own host (hostnames compared
    case-insensitively): the feed decides whose accounts an episode credits, so another host may not supply it."""
    rss_url = clean_https_url(value, RSS_URL_LIMIT)
    if rss_url is None:
        return None
    try:
        feed_host, actor_host = urlsplit(rss_url).hostname, urlsplit(user.ap_profile_id).hostname
    except ValueError:
        return None
    return rss_url if feed_host and actor_host and feed_host.lower() == actor_host.lower() else None


def _twin_ap_id(user, actor_json) -> str | None:
    """name@host, lower-case, as actor_json_to_model builds a remote Group's ap_id: from the podcast's
    preferredUsername (else its user_name) and its domain. Never the User's ap_id, which keeps whatever address the
    actor was looked up by (a podcast found by its handle is stored as '@name@host')."""
    name = actor_name_from_ap(actor_json) or user.user_name
    try:
        domain = user.ap_domain or urlsplit(user.ap_profile_id).hostname
    except ValueError:
        domain = None
    return f'{name.lower()}@{domain.lower()}' if name and domain else None


def _document_fields(user, actor_json) -> dict:
    """The Community fields taken from the podcast's actor document, cleaned as the User's own name and summary are
    when the actor is created or refreshed. An outbox or feed the document does not supply validly is left out, so
    a resync keeps the one already stored. The ap_id is rebuilt on every resync, so a twin stored with the User's
    '@name@host' is corrected the next time the podcast is seen."""
    title = actor_name_from_ap(actor_json, 'name', limit=256)
    if title and title.strip().lower() == '[deleted]':
        title = ''
    about_html = ''
    if 'summary' in actor_json:
        about_html = _as_text(actor_json['summary'])
        if about_html is not None and not about_html.startswith('<'):  # PeerTube
            about_html = '<p>' + about_html + '</p>'
        about_html = allowlist_html(about_html)
    source_markdown = markdown_source(actor_json)
    if source_markdown is not None:
        about, about_html = source_markdown, markdown_to_html(source_markdown)
    else:
        about = html_to_text(about_html)
    fields = {'title': title or user.user_name, 'description': about or '', 'description_html': about_html or '',
              'nsfw': actor_json.get('sensitive') is True}
    ap_id = _twin_ap_id(user, actor_json)
    if ap_id:
        fields['ap_id'] = ap_id
    outbox = clean_https_url(actor_json.get('outbox'), AP_URL_LIMIT)
    if outbox:
        fields['ap_outbox_url'] = outbox
    rss_url = _own_host_feed(user, actor_json.get('rssFeed'))
    if rss_url:
        fields['rss_url'] = rss_url
    return fields


def ensure_podcast_community(user: User, actor_json: dict) -> Community | None:
    """Find or create the Community for a remote podcast user. An existing Community is resynced from the actor
    document (title, description, nsfw, outbox, rss_url, ap_id); its ban state is never touched. None for a local,
    banned or deleted user (no Community is created for them), for an existing Community that is banned, and for a new
    `sensitive` podcast on a site with NSFW off."""
    if _refused(user) or not isinstance(actor_json, dict):
        return None
    fields = _document_fields(user, actor_json)
    community = db.session.query(Community).filter(Community.ap_profile_id == user.ap_profile_id).first()
    if community is not None:
        if community.banned:
            return None
        changed = {name: value for name, value in fields.items() if getattr(community, name) != value}
        if changed:
            for name, value in changed.items():
                setattr(community, name, value)
            db.session.commit()
        return community
    if 'ap_id' not in fields:   # with no ap_id the Community would read as a local one
        return None
    if fields['nsfw']:
        if not any_domain('enable_nsfw'):   # stored when any domain shows NSFW (the storage rule)
            return None
    instance = db.session.get(Instance, user.instance_id) if user.instance_id else None
    community = Community(name=user.user_name, title=fields['title'],
                          description=fields['description'], description_html=fields['description_html'],
                          nsfw=fields['nsfw'], user_id=user.id, instance_id=user.instance_id,
                          ap_id=fields['ap_id'], ap_profile_id=user.ap_profile_id, ap_public_url=user.ap_public_url,
                          ap_followers_url=user.ap_followers_url, ap_inbox_url=user.ap_inbox_url,
                          ap_outbox_url=fields.get('ap_outbox_url'),
                          ap_preferred_username=user.ap_preferred_username, ap_domain=user.ap_domain,
                          public_key=user.public_key, rss_url=fields.get('rss_url'), ap_fetched_at=utcnow(),
                          created_at=user.created or utcnow(), last_active=utcnow(), first_federated_at=utcnow(),
                          content_retention=current_app.config['DEFAULT_CONTENT_RETENTION'],
                          default_post_type='link', subscriptions_count=0,
                          show_popular=instance.popular if instance else True,
                          show_all=not instance.silenced if instance else True)
    db.session.add(community)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return podcast_community_for(user)
    return community


def sync_podcast_twin_ban(user, banned=None, deleted=None) -> None:
    """R3: mirror a remote podcast User's ban or deletion onto its Community twin (banned = banned or deleted), so
    every community read path hides it without a check of its own. An unban mirrors back. `banned`/`deleted` are
    the values being assigned when called from the attribute events below, which fire before the assignment."""
    session = object_session(user)
    if session is None or user.ap_id is None or not user.ap_profile_id or user.id is None:
        return
    banned = user.banned if banned is None else banned
    deleted = user.deleted if deleted is None else deleted
    with session.no_autoflush:
        twin = session.query(Community).filter(Community.ap_profile_id == user.ap_profile_id,
                                               Community.user_id == user.id).first()
    if twin is not None:
        twin.banned = bool(banned or deleted)


# Attribute events rather than a call at each site: a remote User is banned or deleted from ~10 ORM sites (admin
# ban/delete, actor Delete, refresh finding the actor gone, purge, Block from a site admin, unban), and these
# catch all of them, plus any added later, with no seam in upstream files. active_history loads the old value so
# an assignment that changes nothing (an unban of an unbanned user) leaves the twin alone. Raw-SQL writes bypass
# the ORM: admin delete bans through the ORM first, and the ban-expiry task calls
# unban_podcast_twins_of_expired_bans below.
@event.listens_for(User.banned, 'set', active_history=True)
def _user_banned_set(target, value, oldvalue, initiator):
    if bool(value) != bool(oldvalue):
        sync_podcast_twin_ban(target, banned=value)


@event.listens_for(User.deleted, 'set', active_history=True)
def _user_deleted_set(target, value, oldvalue, initiator):
    if bool(value) != bool(oldvalue):
        sync_podcast_twin_ban(target, deleted=value)


def unban_podcast_twins_of_expired_bans(session, cutoff) -> None:
    """R3 for the raw-SQL ban-expiry task: unban the twins of podcast Users whose temporary ban ends now. Run it
    before the User update, which it mirrors (same predicate)."""
    session.execute(text(
        'UPDATE community SET banned = false FROM "user" u '
        'WHERE community.user_id = u.id AND community.ap_profile_id = u.ap_profile_id AND u.ap_id IS NOT NULL '
        'AND u.banned IS TRUE AND u.deleted IS NOT TRUE AND u.banned_until < :cutoff AND u.banned_until IS NOT NULL'
    ), {'cutoff': cutoff})
