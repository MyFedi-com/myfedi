"""The owner's blocks of communities, servers and websites, mutes of people and keyword filters in the C2S API
(docs/superpowers/specs/2026-12-26-c2s-mutes-filters-design.md): written through the outbox, read as collections, and
the filters applied to the lists. Changes go through the same shared actions and Filter rows as the website's and the
Mastodon API's.

c2s imports this module, as it does c2s_media; this one must import nothing of c2s.
"""
from __future__ import annotations

from datetime import date
from urllib.parse import urlsplit

from flask import current_app, request

from app.activitypub import actor_lookup as activitypub_actor, c2s_refusal
from app.constants import SRC_API
from app.extensions import cache, db
from app.local_only import hidden_here, without_hidden_here
from app.mastodon.chats import visible_person
from app.models import Community, CommunityBlock, Domain, DomainBlock, Filter, Instance, InstanceBlock, Post, \
    PostReply, User, UserMute
from app.shared import community as shared_community
from app.shared import domain as shared_domain
from app.shared import site as shared_site
from app.shared import user as shared_user
from app.storefront import hidden_instance_ids, host_hidden_here, host_not_hidden_clause, instance_visible_here
from app.utils import Authorised, filtered_out_communities, user_filters_home, user_filters_posts, \
    user_filters_replies
from app.url_checks import canonical_host

TITLE_LENGTH = (3, 50)   # the website's filter form (KeywordFilterEditForm), as KEYWORDS_LENGTH
KEYWORDS_LENGTH = (3, 500)   # characters of all the keywords, one a line
PLACES = {'home': 'filter_home', 'posts': 'filter_posts', 'comments': 'filter_replies'}
ACTIONS = {'warn': 0, 'hide': 1}   # Filter.hide_type
MUTE_KINDS = ('Block', 'Ignore')
_PG_INT_MAX = 2 ** 31 - 1


class Refused(c2s_refusal.Refused):
    """A block, mute or filter request refused: 400 unless it says otherwise."""
    default_status = 400


def _unknown() -> Refused:
    """The refusal for what is not known here or is hidden from the owner: one answer for both, as the outbox's own."""
    return Refused('unknown object', 422)


def _url(value) -> str | None:
    """The URL a property names: the string itself, or a linked object's `id`."""
    if isinstance(value, dict):
        value = value.get('id')
    return value if isinstance(value, str) and value else None


def _log(kind: str, owner: User) -> None:
    """Logs the account and the kind, never what was named nor a keyword."""
    current_app.logger.info('C2S %s by account %s', kind, owner.id)


def server_root(value) -> str | None:
    """The host of a server's root address (`https://{host}/`), which is how a server is named; None for anything else.
    """
    url = _url(value)
    if url is None:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != 'https' or not parts.hostname or parts.path not in ('', '/') or parts.query or parts.fragment:
        return None
    return canonical_host(parts.hostname)


def website_domain(value) -> str | None:
    """The domain a `Link` names by its `href`, which is how a website is named; None for anything else."""
    if not isinstance(value, dict) or value.get('type') != 'Link' or not isinstance(value.get('href'), str):
        return None
    try:
        host = urlsplit(value['href']).hostname
    except ValueError:
        return None
    return canonical_host(host) if host else None


def named_actor(value):
    """The person or community `value` names, when this server knows it, as c2s_reading.known_actor: a deleted person or
    a banned community of this server's own is returned, so the caller checks."""
    url = _url(value)
    if url is None or not activitypub_actor.validate_remote_actor(url):
        return None
    found = activitypub_actor.find_actor_by_url(url)
    return found if isinstance(found, (User, Community)) else None


def names_person(value, owner: User) -> bool:
    """Whether `value` names someone other than the owner whom a mute may name. An Ignore of anything else is of a
    conversation."""
    actor = named_actor(value)
    return isinstance(actor, User) and actor.id != owner.id and visible_person(actor) is not None


def undoes_mute(value, owner: User) -> bool:
    """Whether an undone Ignore's object names a person: one muted (banned or not since) or whom a mute may name."""
    return names_person(value, owner) or _muted_person(value, owner) is not None


def _muted_person(value, owner: User) -> User | None:
    """The person `value` names among those the owner mutes, else None."""
    url = _url(value)
    if url is None:
        return None
    return _muted_people(owner).filter((User.ap_profile_id == url) | (User.ap_public_url == url)).first()


def _community(value) -> Community | None:
    """The community `value` names when the owner may see it here: not banned, nor hidden on this storefront."""
    actor = named_actor(value)
    if isinstance(actor, Community) and not actor.banned and not hidden_here(actor, True):
        return actor
    return None


def _server(host: str) -> Instance | None:
    """The server `host` when it is known and visible here, else None."""
    server = Instance.query.filter(Instance.domain == host).first()
    return server if server is not None and instance_visible_here(server.id) else None


def blocks_other(value) -> bool:
    """Whether a Block's object names a community, a server or a website rather than a person."""
    return website_domain(value) is not None or server_root(value) is not None or _community(value) is not None


def unblocks_other(value, owner: User) -> bool:
    """Whether an undone Block's object names a community, a server or a website: a community the owner blocked may be
    banned since, and is still theirs to unblock; one hidden here is no more named than one never known."""
    return website_domain(value) is not None or server_root(value) is not None or \
        _community(value) is not None or _blocked_community(value, owner) is not None


def _blocked_community(value, owner: User) -> Community | None:
    """The community among those the owner blocks that `value` names, by its id or its public address."""
    url = _url(value)
    if url is None:
        return None
    return _blocked_communities(owner).filter((Community.ap_profile_id == url) | (Community.ap_public_url == url)) \
        .first()


def _server_item(host: str) -> dict:
    """A blocked server as the lists and the logged activities name it."""
    return {'type': 'Application', 'id': f'https://{host}/', 'name': host}


def _website_item(name: str) -> dict:
    """A blocked website as the lists and the logged activities name it."""
    return {'type': 'Link', 'href': f'https://{name}/', 'name': name}


def block(value, owner: User) -> dict:
    """The community, server or website `value` names (blocks_other says it names one), blocked; what the Block is
    served as names it."""
    auth = Authorised(owner)
    if (name := website_domain(value)) is not None:
        if host_hidden_here(name):   # a hidden domain answers as one never known
            raise _unknown()
        try:
            shared_domain.block_domain(name, SRC_API, auth)
        except Exception as error:
            if str(error) == 'cannot_block_own_domain':
                raise Refused("You cannot block this server's own website", 403) from error
            raise _unknown() from error   # domain_not_found: no post here links to it
        _log('website block', owner)
        return _website_item(name)
    if (host := server_root(value)) is not None:
        server = _server(host)
        if server is None:
            raise _unknown()
        try:
            shared_site.block_remote_instance(server.id, SRC_API, auth)
        except Exception as error:   # its one refusal: the owner's own server
            raise Refused('You cannot block your own server', 403) from error
        _log('server block', owner)
        return _server_item(server.domain)
    community = _community(value)
    shared_community.block_community(community.id, SRC_API, auth)
    _log('community block', owner)
    return community.public_url()


def unblock(value, owner: User) -> dict | str:
    """The block of the community, server or website `value` names (unblocks_other says it names one), lifted; one not
    in force is lifted already, but a server or website never known here is unknown."""
    auth = Authorised(owner)
    if (name := website_domain(value)) is not None:
        if host_hidden_here(name) or db.session.query(Domain.id).filter(Domain.name == name).first() is None:
            raise _unknown()
        shared_domain.unblock_domain(name, SRC_API, auth)
        _log('website unblock', owner)
        return _website_item(name)
    if (host := server_root(value)) is not None:
        server = _server(host)   # one hidden here answers as one never known
        if server is None:
            raise _unknown()
        shared_site.unblock_remote_instance(server.id, SRC_API, auth)
        _log('server unblock', owner)
        return _server_item(server.domain)
    community = _blocked_community(value, owner) or _community(value)
    shared_community.unblock_community(community.id, SRC_API, auth)
    _log('community unblock', owner)
    return community.public_url()


def mute(value, owner: User) -> str:
    """The person `value` names, muted until unmuted, their notifications too."""
    person = named_actor(value)
    shared_user.mute_user(person.id, True, 0, SRC_API, Authorised(owner))
    _log('mute', owner)
    return person.public_url()


def unmute(value, owner: User) -> str:
    """The mute of the person `value` names, lifted; found among those muted by the address the list gives them."""
    person = _muted_person(value, owner)
    if person is None and names_person(value, owner):
        person = named_actor(value)
    if person is None:   # the Ignore hid a conversation, which cannot be undone
        raise Refused('unsupported activity', 422)
    shared_user.unmute_user(person.id, SRC_API, Authorised(owner))
    _log('unmute', owner)
    return person.public_url()


def _blocked_communities(owner: User):
    """The communities the owner blocks, but those hidden here (blocked on another side of the server)."""
    rows = Community.query.join(CommunityBlock, CommunityBlock.community_id == Community.id) \
        .filter(CommunityBlock.user_id == owner.id)
    return without_hidden_here(rows, Community, True)


def _muted_people(owner: User):
    """The people the owner mutes, but those deleted or hidden here."""
    rows = User.query.join(UserMute, UserMute.muted_id == User.id).filter(UserMute.muter_id == owner.id,
                                                                         User.deleted.is_(False))
    return without_hidden_here(rows, User, True)


def list_page(owner: User, term: str, number: int, size: int, community_item, person_item) -> tuple[list, bool]:
    """One numbered page of one of the owner's lists, the latest first: its items, and whether another follows.
    `community_item` and `person_item` draw a community and a person as the other owner reads do."""
    offset = (number - 1) * size
    if term == 'blockedCommunities':
        rows = _blocked_communities(owner).add_columns(CommunityBlock.created_at) \
            .order_by(CommunityBlock.created_at.desc().nulls_last(), Community.id.desc())
        rows = [row for row, _at in rows.offset(offset).limit(size + 1).all()]
        draw = community_item
    elif term == 'blockedServers':
        rows = Instance.query.join(InstanceBlock, InstanceBlock.instance_id == Instance.id) \
            .filter(InstanceBlock.user_id == owner.id, Instance.id.not_in(hidden_instance_ids())) \
            .order_by(InstanceBlock.created_at.desc().nulls_last(), Instance.id.desc())
        rows = rows.offset(offset).limit(size + 1).all()
        draw = lambda server: _server_item(server.domain)   # noqa: E731
    elif term == 'blockedWebsites':
        rows = Domain.query.join(DomainBlock, DomainBlock.domain_id == Domain.id) \
            .filter(DomainBlock.user_id == owner.id)
        if (shown := host_not_hidden_clause(Domain.name)) is not None:
            rows = rows.filter(shown)
        rows = rows.order_by(DomainBlock.created_at.desc().nulls_last(), Domain.id.desc())
        rows = rows.offset(offset).limit(size + 1).all()
        draw = lambda website: _website_item(website.name)   # noqa: E731
    else:   # the muted; an expired mute is no mute
        still = shared_user.muted_ids(owner.id)
        rows = _muted_people(owner).filter(User.id.in_(still or (0,))).order_by(UserMute.id.desc()) \
            .offset(offset).limit(size + 1).all()
        draw = person_item
    return [draw(row) for row in rows[:size]], len(rows) > size


def filter_url(owner: User, row: Filter) -> str:
    """A filter's id: under its owner's address."""
    return f'{owner.public_url()}/filters/{row.id}'


def filter_item(owner: User, row: Filter) -> dict:
    """A filter as its owner reads and writes it, `endTime` only when it expires."""
    item = {'type': 'Filter', 'id': filter_url(owner, row), 'name': row.title or '',
            'keywords': [line.strip() for line in (row.keywords or '').splitlines() if line.strip()],
            'places': [place for place, column in PLACES.items() if getattr(row, column)],
            'action': 'hide' if row.hide_type == 1 else 'warn'}
    if row.expire_after is not None:
        item['endTime'] = row.expire_after.isoformat()
    return item


def filters_page(owner: User, number: int, size: int) -> tuple[list, bool]:
    """One numbered page of the owner's filters, the newest first, and whether another follows."""
    rows = Filter.query.filter(Filter.user_id == owner.id).order_by(Filter.id.desc()) \
        .offset((number - 1) * size).limit(size + 1).all()
    return [filter_item(owner, row) for row in rows[:size]], len(rows) > size


def own_filter(owner: User, value) -> Filter | None:
    """The owner's filter `value` names by its address, else None."""
    url = _url(value)
    prefix = f'{owner.public_url()}/filters/'
    if url is None or not url.startswith(prefix) or not url[len(prefix):].isdigit():
        return None
    number = int(url[len(prefix):])
    if not 0 < number <= _PG_INT_MAX:
        return None
    return Filter.query.filter(Filter.id == number, Filter.user_id == owner.id).first()


def is_filter(value) -> bool:
    """Whether an activity's object is a keyword filter, which the outbox hands to this module."""
    return isinstance(value, dict) and value.get('type') == 'Filter'


def _fields(row: Filter, obj: dict) -> None:
    """The website's checks, then `obj`'s fields on `row`: all of them, an Update replacing them as a Create sets them."""
    name = obj.get('name')
    if not isinstance(name, str) or not TITLE_LENGTH[0] <= len(name.strip()) <= TITLE_LENGTH[1]:
        raise Refused(f'Validation failed: a name is {TITLE_LENGTH[0]} to {TITLE_LENGTH[1]} characters')
    keywords = obj.get('keywords')
    if not isinstance(keywords, list) or not keywords or not all(isinstance(k, str) for k in keywords):
        raise Refused('Validation failed: keywords is a list of words or phrases')
    kept = [keyword.strip() for keyword in keywords]
    if any(not keyword or '\n' in keyword or '\r' in keyword for keyword in kept):
        raise Refused('Validation failed: a keyword is one line of text')
    text = '\n'.join(kept)
    if not KEYWORDS_LENGTH[0] <= len(text) <= KEYWORDS_LENGTH[1]:
        raise Refused(f'Validation failed: the keywords are {KEYWORDS_LENGTH[0]} to {KEYWORDS_LENGTH[1]} characters')
    places = obj.get('places')
    if not isinstance(places, list) or not places or any(place not in PLACES for place in places):
        raise Refused('Validation failed: places is a list of home, posts and comments')
    action = obj.get('action', 'warn')
    if action not in ACTIONS:
        raise Refused('Validation failed: action is warn or hide')
    end = obj.get('endTime')
    if end is not None:
        try:
            end = date.fromisoformat(end) if isinstance(end, str) and len(end) == 10 else None
        except ValueError:
            end = None
        if end is None:
            raise Refused('Validation failed: endTime is a date, YYYY-MM-DD')
        if end <= date.today():
            raise Refused('Validation failed: endTime is after today')
    row.title, row.keywords, row.hide_type, row.expire_after = name.strip(), text, ACTIONS[action], end
    for place, column in PLACES.items():
        setattr(row, column, place in places)


def _saved(owner: User) -> None:
    """Committed, and the owner's filter memos cleared, as the website's filter page clears them."""
    db.session.commit()
    for memo in (user_filters_home, user_filters_posts, user_filters_replies):
        cache.delete_memoized(memo, owner.id)
    cache.delete_memoized(filtered_out_communities, owner)


def create_filter(obj: dict, owner: User) -> dict:
    """A new filter from a Create's object, after the website's checks; answers it as the owner reads it."""
    row = Filter(user_id=owner.id)
    _fields(row, obj)
    db.session.add(row)
    _saved(owner)
    _log('filter made', owner)
    return filter_item(owner, row)


def update_filter(obj: dict, owner: User) -> dict:
    """The owner's filter that an Update names, with every field replaced; refused when it is not theirs."""
    row = own_filter(owner, obj)
    if row is None:
        raise _unknown()
    _fields(row, obj)
    _saved(owner)
    _log('filter changed', owner)
    return filter_item(owner, row)


def delete_filter(row: Filter, owner: User) -> str:
    """The owner's filter `row` (own_filter found it), deleted; its address."""
    url = filter_url(owner, row)
    db.session.delete(row)
    _saved(owner)
    _log('filter deleted', owner)
    return url


def _in_force(owner: User, place: str) -> list[tuple[str, bool, list[str]]]:
    """The owner's filters for `place` in force today, as the website takes them (an end date of today or before is
    past): (name, whether it hides completely, keywords in lower case)."""
    rows = Filter.query.filter(Filter.user_id == owner.id, getattr(Filter, PLACES[place]).is_(True),
                               (Filter.expire_after.is_(None)) | (Filter.expire_after > date.today())) \
        .order_by(Filter.id).all()
    return [(row.title or '', row.hide_type == 1,
             [line.strip().lower() for line in (row.keywords or '').splitlines() if line.strip()]) for row in rows]


def _caught(obj, owner: User, filters: list) -> tuple[str, bool] | None:
    """The first of `filters` that `obj` (a post or comment) matches, by the website's own matcher, and whether it
    hides completely; None when none does (never for the owner's own)."""
    for name, hides, keywords in filters:
        if isinstance(obj, (Post, PostReply)) and obj.blocked_by_content_filter({'caught': keywords}, owner.id):
            return name, hides
    return None


def screened(owner: User, place: str, objects: list, items: list[dict]) -> list[dict]:
    """`items`, drawn from `objects`, as the owner's filters for `place` show them: one caught by a filter that hides
    completely left out, unless it is a comment, which the website shows collapsed whatever the filter; one caught by
    any other marked `filtered` with the filter's name."""
    filters = _in_force(owner, place)
    if not filters:
        return items
    kept = []
    for obj, item in zip(objects, items):
        caught = _caught(obj, owner, filters)
        if caught is not None:
            name, hides = caught
            if hides and place != 'comments':
                continue
            item['object']['filtered'] = name
        kept.append(item)
    return kept


def page_number(raw: str | None, last: int) -> int:
    """A list's `page`: from 1 to `last`, anything else page 1."""
    raw = raw or ''
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 4 else 1
    return number if 1 <= number <= last else 1


def requested_page(last: int) -> int:
    """The `page` this request asks for, bounded as page_number does."""
    return page_number(request.args.get('page'), last)
