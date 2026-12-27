"""Finds the episode address and title in a Castopod podcast's note."""
from __future__ import annotations

import html
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.activitypub.objects import host_of
from app.ap_values import _as_url
from app.utils import shorten_string


# C1. A Castopod episode is announced as a plain Note whose content opens with a link to the episode page
# (`https://pod.example/@mypod/episodes/ep-1`). The Note carries no attachment: the audio lives on the
# `PodcastEpisode` object served at that url, so ingest fetches it afterwards.
_CASTOPOD_EPISODE_PATH = re.compile(r'/@[^/]+/episodes/[^/]+/?')
_CASTOPOD_EPISODE_LINK = re.compile(r'^\s*(?:<p>\s*)?<a\s[^>]*?href="([^"]+)"', re.IGNORECASE)


def castopod_episode_url(note: dict, actor_ap_id: str):
    """The episode page url a Castopod announcement Note opens with, or None.

    The link must be on the author's own host, which stops a Note from naming some third party's url as
    the thing this instance should fetch.
    """
    if not isinstance(note, dict) or note.get('type') != 'Note' or note.get('inReplyTo'):
        return None
    content = note.get('content')
    if not isinstance(content, str):
        return None
    match = _CASTOPOD_EPISODE_LINK.match(content)
    if not match:
        return None
    href = _as_url(html.unescape(match.group(1)), 1024)
    if not href:
        return None
    try:
        parsed = urlparse(href)
    except ValueError:   # an unbalanced IPv6 bracket, a host failing NFKC: no episode
        return None
    if not _CASTOPOD_EPISODE_PATH.fullmatch(parsed.path or '') or parsed.query or not actor_ap_id:
        return None
    if not parsed.hostname or parsed.hostname != host_of(actor_ap_id):
        return None
    return href


POST_TITLE_LIMIT = 255   # Post.title is String(255)


def _note_urls(note: dict) -> set:
    """The Note's own `url` values: a string, a Link's href, or a list of either."""
    value = note.get('url')
    values = value if isinstance(value, list) else [value]
    urls = set()
    for entry in values:
        href = entry.get('href') if isinstance(entry, dict) else entry
        if isinstance(href, str) and href:
            urls.add(href)
    return urls


def podcast_episode_title(note: dict, user, community) -> str | None:
    """D24: the title of a podcast's own episode Note going to its twin community: the text of the first link in the
    content that points to the episode -- the Note's `url`, or a link on the podcast's host under its
    `/@handle/episodes/` path -- whitespace collapsed and capped like other titles. None for any other Note, or when
    there is no such link (the caller keeps its own title rule). Castopod's Note is just that link, and the text up to
    its first period ('208. Martin Connor - ...') made the title '208'."""
    if user is None or community is None or user.is_local() or not user.ap_profile_id or \
            community.user_id != user.id or community.ap_profile_id != user.ap_profile_id:
        return None
    if not isinstance(note, dict) or not isinstance(note.get('content'), str):
        return None
    own_host = host_of(user.ap_profile_id)
    episodes = urlparse(user.ap_public_url or user.ap_profile_id).path.rstrip('/').lower() + '/episodes/'
    note_urls = _note_urls(note)
    for anchor in BeautifulSoup(note['content'], 'html.parser').find_all('a', href=True):
        href = anchor['href']
        try:
            on_episode_path = host_of(href) == own_host and urlparse(href).path.lower().startswith(episodes)
        except ValueError:
            on_episode_path = False
        if href in note_urls or on_episode_path:
            text = ' '.join(anchor.get_text(' ').split())
            if text:
                return shorten_string(text, POST_TITLE_LIMIT)
    return None
