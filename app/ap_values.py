"""Reads single values out of a peer's ActivityPub JSON: text, numbers, URLs, dates, images, languages and keys."""
from __future__ import annotations

import math
from datetime import datetime, timezone


from app.clock import utcnow
from app.model_helpers import mastodon_extra_field_link


def image_url_from(value, prefer_last: bool = False):
    """The url out of an actor's or object's `icon`/`image`, or None.

    `value` may be a string, an object with a `url`, or a list of either. Of a list only one entry is read: the last
    with `prefer_last` (icons, where the largest is conventionally last), otherwise the first.

    Only http(s) is accepted: the result becomes `File.source_url`, which templates put in a bare `href` and
    this instance fetches. It is trimmed to that column's 1024 characters.
    """
    if isinstance(value, str):
        return _as_url(value, 1024)
    if isinstance(value, dict):
        return _as_url(value.get('url'), 1024)
    if isinstance(value, list) and value:
        entry = value[-1] if prefer_last else value[0]
        if isinstance(entry, dict):
            return _as_url(entry.get('url'), 1024)
        if isinstance(entry, str):
            return _as_url(entry, 1024)
    return None


def video_preview(obj: dict):
    """The thumbnail a video Note names in `preview`, as (url, alt text, width, height), or None.

    Loops sends `{type: Image, name, width, height, url: {href, mediaType}}`; `url` may also be a string or a list of
    such links, and `preview` a list of objects. A link whose mediaType is not an image is the video file itself,
    which is never fetched on the inbox path.
    """
    preview = obj.get('preview')
    if isinstance(preview, list):
        preview = next((p for p in preview if isinstance(p, dict) and p.get('type') == 'Image'), None)
    if not isinstance(preview, dict) or preview.get('type') != 'Image':
        return None
    link = preview.get('url')
    if isinstance(link, list):
        link = link[0] if link else None
    if isinstance(link, dict):
        if not str(link.get('mediaType') or 'image/').startswith('image/'):
            return None
        link = link.get('href')
    url = _as_url(link, 1024)
    if url is None:
        return None
    return url, _as_text(preview.get('name')), _as_int(preview.get('width'), None), _as_int(preview.get('height'), None)


def _as_int(value, default):
    """An integer out of a peer's document, or `default` for anything that is not a finite number. A wrong
    type in an Integer column is a DataError at commit, which loses the whole post.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            (isinstance(value, float) and not math.isfinite(value)):
        return default   # json reads NaN and Infinity, and int() of either raises
    return int(value)


def _as_float(value, default):
    """A float out of a peer's document, or `default` for anything that is not a number or is too big to be one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return float(value)
    except OverflowError:   # a JSON integer past about 1e308
        return default


def _as_text(value, limit=None):
    """A non-empty string out of a peer's document, or None. `limit` is the column's width: a longer value would be a
    DataError at commit, which loses the whole post.
    """
    if not isinstance(value, str) or not value:
        return None
    return value[:limit] if limit else value


def _as_url(value, limit=None):
    """An http(s) URL out of a peer's document, or None. Templates render these as links, so a `javascript:`
    URL must not be stored.
    """
    text = _as_text(value, limit)
    if text is None:
        return None
    return text if text.lower().startswith(('http://', 'https://')) else None


def _as_dict(value):
    """`value` if it is a mapping, or an empty dict. For the elements of a peer's array that only make sense
    as objects: `'type' in x` over a string element is a substring test, and the subscript after it raises.
    """
    return value if isinstance(value, dict) else {}


MORE_INFO_LINK_NAME = 'More info'


def more_info_link(url: str) -> dict:
    """An event's 'More info' link as it federates: an extra Link attachment, told apart from the post's own url by its
    name.
    """
    return {'type': 'Link', 'href': url, 'name': MORE_INFO_LINK_NAME}


def is_more_info_link(attachment) -> bool:
    """Whether a peer's attachment is an event's 'More info' link, so ingest does not take it for the post's url."""
    attachment = _as_dict(attachment)
    return attachment.get('type') == 'Link' and attachment.get('name') == MORE_INFO_LINK_NAME


def more_info_url_from(attachments):
    """The 'More info' link among a peer's attachments, scheme-checked as an Event's other links are, or None."""
    for attachment in attachments if isinstance(attachments, list) else []:
        if is_more_info_link(attachment):
            return _as_url(_as_dict(attachment).get('href'), 1024)
    return None


def actor_name_from_ap(activity_json, key='preferredUsername', limit=255):
    """The name a peer publishes for an actor under `key`, stripped and trimmed to `limit`, or None if there is no
    usable one. `activity_json` may be anything a peer's JSON decodes to.
    """
    if not isinstance(activity_json, dict):
        return None
    value = _as_text(activity_json.get(key))
    if value is None:
        return None
    value = value.strip()
    return value[:limit] if value else None


def parse_ap_timestamp(value):
    """A timestamp out of a peer's document as naive UTC, or None if it does not read as one.

    An offset is converted to UTC and dropped, since the columns are `timestamp without time zone`. Unlike
    `parse_ban_expiry`, a date in the past is accepted.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):   # OverflowError: a UTC instant before year 1 or after year 9999
        return None
    return parsed


def parse_ap_published(value):
    """A peer's `published`, as `parse_ap_timestamp` reads it, but never later than now. `posted_at` feeds the hot
    sort's `ranking`, so an unclamped far-future date would pin a post to the top of every feed. End times and
    expiries may legitimately be in the future and keep `parse_ap_timestamp`."""
    parsed = parse_ap_timestamp(value)
    if parsed is None:
        return None
    return min(parsed, utcnow())


def property_value_fields(attachment, limit=1024):
    """The (label, text) pairs out of an actor's `attachment`, stripped and trimmed to `limit`, the width of
    `UserExtraField.label` and `text`.

    An entry that cannot be read is skipped, so one bad field does not stop the profile refresh. Mastodon's anchors
    are converted to plain links.
    """
    if not isinstance(attachment, list):
        return []

    fields = []
    for entry in attachment:
        if not isinstance(entry, dict) or entry.get('type') != 'PropertyValue':
            continue
        label, text = entry.get('name'), entry.get('value')
        if not isinstance(label, str) or not isinstance(text, str):
            continue
        if '<a ' in text:
            text = mastodon_extra_field_link(text)
        fields.append((label.strip()[:limit], text.strip()[:limit]))
    return fields


def public_key_pem(document):
    """The PEM a peer's actor document offers, or None."""
    if not isinstance(document, dict):
        return None
    key = document.get('publicKey')
    if not isinstance(key, dict):
        return None
    pem = key.get('publicKeyPem')
    return pem if isinstance(pem, str) and pem else None


def language_from_ap(value):
    """The (code, name) of a Language out of a peer's `language` entry, or None.

    Both are trimmed to their columns' widths. A missing name falls back to the code; without an `identifier` the
    answer is None.
    """
    if not isinstance(value, dict):
        return None
    code = _as_text(value.get('identifier'), 5)
    if not code:
        return None
    return code, _as_text(value.get('name'), 50) or code
