"""Whether Mastodon 5.0.1 acts on a document we send or serve. The shapes are in
tests/fixtures/ap_contracts/mastodon.json (interop/mastodon_rules.py, read by hand from Mastodon's source); this
module routes a delivery as Mastodon's inbox does and adds the rules that relate fields or need what the receiving
Mastodon holds. Paths are under Mastodon's tree at v5.0.1: A is app/lib/activitypub/activity.rb, act/ the handlers
beside it, PActS app/services/activitypub/process_activity_service.rb, JLD app/helpers/json_ld_helper.rb, SP
app/lib/activitypub/parser/status_parser.rb, FRSS app/services/activitypub/fetch_remote_status_service.rb, PAS
app/services/activitypub/process_account_service.rb.

`mastodon_inbox(activity, Mastodon(...))` answers what stops Mastodon acting on a delivery and what it would drop from
one it takes, [] when it takes it whole. The `Mastodon` names what the receiving server holds: its host, the accounts
followed there, the statuses it has and whose they are, and how to fetch a URL it dereferences."""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlsplit

from tests.ap_peer_contract import check, contract

AS = 'https://www.w3.org/ns/activitystreams'
PUBLIC = (f'{AS}#Public', 'as:Public', 'Public')   # app/lib/activitypub/tag_manager.rb:14-16
STATUS_TYPES = ('Note', 'Question')   # A:9
CONVERTED_TYPES = ('Image', 'Audio', 'Video', 'Article', 'Page', 'Event')   # A:10
ACTOR_TYPES = ('Application', 'Group', 'Organization', 'Person', 'Service')   # act/update.rb:12
DISPATCHED = ('Create', 'Announce', 'Delete', 'Follow', 'Like', 'Block', 'Update', 'Undo', 'Accept', 'Reject',
              'Flag', 'Add', 'Remove', 'Move', 'QuoteRequest', 'FeatureRequest')   # A:30-66
UNDONE = {'Follow': 'UndoneFollow', 'Like': 'UndoneLike', 'Announce': 'UndoneAnnounce', 'Block': 'UndoneBlock',
          'Accept': 'UndoneAccept'}   # act/undo.rb:5-18
USERNAME = re.compile(r'\A[a-z0-9_]+([.-]+[a-z0-9_]+)*\Z', re.IGNORECASE)   # app/models/account.rb:75, 85
WEBFINGER_TYPES = ('application/activity+json', f'application/ld+json; profile="{AS}"')   # app/lib/webfinger.rb:9


@dataclass
class Mastodon:
    """The receiving server. `kinds(url)` names what a URL is ('Person', 'Group', 'Note', 'Page', ...) or None;
    `followed` the actors that have followers here; `authors(url)` the account a status this server holds is by, or
    None when it holds none; `fetch(url)` the document a fetch of url gets, or None when it gets nothing."""
    host: str
    kinds: Callable[[str], str | None] = lambda url: None
    followed: frozenset = frozenset()
    authors: Callable[[str], str | None] | None = None
    fetch: Callable[[str], dict | None] | None = None
    personal: bool = False     # delivered to an account's own inbox (inboxes_controller.rb:41)
    featured: dict = field(default_factory=dict)   # actor -> its featured collection, as stored

    def local(self, url) -> bool:
        return host(url) == self.host

    def local_account(self, url) -> bool:
        return self.local(url) and self.kinds(url) in ACTOR_TYPES


def host(url) -> str | None:
    return (urlsplit(url).hostname or '').lower() or None if isinstance(url, str) else None


def value_or_id(value):
    """A string or None as it is, an object's id, None for anything else (JLD:67-69)."""
    return value if isinstance(value, str) or value is None else value.get('id') if isinstance(value, dict) else None


def as_array(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def supported_context(document: dict) -> bool:
    """JLD:71-73: the AS context, as a string or in a list."""
    context = document.get('@context')
    return context == AS or (isinstance(context, list) and AS in context)


def _checked(document, kind: str, path: str) -> list[str]:
    refusals, losses = check(document, kind, contract('mastodon'), path)
    return refusals + losses


def visibility(status: dict, activity: dict, followers: str) -> str:
    """SP:101-111; each of `to` and `cc` is the object's, or when it has none the activity's (SP:169-175)."""
    to = [value_or_id(item) for item in as_array(status.get('to') if 'to' in status else activity.get('to'))]
    cc = [value_or_id(item) for item in as_array(status.get('cc') if 'cc' in status else activity.get('cc'))]
    if any(item in PUBLIC for item in to):
        return 'public'
    if any(item in PUBLIC for item in cc):
        return 'unlisted'
    return 'private' if followers in to else 'direct'


def _addressed(status: dict, activity: dict) -> list:
    return [value_or_id(item) for key in ('to', 'cc')
            for item in as_array(status.get(key) if key in status else activity.get(key))]


def _attachments(status: dict, path: str) -> list[str]:
    """A loss: an attachment with neither an href (a link: a preview card, act/create.rb:306-310) nor a url (media,
    media_attachment_parser.rb:17-22) is passed over (act/create.rb:312-316)."""
    return [f'{path}.attachment[{index}]: no href and no url: passed over (act/create.rb:306-316)'
            for index, item in enumerate(as_array(status.get('attachment')))
            if isinstance(item, dict) and not item.get('url') and not item.get('href')]


def created(status: dict, activity: dict, signer: str, server: Mastodon, path: str) -> list[str]:
    """act/create.rb:16-33: what stops Mastodon storing a status it is given in a Create."""
    problems = []
    if status.get('type') not in STATUS_TYPES + CONVERTED_TYPES:
        return problems   # the contract names it
    if host(status.get('id')) != host(signer):
        problems.append(f'{path}.id: {status.get("id")} is not of the signer\'s host (act/create.rb:18)')
    seen = visibility(status, activity, f'{signer}/followers')
    addressed = server.personal or any(server.local_account(url) for url in _addressed(status, activity))
    parent = value_or_id(status.get('inReplyTo'))
    responds = server.local(parent) or bool(parent and server.authors and server.authors(parent) in server.followed)
    related = {'public': signer in server.followed or responds or addressed,
               'unlisted': signer in server.followed or responds or addressed,
               'private': signer in server.followed or addressed,
               'direct': addressed}[seen]
    if not related:
        problems.append(f'{path}: a {seen} status nobody here follows, answers or is addressed (act/create.rb:464-485)')
    if status['type'] in STATUS_TYPES:
        text = status.get('content') or next(iter((status.get('contentMap') or {}).values()), None)
        if not text and not any(isinstance(item, dict) and item.get('url') for item in as_array(status.get('attachment'))):
            problems.append(f'{path}: no text and no media (app/models/status.rb:121)')
    return problems + _attachments(status, path)


def fetched(document: dict | None, url: str, path: str) -> list[str]:
    """FRSS:14-48, JLD:194-204, 236: a status Mastodon fetches by its id (an Announce's object, a reply's parent):
    the AS context, the id it was fetched by, a status type or a Create or Announce, and an author of the id's host.
    Returns the problems, and for a fetched Create or Announce the activity it then performs, as the author's."""
    if document is None:
        return [f'{path}: {url} gets nothing Mastodon reads: no 200 of an ActivityPub type at that very URL, a redirect included (JLD:194-204, 236)']
    problems = [] if supported_context(document) else [f'{path}: {url} has no AS context (FRSS:22)']
    if document.get('id') != url:
        problems.append(f'{path}: {url} answers with the id {document.get("id")} (JLD:204)')
    kind = document.get('type')
    if kind in STATUS_TYPES + CONVERTED_TYPES:
        author = value_or_id(as_array(document.get('attributedTo'))[0] if document.get('attributedTo') else None)
    elif kind in ('Create', 'Announce'):
        author = value_or_id(document.get('actor'))
    else:
        article = 'an' if str(kind)[:1] in 'AEIOU' else 'a'
        return problems + [f'{path}: {url} is {article} {kind}: Mastodon takes only a status, a Create or an Announce '
                           f'there (FRSS:28-38, 78-84)']
    if author is None or host(author) != host(document.get('id')):
        problems.append(f'{path}: {url} is by {author}, not of its own host (FRSS:38, 61-66)')
    return problems


def mastodon_inbox(activity: dict, server: Mastodon, signer: str | None = None, path: str = '$') -> list[str]:
    """What stops Mastodon 5.0.1 acting on `activity` delivered to its inbox, signed by `signer`'s key (the actor's,
    when not given); [] when nothing does."""
    signer = signer or value_or_id(activity.get('actor'))
    problems = [] if supported_context(activity) else [f'{path}: no AS @context: dropped (PActS:40; JLD:71-73)']
    if activity.get('actor') is not None and value_or_id(activity['actor']) != signer:
        problems.append(f'{path}.actor: {value_or_id(activity["actor"])} did not sign it ({signer} did; PActS:42-77, 87-89)')
    kind = activity.get('type')
    if kind not in DISPATCHED:
        return problems + [f'{path}: Mastodon has no case for a {kind} (A:30-65)']
    target = activity.get('object')
    if kind == 'Undo':
        undone = target.get('type') if isinstance(target, dict) else None
        if isinstance(target, dict) and undone not in UNDONE:
            return problems + [f'{path}: Mastodon routes no Undo of {undone} (act/undo.rb:5-18)']
        problems += _checked(activity, kind, path)
        inner = value_or_id(target.get('object')) if isinstance(target, dict) else None
        if undone in ('Follow', 'Block') and not server.local_account(inner):
            problems.append(f'{path}.object.object: {inner} is no account here (act/undo.rb:89-101, 116-126)')
        if undone == 'Like' and not server.local(inner):
            problems.append(f'{path}.object.object: {inner} is no status here (act/undo.rb:103-114)')
        return problems
    problems += _checked(activity, kind, path)
    reference = value_or_id(target) if not isinstance(target, list) else None
    if kind == 'Create' and isinstance(target, dict):
        problems += created(target, activity, signer, server, f'{path}.object')
    elif kind == 'Update' and isinstance(target, dict):
        problems += _updated(target, signer, server, f'{path}.object')
    elif kind == 'Delete':
        problems += _deleted(reference, signer, server, f'{path}.object')
    elif kind in ('Follow', 'Block') and not server.local_account(reference):
        lines = 'act/follow.rb:7-9' if kind == 'Follow' else 'act/block.rb:5-7'
        problems.append(f'{path}.object: {reference} is no account here ({lines})')
    elif kind in ('Accept', 'Reject'):
        problems += _answered(target, server, f'{path}.object')
    elif kind == 'Like' and not server.local(reference):
        problems.append(f'{path}.object: {reference} is no status of an account here (act/like.rb:5-7)')
    elif kind == 'Announce':
        problems += _announced(activity, signer, server, path)
    elif kind == 'Flag' and not any(server.local_account(value_or_id(item)) for item in as_array(target)):
        problems.append(f'{path}.object: names no account here, so no report is filed: a status counts only beside '
                        f'its author (act/flag.rb:9-27)')
    elif kind in ('Add', 'Remove') and signer in server.featured and \
            value_or_id(activity.get('target')) != server.featured[signer]:
        problems.append(f'{path}.target: not the actor\'s featured collection (act/{kind.lower()}.rb:5-8)')
    return problems


def _updated(target: dict, signer: str, server: Mastodon, path: str) -> list[str]:
    """The rules of an Update (act/update.rb:7-50; process_status_update_service.rb:29-37)."""
    if target.get('type') in ACTOR_TYPES:
        return [] if target.get('id') == signer else [f'{path}.id: an account updates only itself (act/update.rb:24)']
    if target.get('type') not in STATUS_TYPES + CONVERTED_TYPES:
        return []   # the contract names it
    if host(target.get('id')) != host(signer):
        return [f'{path}.id: not of the signer\'s host (act/update.rb:30)']
    if server.authors and server.authors(target['id']) not in (None, signer):
        return [f'{path}: the status is another account\'s (act/update.rb:32-39; act/create.rb:37-40)']
    if server.authors and server.authors(target['id']) is None:
        published = _date(target.get('published'))
        if published and published < datetime.now(timezone.utc) - timedelta(days=1):
            return [f'{path}: an update of a status Mastodon never had, a day old (act/update.rb:36, 52-56)']
    if not target.get('updated'):
        return [f'{path}.updated: missing: an edit with none changes no text '
                f'(process_status_update_service.rb:31-37)']
    return []


def _date(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _deleted(reference, signer: str, server: Mastodon, path: str) -> list[str]:
    """act/delete.rb:4-56: an account deletes itself; a status goes only when it is the signer's own."""
    if reference == signer or server.authors is None:
        return []
    author = server.authors(reference)
    if author is None:
        return [f'{path}: {reference}: Mastodon holds no such status (act/delete.rb:45-49)']
    if author != signer:
        return [f'{path}: {reference} is {author}\'s: Mastodon deletes a status only at its author\'s word '
                f'(act/delete.rb:46)']
    return []


def _answered(target, server: Mastodon, path: str) -> list[str]:
    """act/accept.rb:4-25, act/reject.rb:4-28: Mastodon's own Follow id, or an embedded Follow by an account here."""
    if isinstance(target, str):
        return [] if server.local(target) else [f'{path}: {target} is not Mastodon\'s Follow (A:148-149)']
    actor = value_or_id(target.get('actor')) if isinstance(target, dict) else None
    if isinstance(target, dict) and not server.local_account(actor):
        return [f'{path}.actor: {actor} is no account here (act/accept.rb:19-21)']
    return []


def _announced(activity: dict, signer: str, server: Mastodon, path: str) -> list[str]:
    """act/announce.rb:4-30, A:106-123, 166-174: an Announce counts only from an actor followed here, or of a status
    here; the object is found, taken as the actor's own status, or fetched by its id."""
    target = activity.get('object')
    reference = value_or_id(target)
    if signer not in server.followed and not server.local(reference):
        return [f'{path}: nobody here follows {signer} (act/announce.rb:5, 77-87)']
    if server.local(reference) or (server.authors and server.authors(reference)):
        return []
    if isinstance(target, dict) and target.get('type') in STATUS_TYPES + CONVERTED_TYPES and \
            value_or_id(as_array(target.get('attributedTo'))[0] if target.get('attributedTo') else None) == signer:
        return created(target, activity, signer, server, f'{path}.object')   # A:113-119, a self-boost
    if server.fetch is None:
        return []
    document = server.fetch(reference)
    problems = fetched(document, reference, f'{path}.object')
    if problems:
        return problems
    status = document.get('object') if document.get('type') == 'Create' else document
    if isinstance(status, dict) and visibility(status, document, '') not in ('public', 'unlisted'):
        problems.append(f'{path}.object: the status is not public: not boosted (act/announce.rb:11, 73-75)')
    return problems


def mastodon_reads(document: dict, kind: str, url: str | None = None) -> list[str]:
    """What stops Mastodon storing an actor (`Actor`), or reading a WebFinger answer or a collection, fetched at url."""
    problems = _checked(document, kind, '$')
    if kind == 'Actor':
        if not supported_context(document):
            problems.append('$: no AS @context (fetch_remote_actor_service.rb:27)')
        if url is not None and document.get('id') != url:
            problems.append(f'$.id: {document.get("id")} is not the URL fetched, {url} (JLD:204)')
        if not document.get('preferredUsername') and not document.get('webfinger'):
            problems.append('$: neither a preferredUsername nor a webfinger: not stored '
                            '(fetch_remote_actor_service.rb:34)')
        keys = [key for key in as_array(document.get('publicKey'))[:10] if isinstance(key, dict)]
        if keys and not any(key.get('owner') == document.get('id') for key in keys):
            problems.append('$.publicKey: no key owned by the actor\'s id: none is stored, so no signature of it '
                            'verifies (PAS:389)')
        if isinstance(document.get('preferredUsername'), str) and not USERNAME.match(document['preferredUsername']):
            problems.append('$.preferredUsername: not a Mastodon username: the account is invalid '
                            '(app/models/account.rb:75, 85, 131)')
        inbox = document.get('inbox')
        inbox = inbox[0] if isinstance(inbox, list) and inbox else value_or_id(inbox)
        if not (isinstance(inbox, str) and inbox.startswith(('http://', 'https://')) and host(inbox)):
            problems.append('$.inbox: not an http(s) URL: nothing can be delivered (PAS:120-130)')
        link = document.get('url')
        if isinstance(link, str) and host(link) != host(document.get('id')):
            problems.append('$.url: of another host than the id: replaced by the id (PAS:248-258, 269-274)')
        for index, item in enumerate(document.get('attachment') or []
                                     if isinstance(document.get('attachment'), list) else []):
            if isinstance(item, dict) and item.get('type') == 'PropertyValue' and not (
                    isinstance(item.get('name'), str) and isinstance(item.get('value'), str)):
                problems.append(f'$.attachment[{index}]: a profile field without a string name and value: dropped '
                                f'(app/models/account/field.rb:67-73)')
    if kind == 'Webfinger':
        links = document.get('links') if isinstance(document.get('links'), list) else []
        if not any(isinstance(link, dict) and link.get('rel') == 'self' and link.get('type') in WEBFINGER_TYPES
                   for link in links):
            problems.append(f'$.links: no self link of type {" or ".join(WEBFINGER_TYPES)} (app/lib/webfinger.rb:'
                            f'34-46)')
    return problems


def key_verifies(key_id: str, actor: dict | None) -> list[str]:
    """Whether Mastodon 5.0 verifies an HTTP signature by `key_id` (signature_verification.rb:102-107;
    fetch_remote_key_service.rb:47-56): it looks the key up by that exact id among the keys it stored of the signing
    actor (`actor`, fetched at the key id without its fragment), which are the embedded publicKeys whose `owner` is
    the actor's id, read by their `id` (PAS:380-411, at most 10). A key id the actor does not publish verifies
    nothing."""
    if not isinstance(actor, dict):
        return [f'{key_id}: no actor document to find the key in (fetch_remote_key_service.rb:47-52)']
    keys = [key for key in as_array(actor.get('publicKey'))[:10] if isinstance(key, dict) and
            key.get('owner') == actor.get('id') and isinstance(key.get('id'), str) and key.get('publicKeyPem')]
    if host(key_id) != host(actor.get('id')):
        return [f'{key_id}: not of the actor\'s host (fetch_remote_key_service.rb:48)']
    if key_id not in {key['id'] for key in keys}:
        return [f'{key_id}: not the id of a key {actor.get("id")} publishes with it as owner '
                f'({[key.get("id") for key in as_array(actor.get("publicKey")) if isinstance(key, dict)]}): '
                f'the signature does not verify (fetch_remote_key_service.rb:53-56; PAS:389-395)']
    return []


def webfinger_loops_back(answer: dict, actor: dict) -> list[str]:
    """PAS:146-178 (check_webfinger!, for an account new to Mastodon or whose handle changed): asked for
    preferredUsername@the id's host, the answer names that account and links to the actor's exact id."""
    subject = str(answer.get('subject', '')).removeprefix('acct:')
    expected = f'{actor.get("preferredUsername")}@{host(actor.get("id"))}'
    href = next((link.get('href') for link in answer.get('links', []) if isinstance(link, dict) and
                 link.get('rel') == 'self' and link.get('type') in WEBFINGER_TYPES), None)
    problems = []
    if subject.lower() != expected.lower():
        problems.append(f'$.subject: {subject}, not {expected}: Mastodon asks again for the subject, which must '
                        f'answer the same (PAS:171-176)')
    if href != actor.get('id'):
        problems.append(f'$.links: the self link {href} does not loop back to {actor.get("id")} '
                        f'(PAS:163)')
    return problems
