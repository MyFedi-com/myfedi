"""Who an activity is addressed to, and what a boost points at."""
from __future__ import annotations

from typing import Union


AS_PUBLIC = ('https://www.w3.org/ns/activitystreams#Public', 'as:Public', 'Public')


def _addressing_list(obj: dict, field: str) -> list:
    """One ActivityPub addressing field as a list of strings; a peer sends a string, a list or nothing."""
    if not isinstance(obj, dict):
        return []
    value = obj.get(field)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str)]
    return []


def activitypub_visibility(obj: dict) -> str:
    """Classify an object's audience, by its own `to` and `cc`, as 'public', 'unlisted', 'followers' or 'direct'.

    Pass the object, never the wrapping activity: create_resolved_object() wraps a boosted object in an activity with
    no addressing. Post.private is no substitute: new_post() sets it for a titleless object unless the activity's own
    `to` or `cc` names Public, so an unlisted post can be stored with private=False.
    """
    to = _addressing_list(obj, 'to')
    cc = _addressing_list(obj, 'cc')

    if any(addr in AS_PUBLIC for addr in to):
        return 'public'
    if any(addr in AS_PUBLIC for addr in cc):
        return 'unlisted'
    if any(addr.endswith('/followers') for addr in to + cc):
        return 'followers'
    return 'direct'


def announce_target_uri(activity: dict) -> Union[str, None]:
    """The URI of the object an Announce (or Undo/Announce) refers to, or None. Mastodon sends a bare URI string; some
    platforms embed the object.
    """
    if not isinstance(activity, dict):
        return None
    obj = activity.get('object')
    if isinstance(obj, str):
        return obj if obj else None
    if isinstance(obj, dict):
        obj_id = obj.get('id')
        return obj_id if isinstance(obj_id, str) and obj_id else None
    return None


def is_top_level(post_data: dict) -> bool:
    """True if a fetched object is a top-level post rather than a reply."""
    if not isinstance(post_data, dict):
        return False
    return not post_data.get('inReplyTo')
