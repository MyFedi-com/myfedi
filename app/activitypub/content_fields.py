"""Reads the content fields of a post or comment from a peer's object: content warning, languages, media address and
quoted post. app.shared.new_content stores them on a new one, app.activitypub.util on an Update."""
from __future__ import annotations

import html
import re
from urllib.parse import urlsplit


from app.activitypub.custom_emoji import emoji_tags
from app.ap_values import _as_text, _as_dict, language_from_ap
from app.url_checks import url_is_storable
from app.utils import strip_quote_fallback, allowlist_html, shorten_string, html_to_text, emoji_url_filtered


CONTENT_WARNING_MAX_LENGTH = 500


def content_warning_from(obj: dict):
    """The content warning in a peer's object: its `summary` as plain text, or None. Mastodon and Pixelfed put the
    warning there on a Note; on any other type `summary` is a description unless `sensitive` is true.
    """
    summary = obj.get('summary')
    if not isinstance(summary, str):
        return None
    if obj.get('type') != 'Note' and obj.get('sensitive') is not True:
        return None
    return shorten_string(html_to_text(summary).strip(), CONTENT_WARNING_MAX_LENGTH) or None


LANGUAGE_TAG = re.compile(r'[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*')
MAX_LANGUAGE_VARIANTS = 10
MAX_VARIANT_SOURCE = 100_000


def primary_subtag(code) -> str | None:
    """`pt-BR` -> `pt`: the lowercase primary subtag of a BCP 47 tag, or None for anything that is not one."""
    if not isinstance(code, str) or not LANGUAGE_TAG.fullmatch(code):
        return None
    return code.split('-')[0].lower()


def _language_map(obj: dict, key: str) -> dict:
    """A peer's `contentMap`/`nameMap`/`summaryMap` as {primary subtag: str}; unusable entries are skipped."""
    value = obj.get(key)
    result = {}
    if isinstance(value, dict):
        for tag, entry in value.items():
            code = primary_subtag(tag)
            if code is not None and isinstance(entry, str):
                result.setdefault(code, entry)
    return result


def language_variants_from(obj: dict, quote_ap_id: str | None = None, titles: bool = True) -> tuple[str | None, dict | None]:
    """The default language code of `obj` and its other languages as {code: {title, body_html, cw}}.

    The default is the `contentMap` key whose text is `content`, else the `language` property's code, else the first
    usable key; (None, None) without a usable `contentMap`. Variant HTML is sanitised as `content` is.
    """
    contents = _language_map(obj, 'contentMap')
    if not contents:
        return None, None
    ap_language = language_from_ap(obj.get('language'))
    default = (next((code for code, text in contents.items() if text == obj.get('content')), None)
               or (primary_subtag(ap_language[0]) if ap_language else None)
               or next(iter(contents)))
    names, summaries = _language_map(obj, 'nameMap'), _language_map(obj, 'summaryMap')
    variants = {}
    # never another server's emoji, and never one the admin's filter excludes (custom_emoji)
    own_emoji = {key: url for key, (_, url) in emoji_tags(obj).items() if not emoji_url_filtered(url)}
    for code, source in contents.items():
        if code == default or len(source) > MAX_VARIANT_SOURCE:
            continue
        if len(variants) == MAX_LANGUAGE_VARIANTS:
            break
        if not (source.startswith('<p>') or source.startswith('<blockquote>')):
            source = '<p>' + source + '</p>'
        body_html = strip_quote_fallback(allowlist_html(source, emoji=own_emoji), quote_ap_id)
        if not html_to_text(body_html).strip():
            continue
        title = html.unescape(names[code].strip()) if titles and names.get(code, '').strip() else None
        cw = content_warning_from({**obj, 'summary': summaries[code]}) if code in summaries else None
        variants[code] = {'title': shorten_string(title, 255) if title else None, 'body_html': body_html, 'cw': cw}
    return default, variants or None


MEDIA_OBJECT_TYPES = ('Audio', 'Document', 'Image', 'Video')  # media objects a peer may Create as posts
# What the inbox and resolve_object file as a post
NEW_CONTENT_TYPES = ('Page', 'Article', 'Link', 'Note', 'Question', 'Event', *MEDIA_OBJECT_TYPES)
MEDIA_URL_KIND = {'Image': 'image', 'Audio': 'audio', 'Document': None}  # Video keeps its object id as the url
MAX_MEDIA_URL_ENTRIES = 20  # url or attachment entries read per object: each costs a url_is_storable check
MAX_POST_URL_LENGTH = 2048  # the width of Post.url
MAX_IMAGE_SOURCE_URL_LENGTH = 1024  # the width of File.source_url


def media_url_from(obj: dict, kind: str | None) -> str | None:
    """The media URL of an Image/Audio/Document object, whose `url` may be a string, a Link, an object or a list: the
    first entry whose `mediaType` is `kind/*`, else the first without one (any entry when `kind` is None). Only http(s)
    URLs that url_is_storable accepts and that fit their column count."""
    value = obj.get('url')
    entries = value[:MAX_MEDIA_URL_ENTRIES] if isinstance(value, list) else [value]
    fallback = None
    for entry in entries:
        media_type = None
        if isinstance(entry, dict):
            media_type = entry.get('mediaType') if isinstance(entry.get('mediaType'), str) else None
            entry = entry.get('href') or entry.get('url')
        # Longer than its column is a DataError; tested before url_is_storable, whose IDNA check of the host costs
        # time in proportion to its length.
        if not isinstance(entry, str) or not entry.lower().startswith(('http://', 'https://')) \
                or len(entry) > MAX_POST_URL_LENGTH or (kind == 'image' and len(entry) > MAX_IMAGE_SOURCE_URL_LENGTH) \
                or not url_is_storable(entry):
            continue
        if kind and media_type:
            if media_type.lower().startswith(kind + '/'):
                return entry
            continue  # e.g. Funkwhale's text/html page beside the audio
        if fallback is None:
            fallback = entry
    return fallback


def attachments_of(obj: dict) -> list:
    """The entries of a peer object's `attachment` list as dicts, and none when it is not a list."""
    attachments = obj.get('attachment')
    return [_as_dict(attachment) for attachment in attachments] if isinstance(attachments, list) else []


def audio_title_from(attachment: dict) -> str | None:
    """The title an Audio attachment gives its post, cut to what the title holds, or None when it gives none."""
    name = _as_text(attachment.get('name'), 255) if attachment.get('type') == 'Audio' else None
    return name if name and name.strip() else None


# FEP-044f first, then the Fedibird and Misskey legacy names
QUOTE_KEYS = ('quote', 'quoteUrl', 'quoteUri', '_misskey_quote')
_URL_FORBIDDEN = frozenset('"<>\\^`{|}')  # RFC 3986: never unencoded in a URI


def _valid_quote_id(value) -> bool:
    """Whether `value` can be stored and fetched as a quoted post's id: an ASCII http(s) URL with a host, no whitespace
    or control characters, that fits its column."""
    if not isinstance(value, str) or not value or len(value) > 255 or not value.isascii():
        return False
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f or c in _URL_FORBIDDEN for c in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname)


def quote_id_from(obj: dict) -> str | None:
    """The id `obj` quotes: the first valid value of QUOTE_KEYS, as a string or an object's `id`; None for none, or for
    a self-quote. An invalid value is skipped, so a later key still counts."""
    for key in QUOTE_KEYS:
        value = obj.get(key)
        if isinstance(value, dict):
            value = value.get('id')
        if _valid_quote_id(value):
            return None if value == obj.get('id') else value
    return None
