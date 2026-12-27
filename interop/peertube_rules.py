"""PeerTube's inbox rules, read by hand from its source, as a contract in the shape interop/rust_models.py writes
(tests/fixtures/ap_contracts/peertube.json), so tests/ap_peer_contract.py checks our documents against PeerTube as it
does against Lemmy, Mbin and Mastodon.

    python3 -m interop.peertube_rules > tests/fixtures/ap_contracts/peertube.json

PeerTube is TypeScript, but its ActivityPub types are not checked at runtime: what it takes is what its validators
under server/core/helpers/custom-validators/activitypub/ accept, and then what each processor under
server/core/lib/activitypub/process/ does. Paths are under PeerTube's `server/core/` at tag v9.0.0 (commit d9af5173d);
V/ is helpers/custom-validators/activitypub/, P/ lib/activitypub/process/.

What a rule means: the inbox answers 204 to a valid request and drops each activity its validator refuses
(controllers/activitypub/inbox.ts:86, 101), so a refusal is silent; `required` is what the validator or the processor
needs. A URL is what `isActivityPubUrlValid` takes (V/misc.ts:12-14; helpers/custom-validators/urls.ts:14-37): a string, http or https, a host with a top-level domain,
at most 2000 characters; tests/peertube_inbox.py applies that to every URL the validators check, as the shapes here
only say "a string". Rules that relate fields or need what PeerTube holds (the signer, its videos, its comments) are
in tests/peertube_inbox.py, each with its line."""
import json
import sys

VERSION = 'peertube 9.0.0'


def field(key: str, kind: str, required: bool = False, with_: str | None = None, source: str = '') -> dict:
    """One field rule: its JSON name and shape, whether the peer needs it, the helper that changes the shapes accepted,
    and the source line it was read from."""
    return {'key': key, 'aliases': [], 'type': kind, 'required': required, 'with': with_, 'flatten': False,
            'source': source}


def struct(source: str, *fields: dict) -> dict:
    """An object with these fields. Unknown fields are allowed: the peer ignores them."""
    return {'source': f'{VERSION} {source}', 'kind': 'struct', 'fields': list(fields), 'deny_unknown': False}


def values(source: str, *accepted: str) -> dict:
    """A string that must be one of these exact values."""
    return {'source': f'{VERSION} {source}', 'kind': 'enum', 'untagged': False,
            'variants': [{'name': value, 'value': value} for value in accepted]}


def union(source: str, *kinds: str) -> dict:
    """One of several types, tried in order."""
    return {'source': f'{VERSION} {source}', 'kind': 'enum', 'untagged': True,
            'variants': [{'name': kind, 'type': kind} for kind in kinds]}


# isBaseActivityValid (V/misc.ts:16-22): an exact type, an id, an actor, and `to` and `cc` absent, a URL or a list
# of URLs (V/misc.ts:24-28: null is none of these)
BASE = (field('id', 'Url', True, source='V/misc.ts:18'),
        field('actor', 'ObjectRef', True, source='V/misc.ts:19, 30-35'),
        field('to', 'Option<Vec<Url>>', False, 'one_or_many', 'V/misc.ts:20, 24-28'),
        field('cc', 'Option<Vec<Url>>', False, 'one_or_many', 'V/misc.ts:21, 24-28'))


def activity(kind: str, source: str, *fields: dict) -> dict:
    """An activity the inbox takes: its exact type, the rules isBaseActivityValid puts on every activity, and its own
    fields."""
    return struct(source, field('type', kind, True, source='V/activity.ts:42-74; V/misc.ts:17'), *BASE, *fields)


OBJECT = field('object', 'ObjectRef', True, source='V/misc.ts:30-35 (isObjectValid)')

TYPES = {
    'Create': activity('CreateType', 'V/activity.ts:69-70, 123-135; P/process-create.ts:44-105',
                       field('object', 'CreatedObject', True, source='V/activity.ts:69-70, 125-134')),
    # of what a Create may hold (V/activity.ts:126-133), a comment and a video are what we could send: a Page, an
    # Article or a Question matches no validator. A URL is fetched, and what it answers checked as if embedded, its
    # id of the URL's host (P/process-create.ts:44-62; tests/peertube_inbox.py)
    'CreatedObject': union('V/activity.ts:69-70, 126-133', 'Comment', 'Video', 'Url'),
    'Comment': struct(
        'V/video-comments.ts:9-30',
        field('type', 'NoteType', True, source='V/video-comments.ts:12, 57-62'),
        field('id', 'Url', True, source='V/video-comments.ts:23'),
        field('content', 'String', True, source='V/video-comments.ts:24, 40-42 (not empty), 47-49 (cut to 100000 characters)'),
        field('inReplyTo', 'Url', True, source='V/video-comments.ts:25 (one URL)'),
        field('published', 'String', True, source='V/video-comments.ts:26 (ISO 8601)'),
        field('url', 'Option<Value>', False, source='V/video-comments.ts:27, 44-55 (none: the id)'),
        field('replyApproval', 'Option<Url>', False, source='V/video-comments.ts:28'),
        field('to', 'Option<Vec<String>>', False, 'one_or_many', 'V/video-comments.ts:29; helpers/activity-pub-utils.ts:66-70'),
        field('cc', 'Option<Vec<String>>', False, 'one_or_many', 'V/video-comments.ts:29')),
    # a comment PeerTube fetches as it walks a thread to its video (lib/activitypub/video-comments.ts:244-304): the
    # same, with one author (getAPId of a list is nothing, :262)
    'FetchedComment': struct(
        'lib/activitypub/video-comments.ts:244-304',
        field('type', 'NoteType', True, source='V/video-comments.ts:57-62'),
        field('id', 'Url', True, source='V/video-comments.ts:23; lib/activitypub/video-comments.ts:271-274'),
        field('content', 'String', True, source='V/video-comments.ts:24'),
        field('inReplyTo', 'Url', True, source='V/video-comments.ts:25; lib/activitypub/video-comments.ts:299-303'),
        field('published', 'String', True, source='V/video-comments.ts:26'),
        field('attributedTo', 'Url', True, source='lib/activitypub/video-comments.ts:263-269, 277'),
        field('url', 'Option<Value>', False, source='V/video-comments.ts:27, 44-55'),
        field('to', 'Option<Vec<String>>', False, 'one_or_many', 'V/video-comments.ts:29'),
        field('cc', 'Option<Vec<String>>', False, 'one_or_many', 'V/video-comments.ts:29')),
    # what PeerTube's own videos carry; ours are proven live (interop/test_video_channel.py), so only the type is read
    'Video': struct('V/videos.ts (sanitizeAndCheckVideoTorrentObject)', field('type', 'VideoType', True),
                    field('id', 'Url', True)),
    'Update': activity('UpdateType', 'V/activity.ts:137-147; P/process-update.ts',
                       field('object', 'UpdatedObject', True, source='V/activity.ts:139-146')),
    # an actor, a video, a playlist, a cache file or player settings: no comment, so an edited comment is not taken
    'UpdatedObject': union('V/activity.ts:139-146', 'Actor', 'Video'),
    'Delete': activity('DeleteType', 'V/activity.ts:149-153; P/process-delete.ts', OBJECT),
    'Follow': activity('FollowType', 'V/activity.ts:155-158; P/process-follow.ts', OBJECT),
    # the object must answer the Follow PeerTube sent, or the Accept is ignored (lib/activitypub/follow.ts:55-79;
    # tests/peertube_inbox.py)
    'Accept': activity('AcceptType', 'V/activity.ts:160-163; P/process-accept.ts:17-58',
                       field('object', 'FollowAnswered', True, source='V/activity.ts:170-173')),
    'Reject': activity('RejectType', 'V/activity.ts:165-168; P/process-reject.ts:14-42',
                       field('object', 'FollowAnswered', True, source='V/activity.ts:170-173')),
    'FollowAnswered': union('V/activity.ts:170-173 (a URL, or one object)', 'Url', 'IdentifiedOrEmbedded'),
    'IdentifiedOrEmbedded': struct('lib/activitypub/follow.ts:66-79 (its id, or its actor and object, are read)'),
    'Undo': activity('UndoType', 'V/activity.ts:175-186; P/process-undo.ts:30-71',
                     field('object', 'Undone', True, source='V/activity.ts:177-185')),
    # a whole activity of its own (V/activity.ts:180-184), routed by its type (P/process-undo.ts:38-66), or the URL
    # of one of the actor's host, looked up as a rate, a share, then a follow (V/activity.ts:179;
    # P/process-undo.ts:34-36, 140-191; tests/peertube_inbox.py)
    'Undone': union('V/activity.ts:179-184', 'Url', 'UndoneFollow', 'UndoneLike', 'UndoneDislike', 'UndoneAnnounce',
                    'UndoneCreate'),
    'UndoneFollow': activity('FollowType', 'V/activity.ts:155-158; P/process-undo.ts:59-62, 260-280',
                             field('object', 'ObjectRef', True, source='P/process-undo.ts:59-60 (getAPId)')),
    'UndoneLike': activity('LikeType', 'V/activity.ts:89-92', OBJECT),
    'UndoneDislike': activity('DislikeType', 'V/activity.ts:94-97', OBJECT),
    'UndoneAnnounce': activity('AnnounceType', 'V/activity.ts:99-102', OBJECT),
    'UndoneCreate': activity('CreateType', 'V/activity.ts:123-135', field('object', 'Value', True)),
    'Like': activity('LikeType', 'V/activity.ts:89-92; P/process-like.ts:29-62', OBJECT),
    'Dislike': activity('DislikeType', 'V/activity.ts:94-97; P/process-dislike.ts', OBJECT),
    'Announce': activity('AnnounceType', 'V/activity.ts:99-102; P/process-announce.ts:16-45', OBJECT),
    # the reason is the first of content and summary that is 2 to 3000 characters once trimmed and cut, else a
    # default (P/process-flag.ts:143-149; initializers/constants.ts:864)
    'Flag': activity('FlagType', 'V/activity.ts:76-87; P/process-flag.ts:34-133',
                     field('content', 'Option<String>', False, source='P/process-flag.ts:143-149'),
                     field('summary', 'Option<String>', False, source='P/process-flag.ts:143-149'),
                     field('object', 'Vec<ObjectRef>', True, 'one_or_many',
                           'V/activity.ts:82-87 (one, or a non-empty list; the first 20 are reported, '
                           'P/process-flag.ts:41-44, 59)')),
    'ObjectRef': union('V/misc.ts:30-35', 'Url', 'IdentifiedObject'),
    'IdentifiedObject': struct('V/misc.ts:33', field('id', 'Url', True)),

    # an actor, as PeerTube fetches it (V/actor.ts:74-93; lib/activitypub/actors/shared/url-to-object.ts:19)
    'Actor': struct(
        'V/actor.ts:74-93',
        field('type', 'ActorType', True, source='V/actor.ts:33-36, 75'),
        field('id', 'Url', True, source='V/actor.ts:80'),
        field('inbox', 'Url', True, source='V/actor.ts:81'),
        field('preferredUsername', 'String', True, source='V/actor.ts:46-51, 82'),
        field('publicKey', 'PublicKey', True, source='V/actor.ts:25-31, 83-84'),
        field('endpoints', 'Option<Endpoints>', False, source='V/actor.ts:16-23, 85'),
        field('outbox', 'Option<Url>', False, source='V/actor.ts:86'),
        field('following', 'Option<Url>', False, source='V/actor.ts:87'),
        field('followers', 'Option<Url>', False, source='V/actor.ts:88'),
        field('attributedTo', 'Option<Value>', False, source='V/actor.ts:90-92; V/misc.ts:43-50'),
        field('name', 'Option<String>', False, source='lib/activitypub/actors/shared/object-to-model-attributes.ts:67'),
        field('summary', 'Option<String>', False, source='V/actor.ts:149-160'),
        field('icon', 'Option<Value>', False, source='V/actor.ts:141, 167-195; object-to-model-attributes.ts:32-64'),
        field('image', 'Option<Value>', False, source='V/actor.ts:142, 167-195; object-to-model-attributes.ts:32-64'),
        field('url', 'Option<Value>', False, source='V/actor.ts:197-205')),
    'Endpoints': struct('V/actor.ts:16-23', field('sharedInbox', 'Option<Url>', False)),
    'PublicKey': struct('V/actor.ts:25-31', field('id', 'Url', True), field('owner', 'Url', True),
                        field('publicKeyPem', 'String', True, source='V/actor.ts:38-44')),
    'Webfinger': struct('lib/activitypub/actors/webfinger.ts:33-54',
                        field('links', 'Vec<WebfingerLink>', True, source='lib/activitypub/actors/webfinger.ts:46')),
    'WebfingerLink': struct('lib/activitypub/actors/webfinger.ts:48-51', field('rel', 'Option<String>', False),
                            field('href', 'Option<String>', False)),
    # followers and following: totalItems is the count; one missing or not an integer from 0 to 2147483647 is
    # counted 0 (lib/activitypub/crawl.ts:70-88), and the actor is still created
    # (lib/activitypub/actors/shared/url-to-object.ts:68-79; models/actor/actor.ts:205-213)
    'Collection': struct('lib/activitypub/actors/shared/url-to-object.ts:68-79; lib/activitypub/crawl.ts:70-88',
                         field('totalItems', 'Option<u32>', False, 'skip_error',
                               'lib/activitypub/crawl.ts:75-85 (at most 2147483647: tests/peertube_inbox.py)')),
}
for name, accepted in {'CreateType': ['Create'], 'UpdateType': ['Update'], 'DeleteType': ['Delete'],
                       'FollowType': ['Follow'], 'AcceptType': ['Accept'], 'RejectType': ['Reject'],
                       'UndoType': ['Undo'], 'LikeType': ['Like'], 'DislikeType': ['Dislike'],
                       'AnnounceType': ['Announce'], 'FlagType': ['Flag'], 'NoteType': ['Note'],
                       'VideoType': ['Video'],
                       'ActorType': ['Person', 'Application', 'Group', 'Service', 'Organization']}.items():
    TYPES[name] = values('V/activity.ts:42-60; V/actor.ts:33; V/video-comments.ts:57-62', *accepted)


def contract() -> dict:
    """The whole contract, as tests/fixtures/ap_contracts/ stores it."""
    return {'server': 'peertube', 'sources': ['peertube 9.0.0 (d9af5173d), read by hand: interop/peertube_rules.py'],
            'objects': {}, 'types': TYPES}


if __name__ == '__main__':  # pragma: no cover - a command line
    json.dump(contract(), sys.stdout, indent=1)
    sys.stdout.write('\n')
