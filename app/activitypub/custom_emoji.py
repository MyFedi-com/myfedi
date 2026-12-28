"""Custom emoji carried by ActivityPub objects.

Mastodon, Misskey, Akkoma, Pleroma, GoToSocial and PieFed put an `Emoji` entry in the `tag` of each object that uses
one. They are stored under the author's instance, and remote content is drawn with its own instance's emoji only.
"""
import re
import time

from sqlalchemy import case, func

import app.extensions as app_pkg
from app.extensions import db
from app.models import Emoji, Instance
from app.model_helpers import guess_mime_type
from app.storefront import PRIMARY_INSTANCE_ID, hosted_instance_ids, link_on
from app.utils import emoji_url_filtered, forget_emoji, instance_emoji, get_setting, instance_allowed, \
    instance_banned, unfiltered_emoji

EMOJI_TAGS_MAX = 64
EMOJI_PER_INSTANCE_MAX = 2000
_SHORTCODE_RE = re.compile(r':?([A-Za-z0-9_+-]{1,48}):?')   # fits Emoji.token, String, with its colons
_URL_MAX = 1024                                      # the width of Emoji.url
_URL_BAD_RE = re.compile(r'[\s"\'<>`\\]')
# When a relayed reaction's origin fails to answer it is left alone for a while, per relay and reactor's instance, so
# one relay's made-up ids never hold back another's. The schedule is that of outbound delivery retries (signature.py);
# a success clears it.
RELAYED_FETCH_BACKOFF_FIRST = 60
RELAYED_FETCH_BACKOFF_MAX = 15360


def _icon_url(icon) -> str | None:
    """The image address of an Emoji tag's `icon`, or None unless it is an https URL with no character that could break
    out of the attribute it is drawn in, and fits its column."""
    if isinstance(icon, list):
        icon = icon[0] if icon else None
    if isinstance(icon, dict):
        icon = icon.get('url')
        if isinstance(icon, dict):
            icon = icon.get('href')
    if not isinstance(icon, str) or len(icon) > _URL_MAX or not icon.lower().startswith('https://') \
            or _URL_BAD_RE.search(icon):
        return None
    return icon


def emoji_tags(obj) -> dict:
    """The Emoji tags of `obj`: {lowercased ':token:': (':token:' as sent, image url)}."""
    tags = obj.get('tag') if isinstance(obj, dict) else None
    if isinstance(tags, dict):
        tags = [tags]
    if not isinstance(tags, list):
        return {}
    found = {}
    for tag in tags[:EMOJI_TAGS_MAX]:
        if not isinstance(tag, dict) or tag.get('type') != 'Emoji' or not isinstance(tag.get('name'), str):
            continue
        shortcode = _SHORTCODE_RE.fullmatch(tag['name'].strip())
        url = _icon_url(tag.get('icon'))
        if shortcode and url:
            token = f':{shortcode.group(1)}:'
            found.setdefault(token.lower(), (token, url))
    return found


def _learns_for(instance_id, session) -> bool:
    """Whether emoji are learned from this instance: not one hosted here, whose emoji are the admin's list, and not one
    this server does not federate with."""
    if not instance_id or instance_id in hosted_instance_ids():
        return False
    instance = session.get(Instance, instance_id)
    if instance is None or not instance.domain:
        return False
    if get_setting('use_allowlist', False):
        return instance_allowed(instance.domain)
    return not instance_banned(instance.domain)


def learn_emoji(obj, instance_id, session=None) -> dict:
    """Store `obj`'s Emoji tags under `instance_id`, for the caller to commit, and return the usable ones as
    {lowercased token: url}. Empty when that instance's emoji are not learned (ours, banned, not allowlisted); ones
    the admin's filter excludes are left out. `session` is the caller's, when it is not db.session.
    """
    session = session or db.session
    tags = emoji_tags(obj)
    if not tags or not _learns_for(instance_id, session):
        return {}
    learned, changed = {}, False
    room = EMOJI_PER_INSTANCE_MAX - session.query(func.count(Emoji.id)).filter(Emoji.instance_id == instance_id).scalar()
    existing = {e.token.lower(): e for e in
                session.query(Emoji).filter(Emoji.instance_id == instance_id,
                                            func.lower(Emoji.token).in_(list(tags))).order_by(Emoji.id).all()}
    for key, (token, url) in tags.items():
        if emoji_url_filtered(url):
            continue
        row = existing.get(key)
        if row is None:
            if room <= 0:   # full: what it already has still draws, nothing new is stored or drawn
                continue
            session.add(Emoji(instance_id=instance_id, token=token, url=url))
            room -= 1
            changed = True
        elif row.url != url:
            row.url = url
            changed = True
        learned[key] = url
    if changed:
        forget_emoji()
    return learned


def remote_emoji(obj, instance_id, session=None) -> dict:
    """What remote content (`obj`, from `instance_id`) is drawn with: its instance's known emoji, overridden by its own
    tags (which are learned). Never another instance's, never ours: an author without such an emoji gets the text."""
    if not _learns_for(instance_id, session or db.session):
        return {}
    known = dict(instance_emoji(instance_id))
    known.update(learn_emoji(obj, instance_id, session))
    return known


def reaction_emoji(user, token: str, session=None) -> Emoji | None:
    """The custom emoji a member's reaction `token` (':name:', any case) is drawn with, as `reaction_rows` picks one:
    the member's instance's, else ours, else any instance's; only one with an https image the admin's emoji filter
    allows. None when this server holds no such emoji, so a client's reaction with it is refused (C2S stage 33, E2)."""
    query = (session or db.session).query(Emoji).filter(func.lower(Emoji.token) == token.lower(),
                                                        Emoji.url.like('https://%'))
    first = case((Emoji.instance_id == user.instance_id, 0), (Emoji.instance_id == PRIMARY_INSTANCE_ID, 1), else_=2)
    return unfiltered_emoji(query).order_by(first, Emoji.instance_id, Emoji.id).first()


def reaction_tag(emoji: Emoji, base: str) -> dict:
    """The `Emoji` tag a reaction with a custom emoji carries (FEP-c0e0), so a peer that does not hold it can draw it;
    our own files named on `base`, the origin the reaction's object federates from."""
    return {'type': 'Emoji', 'name': emoji.token,
            'icon': {'type': 'Image', 'mediaType': guess_mime_type(emoji.url), 'url': link_on(emoji.url, base)}}


def _relayed_fetch_key(relay_host, instance_id) -> str:
    """The Redis key of the failed-fetch count for one relay and one reactor's instance."""
    return f'emoji-relay-fetch:{relay_host}:{instance_id}'


def relayed_fetch_waiting(relay_host, instance_id) -> bool:
    """True while reactions `relay_host` relays from `instance_id` are backing off after a failed fetch."""
    until = app_pkg.redis_client.hget(_relayed_fetch_key(relay_host, instance_id), 'until')
    return until is not None and float(until) > time.time()


def _relayed_fetch_failed(relay_host, instance_id) -> None:
    """Count a failed fetch (no answer, or not the reaction relayed) and back off: 1 min, 2, 4, ... up to the cap."""
    key = _relayed_fetch_key(relay_host, instance_id)
    failures = app_pkg.redis_client.hincrby(key, 'failures', 1)
    wait = min(RELAYED_FETCH_BACKOFF_FIRST * 2 ** min(failures - 1, 32), RELAYED_FETCH_BACKOFF_MAX)
    app_pkg.redis_client.hset(key, 'until', time.time() + wait)
