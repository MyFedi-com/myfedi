"""How a keyword filter's words (app.models.Filter) are held and matched, shared by the website, the Mastodon API and the
client-to-server API so all three catch the same things."""
from __future__ import annotations

import re


class AnywhereKeyword(str):
    """A filter's keyword that matches inside a longer word too, as a Mastodon app asks with whole_word false. A keyword
    that is a plain str matches only as a whole word or phrase, as every keyword written on the website does."""

    def lower(self) -> AnywhereKeyword:
        """In lower case, still matching anywhere (str's own answers a plain str)."""
        return AnywhereKeyword(super().lower())


def keyword_in_text(keyword: str, text: str) -> bool:
    """Whether `text` holds `keyword`, in any case: anywhere for an AnywhereKeyword, else as a whole word or phrase, so
    "class" does not catch a text about a classic."""
    keyword_lower, text_lower = keyword.lower(), text.lower()
    if isinstance(keyword, AnywhereKeyword):
        return keyword_lower in text_lower
    return re.search(rf'(?<!\w){re.escape(keyword_lower)}(?!\w)', text_lower) is not None


def matching_filter(content_filters: dict | None, text: str) -> str | bool:
    """The name of the first of a viewer's filters (name to keywords, as app.utils.user_filters_home gives them) with a
    keyword in `text`, else False."""
    for name, keywords in (content_filters or {}).items():
        if any(keyword_in_text(keyword, text) for keyword in keywords):
            return name
    return False
