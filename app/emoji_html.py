"""Custom emoji as HTML images, and those images back as text."""
from __future__ import annotations

import re
from html import escape as html_escape



def emoji_img(token: str, url: str) -> str:
    """The <img> a custom emoji is drawn with; `token` (':blobcat:') is its alt text, for screen readers and copying."""
    token, url = html_escape(token, quote=True), html_escape(url, quote=True)
    return (f'<img class="custom-emoji" alt="{token}" title="{token}" src="{url}" '
            f'referrerpolicy="no-referrer">')


def replace_emoji(text: str, emoji: dict | None) -> str:
    """`text` (HTML) with each `:token:` of `emoji` ({lowercased token: url}) drawn as its image. Tokens inside a
    tag (an attribute such as title=":x:") are left alone, so the markup stays well formed."""
    if not emoji or not text:
        return text
    tokens = sorted(emoji, key=len, reverse=True)
    pattern = re.compile('(<[^>]*>)|(' + '|'.join(re.escape(token) for token in tokens) + ')', re.IGNORECASE)
    return pattern.sub(lambda m: m.group(1) or emoji_img(m.group(2), emoji[m.group(2).lower()]), text)


EMOJI_IMG_RE = re.compile(r'<img\b[^>]*\bclass="custom-emoji"[^>]*>', re.IGNORECASE)
_EMOJI_ALT_RE = re.compile(r'\balt="(:[A-Za-z0-9_+-]{1,48}:)"')


def emoji_as_text(text: str) -> str:
    """`text` (HTML) with each image replace_emoji drew put back as its `:token:`, for clients that draw it."""
    def token(m):
        alt = _EMOJI_ALT_RE.search(m.group(0))
        return alt.group(1) if alt else m.group(0)
    return EMOJI_IMG_RE.sub(token, text) if text else text
