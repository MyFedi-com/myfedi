"""Finding the account, community, feed or blocklist an actor URL names among those stored here. Nothing is fetched or
created: app.activitypub.util.find_actor_or_create does that."""
from flask import current_app
from urllib.parse import urlsplit

from app.activitypub.objects import extract_domain_and_actor, normalise_actor_string
from app.extensions import db
from app.local_names import find_local_user, local_named
from app.models import Blocklist, Community, Feed, User
from app.storefront import current_storefront, domain_for_host, is_hosted_server
from app.utils import actor_contains_blocked_words, actor_profile_contains_blocked_words, get_setting, \
    instance_allowed, instance_banned


def find_local_community(actor_url: str) -> Community:
    """Find a local community by URL."""
    return db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()


def podcast_twin_refused(community: Community) -> bool:
    """Whether `community` is a podcast's Community whose owner User, with the same id, is banned or deleted. An
    ordinary local community's `user_id` is its creator; the ap_profile_id match tells the two apart."""
    if community is None or not community.user_id:
        return False
    owner = db.session.get(User, community.user_id)
    return owner is not None and owner.ap_profile_id == community.ap_profile_id and (owner.banned or owner.deleted)


def find_local_feed(actor_url: str) -> Feed:
    """Find a local feed by URL."""
    return db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()


def find_local_blocklist(actor_url: str) -> Blocklist:
    """Find a local blocklist by URL."""
    return db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url, Blocklist.ap_id == None).first()


def validate_remote_actor(actor_url, actor=None, allow_banned=False):
    """Whether this server deals with the actor at `actor_url` at all: its server is allowed and not banned, its name
    holds no blocked word, and, given the stored `actor`, that one is neither banned nor deleted. Check it before
    fetching or trusting anything from an actor. `allow_banned` overlooks the actor's own ban, never its server's."""
    if actor_url == 'https://www.w3.org/ns/activitystreams#Public':
        return False
    """Validate if a remote actor is allowed."""
    server, _ = extract_domain_and_actor(actor_url)

    # A webfinger handle ('alice@example.com') has its server after the '@', which urlparse does not see. A URL urlparse
    # refuses has none, and is refused: otherwise a stray '[' in an actor id would evade its instance's ban
    if not server and '://' not in actor_url:
        _, server = normalise_actor_string(actor_url)
    if not server:
        return False

    # One of our own domains is neither allowed nor banned: both lists govern the servers we federate with
    if not is_hosted_server(server):
        if get_setting('use_allowlist', False):
            if not instance_allowed(server):
                return False
        else:
            if instance_banned(server):
                return False

    if actor_contains_blocked_words(actor_url):
        return False

    if actor:
        if getattr(actor, 'banned', False) and not allow_banned:  # Blocklists have no 'banned' attribute
            return False
        if isinstance(actor, Community) and podcast_twin_refused(actor) and not allow_banned:
            return False  # a podcast's banned or deleted User hides its Community, cached or not
        if isinstance(actor, User):
            if actor.deleted or actor_profile_contains_blocked_words(actor):
                return False

    return True


def find_remote_actor(actor_url):
    """The stored person, community, feed or blocklist with this ap_profile_id, or None; None too for a banned
    community. The usual path letters choose which table is tried first."""
    if '/u/' in actor_url:
        actor = db.session.query(User).filter(User.ap_profile_id == actor_url).first()
        if actor:
            return actor
    elif (('/c/' in actor_url and '/p/' not in actor_url) or
          ('/m/' in actor_url and '/t/' not in actor_url)):
        actor = db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()
        if actor and actor.banned:
            # No fallback to an unbanned copy: `Community.ap_profile_id` is unique
            return None
        if actor:
            return actor
    elif '/f/' in actor_url:
        actor = db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()
        if actor:
            return actor
    elif '/b/' in actor_url:
        actor = db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url).first()
        if actor:
            return actor
    
    actor = db.session.query(User).filter(User.ap_profile_id == actor_url).first()

    if actor is None:
        actor = db.session.query(Community).filter(Community.ap_profile_id == actor_url).first()
        if actor and actor.banned:
            return None

    if actor is None:
        actor = db.session.query(Feed).filter(Feed.ap_profile_id == actor_url).first()

    if actor is None:
        actor = db.session.query(Blocklist).filter(Blocklist.ap_profile_id == actor_url).first()

    return actor


def hosted_domain_of(actor: str):
    """The domain this site hosts that `actor` (a URL, or a name@host handle) is on, else None. Such an actor is in the
    database or nowhere: fetching it would be a request to ourselves."""
    if actor.startswith('https://') or actor.startswith('http://'):
        try:
            return domain_for_host(urlsplit(actor).netloc)
        except ValueError:
            return None
    return domain_for_host(actor.removeprefix('@').rpartition('@')[2]) if '@' in actor else None


def find_actor_by_url(actor_url, community_only=False, feed_only=False, allow_banned=False):
    """The stored actor `actor_url` names (a URL, a name@host handle or a bare local name), without creating it: None
    when there is none, False for one that is banned or deleted. Callers must tell the two apart, as only None may be
    fetched."""
    """Warning: this function returns None if not found, False if found and banned/deleted"""
    actor_url = actor_url.strip().lower()
    # Any domain this site hosts is local, not only SERVER_NAME: a URL on an onion address is looked up here, never
    # fetched
    hosted = hosted_domain_of(actor_url)
    # Local only by its host: an address on another server that merely mentions one of ours is that server's
    path = urlsplit(actor_url).path if hosted and '://' in actor_url else ''

    if path.startswith('/c/') and '/p/' not in path:
        actor = find_local_community(actor_url)
        if actor and not feed_only:
            return actor
        return None

    if path.startswith('/f/'):
        actor = find_local_feed(actor_url)
        if actor and not community_only:
            return actor
        return None

    if path.startswith('/b/'):
        actor = find_local_blocklist(actor_url)
        if actor and not community_only and not feed_only:
            return actor
        return None

    if path.startswith('/u/'):
        actor = find_local_user(actor_url, allow_banned=allow_banned)
        if actor and not community_only and not feed_only:
            return actor
        return None

    if actor_url.startswith('https://') or actor_url.startswith('http://'):
        # A Castopod podcast is a User and a Community with one id; a community lookup wants the Community
        actor = (find_local_community(actor_url) if community_only else None) or find_remote_actor(actor_url)

        if actor:
            if not validate_remote_actor(actor_url, actor):
                return False
            if community_only and not isinstance(actor, Community):
                return None
            if feed_only and not isinstance(actor, Feed):
                return None

            return actor

    if '@' in actor_url:
        if hosted:   # name@<a hosted domain>: that domain's own account, or nobody
            name = actor_url.removeprefix('@').rpartition('@')[0]
            local = User.query.filter(local_named(User, name, hosted))
            return (local if allow_banned else local.filter(User.banned.is_(False))).first()
        user: User = User.query.filter_by(ap_id=actor_url.lower()).first()
        return user
    else:
        domain = current_storefront()   # a bare name is on the storefront's domain, not on every domain that holds it
        user: User = User.query.filter(local_named(User, actor_url, domain)).first()
        if user is None and domain.is_primary:
            user = User.query.filter_by(ap_profile_id=f'{current_app.config["SERVER_URL"]}/u/{actor_url.lower()}',
                                        ap_id=None).first()
        return user

    return None
