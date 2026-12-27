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
    """True when this is the first verified delivery of the activity; False when it was already claimed.

    Called only after the signature has verified. set(nx=True) is also the gate for two deliveries verified at once."""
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

# How long a verified duplicate Follow or vote is parked for the Undo it may have overtaken (R-UNDORELEASE). PeerTube
# sends the two at once: in the interop harness the parked Follow and its Undo landed 2 to 6 ms apart (log rows
# 37/38, 58/59). A minute leaves room for a busy sender's queue, and keeps a parked copy from waiting for a later Undo.
DEFERRED_SECONDS = 60

# At most this many parked requests per sending host within DEFERRED_SECONDS (security review, 2026-10-16)
DEFERRED_PER_HOST = 50

# The signed time (signature.signed_at), in epoch seconds, of the delivery process_inbox_request is handling, when it
# was HTTP-signed with its actor's own key (not bounced, not LD-only, not relayed); None otherwise. An Undo's is what
# a request parked for the activity it undoes must be at least as late as (parked_request, review ruling 2026-10-16).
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
    """Remember what a top-level Follow, vote or boost PieFed took named, so that an Undo naming it only by its id can
    be resolved (resolve_undone, audit F3). AS2 lets an Undo's `object` be the URI of the activity undone rather than
    the activity itself, and AP §6.10/§7.12 define Undo over a previous activity in either form; votes carry no
    activity id in the database, so the record is kept in Redis for ACTIVITY_DEDUPE_SECONDS, the window this inbox
    already remembers an inbound activity id for. Kept: the id, type, actor, the object's id and an EmojiReact's
    content -- what the Undo arm reads. Only an id on its own actor's host is kept: the key is scoped to that host."""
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
    """The activity an Undo names only by its id: the record remember_undoable kept of an activity with that id sent by
    `actor` (the Undo's own actor), or None when there is none -- unknown, expired, or another actor's. The record is
    consumed, so one acceptance is undone by id once; the delete decides between two Undos that read it at once."""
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
    """Remember, for ACTIVITY_DEDUPE_SECONDS, that the top-level `activity` (a Follow or a vote) made a membership,
    follower or vote here: `<type>|<actor>`. Only such an id can later have its claim released by an Undo
    (R-UNDORELEASE); the AP log cannot be the record, LOG_ACTIVITYPUB_TO_DB may be off. One inside an Announce is not
    marked, as an announced Undo releases nothing."""
    actor = activity.get('actor')
    if announced or not isinstance(actor, str):
        return
    app_pkg.redis_client.set(activity_accepted_key(activity['id'], actor), f"{activity['type']}|{actor}",
                             ex=ACTIVITY_DEDUPE_SECONDS)
    remember_undoable(activity)   # audit F3: an Undo may name it by its id alone
    # R-UNDORELEASE, repeated cycles: PeerTube reuses the Undo's id as well (`<id>/undo`). This activity was undone
    # before and now really took effect again, so the Undo that undid it is released too: the next one is processed.
    recorded = app_pkg.redis_client.get(undo_of_key(activity['id'], actor))
    # the delete decides (review M1): of two acceptances that both read the record, only one acts on it
    if recorded is None or app_pkg.redis_client.delete(undo_of_key(activity['id'], actor)) != 1:
        return
    undo_id, _, undo_actor = recorded.rpartition('|')
    if undo_actor == actor:
        release_activity(undo_id, actor)


def release_undone_activity(undo: dict, announced: bool, types: tuple) -> dict | None:
    """Forget the claim of the activity an accepted Undo took back (R-UNDORELEASE, spec §6.4, amendment A14), so a
    later activity reusing its id is processed: PeerTube re-sends a Follow with the same id after an unsubscribe, and
    a Like after an Undo(Like) with the same id.

    Called only once the Undo's handler really undid something. Released only when the Undo is the verified
    top-level activity (not `announced`: one inside an Announce was verified as the announcer's), the undone
    activity is embedded with a string id other than the Undo's own, its actor is the Undo's actor, its id lives on
    that actor's host -- the claim being scoped to the host, no other host's id is ever touched -- and its type is
    one of `types`, those the handler undid. The id must also be one PieFed accepted as that type from that actor
    (mark_accepted): otherwise an Undo could name the id of any earlier activity of its actor, a Create say, and
    reopen it to replay. The marker is consumed, so one acceptance allows one release. The Undo is recorded against
    the activity (undo_of_key), so the activity's next acceptance releases the Undo's claim in turn.

    Returns the request parked for the released activity (parked_request), for the caller to run again."""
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
    """Take the request parked under `activity_id` (deferred_key), if any: {'path', 'headers', 'body', 'signed_at'},
    the body base64. It is returned only when it is that activity, of one of `types`, from `actor`, and was signed no
    earlier than the Undo (`undo_signed_at`); otherwise it is discarded. The caller runs it through the inbox again,
    signature check included.

    The signed times tell the two apart (review ruling 2026-10-16): in PeerTube's race the new activity is signed
    after its Undo and only lands first, while a sender's retry of the old one was signed before the Undo it would
    otherwise reverse. Either time missing: discarded."""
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
