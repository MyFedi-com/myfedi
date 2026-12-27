"""Which inbox to deliver an actor's activities to, and which shared inboxes to trust."""
from __future__ import annotations

from flask import current_app
from sqlalchemy.orm import object_session as sa_object_session

from app.activitypub.fetch import fetch_object_capped, remote_object_to_json
from app.activitypub.ids import names_actor
from app.activitypub.objects import host_of
from app.extensions import db
from app.models import User, Instance
from app.utils import get_setting


def shared_inbox_of(actor_json: dict) -> str | None:
    """The actor's shared inbox, or None when `endpoints` does not carry a usable one.

    The spec lets `endpoints` omit sharedInbox or be a URI string naming a document to fetch. Neither is an
    error: the caller falls back to the actor's own inbox. A string `endpoints` is fetched only on the actor's own
    host, and its sharedInbox is used only on that host too (interop C1 item 4). An inline sharedInbox is held to
    the same host: a peer cannot have us deliver an actor's mail to a host the actor does not speak for (owner
    ruling, 2026-10-11). The actor's host is the host of its `id`; an id with no host matches nothing."""
    actor_host = _actor_host(actor_json.get('id'))
    shared_inbox = _declared_shared_inbox(actor_json, actor_host)
    return shared_inbox if actor_host and shared_inbox is not None and inbox_trusted(shared_inbox, actor_host) else None


def _actor_host(actor_id) -> str:
    return host_of(actor_id) if isinstance(actor_id, str) else ''


# Hosted-blog platforms keep their users' inboxes on the platform's host, not the blog's (owner ruling 2026-10-19).
# The admin edits the list in Federation settings; this is the list before they do.
HOSTED_INBOX_HOSTS_DEFAULT = 'public-api.wordpress.com\nmicro.blog'


def hosted_inbox_hosts() -> frozenset[str]:
    """The hosts whose inboxes are trusted for an actor on any host: one per line in the hosted_inbox_hosts
    setting, each normalised as host_of reads a host (a pasted URL is reduced to its host)."""
    # One argument, so the admin save's delete_memoized(stored_setting, 'hosted_inbox_hosts') names this cache key
    setting = get_setting('hosted_inbox_hosts')
    lines = (HOSTED_INBOX_HOSTS_DEFAULT if setting is None else setting).split('\n')
    hosts = (host_of(line.strip() if '//' in line else f'//{line.strip()}') for line in lines if line.strip())
    return frozenset(host for host in hosts if host)


def inbox_trusted(url: str, actor_host: str) -> bool:
    """True when the inbox `url` may carry mail for an actor on `actor_host`: it is on that host (owner ruling
    2026-10-11), or, for an actor that has a host, on a listed hosting platform (owner ruling 2026-10-19)."""
    url_host = host_of(url)
    return url_host == actor_host or (bool(actor_host) and url_host in hosted_inbox_hosts())


def _declared_shared_inbox(actor_json: dict, actor_host: str) -> str | None:
    """The sharedInbox `endpoints` names, inline or in the endpoints document, before its host is checked."""
    endpoints = actor_json.get('endpoints')
    if isinstance(endpoints, str):
        return _shared_inbox_from_endpoints_document(endpoints, actor_host)
    if not isinstance(endpoints, dict):
        return None
    return _usable_shared_inbox(endpoints)


def _usable_shared_inbox(endpoints: dict) -> str | None:
    shared_inbox = endpoints.get('sharedInbox')
    return shared_inbox if isinstance(shared_inbox, str) and shared_inbox else None


def _shared_inbox_from_endpoints_document(endpoints_url: str, actor_host: str) -> str | None:
    """The sharedInbox of the endpoints document at `endpoints_url`, fetched once with fetch_object_capped (capped,
    no retry, no sleep). The URL must be on the actor's own host, so a peer cannot make us fetch from a host it
    does not speak for; the callers hold the sharedInbox it names to that host too. An actor with no host matches
    nothing, rather than '' matching ''.

    Worst case, accepted (C1 residual R1 item 5): a same-host endpoints URL that answers slowly costs one unsigned
    fetch and, on a 401, up to two signed ones, each with a 15 s deadline -- about 45 s inline on the inbox path."""
    if not actor_host or host_of(endpoints_url) != actor_host:
        return None
    document, _reason = fetch_object_capped(endpoints_url)
    if document is None:
        return None
    return _usable_shared_inbox(document)


def off_host_inbox(actor_json: dict) -> str | None:
    """The actor's `inbox` when it is a non-empty string on a host other than that of the actor's `id`, else None.
    actor_json_to_model refuses such an actor (owner ruling, 2026-10-11): it has no inbox this instance may use."""
    inbox = actor_json.get('inbox')
    if isinstance(inbox, str) and inbox and not inbox_trusted(inbox, _actor_host(actor_json.get('id'))):
        return inbox
    return None


# The width of ap_inbox_url on User, Community and Feed. A longer URL from a peer is not stored: it would be a
# DataError at commit, which aborts the refresh task and leaves the actor unrefreshable (the D1372 family).
INBOX_URL_MAX = 255


def delivery_inbox_of(actor_json: dict, actor_id: str) -> str | None:
    """The inbox to deliver to, as a refresh stores it: the shared inbox when `endpoints` carries a usable one, else
    the actor's own `inbox`. Each must be a non-empty string that fits the column. None when neither is usable, and
    the refresh then keeps the inbox it already holds (interop C1 item 2).

    Both are trusted only on the host of `actor_id`, the STORED actor's ap_profile_id, never the document's own
    `id`. A document naming either on another host keeps the stored inbox, and that is logged (owner ruling,
    2026-10-11): falling back from an off-host sharedInbox to the inbox would still let the peer change where the
    actor's mail goes."""
    actor_host = _actor_host(actor_id)
    if not actor_host:   # an id with no host matches nothing, rather than '' matching ''
        return None
    shared_inbox = _declared_shared_inbox(actor_json, actor_host)
    inbox = actor_json.get('inbox')
    off_host = [url for url in (shared_inbox, inbox)
                if isinstance(url, str) and url and not inbox_trusted(url, actor_host)]
    if off_host:
        current_app.logger.warning(f'Refresh of {actor_id} kept the stored inbox: {off_host} '
                                   f'is not on the actor\'s own host')
        return None
    for candidate in (shared_inbox, inbox):
        if isinstance(candidate, str) and candidate and len(candidate) <= INBOX_URL_MAX:
            return candidate
    return None


def own_inbox_of(actor_json: dict) -> str | None:
    """The actor's own `inbox`, where the Accept or Reject of its Follow goes (spec 2026-10-14 §10 A12): a non-empty
    string that fits the column, else None. Its host is not checked here: actor_json_to_model refuses an actor whose
    inbox is on another host (off_host_inbox), and a refresh stores it only when delivery_inbox_of found no inbox
    off the actor's host."""
    inbox = actor_json.get('inbox')
    return inbox if isinstance(inbox, str) and inbox and len(inbox) <= INBOX_URL_MAX else None


def follow_answer_inbox(follower: User) -> str:
    """Where the Accept or Reject of `follower`'s Follow goes: their own inbox (spec 2026-10-14 §10 A12).

    A remote follower stored before ap_own_inbox_url existed has none yet. Their actor document is fetched once,
    here and synchronously, so that the first answer after the upgrade reaches it: PeerTube ignores one at its
    shared inbox and the follow would stay pending. The document must name the follower and pass delivery_inbox_of's
    own-host rule. If the fetch or a check fails, the answer goes to the shared inbox, as it did before."""
    if follower.ap_own_inbox_url is None and not follower.is_local():
        document = remote_object_to_json(follower.ap_public_url, retry_delay=0)   # a request path: no sleep (D775)
        if isinstance(document, dict) and names_actor(document.get('id'), follower) \
                and delivery_inbox_of(document, follower.ap_profile_id):
            own_inbox = own_inbox_of(document)
            if own_inbox:
                follower.ap_own_inbox_url = own_inbox
                session = sa_object_session(follower) or db.session
                session.commit()
    return follower.follow_answer_inbox()


# The width of Instance.inbox and Instance.shared_inbox
INSTANCE_INBOX_MAX = 256


def usable_instance_inbox(shared_inbox, domain: str) -> str | None:
    """`shared_inbox`, the sharedInbox an actor on `domain` names, when deliveries to that instance may go there: a
    non-empty string that fits the column and is trusted for `domain` as the actor's own was (inbox_trusted)."""
    if isinstance(shared_inbox, str) and shared_inbox and len(shared_inbox) <= INSTANCE_INBOX_MAX \
            and inbox_trusted(shared_inbox, domain):
        return shared_inbox
    return None


def learn_shared_inbox(instance_id, shared_inbox) -> None:
    """Deliver to `instance_id` at `shared_inbox`, the sharedInbox one of its actors names, from now on (P1, Pixelfed
    spike 2026-10-28). The instance's /inbox is only find_instance_id's guess, and new_instance_profile_task keeps a
    learned one over its own. The caller commits."""
    instance = db.session.get(Instance, instance_id) if instance_id else None
    if instance is not None and usable_instance_inbox(shared_inbox, instance.domain):
        instance.inbox = instance.shared_inbox = shared_inbox
