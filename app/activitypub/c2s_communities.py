"""Running a community through a member's C2S outbox and reads (C2S stage 34,
docs/superpowers/specs/2026-12-28-c2s-communities-design.md).

The reads: what making a community takes (R1, the owner's `communityForm`), what the owner may do to each community
an owner read lists (R2, `management` on the community item), a community's editable settings (R3) and its moderators
and owners (R4), with the search for people to add as moderators. The acts, each the activity this server federates for the same act and carried out by the code the
website's page runs: a `Create` of a `Group` makes one (W1, `create_local_community`); a `Delete` of one deletes it for
good (W3, `delete_community_task`); `Add` and `Remove` with its moderators collection as `target` add and remove a
moderator (W4), and with the owner's `owners` address of it make and unmake an owner (W5); `Create`, `Update` and
`Delete` of a `lemmy:CommunityTag` make, change and delete a flair (W6); an `Update` of a `Group` edits one (W2,
`edit_community`).

app.activitypub.c2s dispatches the acts here and logs what these functions return; app.activitypub.routes serves the
reads. c2s imports this module, so this one imports nothing of c2s.
"""
import re
from contextlib import contextmanager
from urllib.parse import quote

from flask import current_app, g, request
from sqlalchemy import or_
from sqlalchemy.orm.exc import NoResultFound
from werkzeug.exceptions import HTTPException

from app import domain_config
from app.activitypub import c2s_flair_events, c2s_media, c2s_moderation, reader_media
from app.activitypub.c2s_reading import _PG_INT_MAX, _numbered, known_actor, page_number, person_item, \
    seen_community
from app.activitypub.c2s_refusal import Refused
from app.activitypub.person import community_form_url, community_posts_url
from app.community.forms import AddCommunityForm, refuse_community_address
from app.community.util import delete_community_task, potential_moderators_query, publicize_community, \
    save_banner_file, save_icon_file
from app.constants import COMMUNITY_KIND_DISCUSSION, SRC_API
from app.extensions import cache, db
from app.federation_urls import community_target, object_base
from app.local_only import community_local_only, federating_clause, found_here, hidden_here, \
    without_local_only_actors
from app.models import Community, CommunityFlair, CommunityMember, File, Site, User
from app.permissions import user_access
from app.shared import community as shared_community
from app.shared import community_flair as shared_flair
from app.shared.tasks import task_selector
from app.shared.upload import process_file_delete
from app.storefront import domain_base_url, primary_domain
from app.storefront_links import canonicalise_text
from app.utils import Authorised, can_moderate, is_hex_color, languages_for_form, user_ip_banned

FORM_TYPE = 'CommunityForm'
GROUP_TYPE = 'Group'
# The limits of the website's forms and of the columns they fill
NAME_MAX = 256
ADDRESS_MAX = 50
DESCRIPTION_MAX = 10000
POSTING_WARNING_MAX = 512
FLAIR_MAX = 50
JOINING_PROCESSES = tuple(value for value, _name in AddCommunityForm.joining_options)
# The website's flair form's first values
FLAIR_TEXT_COLOR = '#000000'
FLAIR_BACKGROUND_COLOR = '#deddda'

NOT_ALLOWED = 'This action is not allowed'
NOT_A_MODERATOR = c2s_moderation.NOT_A_MODERATOR
NOT_MODERATORS_MANAGER = "You are not allowed to change this community's moderators."
NOT_MODERATING = 'That user is not a moderator of this community.'
LOCAL_ONLY_MODERATOR = 'That account is not visible to other servers, so it cannot moderate a community they follow.'
PICTURE_NOT_YOURS = 'Validation failed: a picture is not yours or not there'
UNVERIFIED = "You can't create a community until your account is verified."
TOO_NEW = 'Your account is too new to create a community'
BANNED = 'You have been banned.'
RESTRICTED = 'Community creation has been restricted to admins on this site'
COLOUR = 'Choose a colour.'
TEXT_HELD = "Only this community's moderators can change this."
ADDRESS_FIXED = "Validation failed: a community's address cannot be changed"
PUBLICIZE_NEW = 'Validation failed: publicize is only for a new community'


def _unknown() -> Refused:
    """The refusal for something named that is not found here or that the owner may not see: one answer for both."""
    return Refused('unknown object')


def _url_of(value) -> str | None:
    """The URL a property names: the string itself, or a linked object's `id`."""
    if isinstance(value, dict):
        value = value.get('id')
    return value if isinstance(value, str) else None


@contextmanager
def acting_as(user: User):
    """Runs the website code inside as `user`, for the parts of it that read flask-login's `current_user` (the languages
    the create form offers, the post that announces a new community). Works through flask-login's `g._login_user`, as
    app.utils.as_rss_reader does; whoever it held is put back afterwards."""
    held = g.pop('_login_user', None)
    g._login_user = user
    try:
        yield
    finally:
        g.pop('_login_user', None)
        if held is not None:
            g._login_user = held


def _site() -> Site:
    """The request's site, as the website's create page and make_community find it."""
    return g.get('site') or db.session.get(Site, 1)


def creation_refusal(user: User) -> str | None:
    """Why `user` may not make a community now, in the website's words, or None when they may: the create page's checks
    in its order (email verified, approved, a day old unless exempt from account limits, not banned, then the site's
    "creation by admins only" without 'create local communities'). The email and approval checks are those of the
    member's home domain, never of the one the request is on, as the website's since the per-domain sign-up rules."""
    site = _site()
    home = user.home_domain()
    if not (user.verified or not domain_config.checks_addresses(home)) or \
            (user.private_key is None and domain_config.effective(home)['registration_mode'] in ('RequireApplication', 'Closed')):
        return UNVERIFIED
    if not user_access('exempt from account limits', user.id) and user.created_very_recently():
        return TOO_NEW
    if user.banned or user_ip_banned():
        return BANNED
    if shared_community.creation_restricted(user.id, site):
        return RESTRICTED
    return None


def _offered_languages(user: User) -> list[tuple[int, str]]:
    """The languages the website's create form offers `user`, in its order."""
    with acting_as(user):
        return languages_for_form(all_languages=True)


def form_document(user: User) -> dict:
    """R1: what making a community takes, for `user`: whether they may now (`mayCreate`, with the website's `notice`
    when not), the languages and joining processes to choose from, whether NSFW and NSFL may be chosen, the limits, and
    the announce tick's first value."""
    site = _site()
    refusal = creation_refusal(user)
    document = {'type': FORM_TYPE, 'id': community_form_url(user), 'mayCreate': refusal is None}
    if refusal is not None:
        document['notice'] = refusal
    document.update({
        'languages': [{'id': language_id, 'name': name} for language_id, name in _offered_languages(user)],
        'joiningProcesses': [{'value': value, 'name': str(name)} for value, name in AddCommunityForm.joining_options],
        'nsfwAllowed': site.enable_nsfw is not False, 'nsflAllowed': site.enable_nsfl is not False,
        'nameMax': NAME_MAX, 'addressMax': ADDRESS_MAX, 'descriptionMax': DESCRIPTION_MAX,
        'postingWarningMax': POSTING_WARNING_MAX, 'flairMax': FLAIR_MAX,
        'publicizeDefault': not current_app.debug and not current_app.config['CONTENT_WARNING']})
    return document


def _runs_moderators(community: Community, user: User) -> bool:
    """Whether `user` may add and remove `community`'s moderators: an owner, or a holder of 'moderate all communities'
    that reaches it (add_mod_to_community, remove_mod_from_community)."""
    return community.is_owner(user) or user_access('moderate all communities', user.id, on=community)


def _runs_flair(community: Community, user: User) -> bool:
    """Whether `user` may make, change and delete `community`'s flairs: a moderator, or a holder of 'administer all
    communities' that reaches it, as the website's flair pages ask."""
    return community.is_moderator(user) or user_access('administer all communities', user.id, on=community)


def _may_delete(community: Community, user: User) -> bool:
    """Whether `user` may delete `community`: a local one, by an owner or a holder of 'administer all communities' that
    reaches it, as the website's Delete page asks."""
    return community.is_local() and (community.is_owner(user) or
                                     user_access('administer all communities', user.id, on=community))


def may_see_moderators(community: Community, user: User) -> bool:
    """Whether `user` may see `community`'s Moderators page: an owner, a moderator, or a holder of 'administer all
    communities' that reaches it."""
    return community.is_owner(user) or community.is_moderator(user) or \
        user_access('administer all communities', user.id, on=community)


def management(community: Community, user: User) -> list[str]:
    """R2: the acts the website allows `user` on `community`: `edit`, `moderators`, `flair` and `delete`."""
    acts = []
    if can_moderate(community, user):
        acts.append('edit')
    if _runs_moderators(community, user):
        acts.append('moderators')
    if _runs_flair(community, user):
        acts.append('flair')
    if _may_delete(community, user):
        acts.append('delete')
    return acts


def settings_url(user: User, community: Community) -> str:
    """The owner's read of `community`'s settings (R3)."""
    return f'{user.public_url()}/communities/{community.id}/settings'


def moderators_url(user: User, community: Community) -> str:
    """The owner's read of `community`'s moderators (R4)."""
    return f'{user.public_url()}/communities/{community.id}/moderators'


def candidates_url(user: User, community: Community) -> str:
    """The template of R4's moderator search, the address of `community`'s moderators with `q`, as stage 33's
    `reactionEmoji` gives its search: a client puts the name or address it looks for in place of `{query}`."""
    return f'{moderators_url(user, community)}?q={{query}}'


def owners_url(user: User, community: Community) -> str:
    """The owner's read of `community`'s owners (R4), which an Add or Remove names as `target` to make or unmake one
    (W5)."""
    return f'{user.public_url()}/communities/{community.id}/owners'


def management_links(community: Community, user: User) -> dict:
    """R2: what a community item adds for `user`: `management`, the acts they may take on it, and the addresses of its
    settings (with `edit`) and its moderators (when they may see them); empty when none."""
    found = {}
    if acts := management(community, user):
        found['management'] = acts
    if 'edit' in acts:
        found['communitySettings'] = settings_url(user, community)
    if 'moderators' in acts or may_see_moderators(community, user):
        found['moderatorList'] = moderators_url(user, community)
    return found


def community_item(user: User, community: Community, joined: bool) -> dict:
    """A community as an owner read lists it: a Group with its id as this server names it everywhere, name, title,
    description and icon, its page, the address of its posts as the owner is shown them, whether the owner belongs to
    it, its flairs (F1), and what the owner may moderate (M1) and run (R2) there."""
    item = {"type": "Group", "id": community.public_url(), "preferredUsername": community.name,
            "name": community.title or community.name, "url": community.local_url(),
            "posts": community_posts_url(user, community), "joined": joined}
    if community.description_html:
        item['summary'] = community.description_html
    if flairs := c2s_flair_events.community_flairs(community):
        item['lemmy:tagsForPosts'] = flairs
    item.update(c2s_moderation.community_moderation(community, user))
    item.update(management_links(community, user))
    if (icon := reader_media.reader_image(community.icon if community.icon_id is not None else None,
                                          reader_media.reader_base(user))) is not None:
        item['icon'] = icon
    return item


def _runnable(community, user: User) -> Community | None:
    """`community` when it is one the owner may read or run here: not banned, nor hidden on this storefront, and either
    seen by them (the community reads' gates) or one where they may take some act or see its moderators, as a moderator
    hiding NSFW still runs their NSFW community. None otherwise."""
    if not isinstance(community, Community) or community.banned or hidden_here(community, True):
        return None
    if seen_community(user, community.id) is None and not management(community, user) and \
            not may_see_moderators(community, user):
        return None
    return community


def found_community(user: User, community_id: int) -> Community | None:
    """The community `community_id` for one of the owner's reads of it (R3, R4), else None, which the route answers
    404."""
    return _runnable(found_here(Community, community_id), user)


def _image(file: File | None, user: User) -> dict | None:
    """This server's copy of a community's picture as an `Image`, or None."""
    return reader_media.reader_image(file, reader_media.reader_base(user))


def settings_document(user: User, community: Community) -> dict:
    """R3: `community`'s settings as the website's edit form holds them, for `user`, who may edit it; with
    `textForModeratorsOnly` when its title and description are its moderators' alone and `user` is not one."""
    document = {'type': GROUP_TYPE, 'id': community.public_url(), 'preferredUsername': community.name,
                'name': community.title or community.name, 'summary': community.description_html or '',
                'source': {'content': community.description or '', 'mediaType': 'text/markdown'},
                'postingWarning': community.posting_warning or '', 'sensitive': bool(community.nsfw),
                'nsfl': bool(community.nsfl), 'localOnly': bool(community.local_only),
                'private': bool(community.private), 'joiningProcess': community.invitations or 0,
                'languages': [language.id for language in community.languages if language.code != 'und'],
                'questionAnswer': bool(community.question_answer),
                'postingRestrictedToMods': bool(community.restricted_to_mods),
                'newModsWanted': bool(community.new_mods_wanted),
                'textForModeratorsOnly': not community.is_moderator(user)}
    for key, file in (('icon', community.icon if community.icon_id is not None else None),
                      ('image', community.image if community.image_id is not None else None)):
        if (image := _image(file, user)) is not None:
            document[key] = image
    return document


def _moderator_rows(community: Community, owners_only: bool) -> list[tuple[User, bool]]:
    """The people the website's Moderators page lists (not banned, local-only accounts hidden here left out), by id,
    each with whether they own the community; only the owners for `owners_only`."""
    query = db.session.query(User, CommunityMember.is_owner).join(CommunityMember, CommunityMember.user_id == User.id) \
        .filter(User.banned.is_(False), CommunityMember.community_id == community.id,
                or_(CommunityMember.is_moderator.is_(True), CommunityMember.is_owner.is_(True)))
    if owners_only:
        query = query.filter(CommunityMember.is_owner.is_(True))
    return without_local_only_actors(query, User).order_by(User.id).all()


def _person_management(community: Community, user: User, person: User, owns: bool) -> list[str]:
    """R4: what `user` may do to `person`, one of `community`'s moderators, as the website's Moderators page offers it:
    `remove` a moderator who is not an owner, `makeOwner` (may_make_owner, not one already) and `removeOwner` of an
    owner (may_remove_owner)."""
    acts = []
    if not owns and _runs_moderators(community, user):
        acts.append('remove')
    if not owns and shared_community.may_make_owner(community, user, person):
        acts.append('makeOwner')
    if owns and shared_community.may_remove_owner(community, user, person):
        acts.append('removeOwner')
    return acts


def moderators_document(user: User, community: Community, owners_only: bool = False) -> dict:
    """R4: `community`'s moderators, or only its owners, as one page: each a person as the people reads give one, with
    `isOwner` and what `user` may do to them; and the `owners` address."""
    address = owners_url(user, community) if owners_only else moderators_url(user, community)
    items = []
    for person, owns in _moderator_rows(community, owners_only):
        item = {**person_item(user, person), 'isOwner': bool(owns)}
        if acts := _person_management(community, user, person, bool(owns)):
            item['management'] = acts
        items.append(item)
    document = {'type': 'OrderedCollection', 'id': address, 'totalItems': len(items), 'orderedItems': items,
                'owners': owners_url(user, community)}
    if not owners_only and _runs_moderators(community, user):
        document['search'] = candidates_url(user, community)
    return document


def moderator_candidates(user: User, community: Community, query: str, size: int) -> dict | None:
    """R4's search: the people the website's Add moderator page finds for `query` (potential_moderators_query: any
    account by name, or a remote one by its address, neither banned nor deleted), without those W4 would refuse to add:
    the accounts hidden here (as `_person` asks) and, for a community that is not local-only, the local-only ones
    (add_mod_to_community's `local_only_moderator`). Paged as the people search is (the Owner, 2026-12-29): without
    `page`, the collection naming its `first`; with it, that numbered page of `size`, best reputation first, with
    `next` while more follow. Each a person as the people reads give one, with `management` `add` unless they moderate
    it already, as the website shows "Already a moderator". A blank query finds nobody, as the website's form requires
    a name, and so does one with a NUL, which no name or address holds and PostgreSQL refuses in a query. None for a
    `user` who may not add moderators (W4's check)."""
    if not _runs_moderators(community, user):
        return None
    address = f"{moderators_url(user, community)}?q={quote(query, safe='')}"
    if 'page' not in request.args:
        return {'type': 'OrderedCollection', 'id': address, 'first': f"{address}&page=1"}
    if query.strip() and '\x00' not in query:
        found = without_local_only_actors(potential_moderators_query(query), User, True)
        if not community_local_only(community):
            found = found.filter(federating_clause(User))
        people, number, more = _numbered(found.order_by(User.id), size)
    else:
        people, number, more = [], page_number(), False
    moderating = {member.user_id for member in community.moderators()}
    items = []
    for person in people:
        item = person_item(user, person)
        if person.id not in moderating:
            item['management'] = ['add']
        items.append(item)
    page = {'type': 'OrderedCollectionPage', 'id': f"{address}&page={number}", 'partOf': address,
            'orderedItems': items}
    if more:
        page['next'] = f"{address}&page={number + 1}"
    return page


def _flag(obj: dict, key: str) -> bool:
    """A boolean of the object: absent is false, anything not a boolean is refused."""
    value = obj.get(key, False)
    if not isinstance(value, bool):
        raise Refused(f'Validation failed: {key} must be true or false', 400)
    return value


def _text(obj: dict, key: str, limit: int, what: str, required: bool = False) -> str:
    """A text field of the object, '' when absent; refused when it is not text, is longer than `limit`, or is blank and
    `required`."""
    value = obj.get(key, '')
    if not isinstance(value, str):
        raise Refused(f'Validation failed: {what} must be text', 400)
    if required and not value.strip():
        raise Refused(f"Validation failed: {what} can't be blank", 400)
    if len(value) > limit:
        raise Refused(f'Validation failed: {what} is longer than {limit} characters', 400)
    return value


def _description(obj: dict) -> str:
    """The Markdown of a Group's `source`, '' when it has none."""
    if 'source' not in obj:
        return ''
    if not isinstance(obj['source'], dict):
        raise Refused('Validation failed: source must be an object', 400)
    return _text(obj['source'], 'content', DESCRIPTION_MAX, 'Description')


def _joining_process(obj: dict) -> int:
    """A Group's `joiningProcess`, one of the website's choices; 0 (anyone can join) when absent."""
    value = obj.get('joiningProcess', 0)
    if type(value) is not int or value not in JOINING_PROCESSES:
        raise Refused('Validation failed: joiningProcess must be one of '
                      f"{', '.join(str(choice) for choice in JOINING_PROCESSES)}", 400)
    return value


def _languages(obj: dict, user: User) -> list[int]:
    """The language ids a Group's `languages` names, each one the website's create form offers `user` (R1)."""
    value = obj.get('languages', [])
    offered = {language_id for language_id, _name in _offered_languages(user)}
    if not isinstance(value, list) or any(type(item) is not int or item not in offered for item in value):
        raise Refused('Validation failed: languages must name languages the form offers', 400)
    return list(dict.fromkeys(value))


def _upload(obj: dict, key: str, user: User) -> File | None:
    """The owner's upload a Group's `icon` or `image` names, None when it names none."""
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, dict) and value.get('type', 'Image') != 'Image':
        raise Refused(f'Validation failed: {key} must be an Image', 400)
    upload = c2s_media.own_upload(user, value)
    if upload is None:
        raise Refused(PICTURE_NOT_YOURS, 400)
    return upload


def _stored(saver, upload: File, what: str) -> File:
    """`upload` stored by the website's own saver for a community's `what`, as a form's upload is; refused when the
    saver refuses it."""
    try:
        file = saver(c2s_media.as_upload(upload))
    except HTTPException:
        file = None
    if not file:
        raise Refused(f'Validation failed: the {what} could not be stored', 400)
    return file


def _pictures(icon_upload: File | None, banner_upload: File | None) -> tuple[File | None, File | None]:
    """The icon and banner stored from the owner's uploads, as the website's create page stores them: a banner refused
    deletes the icon already stored for it, as nothing will ever refer to it."""
    icon = _stored(save_icon_file, icon_upload, 'icon') if icon_upload is not None else None
    banner = None
    if banner_upload is not None:
        try:
            banner = _stored(save_banner_file, banner_upload, 'banner')
        except Refused:
            if icon:
                icon.delete_from_disk(purge_cdn=False)
            raise
    return icon, banner


def create(obj: dict, user: User) -> dict:
    """W1: the community a `Group` describes, made as the website's create page makes it (create_local_community) and
    announced only when `publicize` is true and the website would; returns its item (R2). Every refusal is 400 and
    makes nothing."""
    if (refusal := creation_refusal(user)) is not None:
        raise Refused(refusal, 400)
    title = _text(obj, 'name', NAME_MAX, 'Name', required=True)
    typed = _text(obj, 'preferredUsername', ADDRESS_MAX, 'Url', required=True)
    description = _description(obj)
    posting_warning = _text(obj, 'postingWarning', POSTING_WARNING_MAX, 'Posting warning')
    flags = {key: _flag(obj, key) for key in ('sensitive', 'nsfl', 'localOnly', 'private', 'publicize',
                                              'questionAnswer', 'postingRestrictedToMods', 'newModsWanted')}
    joining = _joining_process(obj)
    languages = _languages(obj, user)
    icon_upload, banner_upload = _upload(obj, 'icon', user), _upload(obj, 'image', user)
    name, refusal = refuse_community_address(typed)
    if refusal is not None:
        raise Refused(str(refusal), 400)
    site = _site()
    icon, banner = _pictures(icon_upload, banner_upload)
    community = shared_community.create_local_community(
        {'title': title, 'name': name, 'description': description, 'posting_warning': posting_warning, 'theme': '',
         'nsfw': flags['sensitive'] and site.enable_nsfw is not False, 'nsfl': flags['nsfl'],
         'local_only': flags['localOnly'], 'private': flags['private'], 'invitations': joining, 'ai_generated': False,
         'question_answer': flags['questionAnswer'], 'kind': COMMUNITY_KIND_DISCUSSION, 'podcast_category': None,
         'languages': languages, 'restricted_to_mods': flags['postingRestrictedToMods'],
         'new_mods_wanted': flags['newModsWanted']},
        user, site, icon, banner)
    for upload in (icon_upload, banner_upload):
        if upload is not None:
            process_file_delete(upload.source_url, user.id)
    if shared_community.publicized(community, flags['publicize']):
        with acting_as(user):
            publicize_community(community)
    return community_item(user, community, True)


def is_group(obj) -> bool:
    """Whether an Update's object is a community."""
    return isinstance(obj, dict) and obj.get('type') == GROUP_TYPE


def _kept(obj: dict, key: str, stored) -> bool:
    """A boolean the Update names, or the stored one when it names none."""
    return _flag(obj, key) if key in obj else bool(stored)


def _held_text(community: Community, user: User, title: str, description: str) -> None:
    """hold_community_text's rule, asked before anything is stored: a community's title and description are its own
    moderators'. Text sent back as it was read changes nothing, so it is not refused."""
    if community.is_moderator(user):
        return
    if (title or '') != (community.title or '') or \
            (canonicalise_text(description, object_base(community)) or '') != (community.description or ''):
        raise Refused(TEXT_HELD, 403)


def _swapped_pictures(community: Community, icon: File | None, banner: File | None, remove_icon: bool,
                      remove_banner: bool) -> None:
    """The community's icon and banner replaced by the newly stored ones, or removed for a `null`, as the website's edit
    page and its Remove buttons do: the old files' rows go once the new ones are committed, then their files."""
    replaced = []
    for new, remove, key, picture in ((icon, remove_icon, 'icon_id', 'icon'), (banner, remove_banner, 'image_id', 'image')):
        if (new is not None or remove) and getattr(community, key) is not None:
            replaced.append(db.session.get(File, getattr(community, key)))
        if new is not None:
            setattr(community, picture, new)
        elif remove:
            setattr(community, key, None)
    if banner is not None or remove_banner:
        cache.delete_memoized(Community.header_image, community)
    for old_file in replaced:
        db.session.delete(old_file)
    db.session.commit()
    for old_file in replaced:
        old_file.delete_from_disk()


def update(obj: dict, user: User, auth: Authorised) -> dict:
    """W2: the community the object's `id` names, changed in the fields it names and kept in the rest, through the
    website's `edit_community` (its API path, which queues the community's Update for its followers); returns its
    settings (R3). The NSFW and NSFL marks follow the website's edit form: a mark may be cleared whatever the site's
    switch says, but not set while the switch is off, where the stored value stays. Every refusal changes nothing."""
    community = known_actor(_url_of(obj.get('id'))) if _url_of(obj.get('id')) is not None else None
    if _runnable(community, user) is None:
        raise _unknown()
    if not can_moderate(community, user):
        raise Refused(NOT_A_MODERATOR, 403)
    if 'preferredUsername' in obj and obj['preferredUsername'] != community.name:
        raise Refused(ADDRESS_FIXED, 400)
    if 'publicize' in obj:
        raise Refused(PUBLICIZE_NEW, 400)
    site = _site()
    title = _text(obj, 'name', NAME_MAX, 'Name', required=True) if 'name' in obj else community.title
    description = _description(obj) if 'source' in obj else (community.description or '')
    settings = {}
    if 'postingWarning' in obj:
        settings['posting_warning'] = _text(obj, 'postingWarning', POSTING_WARNING_MAX, 'Posting warning')
    for key, setting in (('nsfl', 'nsfl'), ('private', 'private'), ('newModsWanted', 'new_mods_wanted')):
        if key in obj:
            settings[setting] = _flag(obj, key)
    if 'joiningProcess' in obj:
        settings['invitations'] = _joining_process(obj)
    nsfw = _kept(obj, 'sensitive', community.nsfw)
    values = {'title': title, 'description': description, 'rules': community.rules,
              'nsfw': bool(nsfw and (site.enable_nsfw is not False or community.nsfw)),
              'restricted_to_mods': _kept(obj, 'postingRestrictedToMods', community.restricted_to_mods),
              'local_only': _kept(obj, 'localOnly', community.local_only),
              'question_answer': _kept(obj, 'questionAnswer', community.question_answer),
              'discussion_languages': _languages(obj, user) if 'languages' in obj else community.language_ids()}
    icon_upload, banner_upload = _upload(obj, 'icon', user), _upload(obj, 'image', user)
    _held_text(community, user, title, description)
    icon, banner = _pictures(icon_upload, banner_upload)
    _swapped_pictures(community, icon, banner, 'icon' in obj and obj['icon'] is None,
                      'image' in obj and obj['image'] is None)
    values['icon_url'] = community.icon.medium_url() if community.icon_id is not None else None
    values['banner_url'] = community.image.medium_url() if community.image_id is not None else None
    shared_community.edit_community({**values, **settings}, community, SRC_API, auth)
    for upload in (icon_upload, banner_upload):
        if upload is not None:
            process_file_delete(upload.source_url, user.id)
    db.session.refresh(community)
    return settings_document(user, community)


def delete(url, user: User) -> str | None:
    """W3 and W6: the community or flair `url` names, deleted for good, returning its address; None when it names
    neither, which the outbox's Delete handles as before. A community goes by the website's `delete_community_task`
    (with everything in it, logged in the mod log, nothing federated); a flair as the website's flair page deletes
    it."""
    flair = _flair_at(url)
    if flair is not None:
        return _delete_flair(url, flair, user)
    community = known_actor(url) if isinstance(url, str) else None
    if not isinstance(community, Community):
        return None
    if _runnable(community, user) is None:
        raise _unknown()
    if not _may_delete(community, user):
        raise Refused(NOT_ALLOWED, 403)
    named = community.public_url()
    # By id: the task runs in a worker, where there is no current_user.
    if current_app.debug:
        delete_community_task(community.id, user.id)
    else:
        delete_community_task.delay(community.id, user.id)
    return named


def is_flair(obj) -> bool:
    """Whether a Create's or Update's object is a community's flair."""
    return isinstance(obj, dict) and obj.get('type') == c2s_flair_events.FLAIR_TYPE


def _flair_at(url) -> CommunityFlair | None:
    """The flair `url` names as F1 names it: by its stored `ap_id`, or by an id ending in `/c/<its community>/tag/<its
    number>` on any host (c2s_flair_events.flair_named); None for anything else."""
    if not isinstance(url, str):
        return None
    flair = CommunityFlair.query.filter_by(ap_id=url).first()
    if flair is not None:
        return flair
    number = url.rpartition('/tag/')[2]
    if not re.fullmatch(r'[0-9]{1,10}', number) or not 0 < int(number) <= _PG_INT_MAX:
        return None
    flair = db.session.get(CommunityFlair, int(number))
    if flair is None or flair.community is None or c2s_flair_events.flair_named(url, flair.community) is not flair:
        return None
    return flair


def _flair_community(community, user: User) -> Community:
    """The community whose flairs `user` changes: one they may run, else unknown; one whose flairs they may not change,
    refused."""
    if _runnable(community, user) is None:
        raise _unknown()
    if not _runs_flair(community, user):
        raise Refused(NOT_A_MODERATOR, 403)
    return community


def _colour(obj: dict, key: str, kept: str) -> str:
    """A flair's colour: `#` and hex digits, or empty, else refused in the website's words; `kept` when absent."""
    value = obj.get(key, kept)
    if not isinstance(value, str) or (value and not is_hex_color(value)):
        raise Refused(COLOUR, 400)
    return value


def _flair_item(community: Community, flair: CommunityFlair) -> dict:
    """A flair as F1 names it in its community's `lemmy:tagsForPosts`."""
    return {'type': c2s_flair_events.FLAIR_TYPE,
            'id': community.flair_tag_id(flair, domain_base_url(primary_domain())),
            'display_name': flair.flair, 'text_color': flair.text_color,
            'background_color': flair.background_color, 'blur_images': flair.blur_images}


def _saved_flair(obj: dict, community: Community, flair: CommunityFlair | None, user: User) -> dict:
    """W6: `flair` of `community` changed to what `obj` names, the rest kept, or a new one when it is None, saved as
    the website's flair page saves it and its community's Update queued; returns it as F1 names it."""
    if flair is None or 'display_name' in obj:
        name = _text(obj, 'display_name', FLAIR_MAX, 'Flair', required=True)
    else:
        name = flair.flair
    text_color = _colour(obj, 'text_color', flair.text_color if flair is not None else FLAIR_TEXT_COLOR)
    background_color = _colour(obj, 'background_color',
                               flair.background_color if flair is not None else FLAIR_BACKGROUND_COLOR)
    blur = _flag(obj, 'blur_images') if 'blur_images' in obj or flair is None else bool(flair.blur_images)
    flair = shared_flair.save_flair(community, flair, name, text_color, background_color, blur)
    task_selector('edit_community', user_id=user.id, community_id=community.id)
    return _flair_item(community, flair)


def create_flair(activity: dict, obj: dict, user: User) -> dict:
    """W6: a flair made in the community the Create's `target` names."""
    target = _url_of(activity.get('target'))
    community = _flair_community(known_actor(target) if target is not None else None, user)
    return _saved_flair(obj, community, None, user)


def update_flair(obj: dict, user: User) -> dict:
    """W6: the flair the object's `id` names, changed in the fields it names."""
    flair = _flair_at(_url_of(obj.get('id')))
    if flair is None:
        raise _unknown()
    return _saved_flair(obj, _flair_community(flair.community, user), flair, user)


def _delete_flair(url: str, flair: CommunityFlair, user: User) -> str:
    """W6: `flair` deleted for good, as the website's flair page deletes it, and its community's Update queued."""
    community = _flair_community(flair.community, user)
    shared_flair.delete_flair(flair.id)
    task_selector('edit_community', user_id=user.id, community_id=community.id)
    return url


def _moderators_community(target: str) -> Community | None:
    """The community whose moderators collection `target` is: the address its actor document publishes
    (community_target), the one stored from a remote one's, or one built from its address or profile id."""
    community = known_actor(target[:-len('/moderators')]) if target.endswith('/moderators') else None
    if not isinstance(community, Community):
        community = Community.query.filter(Community.ap_moderators_url == target).first()
    if community is None:
        return None
    named = {community_target(community, 'moderators'), community.ap_moderators_url,
             f'{community.public_url()}/moderators', f'{community.ap_profile_id}/moderators'}
    return community if target in named else None


def _owners_id(target: str, user: User) -> int | None:
    """The community id in `target` when it is one of `user`'s own `owners` addresses (R4), else None."""
    match = re.fullmatch(re.escape(f'{user.public_url()}/communities/') + r'([0-9]{1,10})/owners', target)
    return int(match.group(1)) if match else None


def _person(url, community: Community) -> User:
    """The person an Add or Remove names: one this server knows, neither deleted, banned nor hidden here."""
    person = known_actor(url) if isinstance(url, str) else None
    if not isinstance(person, User) or person.deleted or person.banned or hidden_here(person, True):
        raise _unknown()
    return person


def _change_moderator(community: Community, person: User, add: bool, user: User, auth: Authorised) -> None:
    """W4: `person` added to or removed from `community`'s moderators through the website's shared functions, with
    their notification, mod log, caches and federated Add or Remove. Adding one who moderates already changes
    nothing. An owner is removed only by themselves or a holder of 'moderate all communities' (OWNER_REMOVAL, 403)."""
    if not _runs_moderators(community, user):
        raise Refused(NOT_MODERATORS_MANAGER, 403)
    try:
        if add:
            if not community.is_moderator(person):
                shared_community.add_mod_to_community(community.id, person.id, SRC_API, auth)
        else:
            shared_community.remove_mod_from_community(community.id, person.id, SRC_API, auth)
    except NoResultFound:
        raise _unknown()
    except Exception as error:
        if str(error) == shared_community.OWNER_REMOVAL:
            raise Refused(shared_community.OWNER_REMOVAL, 403)
        words = {'local_only_moderator': LOCAL_ONLY_MODERATOR, NOT_MODERATING: NOT_MODERATING,
                 shared_community.LAST_OWNER: shared_community.LAST_OWNER}.get(str(error))
        if words is None:
            raise
        raise Refused(words, 400)


def _change_owner(community: Community, person: User, add: bool, user: User) -> None:
    """W5: `person`, one of `community`'s moderators, made an owner (may_make_owner, make_owner) or no longer one
    (may_remove_owner, remove_owner), as the website's Moderators page does; nothing federates. Making an owner of an
    owner changes nothing."""
    if add:
        if not _runs_moderators(community, user):
            raise Refused(NOT_MODERATORS_MANAGER, 403)
        if not shared_community.may_make_owner(community, user, person):
            raise Refused(NOT_MODERATING, 400)
        if not community.is_owner(person):
            shared_community.make_owner(community, user, person)
        return
    if not shared_community.may_remove_owner(community, user, person):
        raise Refused(NOT_MODERATORS_MANAGER, 403)
    if not shared_community.remove_owner(community, user, person):
        raise Refused(shared_community.LAST_OWNER, 400)


def change_moderators(activity: dict, user: User, auth: Authorised) -> tuple[str, str] | None:
    """W4 and W5: an Add or Remove whose `target` is a community's moderators collection, or one of the owner's
    `owners` addresses, carried out; returns the person's address and the target for the log. None for any other
    target, which the outbox handles as before."""
    target = _url_of(activity.get('target'))
    if target is None:
        return None
    owners_of = _owners_id(target, user)
    community = found_here(Community, owners_of) if owners_of is not None else _moderators_community(target)
    if community is None and owners_of is None:
        return None
    if _runnable(community, user) is None:
        raise _unknown()
    person = _person(_url_of(activity.get('object')), community)
    if owners_of is not None:
        _change_owner(community, person, activity['type'] == 'Add', user)
    else:
        _change_moderator(community, person, activity['type'] == 'Add', user, auth)
    return person.public_url(), target
