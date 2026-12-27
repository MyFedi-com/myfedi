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
    """The actor's shared inbox, or None when `endpoints` does not carry a usable one; the caller then falls back to
    the actor's own inbox.

    A string `endpoints` names a document, which is fetched. It and the sharedInbox must be on the host of the actor's
    `id`, so a peer cannot have an actor's mail delivered elsewhere (interop C1 item 4; owner ruling, 2026-10-11).
    """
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
    """The sharedInbox of the endpoints document at `endpoints_url`, or None. It is fetched once, and only on the
    actor's own host. A slow answer can cost about 45 s inline on the inbox path (one unsigned and up to two signed
    fetches of 15 s each), which is accepted (C1 residual R1 item 5).
    """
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


# The width of ap_inbox_url on User, Community and Feed. A longer URL from a peer is not stored: a DataError at commit
# would abort the refresh task.
INBOX_URL_MAX = 255


def delivery_inbox_of(actor_json: dict, actor_id: str) -> str | None:
    """The inbox to deliver to, as a refresh stores it: the shared inbox when there is a usable one, else the actor's
    own `inbox`. None when neither is usable; the refresh then keeps the stored inbox (interop C1 item 2).

    Both must be on the host of `actor_id`, the stored actor's ap_profile_id, never the document's own `id`. If either
    is not, the answer is None and that is logged (owner ruling, 2026-10-11): falling back to the other would let the
    peer move the actor's mail.
    """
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
    """The actor's own `inbox`, where the Accept or Reject of its Follow goes (spec 2026-10-14 §10 A12), or None
    unless it is a non-empty string that fits the column. Its host is not checked here; the callers do that.
    """
    inbox = actor_json.get('inbox')
    return inbox if isinstance(inbox, str) and inbox and len(inbox) <= INBOX_URL_MAX else None


def follow_answer_inbox(follower: User) -> str:
    """Where the Accept or Reject of `follower`'s Follow goes: their own inbox (spec 2026-10-14 §10 A12), as PeerTube
    ignores one at its shared inbox.

    A remote follower without a stored ap_own_inbox_url has their actor document fetched once, synchronously, and the
    inbox stored and committed. If the fetch or a check fails, the answer goes to the shared inbox.
    """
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
    """Deliver to `instance_id` at `shared_inbox`, the sharedInbox one of its actors names, from now on (P1): the
    instance's /inbox is only find_instance_id's guess. The caller commits.
    """
    instance = db.session.get(Instance, instance_id) if instance_id else None
    if instance is not None and usable_instance_inbox(shared_inbox, instance.domain):
        instance.inbox = instance.shared_inbox = shared_inbox
