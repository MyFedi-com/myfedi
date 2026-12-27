"""Whether Mbin 1.11.2 acts on a document we send or serve. The shapes are in tests/fixtures/ap_contracts/mbin.json
(interop/mbin_rules.py, read by hand from Mbin's source); this module routes a delivery the way Mbin's shared inbox does
and adds the rules that relate one field to another. Every rule names the line it was read from: paths under Mbin's
`src/` at v1.11.2, AH being MessageHandler/ActivityPub/Inbox/ActivityHandler.php, APM Service/ActivityPubManager.php,
I/ the inbox handlers.

`mbin_inbox(activity, resolve=, collections=)` answers what stops Mbin acting on a delivery, [] when nothing does.
`resolve(url, path)` names the type of the document a reference leads to ('Person', 'Application', 'Group', ...), or
None when unknown; `collections(url)` names the collection of a Group's document a URL is ('moderators' when it is
the Group's `attributedTo`, 'featured'), as Mbin matches an Add's or Remove's target against the Group it stored."""
import re
from urllib.parse import urlsplit

from tests.ap_peer_contract import check, contract

PUBLIC = ('https://www.w3.org/ns/activitystreams#Public', 'as:Public', 'Public')  # Entity/Contracts/ActivityPubActivityInterface.php:18-20
HANDLE = re.compile(r'^[\w\-.]+$')  # ActivityPub/ActorHandle.php:9, the name part
VIDEO_EXTENSIONS = ('mp4', 'webm', 'mov', 'ogv', 'ogg')  # Service/VideoManager.php:12
ACTIVITY_JSON = 'application/activity+json'
# the activity types the shared inbox dispatches (AH:197-248), as the contract names them
DIRECT = {'Like': 'Like', 'Dislike': 'Dislike', 'Follow': 'Follow', 'Delete': 'Delete', 'Update': 'Update',
          'Add': 'Add', 'Remove': 'Remove', 'Flag': 'Flag', 'Block': 'Block', 'Lock': 'Lock', 'Create': 'Create'}
UNDONE = {'Follow': 'UndoFollow', 'Like': 'UndoLike', 'Dislike': 'UndoDislike', 'Block': 'UndoBlock',
          'Lock': 'UndoLock'}   # AH:259-277


def origin(url) -> str | None:
    """UrlUtils::getOrigin: scheme, host and port, or None when the URL has no host."""
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}'.lower() if parts.scheme and parts.hostname else None


def same_origin(document: dict, path: str = '$') -> list[str]:
    """AH:306-359 (verifyActivityActorOrigin), before any handler runs: an activity's id has an origin, each of its
    actors (`actor`, and `attributedTo`'s strings and typed objects, APM:1259-1270) shares it, and the same holds for
    an embedded `object` or `payload` that has a `type`, each against its own id."""
    own = origin(document.get('id'))
    if own is None:
        return [f'{path}.id: {"missing" if "id" not in document else "not a URL with a host"} (AH:308-315)']
    actors = [document['actor']] if document.get('actor') is not None else []
    attributed = document.get('attributedTo')
    if isinstance(attributed, str):
        actors.append(attributed)
    elif isinstance(attributed, list):
        actors += [item for item in attributed if isinstance(item, str) or (isinstance(item, dict) and item.get('type'))]
    problems = []
    for actor in actors:
        actor_id = actor if isinstance(actor, str) else actor.get('id') if isinstance(actor, dict) else None
        if origin(actor_id) != own:
            problems.append(f'{path}: actor {actor_id} is not of the origin of the id {document.get("id")} (AH:325-344)')
    for key in ('object', 'payload'):
        child = document.get(key)
        if isinstance(child, dict) and child.get('type'):
            problems += same_origin(child, f'{path}.{key}')
    return problems


def _checked(document, kind: str, path: str, resolve) -> list[str]:
    refusals, losses = check(document, kind, contract('mbin'), path, resolve=resolve)
    return refusals + losses


def _body(note: dict) -> str | None:
    """The body Mbin reads, as far as its emptiness (Service/ActivityPub/ApObjectExtractor.php:20-44)."""
    content, source = note.get('content'), note.get('source')
    if content is None and source is None:
        return None
    if source and isinstance(source, dict) and source.get('mediaType') == 'text/markdown':
        return source.get('content')
    if content and isinstance(content, str):
        return re.sub(r'<[^>]*>', '', content).strip() if note.get('mediaType') != 'text/markdown' else content
    return ''


def _extension(url) -> str:
    return urlsplit(url).path.rsplit('.', 1)[-1].lower() if isinstance(url, str) and '.' in urlsplit(url).path else ''


def _is_image(item: dict) -> bool:
    """APM:1103-1115 (isImageAttachment)."""
    if item.get('type') not in ('Document', 'Image') or not isinstance(item.get('url'), str):
        return False
    media = item.get('mediaType')
    return bool(media and str(media).startswith('image/')) or _extension(item['url']) in (
        'jpeg', 'jpg', 'gif', 'png', 'webp', 'avif', 'svg+xml')


def _note_attachments(note: dict, path: str) -> list[str]:
    """A Note's attachments go through handleExternalImages and handleExternalVideos (APM:993-1027, from
    ApObjectExtractor.php:46-83) as well as handleImages: an image after the first (the one stored as the post's
    image, APM:511-583), or a video, with no `mediaType` reaches `create(string $url, string $format)` as null, and a
    Document or Video with no string `url` reaches `isVideoUrl(string)`: a TypeError."""
    items = note.get('attachment')
    if not isinstance(items, list):
        return []
    problems, images = [], 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        where = f'{path}.attachment[{index}]'
        if item.get('type') in ('Document', 'Video') and not isinstance(item.get('url'), str):
            problems.append(f'{where}: a {item["type"]} with no url (APM:1013, isVideoUrl(string))')
            continue
        video = item.get('type') in ('Document', 'Video') and (
            str(item.get('mediaType') or '').startswith('video/') or _extension(item.get('url')) in VIDEO_EXTENSIONS)
        if _is_image(item):
            images += 1
        if not item.get('mediaType') and (video or (_is_image(item) and images > 1)):
            problems.append(f'{where}: an {"video" if video else "image after the first"} with no mediaType '
                            f'(APM:1001-1004, 1019-1022)')
    return problems


def created(document: dict, path: str, resolve) -> list[str]:
    """A Note's or Page's rules beyond its shape."""
    problems = []
    to_and_cc = [value for key in ('to', 'cc') for value in (
        document.get(key) if isinstance(document.get(key), list) else [document.get(key)])]
    if not any(value in PUBLIC or (isinstance(value, str) and value.endswith('/followers')) for value in to_and_cc):
        # Service/ActivityPub/ActivityPubContent.php:21-33: public, or to the author's followers
        problems.append(f'{path}: neither public nor to the followers ("PM: not implemented", ActivityPubContent.php:25)')
    if document.get('type') in ('Note', 'Question'):
        has_image = any(isinstance(item, dict) and _is_image(item) for item in document.get('attachment') or [])
        if not _body(document) and not has_image:
            # Service/PostManager.php:115-117, Service/EntryCommentManager.php:107-109 and the other managers
            problems.append(f'{path}: no body and no image ("body and image cannot be empty")')
        problems += _note_attachments(document, path)
    return problems


def mbin_inbox(activity: dict, resolve=None, collections=None, path: str = '$') -> list[str]:
    """What stops Mbin 1.11.2's shared inbox acting on `activity`; [] when nothing does."""
    problems = same_origin(activity, path) if path == '$' else []
    kind = activity.get('type')
    target = activity.get('object')
    if kind == 'Announce':
        if isinstance(target, dict):    # AH:169-193: unwrapped, the activity it holds dispatched by its own type
            return problems + _checked(activity, 'AnnounceActivity', path, resolve) + \
                mbin_inbox(target, resolve, collections, f'{path}.object')
        return problems + _checked(activity, 'Boost', path, resolve)
    if kind == 'Undo':
        undone = target.get('type') if isinstance(target, dict) else None
        if undone == 'Announce':
            return problems + [f'{path}: Mbin takes no Undo of an Announce (I/AnnounceHandler.php:70-72)']
        if undone not in UNDONE:
            return problems + [f'{path}: Mbin routes no Undo of {undone or "a reference"} (AH:251-279)']
        return problems + _checked(activity, UNDONE[undone], path, resolve)
    if kind in ('Accept', 'Reject'):
        if not (isinstance(target, dict) and target.get('type') == 'Follow'):
            return problems + [f'{path}: Mbin takes an {kind} only of an embedded Follow (AH:281-292)']
        return problems + _checked(activity, f'{kind}Follow', path, resolve)
    if kind not in DIRECT:
        return problems + [f'{path}: Mbin has no case for a {kind} (AH:197-248)']
    problems += _checked(activity, DIRECT[kind], path, resolve)
    if kind == 'Create' and isinstance(target, dict) and target.get('type') in ('Note', 'Question', 'Page', 'Article',
                                                                                 'Video'):
        problems += created(target, f'{path}.object', resolve)
    if kind == 'Update' and isinstance(target, dict) and target.get('type') in ('Page', 'Article', 'Video') and \
            not isinstance(target.get('name'), str):
        problems.append(f'{path}.object.name: an edited entry needs its title (Service/EntryManager.php:198)')
    if kind in ('Add', 'Remove'):
        problems += _collection_change(activity, path, collections)
    if kind == 'Delete' and resolve:
        deleted = target.get('id') if isinstance(target, dict) else target
        if resolve(deleted, f'{path}.object') == 'ChatMessage':
            # I/DeleteHandler.php:86-97: content and accounts have a branch; a private message, found, has none
            problems.append(f'{path}.object: Mbin deletes no private message (I/DeleteHandler.php:86-97)')
    if kind == 'Block':
        problems += _ban(activity, path)
    if kind == 'Flag':
        named = target if isinstance(target, list) else [target]
        if not any(isinstance(item, str) for item in named):
            problems.append(f'{path}.object: names nothing Mbin reports: only strings are read (I/FlagHandler.php:61-64)')
    return problems


def _collection_change(activity: dict, path: str, collections) -> list[str]:
    """I/AddHandler.php:64-76, I/RemoveHandler.php:63-77; Repository/MagazineRepository.php:567-597: the target is
    the Group's stored `attributedTo` (its moderators) or `featured`, compared exactly; a moderator is named by URL
    (findUserActorOrCreateOrThrow(?string), I/AddHandler.php:85, I/RemoveHandler.php:87)."""
    which = collections(activity.get('target')) if collections else None
    if collections and which is None:
        return [f'{path}.target: {activity.get("target")} is neither the Group\'s attributedTo nor its featured '
                f'(Repository/MagazineRepository.php:567-597)']
    if which == 'moderators' and not isinstance(activity.get('object'), str):
        return [f'{path}.object: a moderator must be named by URL (I/AddHandler.php:85)']
    return []


def _ban(activity: dict, path: str) -> list[str]:
    """Service/MagazineManager.php:234: a ban's `expires` must be in the future (`Assert::nullOrGreaterThan`)."""
    from datetime import datetime, timezone
    expires = activity.get('expires')
    if isinstance(expires, str):
        try:
            when = datetime.fromisoformat(expires.replace('Z', '+00:00'))
        except ValueError:
            return [f'{path}.expires: not a date (I/BlockHandler.php:103)']
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when <= datetime.now(timezone.utc):
            return [f'{path}.expires: in the past (Service/MagazineManager.php:234)']
    return []


def mbin_reads(document: dict, kind: str, resolve=None) -> list[str]:
    """What stops Mbin storing an actor, or reading a collection or a WebFinger answer, we serve."""
    problems = _checked(document, kind, '$', resolve)
    if kind in ('Person', 'Group'):
        endpoints = document.get('endpoints')
        if not document.get('inbox') and not (isinstance(endpoints, dict) and endpoints.get('sharedInbox')):
            problems.append('$: no inbox and no endpoints.sharedInbox (APM:400, 666)')
        if kind == 'Person' and isinstance(document.get('preferredUsername'), str) and \
                not HANDLE.match(document['preferredUsername']):
            problems.append('$.preferredUsername: not a handle Mbin parses (ActivityPub/ActorHandle.php:9)')
        url = document.get('url')
        if isinstance(url, list) and any(not isinstance(item, (str, dict)) for item in url):
            problems.append('$.url: a list of strings and links (APM:1355-1366)')
    if kind == 'Webfinger':
        links = document.get('links') if isinstance(document.get('links'), list) else []
        if not any(isinstance(link, dict) and link.get('rel') == 'self' and link.get('type') == ACTIVITY_JSON and
                   isinstance(link.get('href'), str) for link in links):
            problems.append(f'$.links: no self link of type {ACTIVITY_JSON} (Webfinger/WebFinger.php:86-95)')
    return problems
