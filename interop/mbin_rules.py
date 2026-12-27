"""Mbin's inbox rules, read by hand from its source, as a contract in the shape interop/rust_models.py writes
(tests/fixtures/ap_contracts/mbin.json), so tests/ap_peer_contract.py checks our documents against Mbin as it does
against Lemmy.

    python3 -m interop.mbin_rules > tests/fixtures/ap_contracts/mbin.json

Mbin is PHP: nothing declares the shapes it reads, so the rules below were read from the handlers that apply them and
name the lines. Paths are under Mbin's `src/` at tag v1.11.2 (commit be5e1710); AH is
MessageHandler/ActivityPub/Inbox/ActivityHandler.php, APM Service/ActivityPubManager.php, I/ the other inbox handlers.

What a rule means, in production (Symfony's `php_errors.throw` is off there, so a missing key reads as null with a
warning; every file is `strict_types`):
- `required`: Mbin does not act on the document without the field: a null reaches a typed parameter (TypeError), a
  check throws, or the handler returns early.
- a type is the shape Mbin can use; another shape fails the same way. `String` where Mbin passes the value to a
  `string` parameter; `Url` where it must also be a URL (`filter_var`, `parse_url` hosts); `Vec` with `one_or_many`
  where Mbin wraps a single value (`JsonldUtils::getArrayValue`, `is_string(...) ? [...]`); a plain `Vec` where it
  iterates the value as a list, so a lone object is read as its values and fails.
- `ObjectId<User>`: the reference must lead to a person (`Person`, `Service`, `Organization`, `Application`): the
  handler passes the actor to a `User` parameter, or ignores any other.
Rules that relate fields (an id's origin, the audience, the body) are in tests/mbin_inbox.py, each with its line."""
import json
import sys

VERSION = 'mbin 1.11.2'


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


def newtype(source: str, kind: str) -> dict:
    """Another name for a type."""
    return {'source': f'{VERSION} {source}', 'kind': 'newtype', 'type': kind}


ID = field('id', 'Url', True, source='AH:308-315 (a string with an origin)')
TO = field('to', 'Vec<Value>', False, 'one_or_many', 'Utils/JsonldUtils.php:9-19')
CC = field('cc', 'Vec<Value>', False, 'one_or_many', 'Utils/JsonldUtils.php:9-19')
USER = 'ObjectId<User>'


def activity(kind: str, source: str, *fields: dict, actor: str = USER, actor_source: str = '') -> dict:
    """An activity the inbox takes: its exact type, the id and actor rules every activity shares, and its own fields.
    """
    return struct(source, field('type', kind, True, source='AH:197-248'), ID,
                  field('actor', actor, True, source=actor_source or 'AH:133-157'), *fields)


def undo(kind: str, source: str, inner: str) -> dict:
    """The Undo of an activity whose embedded object is of type `inner`."""
    return activity(kind, source, field('object', inner, True, source='AH:251-279 (routed by object.type)'))


TYPES = {
    # what the shared inbox dispatches (AH:197-248), and the Undo, Accept and Reject routing (AH:251-292)
    'Like': activity('LikeType', 'I/LikeHandler.php:62-72',
                     field('object', 'ObjectRef', True, source='I/LikeHandler.php:63; APM:1142-1195'),
                     actor_source='I/LikeHandler.php:68-71; Service/FavouriteManager.php:33 (toggle(User ...))'),
    'Dislike': activity('DislikeType', 'I/DislikeHandler.php:70-81',
                        field('object', 'ObjectRef', True, source='I/DislikeHandler.php:71'),
                        actor_source='I/DislikeHandler.php:76-79 (only a User votes)'),
    'UndoLike': undo('UndoType', 'I/LikeHandler.php:73-85', 'UndoneLike'),
    'UndoneLike': struct('I/LikeHandler.php:74-75', field('type', 'LikeType', True), ID,
                         field('object', 'ObjectRef', True, source='I/LikeHandler.php:75')),
    'UndoDislike': undo('UndoType', 'I/DislikeHandler.php:88-99', 'UndoneDislike'),
    'UndoneDislike': struct('I/DislikeHandler.php:89-90', field('type', 'DislikeType', True), ID,
                            field('object', 'ObjectRef', True, source='I/DislikeHandler.php:90')),
    'Follow': activity('FollowType', 'I/FollowHandler.php:51-68',
                       field('object', 'String', True, source='I/FollowHandler.php:55 (findActorOrCreate(?string))'),
                       actor_source='I/FollowHandler.php:61, 100 (handleFollow(..., User $actor))'),
    'UndoFollow': undo('UndoType', 'I/FollowHandler.php:73-77, 116-124', 'UndoneFollow'),
    'UndoneFollow': struct('I/FollowHandler.php:76', field('type', 'FollowType', True), ID,
                           field('object', 'String', True, source='I/FollowHandler.php:76 (findActorOrCreate(?string))')),
    'AcceptFollow': activity('AcceptType', 'I/FollowHandler.php:79-86, 126-137',
                             field('object', 'AnsweredFollow', True, source='AH:281-292'),
                             actor_source='I/FollowHandler.php:80 (an Accept from a Group is not read)'),
    'RejectFollow': activity('RejectType', 'I/FollowHandler.php:87-92, 139-148',
                             field('object', 'AnsweredFollow', True, source='AH:281-292'),
                             actor_source='I/FollowHandler.php:88 (handleReject(User $actor, ...))'),
    'AnsweredFollow': struct('I/FollowHandler.php:83, 90', field('type', 'FollowType', True), ID,
                             field('actor', 'String', True, source='I/FollowHandler.php:83, 90')),
    # a person's boost: an Announce of a URL (AH:170-171); Undo of one is routed to AnnounceHandler, which returns
    # without acting (I/AnnounceHandler.php:70-72)
    'Boost': struct('I/AnnounceHandler.php:54-67', field('type', 'AnnounceType', True), ID,
                    field('actor', 'String', True, source='I/AnnounceHandler.php:59-67'),
                    field('object', 'Url', True, source='I/AnnounceHandler.php:55; APM:1142-1177')),
    # a Group's Announce of an activity: AH unwraps it and dispatches the activity it holds by its type (AH:169-193)
    'AnnounceActivity': struct('AH:169-193', field('type', 'AnnounceType', True), ID,
                               field('actor', 'String', True, source='AH:172'),
                               field('object', 'Value', True, source='AH:181')),
    'Create': activity('CreateType', 'I/CreateHandler.php:69-125',
                       field('object', 'CreatedObject', True,
                             source='AH:199; Message/ActivityPub/Inbox/CreateMessage.php:11 (array $payload)'),
                       actor='String'),
    'CreatedObject': union('I/CreateHandler.php:77-104 (any other type: "unknown type; ignoring")',
                           'ChatMessage', 'Note', 'Page'),
    'Note': struct(
        'Service/ActivityPub/Note.php:50-300',
        field('type', 'NoteType', True, source='I/CreateHandler.php:78'), ID,
        field('attributedTo', 'String', True, source='Service/ActivityPub/Note.php:142 (findActorOrCreate(?string))'),
        field('published', 'String', True, source='Service/ActivityPub/ActivityPubContent.php:42 (string $date)'),
        field('inReplyTo', 'Option<ObjectRef>', False, source='I/CreateHandler.php:137-138; Utils/JsonldUtils.php:21-34'),
        TO, CC,
        field('content', 'Option<String>', False, source='Service/ActivityPub/ApObjectExtractor.php:22-42'),
        field('source', 'Option<Value>', False, source='Service/ActivityPub/ApObjectExtractor.php:30 (isset on a string is false)'),
        field('attachment', 'Option<Vec<Attachment>>', False,
              source='APM:511-583, 993-1027 (each item an array: isImageAttachment(array))'),
        field('sensitive', 'Option<Sensitive>', False,
              source='Service/ActivityPub/ActivityPubContent.php:48 (string|bool)'),
        field('language', 'Option<Language>', False, source='Service/ActivityPub/Note.php:161-162'),
        field('contentMap', 'Option<Map<String,Value>>', False, source='Service/ActivityPub/Note.php:163-164'),
        field('tag', 'Option<Vec<Value>>', False,
              source='Service/ActivityPub/MarkdownConverter.php:26 (convert(string, array $apTags))')),
    'Page': struct(
        'Service/ActivityPub/Page.php:50-161',
        field('type', 'PageType', True, source='I/CreateHandler.php:77'), ID,
        field('attributedTo', 'PageAuthor', True, source='Service/ActivityPub/Page.php:62; APM:1246-1270'),
        field('name', 'String', True, source='Service/ActivityPub/Page.php:101; Entity/Entry.php:149 (string $title)'),
        field('published', 'String', True, source='Service/ActivityPub/Page.php:112; ActivityPubContent.php:42'),
        TO, CC,
        field('content', 'Option<String>', False, source='Service/ActivityPub/ApObjectExtractor.php:22-42'),
        field('source', 'Option<Value>', False, source='Service/ActivityPub/ApObjectExtractor.php:30 (isset on a string is false)'),
        field('attachment', 'Option<Vec<Attachment>>', False, source='Service/ActivityPub/Page.php:104, 146-148'),
        field('sensitive', 'Option<Sensitive>', False, source='Service/ActivityPub/Page.php:113-115'),
        field('language', 'Option<Language>', False, source='Service/ActivityPub/Page.php:121-122'),
        field('contentMap', 'Option<Map<String,Value>>', False, source='Service/ActivityPub/Page.php:123-124')),
    'PageAuthor': union('APM:1246-1270 (a string, or a list whose first person is taken)', 'String', 'Vec<Value>'),
    'ChatMessage': struct(
        'Service/MessageManager.php:122-161',
        field('type', 'ChatMessageType', True, source='I/CreateHandler.php:81'),
        field('attributedTo', 'String', True, source='Service/MessageManager.php:129-131'),
        field('to', 'Vec<Value>', True, 'one_or_many', 'Service/MessageManager.php:125-149'),
        field('content', 'String', True, source='APM:1209-1218 (convert(string))')),
    'Attachment': struct('APM:511-583, 585-603, 1103-1115',
                         field('type', 'String', True, source='APM:1106'),
                         field('url', 'Option<String>', False, source='APM:1106'),
                         field('href', 'Option<String>', False, source='APM:585-603'),
                         field('mediaType', 'Option<String>', False, source='APM:1113 (isImageType(string))')),
    'Sensitive': union('Service/ActivityPub/ActivityPubContent.php:48', 'bool', 'String'),
    'Language': struct('Service/ActivityPub/Note.php:162', field('identifier', 'String', True)),
    # an object named by id or embedded (getEntityObject, APM:1142-1195; JsonldUtils::getApId)
    'ObjectRef': union('APM:1142-1167', 'Url', 'IdentifiedObject'),
    'IdentifiedObject': struct('APM:1167 (findByObjectId(string))', field('id', 'Url', True)),
    'Update': activity('UpdateType', 'I/UpdateHandler.php:70-258',
                       field('object', 'UpdatedObject', True, source='I/UpdateHandler.php:86, 94'),
                       actor_source='I/UpdateHandler.php:81 (findRemoteActor: a User); 110, 237, 248 (User $actor)'),
    'UpdatedObject': struct('I/UpdateHandler.php:86-107', field('id', 'Url', True),
                            field('name', 'Option<String>', False,
                                  source='I/UpdateHandler.php:148; Service/EntryManager.php:198'),
                            field('attachment', 'Option<Vec<Attachment>>', False,
                                  source='I/UpdateHandler.php:204-215')),
    'Delete': activity('DeleteType', 'I/DeleteHandler.php:55-119',
                       field('object', 'ObjectRef', True, source='I/DeleteHandler.php:60-61'),
                       actor_source='I/DeleteHandler.php:58, 101-119 (deleteEntry(..., User))'),
    'Add': activity('AddType', 'I/AddHandler.php:58-76',
                    field('target', 'String', True, source='I/AddHandler.php:64-76; Repository/MagazineRepository.php:567-597'),
                    field('object', 'ObjectRef', True, source='I/AddHandler.php:85, 126-133'),
                    actor_source='I/AddHandler.php:63 (findUserActorOrCreateOrThrow)'),
    'Remove': activity('RemoveType', 'I/RemoveHandler.php:56-77',
                       field('target', 'String', True, source='I/RemoveHandler.php:63-77'),
                       field('object', 'ObjectRef', True, source='I/RemoveHandler.php:87, 131-138'),
                       actor_source='I/RemoveHandler.php:61 (findUserActorOrCreateOrThrow)'),
    'Lock': activity('LockType', 'I/LockHandler.php:45-95',
                     field('object', 'ObjectRef', True, source='I/LockHandler.php:64'),
                     actor_source='I/LockHandler.php:51, 73 (userIsModerator(User))'),
    'UndoLock': undo('UndoType', 'I/LockHandler.php:58-64', 'UndoneLock'),
    'UndoneLock': struct('I/LockHandler.php:60-64', field('type', 'LockType', True), ID,
                         field('object', 'ObjectRef', True, source='I/LockHandler.php:64')),
    'Block': activity('BlockType', 'I/BlockHandler.php:59-110',
                      field('object', USER, True, source='I/BlockHandler.php:72, 81-87'),
                      field('target', 'String', True, source='I/BlockHandler.php:72-74, 89-98'),
                      field('summary', 'Option<String>', False, source='I/BlockHandler.php:100 (string $reason)'),
                      field('expires', 'Option<String>', False, source='I/BlockHandler.php:101-104'),
                      actor_source='I/BlockHandler.php:76-79, 113, 127 (User $actor)'),
    'UndoBlock': undo('UndoType', 'I/BlockHandler.php:59-74', 'Block'),
    'Flag': activity('FlagType', 'I/FlagHandler.php:50-80',
                     field('object', 'Vec<Value>', True, 'one_or_many', 'I/FlagHandler.php:56-64'),
                     field('summary', 'Option<Value>', False, source='I/FlagHandler.php:73-76'),
                     actor_source='I/FlagHandler.php:55-60 (a User, or LogicException)'),

    # the actors Mbin fetches (APM:140-266): a person type creates a User, Group a Magazine, anything else nothing
    'Person': struct(
        'APM:348-509 (createUser, updateUser)',
        field('type', 'PersonType', True, source='APM:238; Entity/User.php:89-98'), ID,
        field('preferredUsername', 'String', True, source='APM:327-328'),
        field('inbox', 'Option<Url>', False, source='APM:400, 403 (inbox or endpoints.sharedInbox)'),
        field('endpoints', 'Option<Endpoints>', False, source='APM:400, 403'),
        field('publicKey', 'PublicKey', True, source='APM:471-479; Service/ActivityPub/SignatureValidator.php:117-129'),
        field('followers', 'Option<String>', False, source='APM:412'),
        field('attributedTo', 'Option<String>', False, source='APM:413'),
        field('name', 'Option<String>', False, source='APM:415'),
        field('discoverable', 'Option<bool>', False, source='APM:416'),
        field('indexable', 'Option<bool>', False, source='APM:417'),
        field('manuallyApprovesFollowers', 'Option<bool>', False, source='APM:418'),
        field('url', 'Option<ActorUrl>', False, source='APM:419, 1343-1374'),
        field('published', 'Option<String>', False, source='APM:424-433'),
        field('summary', 'Option<String>', False, source='APM:436-439'),
        field('icon', 'Option<Images>', False, source='APM:442-453'),
        field('image', 'Option<Images>', False, source='APM:456-467')),
    'Application': newtype('Entity/User.php:89-98 (a person type)', 'Person'),
    'Service': newtype('Entity/User.php:89-98 (a person type)', 'Person'),
    'Organization': newtype('Entity/User.php:89-98 (a person type)', 'Person'),
    'User': union('APM:238-241; Entity/User.php:89-98', 'Person', 'Application', 'Service', 'Organization'),
    'Group': struct(
        'APM:614-782 (createMagazine, updateMagazine)',
        field('type', 'GroupType', True, source='APM:245'), ID,
        field('preferredUsername', 'String', True, source='APM:327-328'),
        field('inbox', 'Option<Url>', False, source='APM:666, 714'),
        field('endpoints', 'Option<Endpoints>', False, source='APM:666, 714'),
        field('publicKey', 'PublicKey', True, source='APM:757-765'),
        field('followers', 'Option<String>', False, source='APM:716'),
        field('attributedTo', 'Option<Moderators>', False, source='APM:717, 741-747'),
        field('featured', 'Option<String>', False, source='APM:718, 750-755'),
        field('discoverable', 'Option<bool>', False, source='APM:720'),
        field('url', 'Option<ActorUrl>', False, source='APM:721, 1343-1374'),
        field('sensitive', 'Option<bool>', False, source='APM:725'),
        field('indexable', 'Option<bool>', False, source='APM:727'),
        field('name', 'Option<String>', False, source='APM:697-701'),
        field('summary', 'Option<String>', False, source='APM:667-669, 1198-1207'),
        field('icon', 'Option<Images>', False, source='APM:671-683'),
        field('image', 'Option<Images>', False, source='APM:684-695')),
    'Endpoints': struct('APM:400', field('sharedInbox', 'Option<Url>', False)),
    'PublicKey': struct('APM:471-479', field('publicKeyPem', 'String', True)),
    # a list of links; a lone Link object is read as its values, its `type` taken as the URL (APM:1355-1366)
    'ActorUrl': union('APM:1343-1374', 'String', 'Vec<Value>'),
    # an image object (it has a `type`), or a list of them; a bare URL fails array_key_exists (APM:445, 459)
    'Images': union('APM:442-469', 'Image', 'Vec<Image>'),
    'Image': struct('APM:445, 1103-1115', field('type', 'String', True), field('url', 'Option<String>', False),
                    field('mediaType', 'Option<String>', False)),
    'Moderators': union('APM:717, 741-747 (a collection URL, or the list itself)', 'String', 'Vec<Value>'),
    'Collection': struct('APM:787-808, 859-945 (inline items only: first/next are not followed)',
                         field('items', 'Option<Vec<Value>>', False),
                         field('orderedItems', 'Option<Vec<Value>>', False)),
    'Webfinger': struct('Service/ActivityPub/Webfinger/WebFinger.php:40-95',
                        field('subject', 'String', True, source='WebFinger.php:48, 189'),
                        field('links', 'Vec<WebfingerLink>', True, source='WebFinger.php:150-157')),
    'WebfingerLink': struct('Service/ActivityPub/Webfinger/WebFinger.php:150-157',
                            field('rel', 'String', True), field('type', 'Option<String>', False),
                            field('href', 'Option<String>', False)),
}
for name, accepted in {'LikeType': ['Like'], 'DislikeType': ['Dislike'], 'UndoType': ['Undo'],
                       'FollowType': ['Follow'], 'AcceptType': ['Accept'], 'RejectType': ['Reject'],
                       'AnnounceType': ['Announce'], 'CreateType': ['Create'], 'UpdateType': ['Update'],
                       'DeleteType': ['Delete'], 'AddType': ['Add'], 'RemoveType': ['Remove'], 'LockType': ['Lock'],
                       'BlockType': ['Block'], 'FlagType': ['Flag'], 'NoteType': ['Note', 'Question'],
                       'PageType': ['Page', 'Article', 'Video'], 'ChatMessageType': ['ChatMessage'],
                       'PersonType': ['Person', 'Service', 'Organization', 'Application'],
                       'GroupType': ['Group']}.items():
    TYPES[name] = values('AH:197-248; I/CreateHandler.php:77-78; Entity/User.php:89-98', *accepted)


def contract() -> dict:
    """The whole contract, as tests/fixtures/ap_contracts/ stores it."""
    return {'server': 'mbin', 'sources': ['mbin 1.11.2 (be5e1710), read by hand: interop/mbin_rules.py'],
            'objects': {'User': 'User', 'Magazine': 'Group'}, 'types': TYPES}


if __name__ == '__main__':  # pragma: no cover - a command line
    json.dump(contract(), sys.stdout, indent=1)
    sys.stdout.write('\n')
