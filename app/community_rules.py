"""A community's rules, to show beside it: a local one's from what is stored, another server's fetched from that server.

A fetch happens only when a reader asks for the rules, and its answer is kept, so readers cannot make this server flood
another. Nothing about the reader is sent or kept, and nothing is stored in the database: bringing a community's row up to
date stays the refresh task's work (app.activitypub.util).
"""
from datetime import datetime
from typing import Callable, NamedTuple

from flask import current_app
from redis.exceptions import RedisError

from app.activitypub.descriptions import description_from_ap
from app.activitypub.fetch import fetch_object_capped
from app.extensions import cache
from app.models import Community
from app.rules_text import rules_section
from app.utils import get_setting, instance_allowed, instance_banned, markdown_to_html

KEPT_SECONDS = 3600
FAILURE_KEPT_SECONDS = 300
_FAILED = 'failed'


class ShownRules(NamedTuple):
    """What a page shows as a community's rules. `whole_description` says that no rules were found and `html` is all of
    its description, '' when there is none. `live` says they are its server's now; otherwise they are from our stored
    copy, taken at `copied_at` (None when that is not known)."""
    html: str
    whole_description: bool
    live: bool
    copied_at: datetime | None = None


def local_rules(community: Community) -> str | None:
    """The rules stored for `community` as cleaned HTML: its `rules` column, else the rules section of its description.
    None when neither has any."""
    if community.rules and community.rules.strip():
        return markdown_to_html(community.rules)
    return rules_section(community.description_html)


def shown_rules(community: Community, may_fetch: Callable[[], bool] | None = None) -> ShownRules:
    """`community`'s rules for a page to show. For another server's community this may ask that server, so call it only
    when a reader asked for the rules, never while building a page that merely links to them. `may_fetch` is asked just
    before a request would be made, and a False from it shows our copy instead: a rate limit counts there, so a kept
    answer costs a reader nothing."""
    if community.is_local():
        return _stored(community, live=True)
    kept = _kept(community)
    if kept is None:
        if community.is_gone() or not _may_contact(community.ap_domain) \
                or (may_fetch is not None and not may_fetch()):
            return _stored(community, live=False)
        kept = _fetch(community)
        _keep(community, kept)
    return _stored(community, live=False) if kept == _FAILED else ShownRules(*kept, live=True)


def _may_contact(host: str) -> bool:
    """Whether this site federates with `host`: rules are not asked of a server it blocks, or has not allowed."""
    return not instance_banned(host) and (not get_setting('use_allowlist') or instance_allowed(host))


def _stored(community: Community, live: bool) -> ShownRules:
    """The rules in what this server has stored."""
    rules = local_rules(community)
    return ShownRules(community.description_html or '' if rules is None else rules, rules is None, live,
                      None if live else community.ap_fetched_at)


def _fetch(community: Community) -> tuple[str, bool] | str:
    """Ask `community`'s server for its actor: (the HTML to show, whether it is the whole description), or _FAILED. Only
    a Group with the id stored for the community counts, so no other document's text is shown as its rules."""
    document, reason = fetch_object_capped(community.ap_public_url or community.ap_profile_id)
    if document is None:
        current_app.logger.info(f'rules of community {community.id}: {reason}')
        return _FAILED
    types = document.get('type')
    actor_id = document.get('id')
    if 'Group' not in (types if isinstance(types, list) else [types]) or not isinstance(actor_id, str) \
            or actor_id.lower() != community.ap_profile_id:
        current_app.logger.info(f'rules of community {community.id}: the answer is another document')
        return _FAILED
    described = description_from_ap(document)
    html = described[1] if described else ''
    rules = rules_section(html)
    return (html, True) if rules is None else (rules, False)


def _key(community: Community) -> str:
    """The cache key of `community`'s fetched rules."""
    return f'community_rules_{community.id}'


def _kept(community: Community):
    """What `_keep` kept, or None: nothing kept, or no Redis to ask."""
    try:
        return cache.get(_key(community))
    except RedisError:
        return None


def _keep(community: Community, answer) -> None:
    """Keep what `_fetch` gave, a failure for a shorter time. Without Redis nothing is kept."""
    try:
        cache.set(_key(community), answer, timeout=FAILURE_KEPT_SECONDS if answer == _FAILED else KEPT_SECONDS)
    except RedisError:
        current_app.logger.info('fetched rules were not kept: no Redis')
