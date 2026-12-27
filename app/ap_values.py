"""Reads single values out of a peer's ActivityPub JSON: text, numbers, URLs, dates, images, languages and keys."""
from __future__ import annotations

import math
from datetime import datetime, timezone


from app.clock import utcnow
from app.model_helpers import mastodon_extra_field_link


def image_url_from(value, prefer_last: bool = False):
    """The url out of an actor's or object's `icon`/`image`, whatever shape a peer
    sent.

    D1325 gave the three profile-refresh tasks and `actor_json_to_model` one
    reading of these two keys. D1341 is the copy this file kept: `new_post`'s Video
    branch read `request_json['object']['icon'][-1]['url']` behind an
    `isinstance(..., list)` test that says nothing about the list being non-empty
    or its entries being objects, so a peer's Video with `icon: []` was an
    IndexError and `icon: [5]` a TypeError -- and the post was lost either way.

    Round 143's property test looked for the shape in `app/activitypub/util.py`
    only, which is why this one survived it (fact 687, one file over). It now scans
    every file under app/.

    Which end of a list is used is kept as it was: the LAST entry for an icon, where
    the largest is conventionally offered, and the FIRST for an image. An entry that
    is unusable gives None rather than a look at the other end.

    D1405. Every shape is read through `_as_url`, so the scheme is checked here and
    nowhere else. What this function returns becomes `File.source_url`, and
    `File.view_url()`, `User.avatar_image()`, `User.cover_image()` and the Community
    and Feed equivalents all return that string unchanged when there is no local copy
    (`served_path` rewrites only our own `app/` paths). Twelve templates put
    `view_url()` in a bare `href` and eight put `avatar_image()`/`cover_image()` there,
    including `user/show_profile.html:40` -- so an actor with
    `icon: {"url": "javascript:alert(document.domain)"}` was a clickable javascript:
    link on its own profile page for every visitor. Measured:

        PROBE actor icon      source_url='javascript:alert(document.domain)'
              avatar_image()  'javascript:alert(document.domain)'
              cover_image()   'javascript:alert(2)'

    An ALLOWLIST of http(s) rather than the href blocklist `Post.url` gets
    (`url_is_storable`), and the reason is what the value is FOR: this instance fetches
    it, with `httpx`, in `make_image_sizes`. A scheme httpx cannot fetch is not a
    picture this instance could ever display, so there is no legitimate `magnet:` or
    `matrix:` image to protect and nothing to audit -- the argument recorded at
    UNSAFE_URL_SCHEMES for keeping link schemes open does not apply to an image.

    1024 is `File.source_url`'s own width, so a peer cannot make a DataError at commit
    out of a very long url either.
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
    """The thumbnail a video Note names in `preview`, as (url, alt text, width, height), or None (I1, I2).

    Loops sends `{type: Image, name, width, height, url: {href, mediaType}}`; `url` may also be a string or a list
    of such links, and `preview` a list of objects. A link whose mediaType is not an image is passed over: that
    would be the video file itself, which is never fetched on the inbox path (C4 ruling R2)."""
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
    """An integer out of a peer's document, or `default`.

    D1339's companions. These columns are Integer, Float and String, so a peer
    sending a list where a number belongs is a DataError at commit -- which
    poisons the transaction and loses the post, not just the field.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            (isinstance(value, float) and not math.isfinite(value)):
        return default   # json reads NaN and Infinity, and int() of either raises
    return int(value)


def _as_float(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return float(value)
    except OverflowError:   # a JSON integer past about 1e308
        return default


def _as_text(value, limit=None):
    """A string out of a peer's document, or None, trimmed to what fits.

    `limit` is the column's own width. A peer choosing a 200-character timezone
    for a `String(30)` is a DataError at commit, which loses the post and not just
    the field -- the same arithmetic as every other value here.
    """
    if not isinstance(value, str) or not value:
        return None
    return value[:limit] if limit else value


def _as_url(value, limit=None):
    """An http(s) URL out of a peer's document, or None.

    D1403. Three of an Event's fields are URLs a peer supplies, and all three were read
    with `_as_text` -- which checks that the value is a string and trims it to the
    column's width, and says nothing about its scheme. `post/_post_full.html:219`
    renders one of them as a link:

        <a href="{{ event.online_link }}" target="_blank" rel="nofollow ugc">

    so a peer sending `onlineLink: "javascript:alert(document.domain)"` got a clickable
    `javascript:` href on the post page. Measured, straight out of `new_post`:

        stored online_link:                'javascript:alert(document.domain)'
        stored external_participation_url: 'javascript:alert(2)'
        stored buy_tickets_link:           'javascript:alert(3)'

    `rel="nofollow ugc"` does not stop a scheme from executing, and the other two are
    stored unrendered today -- a template linking them later would inherit the hole.

    `http://` and `https://` are exactly what the local form requires of the same
    fields (`CreateEventForm.online_link`, `Regexp(r'^https?://')`), so the two
    producers of an Event now agree on what a link is. A value that is not one is
    dropped rather than refused: the rest of the event is still worth ingesting, and
    None is what these columns hold for an event that named no link at all.
    """
    text = _as_text(value, limit)
    if text is None:
        return None
    return text if text.lower().startswith(('http://', 'https://')) else None


def _as_dict(value):
    """A mapping out of a peer's document, or an empty one.

    D1397. `'type' in x and x['type'] == 'Mention'` is how this codebase reads an
    element of a peer's array, and over a STRING element `in` is a substring test
    while the subscript is `TypeError: string indices must be integers`. Every
    actor URL that happens to contain the key reaches it -- `prototype`,
    `typewriter`, `stereotype`, `.../type/1` -- and the exception leaves the inbox
    request through the handler, so one crafted `tag` entry stops the activity
    being processed at all. The arrays themselves are `isinstance(..., list)`
    checked at every site; their ELEMENTS were not.

    An empty dict rather than None, so the reads that follow need no second guard:
    `'type' in {}` is False and `{}.get('type')` is None, which is what a peer
    sending something that is not an object should amount to.

    Where a bare string IS meaningful -- an `attributedTo` entry naming an actor by
    url -- the caller keeps its own `isinstance(..., str)` arm, as
    app/activitypub/util.py:4472 and :4556 already do. This helper is for the
    elements that only ever make sense as objects.
    """
    return value if isinstance(value, dict) else {}


# R223: an event's 'More info' link federates as an extra Link attachment carrying this name, which is how
# ingest tells it apart from a Link holding the post's own url
MORE_INFO_LINK_NAME = 'More info'


def more_info_link(url: str) -> dict:
    return {'type': 'Link', 'href': url, 'name': MORE_INFO_LINK_NAME}


def is_more_info_link(attachment) -> bool:
    attachment = _as_dict(attachment)
    return attachment.get('type') == 'Link' and attachment.get('name') == MORE_INFO_LINK_NAME


def more_info_url_from(attachments):
    """The 'More info' link among a peer's attachments, scheme-checked as an Event's other links are, or None."""
    for attachment in attachments if isinstance(attachments, list) else []:
        if is_more_info_link(attachment):
            return _as_url(_as_dict(attachment).get('href'), 1024)
    return None


def actor_name_from_ap(activity_json, key='preferredUsername', limit=255):
    """The name a peer publishes for an actor under `key`, or None if it published
    nothing a name column can hold.

    D1372. Four places read `preferredUsername` by hand as
    `activity_json['preferredUsername'].strip()`, and one untrusted value failed
    three different ways: the key absent was `KeyError`, a number or a list was
    `AttributeError: 'int' object has no attribute 'strip'`, and a value wider than
    the column was a `DataError` at commit. In `refresh_user_profile_task` any of
    those aborts the task, so an actor whose document carries
    `preferredUsername: null` can never be refreshed again -- and the guard that
    was there, `except KeyError`, catches exactly one of the three.

    Stripped before the width test, because the width that matters is the width of
    what is stored. The mapping test is `public_key_pem`'s: what reaches these
    readers is whatever a peer's `.json()` returned, which may be a list or a bare
    string.
    """
    if not isinstance(activity_json, dict):
        return None
    value = _as_text(activity_json.get(key))
    if value is None:
        return None
    value = value.strip()
    return value[:limit] if value else None


def parse_ap_timestamp(value):
    """A timestamp out of a peer's document, or None if it does not read as one.

    Named for polls when it was written (`parse_poll_end_time`) and renamed when
    the Event branches turned out to need exactly the same thing: a string from a
    peer going into a `db.DateTime` column.

    D1330. `new_post` assigned `request_json['object']['endTime']` straight into
    `Poll.end_poll`, a DateTime column, so a peer sending `endTime: "not a
    date"` was

        DataError: (psycopg2.errors.InvalidDatetimeFormat) invalid input syntax
        for type timestamp: "not a date"

    -- which also poisons the transaction, so the post is lost as well as the
    poll. The UPDATE path in `app/activitypub/util.py` already refused a missing
    endTime and assigned the string the same way; both go through this now.

    `parse_ban_expiry` beside it is the same two-step parse and is NOT reused: it
    answers None for a date in the past, which is right for a ban and wrong for a
    poll, since a poll that has already closed still has an end time.

    An offset is converted to UTC and dropped, because `Poll.end_poll` is
    `timestamp without time zone` and everything else in this file stores naive
    UTC (`utcnow`). Storing an AWARE datetime there would leave the conversion to
    the database session's own TimeZone, so the same document would mean different
    instants on differently configured servers. What the peer's string used to do
    was worse still: assigned as a string, PostgreSQL discarded the offset
    entirely, so `12:00+05:00` stored as 12:00 rather than 07:00 and the poll
    closed five hours late (recorded by round 129's
    `test_the_end_time_string_is_cast_by_postgres_to_a_naive_datetime`, which now
    asserts the conversion instead).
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
    """The (label, text) pairs out of an actor's `attachment`, ready to store.

    D1354. Two copies of this loop read `field_data['type']`, `['value']` and
    `['name']` outright and then called `.strip()` on both, so every one of these
    raised out of `refresh_user_profile_task` -- and a task that raises leaves the
    actor UNREFRESHABLE, which is the consequence D1325 was about. Measured, each
    as the only entry of `attachment`:

        {'type': 'PropertyValue'}                    KeyError: 'value'
        {'type': 'PropertyValue', 'value': 'x'}      KeyError: 'name'
        {'type': 'PropertyValue', 'name': 'n'}       KeyError: 'value'
        {'type': ..., 'name': 'n', 'value': 5}       TypeError: argument of type
                                                     'int' is not iterable
        {'type': ..., 'name': 5, 'value': 'x'}       AttributeError: 'int' object
                                                     has no attribute 'strip'
        {'type': ..., 'name': 'n', 'value': None}    TypeError: argument of type
                                                     'NoneType' is not iterable
        {'value': 'x', 'name': 'n'}                  KeyError: 'type'
        'a string'                                   TypeError: string indices
                                                     must be integers
        5                                            TypeError: 'int' object is
                                                     not subscriptable
        None                                         TypeError: 'NoneType' object
                                                     is not subscriptable
        name and value of 3000 characters            DataError: value too long
                                                     for type character varying

    An entry this instance cannot read is SKIPPED rather than losing the refresh:
    the rest of the profile is still worth applying. `limit` is
    `UserExtraField.label`/`text`'s own String(1024), because a column width is not
    a validation rule the peer knows about.

    The Mastodon anchor conversion stays here so both callers share it -- the
    substring test `'<a ' in value` is only safe once `value` is known to be a str.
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
    """The PEM a peer's actor document offers, or None.

    D1354. `activity_json['publicKey']['publicKeyPem']` in
    `refresh_user_profile_task` was a KeyError for a document with no `publicKey`,
    a TypeError for one where it is a string or a number, and -- worse than either
    -- `{'publicKeyPem': None}` stored the STRING 'None' as the key, which no
    signature can ever verify against.
    """
    if not isinstance(document, dict):
        return None
    key = document.get('publicKey')
    if not isinstance(key, dict):
        return None
    pem = key.get('publicKeyPem')
    return pem if isinstance(pem, str) and pem else None


def language_from_ap(value):
    """The (code, name) of a Language out of a peer's `language` entry, or None.

    D1355. Seven sites read `['identifier']` and `['name']` off whatever the peer
    sent. Measured through `refresh_community_profile_task`, each as the only entry
    of a community's `language` list:

        'en'                                 TypeError: string indices must be
                                             integers -- and a list of plain
                                             language codes is a shape peers send
        {'identifier': 'en'}                 KeyError: 'name'
        {'name': 'English'}                  KeyError: 'identifier'
        {'identifier': 5, 'name': '...'}     ProgrammingError: operator does not
                                             exist: character varying = integer
        None / 5                             TypeError: not subscriptable
        a 50-character identifier            DataError: value too long for type
                                             character varying

    `Language.code` is String(5) and `Language.name` is String(50), so both are
    capped: a column width is not a validation rule the peer knows about. A missing
    name falls back to the code, because a language this instance can identify is
    worth keeping even unnamed -- but without an identifier there is nothing to
    key on, so that gives None and the caller skips the entry.
    """
    if not isinstance(value, dict):
        return None
    code = _as_text(value.get('identifier'), 5)
    if not code:
        return None
    return code, _as_text(value.get('name'), 50) or code
