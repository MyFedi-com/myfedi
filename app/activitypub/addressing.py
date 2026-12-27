"""Who an activity is addressed to, and what a boost points at."""
from __future__ import annotations

from typing import Union


AS_PUBLIC = ('https://www.w3.org/ns/activitystreams#Public', 'as:Public', 'Public')


def _addressing_list(obj: dict, field: str) -> list:
    """Normalise one ActivityPub addressing field to a list of strings.

    `to` and `cc` are each independently a string, a list, or absent.
    """
    if not isinstance(obj, dict):
        return []
    value = obj.get(field)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str)]
    return []


def activitypub_visibility(obj: dict) -> str:
    """Classify an object's audience as 'public', 'unlisted', 'followers' or 'direct'.

    Pass the OBJECT, never the wrapping activity. In the boost path
    create_resolved_object() synthesises {'id': ..., 'object': post_data} with no
    addressing at the activity level, so reading the activity would see nothing and
    classify everything as public.

    Note that Post.private does NOT mean "not public": new_post() sets it for any
    titleless object, i.e. every microblog post, making it an unlisted marker.
    PostReply.private is no longer read or written: a reply's visibility column
    carries followers-only.

    Also note new_post() clears that private flag whenever the ACTIVITY-level
    'to' or 'cc' contains Public (app/models.py ~1802-1807), including via 'cc' --
    i.e. for a genuinely unlisted post. This classifier reads the OBJECT's own
    'to'/'cc' instead. So a directly-delivered unlisted Mastodon post ends up
    stored with private=False (new_post's activity-level check) even though this
    classifier would call it 'unlisted' (the object-level check): two sources of
    truth for addressing, five hundred lines apart. Do not conflate them.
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
    """Return the URI of the object an Announce (or Undo/Announce) refers to.

    Mastodon sends the object as a bare URI string. Some platforms embed the
    object, in which case its 'id' is the URI. Returns None if neither is usable.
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
