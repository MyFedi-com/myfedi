"""Remembers in Redis which activities were seen, accepted, undone, or parked to be run again."""
from __future__ import annotations

import base64
from contextvars import ContextVar

from flask import json

import app.extensions as app_pkg
from app.activitypub.ids import _id_of
from app.activitypub.objects import host_of


# How long an inbound activity id is remembered so a redelivery is not processed twice (S2.4)
ACTIVITY_DEDUPE_SECONDS = 86400


def activity_dedupe_key(activity_id, actor_url) -> str:
    """The Redis key remembering an inbound activity. Namespaced so a sender-chosen id can never name another
    mechanism's key, and scoped to the actor's host so one host cannot claim another host's id."""
    return f'ap-dedupe:{host_of(actor_url) if isinstance(actor_url, str) else ""}:{activity_id}'


def claim_activity(activity_id, actor_url) -> bool:
    """True when this is the first verified delivery of the activity; False when it was already claimed. Call it only
    after the signature has verified.
    """
    return bool(app_pkg.redis_client.set(activity_dedupe_key(activity_id, actor_url), 1,
                                         ex=ACTIVITY_DEDUPE_SECONDS, nx=True))


def release_activity(activity_id, actor_url) -> None:
    """Forget a claim whose activity was never handed on for processing (R-DEDUPEUNDO): the request failed, the
    sender will retry the same id, and that retry must be processed rather than dropped as already seen."""
    app_pkg.redis_client.delete(activity_dedupe_key(activity_id, actor_url))


def activity_accepted_key(activity_id, actor_url) -> str:
    """The Redis key recording that PieFed took an inbound Follow or vote: scoped like the dedupe key."""
    return 'ap-accepted:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


# R-UNDORELEASE: the types an Undo arm undoes, so only an activity of that type has its claim released
FOLLOW_TYPES = ('Follow',)
VOTE_TYPES = ('Like', 'Dislike', 'EmojiReact')

# A verified duplicate of one of these is parked (_park_duplicate) for the Undo it may have overtaken
DEFERRABLE_TYPES = FOLLOW_TYPES + VOTE_TYPES
DEFERRED_MAX_BYTES = 8 * 1024   # a Follow or vote is a few hundred bytes: anything larger is not parked

# What the inbox's signature checks read, kept with a parked body so the re-run verifies it as it was sent
DEFERRED_HEADERS = ('Host', 'Date', 'Digest', 'Content-Digest', 'Signature', 'Signature-Input', 'Content-Type')

# How long a verified duplicate Follow or vote is parked for the Undo it may have overtaken (R-UNDORELEASE): PeerTube
# sends the two at once
DEFERRED_SECONDS = 60

# At most this many parked requests per sending host within DEFERRED_SECONDS (security review, 2026-10-16)
DEFERRED_PER_HOST = 50

# When, in epoch seconds, the delivery process_inbox_request is handling was signed (signature.signed_at), if its
# actor's own key HTTP-signed it; None otherwise. parked_request compares an Undo's (review ruling 2026-10-16).
current_signed_at: ContextVar = ContextVar('current_signed_at', default=None)

# Set in the environ of a parked request's re-run (rerun_parked_request): it has no sender address of its own (M6)
PARKED_RERUN_ENVIRON = 'piefed.parked_rerun'


def deferred_count_key(actor_url) -> str:
    """The Redis counter of requests the actor's host has parked in the current window."""
    return f'ap-deferred-count:{host_of(actor_url) if isinstance(actor_url, str) else ""}'


def deferred_key(activity_id, actor_url) -> str:
    """The Redis key holding a parked request: a verified Follow or vote dropped as a duplicate. PeerTube sends an
    Undo and the activity re-using the undone id at once, so the new one can land while the old claim stands."""
    return 'ap-deferred:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def undo_of_key(activity_id, actor_url) -> str:
    """The Redis key naming the Undo whose acceptance released this activity's claim: `<undo id>|<actor>`."""
    return 'ap-undo-of:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def activity_undoable_key(activity_id, actor_url) -> str:
    """The Redis key holding what an accepted Follow, vote or boost named (remember_undoable): scoped like the
    dedupe key, so one host can never name another host's activity."""
    return 'ap-undoable:' + activity_dedupe_key(activity_id, actor_url).removeprefix('ap-dedupe:')


def remember_undoable(activity: dict) -> None:
    """Remember a top-level Follow, vote or boost for ACTIVITY_DEDUPE_SECONDS, so that an Undo naming it only by its
    id can be resolved (resolve_undone, audit F3; AP §6.10/§7.12 allow that form). Votes carry no activity id in the
    database, so the record is in Redis. Only an id on its own actor's host is kept, as the key is scoped to that
    host.
    """
    actor = _id_of(activity.get('actor'))
    activity_id = activity.get('id')
    object_id = _id_of(activity.get('object'))
    if not actor or not isinstance(activity_id, str) or not object_id or not host_of(actor) or \
            host_of(activity_id) != host_of(actor) or not isinstance(activity.get('type'), str):
        return
    record = {'id': activity_id, 'type': activity['type'], 'actor': actor, 'object': object_id}
    if isinstance(activity.get('content'), str):
        record['content'] = activity['content']
    app_pkg.redis_client.set(activity_undoable_key(activity_id, actor), json.dumps(record), ex=ACTIVITY_DEDUPE_SECONDS)


def resolve_undone(object_id, actor) -> dict | None:
    """The record remember_undoable kept of the activity `object_id`, sent by `actor` (the Undo's own actor), or None
    when it is unknown, expired or another actor's. The record is consumed, so of two Undos at once only one gets it.
    """
    if not isinstance(object_id, str) or not object_id or not isinstance(actor, str) or not actor:
        return None
    key = activity_undoable_key(object_id, actor)
    raw = app_pkg.redis_client.get(key)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    # checked before the delete, so another actor on the same host cannot consume this actor's record
    if not isinstance(record, dict) or record.get('actor') != actor or record.get('id') != object_id or \
            app_pkg.redis_client.delete(key) != 1:
        return None
    return record


def mark_accepted(activity: dict, announced: bool) -> None:
    """Remember, for ACTIVITY_DEDUPE_SECONDS, that the top-level `activity` (a Follow or a vote) took effect here:
    only such an id can later have its claim released by an Undo (R-UNDORELEASE). The AP log cannot be the record, as
    LOG_ACTIVITYPUB_TO_DB may be off. Does nothing for one inside an Announce.
    """
    actor = activity.get('actor')
    if announced or not isinstance(actor, str):
        return
    app_pkg.redis_client.set(activity_accepted_key(activity['id'], actor), f"{activity['type']}|{actor}",
                             ex=ACTIVITY_DEDUPE_SECONDS)
    remember_undoable(activity)   # audit F3: an Undo may name it by its id alone
    # PeerTube reuses the Undo's id as well (`<id>/undo`), so an activity that takes effect again also releases the
    # Undo that undid it (R-UNDORELEASE)
    recorded = app_pkg.redis_client.get(undo_of_key(activity['id'], actor))
    # the delete decides (review M1): of two acceptances that both read the record, only one acts on it
    if recorded is None or app_pkg.redis_client.delete(undo_of_key(activity['id'], actor)) != 1:
        return
    undo_id, _, undo_actor = recorded.rpartition('|')
    if undo_actor == actor:
        release_activity(undo_id, actor)


def release_undone_activity(undo: dict, announced: bool, types: tuple) -> dict | None:
    """Forget the claim of the activity an accepted Undo took back, so a later activity reusing its id is processed:
    PeerTube does that with a Follow and a Like (R-UNDORELEASE, spec §6.4, amendment A14). Call it only once the Undo
    really undid something. Returns the request parked for that activity (parked_request), to run again, or None.

    Nothing is released for an `announced` Undo (it was verified as the announcer's), or unless the undone activity is
    embedded with an id of its own on the actor's host, from the Undo's actor, of one of `types`, and was accepted
    here (mark_accepted). Otherwise an Undo could reopen any earlier activity of its actor to replay. One acceptance
    allows one release.
    """
    actor = undo['actor']
    undone = undo['object']
    if announced or not isinstance(actor, str) or not isinstance(undone, dict):
        return
    undone_id = undone.get('id')
    if not isinstance(undone_id, str) or undone_id == undo.get('id') or undone.get('actor') != actor or \
            host_of(undone_id) != host_of(actor) or undone.get('type') not in types:
        return
    marker = activity_accepted_key(undone_id, actor)
    # the delete decides (review M1): of two Undos that both read the marker, only one releases
    if app_pkg.redis_client.get(marker) != f"{undone['type']}|{actor}" or app_pkg.redis_client.delete(marker) != 1:
        return
    release_activity(undone_id, actor)
    app_pkg.redis_client.set(undo_of_key(undone_id, actor), f"{undo['id']}|{actor}", ex=ACTIVITY_DEDUPE_SECONDS)
    return parked_request(undone_id, actor, types, current_signed_at.get())


def parked_request(activity_id, actor, types: tuple, undo_signed_at: int | None) -> dict | None:
    """Take the request parked under `activity_id`, if any: {'path', 'headers', 'body', 'signed_at'}, the body base64.
    The caller runs it through the inbox again, signature check included.

    It is discarded, and None returned, unless it is that activity, of one of `types`, from `actor`, signed no earlier
    than the Undo (`undo_signed_at`): in PeerTube's race the new activity is signed after its Undo, while a retry of
    the old one was signed before it (review ruling 2026-10-16).
    """
    key = deferred_key(activity_id, actor)
    raw = app_pkg.redis_client.get(key)
    if raw is None or app_pkg.redis_client.delete(key) != 1:   # the delete decides who runs it (review M1)
        return None
    parked = json.loads(raw)
    body = json.loads(base64.b64decode(parked['body']))
    if body.get('id') != activity_id or body.get('actor') != actor or body.get('type') not in types or \
            parked.get('signed_at') is None or undo_signed_at is None or parked['signed_at'] < undo_signed_at:
        return None
    return parked
