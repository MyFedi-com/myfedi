"""Reduces an activity whose type is a list to the one type this server dispatches on."""
from __future__ import annotations

import copy


# Every `type` the inbox dispatches on (process_inbox_request in routes.py and the handlers it calls), so an
# array-valued type resolves to the one this instance acts on rather than to an extension alias listed first.
DISPATCHED_AP_TYPES = frozenset({
    'Accept', 'Add', 'Announce', 'Block', 'ChooseAnswer', 'Create', 'Delete', 'Dislike', 'EmojiReact', 'Flag',
    'Follow', 'Like', 'Lock', 'Move', 'PollVote', 'QuoteRequest', 'Reject', 'Remove', 'Undo', 'Update',
    'Application', 'Article', 'Audio', 'ChatMessage', 'Document', 'Event', 'Feed', 'Group', 'Image', 'Link', 'Note',
    'OrderedCollection', 'Page', 'Person', 'Podcast', 'Question', 'Service', 'Tombstone', 'Video',
})
NO_STRING_TYPE_MESSAGE = 'Activity type has no single string value'


def _single_type(value):
    """`value` unchanged unless it is an array. For an array: its one type the inbox dispatches on, else its first
    string, else None. None too when it names several dispatched types: a peer picking another one would act on a type
    never checked here.
    """
    if not isinstance(value, list):
        return value
    strings = [entry for entry in value if isinstance(entry, str)]
    dispatched = {entry for entry in strings if entry in DISPATCHED_AP_TYPES}
    if len(dispatched) > 1:
        return None
    return (([entry for entry in strings if entry in dispatched]) or strings or [None])[0]


def _type_holders(activity: dict) -> list:
    """The dicts whose `type` the dispatcher reads: the activity, its object, and an Announce's announced object."""
    holders = [activity]
    obj = activity.get('object')
    if isinstance(obj, dict):
        holders.append(obj)
        if _single_type(activity.get('type')) == 'Announce' and isinstance(obj.get('object'), dict):
            holders.append(obj['object'])
    return holders


def normalise_activity_types(activity: dict) -> dict | None:
    """The activity with each array-valued `type` the dispatcher reads reduced to one string (interop C1 item 8), or
    None when an array holds no usable type (_single_type) or the document is not an object.

    The original, which is stored, logged and LD-verified, is never changed: the result is `activity` itself when
    there is nothing to reduce, else a deep copy.
    """
    if not isinstance(activity, dict):
        return None
    if not any(isinstance(holder.get('type'), list) for holder in _type_holders(activity)):
        return activity
    normalised = copy.deepcopy(activity)
    for holder in _type_holders(normalised):
        if isinstance(holder.get('type'), list):
            single = _single_type(holder['type'])
            if single is None:
                return None
            holder['type'] = single
    return normalised
