"""Post flair and event posts through the C2S API (docs/superpowers/specs/2026-12-27-c2s-flair-events-design.md): a
community's flairs as its item names them (F1), the flairs a post's `tag` names (F3, F4), an `Event` object read into
the shared post's event input with the website's event form's checks (F5), and the posts of flairs the owner hid left
out of the reads (F6). Posts and events are made and edited through the shared post code, as the website's are.

c2s imports this module, as it does c2s_polls; this one must import nothing of c2s.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.activitypub.c2s_refusal import Refused
from app.ap_values import is_more_info_link
from app.clock import utcnow
from app.constants import EVENT_LINK_MAX
from app.models import Community, CommunityFlair, CommunityFlairBlock, Post, User
from app.url_checks import url_is_storable
from app.utils import domain_name_from_url, get_timezones, link_refused

FLAIR_TYPE = 'lemmy:CommunityTag'
EVENT_TYPE = 'Event'
# The website's "Cost" choices (CreateEventForm.join_mode), which this server federates as `joinMode`
JOIN_MODES = ('free', 'donation', 'paid')
_LOCATION_FIELDS = ('address', 'city', 'country')


def community_flairs(community: Community) -> list[dict]:
    """F1: the community's flairs as its `Group` actor names them in `lemmy:tagsForPosts`, ordered by name; empty for a
    community with none. For the community item a C2S read lists."""
    return sorted(community.flair_for_ap(version=1), key=lambda entry: (entry['display_name'] or '').lower())


def flair_named(name, community: Community) -> CommunityFlair | None:
    """The community's flair a client named: by its stored `ap_id`, or by an id ending in `/c/<the community>/tag/<the
    flair's number>` on any host, as F1 and a post's `tag` name it (a remote community's flairs are named on the host
    of whoever serves the copy). Only `community`'s own flairs can match, so the host does not matter."""
    if not isinstance(name, str) or not name:
        return None
    for flair in community.flair:
        if flair.ap_id == name:
            return flair
    head, _sep, number = name.rpartition('/tag/')
    if not number.isascii() or not number.isdigit():
        return None
    if not any(head.endswith(f'/c/{place}') for place in {community.name, community.link()}):
        return None
    return next((flair for flair in community.flair if flair.id == int(number)), None)


def named_flairs(obj: dict, community: Community) -> list[CommunityFlair] | None:
    """F3, F4: the community's flairs the object's `tag` names, each once and in the order named; None when the object
    has no `tag` (an edit then keeps the post's flair). Entries of other types are ignored. Refused when an entry names
    no flair of `community`, with nothing made or changed."""
    if 'tag' not in obj:
        return None
    entries = obj['tag'] if isinstance(obj['tag'], list) else [obj['tag']]
    chosen = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('type') != FLAIR_TYPE:
            continue
        name = entry.get('id')
        flair = flair_named(name, community)
        if flair is None:
            raise Refused(f'{name} is not a flair of {community.display_name()}', 400)
        if flair not in chosen:
            chosen.append(flair)
    return chosen


def is_event(obj) -> bool:
    """Whether a Create's or Update's object is an `Event`."""
    return isinstance(obj, dict) and obj.get('type') == EVENT_TYPE


def _when(obj: dict, name: str) -> datetime:
    """An ISO 8601 time with its offset, as UTC without a zone (as Event keeps its times); refused when missing or
    unreadable, or without an offset, which would leave its instant unknown."""
    value = obj.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Refused(f'An event needs a {name}', 400)
    try:
        moment = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        raise Refused(f'{name} must be a time', 400) from None
    if moment.tzinfo is None:
        raise Refused(f'{name} must name its offset', 400)
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _zone(obj: dict) -> str:
    """The event's zone name, one the website's form offers (`get_timezones`); refused otherwise."""
    value = obj.get('timezone')
    names = {name for zones in get_timezones().values() for name, _label in zones}
    if not isinstance(value, str) or value not in names:
        raise Refused('An event needs a timezone this server knows', 400)
    return value


def _web_link(value, name: str) -> str | None:
    """An http or https link of at most EVENT_LINK_MAX characters, None when not given; refused otherwise, and refused as no
    post may store or link to one: when it cannot be parsed or a browser would read its host differently
    (url_is_storable), or its domain is refused (link_refused: banned, or a *.pages.dev site while that setting is on)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not value.strip().lower().startswith(('http://', 'https://')):
        raise Refused(f'{name} must start with http:// or https://', 400)
    link = value.strip()
    if len(link) > EVENT_LINK_MAX:
        raise Refused(f'Links can be at most {EVENT_LINK_MAX} characters.', 400)
    if not url_is_storable(link) or domain_name_from_url(link) is None:
        raise Refused('This URL could not be understood. Please check it and try again.', 400)
    if link_refused(link):
        raise Refused(f'Links to {domain_name_from_url(link)} are not allowed.', 400)
    return link


def more_info_link(obj: dict) -> str | None:
    """The `href` of the object's 'More info' Link attachment (app.ap_values.more_info_link's shape), if any."""
    attachments = obj.get('attachment')
    for attachment in attachments if isinstance(attachments, list) else [attachments]:
        if is_more_info_link(attachment):
            return _web_link(attachment.get('href'), 'The more information link')
    return None


def other_link(obj: dict) -> bool:
    """Whether the object names a link other than its 'More info' one: an event shares none."""
    attachments = obj.get('attachment')
    for attachment in attachments if isinstance(attachments, list) else [attachments]:
        if isinstance(attachment, dict) and attachment.get('type') == 'Link' and not is_more_info_link(attachment):
            return True
    return obj.get('url') not in (None, '')


def _place(obj: dict) -> dict:
    """The event's place, `{address, city, country}`, each required and text, nothing else; refused otherwise with the
    website's words."""
    location = obj.get('location')
    if not isinstance(location, dict) or set(location) - set(_LOCATION_FIELDS):
        raise Refused('location names an address, a city and a country', 400)
    place = {}
    for field in _LOCATION_FIELDS:
        value = location.get(field)
        if not isinstance(value, str) or not value.strip():
            raise Refused(f'{field.capitalize()} is required for physical events.', 400)
        place[field] = value.strip()
    return place


def _attendees(obj: dict) -> int:
    """The attendee limit: a whole number from 0, where 0 (or none given) is no limit."""
    value = obj.get('maximumAttendeeCapacity', 0)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Refused('maximumAttendeeCapacity must be a whole number from 0', 400)
    return value


def event_input(obj: dict, community: Community) -> dict:
    """F5: the shared post's `event` input for an `Event` object, its times in UTC as the website's form keeps them.
    Refused, with nothing made, where the community's server takes no events and as CreateEventForm refuses: a time in
    the past, a start after the end, an online event without its link, a place without its address, city or country."""
    if not community.instance.can_event():
        raise Refused(f'Events cannot be posted to {community.display_name()}', 400)
    start, end = _when(obj, 'startTime'), _when(obj, 'endTime')
    zone = _zone(obj)
    now = utcnow()
    if start < now or end < now:
        raise Refused('This time is in the past.', 400)
    if start > end:
        raise Refused('Start must be less than end.', 400)
    online = obj.get('isOnline', False)
    if not isinstance(online, bool):
        raise Refused('isOnline must be true or false', 400)
    link = _web_link(obj.get('onlineLink'), 'The online link')
    if online and link is None:
        raise Refused('Online link is required for online events.', 400)
    mode = obj.get('joinMode', 'free')
    if mode not in JOIN_MODES:
        raise Refused(f"joinMode must be one of {', '.join(JOIN_MODES)}", 400)
    return {'start': start, 'end': end, 'timezone': zone, 'online': online, 'online_link': link,
            'location': {field: '' for field in _LOCATION_FIELDS} if online else _place(obj),
            'join_mode': mode, 'max_attendees': _attendees(obj), 'more_info_url': more_info_link(obj)}


def hidden_flair_ids(user: User) -> set[int]:
    """F6: the flairs the owner hid on the website (CommunityFlairBlock)."""
    return {row.community_flair_id for row in CommunityFlairBlock.query.filter_by(user_id=user.id)}


def shown(rows: list, hidden: set[int], filtered: int | None = None) -> list:
    """F6: `rows` without the posts that carry a flair the owner hid, as the website's lists leave them out; a read
    filtered (F2) by one flair keeps that flair's posts, as the website does. Comments and other rows stay."""
    if not hidden:
        return rows
    return [row for row in rows if not isinstance(row, Post)
            or not any(flair.id in hidden and flair.id != filtered for flair in row.flair)]

