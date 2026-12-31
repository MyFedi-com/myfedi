"""Plain community names: the web view without FediVerse instance details.

A user who has not enabled "Enable FediVerse instance details" (User.show_instance_details, off by default, and off for
signed-out visitors) sees every community by its name alone. Only the HTML a browser is served changes: the API,
ActivityPub, stored text and every action URL (join, submit, moderate) keep the exact community.
"""
import re

from flask import before_render_template, current_app, g, has_request_context, template_rendered
from flask_login import current_user
from markupsafe import escape
from sqlalchemy import Integer, and_, any_, desc, false, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import cache, db
from app import utils   # its names are read at call time: it imports this module too
from app.local_names import local_clause, named_by_actor
from app.local_only import hidden_here, switched_off
from app.constants import MICROBLOGS_COMMUNITY_NAME
from app.models import Community, CommunityMember
from app.storefront import current_storefront, link_host, on_domain

# An email goes to a recipient, not the reader of the page that sent it.
_NOT_WEB_VIEW_TEMPLATES = ('email/',)
# How many same-named remote communities `resolve_community_name` looks through for one the reader may see.
_ANY_CANDIDATES = 20
# New lookups mentions may cost one request. Past it a handle links to the lookup page and a bare name stays text.
MENTION_LOOKUPS = 100
MERGED_MEMBERS = 20


def instance_details_shown() -> bool:
    """Whether the reader of this request sees instance details. Outside a request (a task, the CLI) they are shown, so
    nothing stored or sent depends on a reader's preference."""
    if not has_request_context():
        return True
    return bool(current_user.is_authenticated and current_user.show_instance_details)


# Read by Community.display_name(), which cannot import this module (it imports app.models).
HIDE_DOMAINS_FLAG = '_plain_hide_domains'


def _render_started(sender, template, context, **extra) -> None:
    """Signal receiver: a template began."""
    _count(template, +1)


def _render_finished(sender, template, context, **extra) -> None:
    """Signal receiver: a template ended."""
    _count(template, -1)


def _count(template, step: int) -> None:
    """Keep the depth of web-view and email templates now rendering, and set HIDE_DOMAINS_FLAG from it: hide only inside
    a web-view template, with no email template open.
    """
    counter = '_plain_render_paused' if (template.name or '').startswith(_NOT_WEB_VIEW_TEMPLATES) \
        else '_plain_render_depth'
    setattr(g, counter, max(g.get(counter, 0) + step, 0))
    hide = bool(g.get('_plain_render_depth')) and not g.get('_plain_render_paused')
    if hide:
        try:
            hide = not instance_details_shown()
        except SQLAlchemyError:   # an error page after a failed transaction still renders, with the domains shown
            hide = False
    setattr(g, HIDE_DOMAINS_FLAG, hide)


def plain_rendering() -> bool:
    """Whether a web-view template is rendering for a reader who does not see instance details: the only time
    Community.display_name() leaves the domain off."""
    return bool(g.get(HIDE_DOMAINS_FLAG)) if has_request_context() else False


def install(app) -> None:
    """Track template rendering, and give templates the helpers below."""
    before_render_template.connect(_render_started, app)
    template_rendered.connect(_render_finished, app)
    app.jinja_env.globals['instance_details_shown'] = instance_details_shown
    app.jinja_env.globals['name_is_shared'] = name_is_shared
    app.jinja_env.globals['community_host'] = host_of
    app.jinja_env.globals['community_href'] = community_href
    app.jinja_env.globals['theme_community'] = theme_community
    app.jinja_env.globals['plain_communities'] = plain_communities
    app.jinja_env.globals['community_label'] = community_label
    shown_post_community_link = app.jinja_env.globals['post_community_link']
    app.jinja_env.globals['post_community_link'] = \
        lambda post: shown_post_community_link(post) if instance_details_shown() else community_href(post.community)


def resolve_community_name(name: str):
    """The community a bare `name` means to this request's reader, or None: the local one, else one they joined, else
    any other of that name they may see; the most subscribers here first, then the oldest. Memoized for the request."""
    if not name or '@' in name:
        return None
    key = name.strip().lower()
    memo = g.setdefault('_plain_resolved', {}) if has_request_context() else {}
    if key in memo:
        return memo[key]
    community = _resolve(key)
    memo[key] = community
    return community


def merged_view_members(name: str) -> list:
    """The communities the page at a bare `/c/<name>` shows together, for a reader without instance details: every
    community whose name reads as `name` does (`name_key`), the one `resolve_community_name` picks first and the rest in
    `_rank`'s order, at most `MERGED_MEMBERS`, without those the reader may not see (`_mergeable`). [] with instance
    details, for a handle, for the microblogs community (its server views already split it) or when nothing resolves.
    Memoized for the request."""
    if not name or '@' in name or instance_details_shown():
        return []
    key = name_key(name)
    if key == MICROBLOGS_COMMUNITY_NAME:
        return []
    memo = g.setdefault('_plain_merged', {}) if has_request_context() else {}
    if key in memo:
        return memo[key]
    members = _merged_members(name, key)
    memo[key] = members
    return members


def _merged_members(name: str, key: str) -> list:
    """`merged_view_members` without its checks and memo."""
    representative = resolve_community_name(name)
    if representative is None:
        return []
    joined = _member_ids()
    candidates = Community.query.filter(_key_sql(Community.name) == key, Community.banned.is_(False),
                                        Community.id != representative.id)
    by_popularity = (desc(func.coalesce(Community.subscriptions_count, 0)), Community.id)
    others = [community for community in candidates.order_by(*by_popularity).limit(MERGED_MEMBERS * 2)
              if _mergeable(community)]
    others.sort(key=lambda community: _rank(here(community), community.id in joined, subscribers(community),
                                            community.id))
    return [representative] + others[:MERGED_MEMBERS - 1]


def _mergeable(community) -> bool:
    """Whether a merged view may add `community`'s posts to its first member's page: the reader could open it on its
    own (this domain shows what it is marked as), has not blocked it, and has not asked to hide what it is marked as. A
    local community counts only on its own storefront."""
    if community.ap_id is None and not here(community):
        return False
    if not _may_see(community) or not _may_read(community) or switched_off(community):
        return False
    if not current_user.is_authenticated:
        if community.nsfl or (community.nsfw and not current_app.config['CONTENT_WARNING']):
            return False
        return True
    if community.id in utils.blocked_communities(current_user.id):
        return False
    return not ((community.nsfw and current_user.hide_nsfw == 1) or (community.nsfl and current_user.hide_nsfl == 1))


def _resolve(name: str):
    """`resolve_community_name` without its memo. `name` is already lower-cased."""
    local = Community.query.filter(local_clause(Community, name), Community.banned.is_(False)).first()
    if local is not None and not hidden_here(local):
        return local
    remote = Community.query.filter(func.lower(Community.name) == name, Community.ap_id.isnot(None),
                                    Community.banned.is_(False))
    # subscribers()'s count: never a remote-reported total
    by_popularity = (desc(func.coalesce(Community.subscriptions_count, 0)), Community.id)
    if current_user.is_authenticated:
        joined = remote.join(CommunityMember, CommunityMember.community_id == Community.id).filter(
            CommunityMember.user_id == current_user.id, CommunityMember.is_banned.is_(False))
        for community in joined.order_by(*by_popularity).limit(_ANY_CANDIDATES):
            if _may_see(community):
                return community
    for community in remote.filter(Community.private.isnot(True)).order_by(*by_popularity).limit(_ANY_CANDIDATES):
        if _may_see(community):
            return community
    return None


def _may_see(community) -> bool:
    """Whether this request's reader may be pointed at `community` by name: not hidden on this domain, and its instance
    neither banned nor blocked by them.
    """
    if hidden_here(community):
        return False
    if current_user.is_authenticated and community.instance_id in \
            set(utils.banned_instances(current_user.id)) | set(utils.blocked_instances(current_user.id)):
        return False
    return True


def _may_read(community) -> bool:
    """Whether `community` is open to this request's reader: a private one only to its members, and a banned member is no
    member (community_membership_private)."""
    return not community.private or (current_user.is_authenticated and
                                     community.id in utils.community_membership_private(current_user.id))


def community_href(community) -> str:
    """The path segment after /c/ that a navigational link to `community` uses: its bare name for a reader without
    instance details (resolved by name when followed), else its exact link(). Never use it for an action URL."""
    # A local community needs its domain on another of ours, where the bare name is that domain's own community.
    if instance_details_shown() or not isinstance(community, Community) or community.ap_id is None:
        return community.link()
    return community.name


def community_label(community) -> str:
    """A community's title with its domain (`title@domain`), or the title alone for a reader without instance
    details."""
    if instance_details_shown() or not isinstance(community, Community):
        return f'{community.title}@{community.ap_domain}'
    return community.title


def theme_community(community):
    """The community whose theme a page about `community` is shown in: the one its name resolves to for a reader
    without instance details, else the community itself."""
    if not community or instance_details_shown():
        return community
    return resolve_community_name(community.name) or community


def host_of(community) -> str:
    """The host a reader is told `community` lives on, as in its handle."""
    return link_host(community.home_domain()) if community.ap_id is None else community.ap_domain


def name_is_shared(community) -> bool:
    """Whether a reader without instance details, on a page about something in `community`, may take it for another one of
    its name, so the page should say which server it is on. Only a public community, or one the bare name leads this
    reader to and they may read, makes it true: it must not tell them of one they may not see."""
    if instance_details_shown() or name_key(community.name) == MICROBLOGS_COMMUNITY_NAME:
        return False
    resolved = resolve_community_name(community.name)
    if resolved is not None and resolved.id != community.id and _may_read(resolved):
        return True
    return any(community_id != community.id for community_id in _public_namesakes(name_key(community.name)))


@cache.memoize(timeout=500)
def _public_namesakes(key: str) -> list[int]:
    """The ids of two public remote communities whose name reads as `key`, or fewer: enough to tell one from none."""
    return list(db.session.scalars(select(Community.id).where(
        _key_sql(Community.name) == key, Community.ap_id.isnot(None), Community.banned.is_(False),
        Community.private.isnot(True)).order_by(Community.id).limit(2)))


def subscribers(community) -> int:
    """The subscriber count a same-named community is ranked by: its subscribers here. Never the total a remote server
    reports, which a squatter could inflate to take over a bare name."""
    return community.subscriptions_count or 0


def here(community) -> bool:
    """Whether `community` (a Community, or a row with its `ap_id` and `site_domain_id`) is local to this request's
    storefront, the community a bare name means first (`local_clause`). One local to another of our domains is not."""
    if community.ap_id is not None:
        return False
    domain = current_storefront()
    return community.site_domain_id == domain.id or (domain.is_primary and community.site_domain_id is None)


def _here_sql():
    """`here` as a column expression."""
    return func.coalesce(and_(Community.ap_id.is_(None), on_domain(current_storefront(), Community)), false())


def _rank(is_local: bool, is_member: bool, subscriber_count: int, community_id: int) -> tuple:
    """`_resolve`'s order, for a group already in hand: local first, then one the reader joined, then the most
    subscribed here, then the oldest."""
    return not is_local, not is_member, -(subscriber_count or 0), community_id


def _member_ids() -> set:
    """The ids of the communities the reader has joined or moderates; empty when signed out."""
    if not current_user.is_authenticated:
        return set()
    return set(utils.joined_or_modding_communities(current_user.id))


def name_key(text: str) -> str:
    """A community name or title as a reader tells them apart: any case, with `_`, `-` and runs of white space all one
    space. `lower()`, not `casefold()`, to agree with the database's lower() in `_key_sql`."""
    return ' '.join(_SEPARATORS_RE.sub(' ', text or '').lower().split())


_SEPARATORS_RE = re.compile(r'[_\-\s]+')


def _duplicate_groups(entries) -> dict:
    """{id: group id} for `entries` of (id, name, title): two are one group when their titles or their names read the
    same (`name_key`). Transitively, so an entry matching two others joins them."""
    parent = {}

    def root(node):
        while parent.setdefault(node, node) != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for community_id, name, title in entries:
        node = ('id', community_id)
        for key in _keys(name, title):
            parent[root(key)] = root(node)
    return {community_id: root(('id', community_id)) for community_id, _name, _title in entries}


def plain_communities(*sections) -> list:
    """The lists of communities in `sections` with each name once across all of them, for a reader without instance
    details; unchanged otherwise. Of a group (`_duplicate_groups`) the one `_rank` puts first stands for them all, at
    the first position any of them held; its `is_duplicate` is set to False. One list in, one list out; several in, a
    list of lists out."""
    sections = [list(section or []) for section in sections]
    if not instance_details_shown():
        everyone = {community.id: community for section in sections for community in section}
        winners = _winners({community.id: (community.name, community.title, here(community),
                                           subscribers(community)) for community in everyone.values()}, _member_ids())
        seen = set()
        plain = []
        for section in sections:
            kept = []
            for community in section:
                winner = winners[community.id]
                if winner not in seen:
                    seen.add(winner)
                    everyone[winner].is_duplicate = False
                    kept.append(everyone[winner])
            plain.append(kept)
        sections = plain
    return sections[0] if len(sections) == 1 else sections


def plain_choices(which_community: dict, facts: dict, others: str = 'Others') -> dict:
    """possible_communities()'s `{section: [(id, label)]}` with each name once across all sections, for a reader without
    instance details, labelled by title alone; unchanged otherwise. `facts` maps each id to (name, title, is_local,
    subscriber_count).

    The reader's own sections (every one but `others`) group among themselves. Anyone can choose the names in `others`,
    so those group among themselves too, and one that reads as a name or title in the reader's own sections is left out:
    a stranger's community never replaces, hides or joins together the reader's own."""
    if instance_details_shown():
        return which_community
    members = _member_ids()
    own_ids = {community_id for section, choices in which_community.items() if section != others
               for community_id, _label in choices}
    own_keys = {key for community_id in own_ids for key in _keys(*facts[community_id][:2])}
    strangers = [community_id for community_id, _label in which_community.get(others, [])
                 if community_id not in own_ids and not own_keys & set(_keys(*facts[community_id][:2]))]
    winners = {}
    for population in (own_ids, strangers):
        winners.update(_winners({community_id: facts[community_id] for community_id in population}, members))
    seen = set()
    plain = {}
    for section, choices in which_community.items():
        kept = []
        for community_id, _label in choices:
            winner = winners.get(community_id)
            if winner is not None and winner not in seen:
                seen.add(winner)
                kept.append((winner, facts[winner][1]))
        if kept:
            plain[section] = kept
    return plain


def plain_list_clause(community_query):
    """For a reader without instance details, a clause that keeps, of the communities `community_query` selects, those
    `_rank`'s order puts first both for their title and for their name (`name_key`); None with details. Done with window
    functions, so a list of any length costs one query and is paginated by the database. It differs from
    `_duplicate_groups` only where titles and names chain (A shares a title with B, which shares a name with C)."""
    if instance_details_shown():
        return None
    members = sorted(_member_ids())
    is_member = func.coalesce(Community.id == any_(literal(members, ARRAY(Integer))), false())
    order = (desc(_here_sql()), desc(is_member), desc(func.coalesce(Community.subscriptions_count, 0)), Community.id)
    ranked = community_query.order_by(None).with_entities(
        Community.id.label('id'),
        func.row_number().over(partition_by=_key_sql(Community.title), order_by=order).label('by_title'),
        func.row_number().over(partition_by=_key_sql(Community.name), order_by=order).label('by_name')).subquery()
    return Community.id.in_(select(ranked.c.id).where(ranked.c.by_title == 1, ranked.c.by_name == 1))


def _key_sql(column):
    """`name_key` as a column expression."""
    return func.lower(func.btrim(func.regexp_replace(func.coalesce(column, ''), _SEPARATORS_RE.pattern, ' ', 'g')))


def _winners(facts: dict, members: set) -> dict:
    """{id: the id standing for its group} for `facts` of {id: (name, title, is_local, subscriber_count)}: of each of
    `_duplicate_groups`' groups, the one `_rank` puts first (`members` are the ids of the reader's communities)."""
    groups = _duplicate_groups([(community_id, name, title) for community_id, (name, title, _local, _subs)
                                in facts.items()])
    best = {}
    for community_id, (_name, _title, is_local, subscriber_count) in facts.items():
        rank = _rank(is_local, community_id in members, subscriber_count, community_id)
        group = groups[community_id]
        if group not in best or rank < best[group][0]:
            best[group] = (rank, community_id)
    return {community_id: best[groups[community_id]][1] for community_id in facts}


def _keys(name: str, title: str) -> tuple:
    """The keys `_duplicate_groups` groups by."""
    return ('title', name_key(title)), ('name', name_key(name))


_MENTION_LINK_RE = re.compile(r'(<a\b[^>]*>)\s*!([a-zA-Z0-9_.-]+)@([a-zA-Z0-9_.-]+)\s*</a>')
_HREF_RE = re.compile(r'''\bhref\s*=\s*(["'])[^"']*\1''')
_TEXT_MENTION_RE = re.compile(r'(?<![\w/<!@&])!([a-zA-Z0-9_]+(?:[.-][a-zA-Z0-9_]+)*)(@[a-zA-Z0-9_.-]+\b)?')


def plain_community_mentions(html: str) -> str:
    """Community mentions in rendered `html` for a reader without instance details. A handle, `!name@domain` as text or
    a peer's link, is shown as `!name` but links to the community it names: /c/<handle> for one we know, else the lookup
    (text) or the peer's own href (link). A bare `!name` that resolves links to /c/name. Code is left alone."""
    if not html:
        return html
    code_placeholder = '\x00' + utils.gibberish(10)
    link_placeholder = '\x00' + utils.gibberish(10)
    tag_placeholder = '\x00' + utils.gibberish(10)

    code_snippets, html = utils.stash_code_html(html, code_placeholder, utils._ANY_CODE_HTML_RE)
    html = _MENTION_LINK_RE.sub(_link_mention, html)
    link_snippets, html = utils.stash_link_html(html, link_placeholder, utils._ANY_LINK_HTML_RE)
    tag_snippets, html = utils.stash_code_html(html, tag_placeholder, utils._ANY_TAG_HTML_RE)

    html = _TEXT_MENTION_RE.sub(_text_mention, html)

    html = utils.pop_code(code_snippets=tag_snippets, text=html, placeholder=tag_placeholder)
    html = utils.pop_link(link_snippets=link_snippets, text=html, placeholder=link_placeholder)
    return utils.pop_code(code_snippets=code_snippets, text=html, placeholder=code_placeholder)


def _text_mention(match) -> str:
    """A mention found in text, as a link; the text itself when it names no community."""
    name, domain = match.group(1), match.group(2)
    if domain is not None:
        known = _known_handle(name, domain[1:])
        href = f'/c/{known}' if known else f'/community/lookup/{name}/{domain[1:]}'
        return f'<a href="{escape(href)}">{escape("!" + name)}</a>'
    if not _mention_lookup_allowed(name.lower()) or resolve_community_name(name) is None:
        return match.group(0)   # an exclamation, not a mention (or past the lookup budget)
    return f'<a href="/c/{escape(name.lower())}">{escape("!" + name)}</a>'


def _link_mention(match) -> str:
    """A peer's mention link, shown as `!name` and pointed at our page for the community when we know it."""
    opening, name, host = match.group(1), match.group(2), match.group(3)
    known = _known_handle(name, host)
    if known:
        opening = _HREF_RE.sub(lambda _m: f'href="/c/{escape(known)}"', opening, count=1)
    return f'{opening}{escape("!" + name)}</a>'


def _known_handle(name: str, host: str) -> str | None:
    """The /c/ path of the community `name@host` names exactly (a hosted domain's own, or the remote one), else None.
    Memoized for the request, and None without a query once the request's mention lookups are spent."""
    handle = f'{name}@{host}'.lower()
    memo = g.setdefault('_plain_handles', {})
    if handle not in memo:
        if not _mention_lookup_allowed(handle):
            return None
        community = Community.query.filter(named_by_actor(Community, handle), Community.banned.is_(False)).first()
        memo[handle] = None if community is None or hidden_here(community) else community.link()
    return memo[handle]


def _mention_lookup_allowed(key: str) -> bool:
    """Whether a mention may look up `key` (a bare name or a handle): always if it was looked up already this request,
    else while MENTION_LOOKUPS lasts, and this one is counted."""
    if key in g.get('_plain_resolved', {}) or key in g.get('_plain_handles', {}):
        return True
    spent = g.get('_plain_mention_lookups', 0)
    if spent >= MENTION_LOOKUPS:
        return False
    g._plain_mention_lookups = spent + 1
    return True


def community_links(html: str, server_name_override: str | None = None) -> str:
    """The `community_links` template filter: lookup links for a reader with instance details, plain mentions
    otherwise."""
    if instance_details_shown():
        return utils.community_link_to_href(html, server_name_override)
    return plain_community_mentions(html)
