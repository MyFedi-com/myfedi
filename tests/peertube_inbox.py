"""Whether PeerTube 9.0.0 acts on a document we send or serve. The shapes are in
tests/fixtures/ap_contracts/peertube.json (interop/peertube_rules.py, read by hand from PeerTube's source); this module
routes a delivery as PeerTube's inbox does and adds the rules that relate fields or need what the receiving PeerTube
holds. Paths are under PeerTube's `server/core/` at v9.0.0: V/ is helpers/custom-validators/activitypub/, P/
lib/activitypub/process/, actors/ lib/activitypub/actors/, VC lib/activitypub/video-comments.ts.

`peertube_inbox(activity, PeerTube(...))` answers what stops PeerTube acting on a delivery and what it would drop from
one it takes, [] when it takes it whole."""
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit

from tests.ap_peer_contract import check, contract

PUBLIC = ('https://www.w3.org/ns/activitystreams#Public', 'as:Public')   # helpers/activity-pub-utils.ts:62-70
ACCOUNT_TYPES = ('Person', 'Application', 'Service', 'Organization')   # helpers/actors.ts:15-22
ACTOR_TYPES = ACCOUNT_TYPES + ('Group',)
CHECKED = ('Create', 'Update', 'Delete', 'Follow', 'Accept', 'Reject', 'Announce', 'Undo', 'Like', 'View', 'Flag',
           'Dislike', 'ApproveReply', 'RejectReply', 'Download')   # V/activity.ts:42-60
UNDONE = {'Follow': 'UndoneFollow', 'Like': 'UndoneLike', 'Dislike': 'UndoneDislike', 'Announce': 'UndoneAnnounce',
          'Create': 'UndoneCreate'}   # V/activity.ts:180-184
USERNAME = re.compile(r'^[A-Za-z0-9\-_.:]+$')   # V/actor.ts:46-51
IMAGE_TYPES = {'image/png': '.png', 'image/gif': '.gif', 'image/webp': '.webp', 'image/jpg': '.jpg',
               'image/jpeg': '.jpg'}   # initializers/constants.ts:997-1006, 1056
TLD = re.compile(r'\.[a-z¡-￿]{2,}$', re.IGNORECASE)   # validator.js isFQDN, require_tld
MAX_COMMENTS = 100   # initializers/constants.ts:1089 (ACTIVITY_PUB.MAX_RECURSION_COMMENTS)
MAX_COMMENT_TEXT = 100_000   # initializers/constants.ts:1101 (ACTIVITY_PUB.MAX_COMMENT_TEXT_LENGTH)
MAX_ICON_DIMENSION = 10_000   # initializers/constants.ts:1094
MAX_ACTOR_IMAGES = 10   # initializers/constants.ts:1096
MAX_OWNER_CANDIDATES = 5   # initializers/constants.ts:1098
MAX_FLAG_OBJECTS = 20   # initializers/constants.ts:1099
MAX_COUNT = 2147483647   # lib/activitypub/crawl.ts:82 (an INTEGER column)


@dataclass
class PeerTube:
    """The receiving server. `kinds(url)` names what a URL is ('Person', 'Group', 'Video', 'Comment', ...) or None;
    `authors(url)` the account a comment it holds is by; `fetch(url)` what a fetch of url gets (None: nothing)."""
    host: str
    kinds: Callable[[str], str | None] = lambda url: None
    authors: Callable[[str], str | None] | None = None
    fetch: Callable[[str], dict | None] | None = None
    personal: bool = False   # delivered to an account's or channel's own inbox (controllers/activitypub/inbox.ts:30-48)
    follow: str | None = None   # the id of the Follow it sent, that an Accept or Reject answers
    follower: str | None = None   # the account or channel of its own that sent that Follow

    def local(self, url) -> bool:
        return host(url) == self.host


def host(url) -> str | None:
    return (urlsplit(url).hostname or '').lower() or None if isinstance(url, str) else None


def url_valid(url) -> bool:
    """Whether PeerTube takes a URL (V/misc.ts:12-14; helpers/custom-validators/urls.ts:14-37): a string, http or https,
    a host with a top-level domain, at most 2000 characters (constants.ts:623)."""
    if not isinstance(url, str) or not 3 <= len(url) <= 2000:
        return False
    parts = urlsplit(url)
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and bool(TLD.search(parts.hostname))


ACCEPT = 'application/activity+json, application/ld+json'   # initializers/constants.ts:1085 (ACTIVITY_PUB.ACCEPT_HEADER)


def activitypub_content_type(content_type) -> bool:
    """helpers/activity-pub-utils.ts:72-87; lib/activitypub/activity.ts:57-61: a fetch PeerTube 9.0.0 makes of a
    document takes it only as application/activity+json, or application/ld+json with the ActivityStreams profile."""
    if not isinstance(content_type, str) or not content_type:
        return False
    media_type, *params = [part.strip() for part in content_type.split(';')]
    if media_type.lower() == 'application/activity+json':
        return True
    if media_type.lower() != 'application/ld+json':
        return False
    return any(key.strip().lower() == 'profile' and 'https://www.w3.org/ns/activitystreams' in value.strip().strip('"').split()
               for key, _, value in (param.partition('=') for param in params) if _)


def get_id(value):
    """getAPId (lib/activitypub/activity.ts:7-11): a string, or an object's id."""
    return value if isinstance(value, str) else value.get('id') if isinstance(value, dict) else None


def as_array(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def _checked(document, kind: str, path: str) -> list[str]:
    refusals, losses = check(document, kind, contract('peertube'), path)
    return refusals + losses


def base(activity: dict, path: str) -> list[str]:
    """V/misc.ts:16-35 (isBaseActivityValid): every URL it checks, as isActivityPubUrlValid reads it."""
    problems = []
    if not url_valid(activity.get('id')):
        problems.append(f'{path}.id: {activity.get("id")!r} is not a URL PeerTube takes (V/misc.ts:18)')
    if not url_valid(get_id(activity.get('actor'))):
        problems.append(f'{path}.actor: not a URL PeerTube takes (V/misc.ts:19, 30-35)')
    for key in ('to', 'cc'):
        if key in activity and not (isinstance(activity[key], (str, list)) and
                                    all(url_valid(item) for item in as_array(activity[key]))):
            problems.append(f'{path}.{key}: {activity[key]!r}: absent, a URL or a list of URLs only (V/misc.ts:24-28)')
    return problems


def _date(value) -> bool:
    try:
        datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return False
    return isinstance(value, str)


def comment(note: dict, path: str) -> list[str]:
    """V/video-comments.ts:9-30 beyond the shapes: the URLs, the date, and a public or unlisted audience."""
    problems = []
    for key in ('id', 'inReplyTo'):
        if note.get(key) is not None and not url_valid(note[key]):
            problems.append(f'{path}.{key}: not a URL PeerTube takes (V/video-comments.ts:23, 25)')
    if note.get('published') is not None and not _date(note['published']):
        problems.append(f'{path}.published: not an ISO 8601 date (V/video-comments.ts:26)')
    if note.get('content') == '':
        problems.append(f'{path}.content: empty (V/video-comments.ts:40-42)')
    if isinstance(note.get('content'), str) and len(note['content']) > MAX_COMMENT_TEXT:
        problems.append(f'{path}.content: {len(note["content"])} characters: cut to {MAX_COMMENT_TEXT} '
                        f'(V/video-comments.ts:47-49)')
    if not any(item in PUBLIC for key in ('to', 'cc') for item in as_array(note.get(key))):
        problems.append(f'{path}: neither public nor unlisted (V/video-comments.ts:29)')
    return problems


def thread(url: str, server: PeerTube, path: str, depth: int = 0) -> list[str]:
    """VC:61-101, 244-304: PeerTube fetches a comment it does not hold and walks its inReplyTo to a video or to a
    comment it holds; a step that is neither a video nor a public comment, by an account of its own host, fails."""
    kind = server.kinds(url)
    if kind in ('Video', 'Comment'):
        return []
    if depth > MAX_COMMENTS:
        return [f'{path}: a thread deeper than {MAX_COMMENTS} (VC:247-250)']
    document = server.fetch(url) if server.fetch else None
    if isinstance(document, dict) and document.get('type') == 'Video':
        return []
    if not isinstance(document, dict) or document.get('type') != 'Note':
        return [f'{path}: {url} is neither a video nor a comment PeerTube can fetch (VC:81-101, 257-261)']
    problems = _checked(document, 'FetchedComment', path) + comment(document, path)
    author = document.get('attributedTo')
    if isinstance(author, str) and host(author) != host(url):
        problems.append(f'{path}.attributedTo: {author} is not of the host of {url} (VC:266-269)')
    if host(document.get('id')) != host(url):
        problems.append(f'{path}.id: not of the host it was fetched from (VC:271-274)')
    if isinstance(author, str) and server.kinds(author) not in (None,) + ACCOUNT_TYPES:
        problems.append(f'{path}.attributedTo: {author} is a {server.kinds(author)}, not an account (VC:276-284)')
    if problems:
        return problems
    return thread(document['inReplyTo'], server, f'{path}.inReplyTo', depth + 1)


def peertube_inbox(activity: dict, server: PeerTube, signer: str | None = None, path: str = '$') -> list[str]:
    """What stops PeerTube 9.0.0 acting on `activity` delivered to its inbox, signed by `signer`'s key (the actor's,
    when not given); [] when nothing does."""
    signer = signer or get_id(activity.get('actor'))
    kind = activity.get('type')
    if kind not in CHECKED:
        return [f'{path}: PeerTube has no case for a {kind} (V/activity.ts:62-67)']
    problems = base(activity, path)
    if get_id(activity.get('actor')) != signer:
        problems.append(f'{path}.actor: {get_id(activity.get("actor"))} did not sign it ({signer} did; '
                        f'P/process.ts:83-90)')
    target = activity.get('object')
    if kind == 'Undo':
        if isinstance(target, str):
            return problems + _undone_by_url(target, signer, server, path)
        undone = target.get('type') if isinstance(target, dict) else None
        if undone not in UNDONE:
            return problems + [f'{path}: PeerTube takes no Undo of {undone or "that"} (V/activity.ts:175-186)']
        problems += _checked(activity, 'Undo', path) + base(target, f'{path}.object')
        inner = get_id(target.get('object'))
        if undone in ('Like', 'Dislike') and not (server.local(inner) and server.kinds(inner) == 'Video'):
            problems.append(f'{path}.object.object: {inner} is no video here (P/process-undo.ts:85-86, 106-107)')
        elif undone in ('Like', 'Dislike') and host(target.get('id')) != host(signer):
            problems.append(f'{path}.object.id: the {undone} is not of the actor\'s host: it throws '
                            f'(P/process-undo.ts:92, 113; lib/activitypub/video-rates.ts:38-40)')
        if undone == 'Create':
            problems.append(f'{path}: PeerTube undoes only a cache file\'s Create (P/process-undo.ts:42-52)')
        return problems
    problems += _checked(activity, kind, path)
    reference = get_id(target) if not isinstance(target, list) else None
    signed_by = server.kinds(signer)
    if kind in ('Like', 'Dislike', 'Flag', 'Follow') or (kind == 'Create' and isinstance(target, dict) and
                                                          target.get('type') == 'Note'):
        if signed_by not in (None,) + ACCOUNT_TYPES:
            problems.append(f'{path}.actor: {signer} is a {signed_by}: PeerTube takes a {kind} only from an account '
                            f'(P/process-like.ts:32-33, process-dislike.ts:31-33, process-flag.ts:35-36, '
                            f'process-create.ts:181-182, process-follow.ts:124)')
    if kind in ('Like', 'Dislike', 'Follow') and host(activity.get('id')) != host(signer):
        problems.append(f'{path}.id: not of the actor\'s host: a {kind} PeerTube refuses (P/process-follow.ts:28-32; '
                        f'lib/activitypub/video-rates.ts:38-40)')
    if kind == 'Create' and isinstance(target, str) and url_valid(target):
        problems += _created_by_url(activity, target, signer, server, path)
    elif kind == 'Create' and isinstance(target, dict) and target.get('type') == 'Note':
        problems += comment(target, f'{path}.object')
        if not problems:
            problems += thread(target['id'], server, f'{path}.object')
    elif kind == 'Update' and isinstance(target, dict) and target.get('type') in ACTOR_TYPES:
        if target.get('id') != signer:
            problems.append(f'{path}.object.id: an actor updates only itself (P/process-update.ts:44-50)')
        problems += _actor(target, f'{path}.object', server)
    elif kind == 'Delete':
        problems += _deleted(activity, reference, signer, server, f'{path}.object')
    elif kind == 'Follow' and not (server.local(reference) and server.kinds(reference) in ACTOR_TYPES):
        problems.append(f'{path}.object: {reference} is no account or channel here (P/process-follow.ts:49-52)')
    elif kind in ('Accept', 'Reject'):
        if not server.personal:
            problems.append(f'{path}: PeerTube takes an {kind} only at the follower\'s own inbox, not the shared one '
                            f'(P/process-{kind.lower()}.ts:{"18-19" if kind == "Accept" else "15-16"})')
        problems += _answers_the_follow(target, signer, server, path)
    elif kind in ('Like', 'Dislike') and not (server.local(reference) and server.kinds(reference) == 'Video'):
        problems.append(f'{path}.object: {reference} is no video here: a {kind} of anything else is ignored '
                        f'(P/process-{kind.lower()}.ts:36-37)')
    elif kind == 'Announce':
        if signed_by not in (None, 'Application', 'Group'):
            problems.append(f'{path}.actor: PeerTube takes no Announce from a {signed_by} (P/process-announce.ts:22)')
        if host(activity.get('id')) != host(signer):
            problems.append(f'{path}.id: not of the announcer\'s host (P/process-announce.ts:38-42)')
        if server.kinds(reference) != 'Video':
            problems.append(f'{path}.object: {reference} is no video: PeerTube shares only videos '
                            f'(P/process-announce.ts:44-45)')
    elif kind == 'Flag':
        problems += _flagged(activity, server, path)
    return problems


def _undone_by_url(url: str, signer: str, server: PeerTube, path: str) -> list[str]:
    """P/process-undo.ts:34-36, 140-191: an Undo naming an activity by its URL, of the actor's host, looked up as a
    rate, a share, then a follow PeerTube holds."""
    if not url_valid(url):
        return [f'{path}.object: not a URL PeerTube takes (V/activity.ts:179)']
    if host(url) != host(signer):
        return [f'{path}.object: {url} is not of the actor\'s host: ignored (P/process-undo.ts:143-147)']
    if server.kinds(url) not in ('Like', 'Dislike', 'Announce', 'Follow'):
        return [f'{path}.object: {url}: PeerTube holds no such rate, share or follow (P/process-undo.ts:149-162)']
    return []


def _created_by_url(activity: dict, url: str, signer: str, server: PeerTube, path: str) -> list[str]:
    """P/process-create.ts:44-62: a Create naming its object by URL: PeerTube fetches it, checks it as an embedded
    one, and takes it only with an id of the URL's host."""
    if server.kinds(url) == 'Video':
        return []   # a known video: P/process-create.ts:45-48
    document = server.fetch(url) if server.fetch else None
    if not isinstance(document, dict):
        return [f'{path}.object: {url} gets nothing PeerTube reads (P/process-create.ts:51; lib/activitypub/'
                f'activity.ts:59-61)']
    if host(document.get('id')) != host(url):
        return [f'{path}.object: {url} answers an id of another host: skipped (P/process-create.ts:60-63)']
    return peertube_inbox(dict(activity, object=document), server, signer, path)


def _answers_the_follow(target, signer: str, server: PeerTube, path: str) -> list[str]:
    """lib/activitypub/follow.ts:55-79: an Accept or Reject answers the Follow PeerTube sent: its id, or an embedded
    Follow (a type, if any, that is Follow) by its id, or by its actor and object, the follower and the signer."""
    if isinstance(target, str):
        answered = target == server.follow
    elif isinstance(target, dict):
        kinds = as_array(target.get('type'))
        answered = (not kinds or 'Follow' in kinds) and (
            (server.follow is not None and get_id(target) == server.follow) or
            (target.get('actor') is not None and target.get('object') is not None and
             get_id(target['actor']) == server.follower and get_id(target['object']) == signer))
    else:
        answered = False
    return [] if answered else [f'{path}.object: does not answer the Follow PeerTube sent: ignored '
                                f'(lib/activitypub/follow.ts:55-79; P/process-accept.ts:38-41)']


def _flagged(activity: dict, server: PeerTube, path: str) -> list[str]:
    """V/activity.ts:76-87; P/process-flag.ts:34-133: one object or a non-empty list, each a URL or an object with
    one; of the first 20, each a video, a comment, an account or a channel (its account) PeerTube holds is reported,
    any other passed over."""
    named = [get_id(item) for item in as_array(activity.get('object'))]
    if not named or not all(url_valid(url) for url in named):
        return [f'{path}.object: not one or more URLs PeerTube takes (V/activity.ts:82-87; V/misc.ts:30-35)']
    reported = list(dict.fromkeys(named))[:MAX_FLAG_OBJECTS]
    unknown = [url for url in reported if server.kinds(url) not in ('Video', 'Comment', 'Group') + ACCOUNT_TYPES]
    if len(unknown) == len(reported):
        return [f'{path}.object: {unknown} is no video, comment, account or channel here (P/process-flag.ts:66-79)']
    return []


def _deleted(activity: dict, reference, signer: str, server: PeerTube, path: str) -> list[str]:
    """P/process-delete.ts:223-358: an actor deletes itself (`actor` the string itself); a comment goes at its
    author's word or its video's owner's; a video at its owner's."""
    if activity.get('actor') == reference:
        return []
    kind = server.kinds(reference)
    if kind is None:
        return [f'{path}: {reference}: PeerTube holds no such comment or video (P/process-delete.ts:246-250, 271)']
    if server.authors and server.authors(reference) != signer:
        return [f'{path}: {reference} is not {signer}\'s (P/process-delete.ts:337-339)']
    return []


def _actor(document: dict, path: str, server: PeerTube | None, url: str | None = None) -> list[str]:
    """V/actor.ts:74-93, and what creating the actor needs (lib/activitypub/actors/)."""
    problems = []
    for key in ('id', 'inbox'):
        if not url_valid(document.get(key)):
            problems.append(f'{path}.{key}: not a URL PeerTube takes (V/actor.ts:80-81)')
    for key in ('outbox', 'following', 'followers'):
        if document.get(key) and not url_valid(document[key]):
            problems.append(f'{path}.{key}: not a URL PeerTube takes (V/actor.ts:86-88)')
    shared = (document.get('endpoints') or {}).get('sharedInbox') if isinstance(document.get('endpoints'), dict) else None
    if shared and not url_valid(shared):
        problems.append(f'{path}.endpoints.sharedInbox: not a URL PeerTube takes (V/actor.ts:16-23)')
    name = document.get('preferredUsername')
    if isinstance(name, str) and not USERNAME.match(name):
        problems.append(f'{path}.preferredUsername: not a PeerTube actor name (V/actor.ts:46-51)')
    key = document.get('publicKey') if isinstance(document.get('publicKey'), dict) else {}
    pem = key.get('publicKeyPem')
    if isinstance(pem, str) and not (pem.startswith('-----BEGIN PUBLIC KEY-----') and
                                     '-----END PUBLIC KEY-----' in pem and 10 <= len(pem) <= 5000):
        problems.append(f'{path}.publicKey.publicKeyPem: not a PEM public key PeerTube takes (V/actor.ts:38-44)')
    if key and key.get('owner') != document.get('id'):
        problems.append(f'{path}.publicKey.owner: not the actor\'s id (V/actor.ts:84)')
    if url is not None and host(document.get('id')) != host(url):
        problems.append(f'{path}.id: not of the host it was fetched from (actors/shared/url-to-object.ts:32-35)')
    actor_host = host(document.get('id'))
    for key in ('outbox', 'following', 'followers'):
        if isinstance(document.get(key), str) and host(document[key]) != actor_host:
            problems.append(f'{path}.{key}: not of the actor\'s host: PeerTube refuses the actor (V/actor.ts:89, '
                            f'95-113)')
    for key, value in (('inbox', document.get('inbox')), ('endpoints.sharedInbox', shared), ('id', document.get('id'))):
        if server is not None and isinstance(value, str) and server.local(value):
            problems.append(f'{path}.{key}: of PeerTube\'s own host: it refuses the actor (V/actor.ts:89, 95-113)')
    if document.get('type') == 'Group':
        problems += _channel(document, path, server)
    for which in ('icon', 'image'):
        problems += _images(document.get(which), f'{path}.{which}')
    return problems


def _images(images, path: str) -> list[str]:
    """V/actor.ts:141-142, 167-195; actors/shared/object-to-model-attributes.ts:39-53: the first 10, each an Image
    with a URL, of a type or extension PeerTube keeps, any width and height an integer from 0 to 10000, one per
    width; the rest are dropped."""
    problems, widths = [], set()
    listed = as_array(images)
    for index, image in enumerate(listed):
        if index >= MAX_ACTOR_IMAGES:
            problems.append(f'{path}[{index}]: past the first {MAX_ACTOR_IMAGES}: dropped (V/actor.ts:180)')
            continue
        width = image.get('width') if isinstance(image, dict) else None
        if not _image(image):
            problems.append(f'{path}[{index}]: an image PeerTube cannot take: dropped '
                            f'(V/actor.ts:181-187; actors/shared/object-to-model-attributes.ts:41-53)')
        elif str(width or 'none') in widths:
            problems.append(f'{path}[{index}]: a second image {width or "without a"} width: dropped '
                            f'(V/actor.ts:189-191)')
        else:
            widths.add(str(width or 'none'))
    return problems


def _image(image) -> bool:
    """object-to-model-attributes.ts:41-53, V/actor.ts:176-187: an Image with a URL string, of a type, or an
    extension, PeerTube keeps, and a width and height, if any, integers from 0 to 10000."""
    if not isinstance(image, dict) or image.get('type') != 'Image' or not url_valid(image.get('url')):
        return False
    for key in ('width', 'height'):
        value = image.get(key)
        if value is not None and not (str(value).isdigit() and int(value) <= MAX_ICON_DIMENSION):
            return False
    if image.get('mediaType'):
        return image['mediaType'] in IMAGE_TYPES
    return '.' + urlsplit(image['url']).path.rsplit('.', 1)[-1].lower() in set(IMAGE_TYPES.values())


def _channel(group: dict, path: str, server: PeerTube | None) -> list[str]:
    """V/actor.ts:90-92, V/misc.ts:43-50, actors/get.ts:136, 197-200, 214-297: a Group is a channel, and a channel
    is an account's: of the first five of its attributedTo of the Group's own host, each fetched from its URL (an
    embedded one is not trusted), one must be a Person of that host."""
    named = [entry for entry in as_array(group.get('attributedTo'))
             if url_valid(entry) or (isinstance(entry, dict) and entry.get('type') in ('Group', 'Person') and
                                     url_valid(entry.get('id')))]
    if not named:
        return [f'{path}.attributedTo: names no account: PeerTube refuses the Group (V/actor.ts:90-92)']
    problems = []
    name = group.get('name')
    if isinstance(name, str) and not 1 <= len(name) <= 120:
        problems.append(f'{path}.name: {len(name)} characters: a channel\'s is 1 to 120 '
                        f'(models/video/video-channel.ts:172)')
    if server is None or server.fetch is None:
        return problems
    candidates = list(dict.fromkeys(get_id(entry) for entry in named if host(get_id(entry)) == host(group.get('id'))))
    for candidate in candidates[:MAX_OWNER_CANDIDATES]:
        owner = server.fetch(candidate)
        if isinstance(owner, dict) and owner.get('type') == 'Person' and host(owner.get('id')) == host(group.get('id')):
            return problems
    return problems + [f'{path}.attributedTo: no Person of the Group\'s host among {[get_id(e) for e in named]}: '
                       f'"Cannot find account attributed to video channel" (actors/get.ts:197-200, 231-246, 265-276)']


def peertube_reads(document: dict, kind: str, server: PeerTube | None = None, url: str | None = None) -> list[str]:
    """What stops PeerTube creating an actor (`Actor`), or reading a WebFinger answer or a collection, fetched at url."""
    problems = _checked(document, kind, '$')
    if kind == 'Actor':
        problems += _actor(document, '$', server, url)
    if kind == 'Collection' and isinstance(document.get('totalItems'), int) and document['totalItems'] > MAX_COUNT:
        problems.append(f'$.totalItems: past {MAX_COUNT}: counted 0 (lib/activitypub/crawl.ts:81-85)')
    if kind == 'Webfinger':
        self_link = next((link for link in document.get('links') or [] if isinstance(link, dict) and
                          link.get('rel') == 'self'), None)
        if self_link is None or not url_valid(self_link.get('href')):
            problems.append('$.links: no self link to a URL PeerTube takes (lib/activitypub/actors/webfinger.ts:48-51)')
    return problems
