"""Mastodon's inbox rules, read by hand from its source, as a contract in the shape interop/rust_models.py writes
(tests/fixtures/ap_contracts/mastodon.json), so tests/ap_peer_contract.py checks our documents against Mastodon as it
does against Lemmy and Mbin.

    python3 -m interop.mastodon_rules > tests/fixtures/ap_contracts/mastodon.json

Mastodon is Ruby: nothing declares the shapes it reads, so the rules name the lines they were read from. Paths are under
Mastodon's tree at tag v5.0.1 (commit 653bf4a2b); A is app/lib/activitypub/activity.rb, act/ the activity handlers
beside it, PActS app/services/activitypub/process_activity_service.rb, JLD app/helpers/json_ld_helper.rb, SP
app/lib/activitypub/parser/status_parser.rb, PAS app/services/activitypub/process_account_service.rb.

What a rule means: the inbox answers 202 before it reads anything (app/controllers/activitypub/inboxes_controller.rb:
14-15), so a refusal is silent; a rule is `required` where, without the field or with another shape, the handler
returns, rejects the payload (`reject_payload!`) or raises. Mastodon reads keys literally (no JSON-LD expansion
unless an LD signature is present, PActS:20-38). `value_or_id` (JLD:67-69) takes a string or an object's `id`: that is
`ObjectRef` here. `as_array` takes one value or a list: `one_or_many`. A field Mastodon reads and drops when its shape
is wrong, keeping the rest, is `skip_error`: a loss, not a refusal (an avatar it cannot read, an attachment with no
`url`). Rules that relate fields or need what Mastodon holds (the signer, its own accounts and statuses, the
followers it has) are in tests/mastodon_inbox.py, each with its line."""
import json
import sys

VERSION = 'mastodon 5.0.1'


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


AUDIENCE = 'Option<Vec<ObjectRef>>'   # SP:169-175 (as_array, value_or_id)
TO = field('to', AUDIENCE, False, 'one_or_many', 'SP:101-111, 169-175')
CC = field('cc', AUDIENCE, False, 'one_or_many', 'SP:101-111, 169-175')
ACTOR = field('actor', 'Option<ObjectRef>', False, source='PActS:40, 77, 87-89 (when present, the signer)')
ID = field('id', 'Option<String>', False, source='A:189 (logging; a handler stores it where it keeps one)')


def activity(kind: str, source: str, *fields: dict) -> dict:
    """An activity the inbox takes: its exact type, the id and actor rules every activity shares, and its own fields.
    """
    return struct(source, field('type', kind, True, source='A:30-65 (an exact string)'), ID, ACTOR, *fields)


TYPES = {
    # the activities Mastodon dispatches (A:30-65); any other type gets no class and is ignored (A:24-26)
    'Create': activity('CreateType', 'act/create.rb:16-33',
                       field('object', 'Status', True, source='act/create.rb:18 (an embedded Note or converted type; '
                                                              'a string is dereferenced, A:125-131)')),
    'Update': activity('UpdateType', 'act/update.rb:7-42',
                       field('object', 'UpdatedObject', True, source='act/update.rb:12-19')),
    'UpdatedObject': union('act/update.rb:12-19 (an account, or a status; a FeaturedCollection, which we never send; any other type: nothing)',
                           'Status', 'Actor'),
    'Delete': activity('DeleteType', 'act/delete.rb:4-56',
                       field('object', 'ObjectRef', True, source='act/delete.rb:20, 46-47')),
    'Follow': activity('FollowType', 'act/follow.rb:6-38',
                       field('object', 'ObjectRef', True, source='act/follow.rb:7-9')),
    'Accept': activity('AcceptType', 'act/accept.rb:4-25',
                       field('object', 'AnsweredFollow', True, source='act/accept.rb:6, 10-12 (nil: NoMethodError)')),
    'Reject': activity('RejectType', 'act/reject.rb:4-28',
                       field('object', 'AnsweredFollow', True, source='act/reject.rb:6-13')),
    # Mastodon's own Follow id (A:148-149), or an embedded Follow whose actor is the local follower (act/accept.rb:
    # 19-26, 72-74)
    'AnsweredFollow': union('act/accept.rb:6-12, 18-25', 'String', 'EmbeddedFollow'),
    'EmbeddedFollow': struct('act/accept.rb:10-12, 72-74', field('type', 'FollowType', True),
                             field('actor', 'ObjectRef', True, source='act/accept.rb:19-21, 72-74')),
    'Undo': activity('UndoType', 'act/undo.rb:4-19',
                     field('object', 'Undone', True, source='act/undo.rb:5 (nil: NoMethodError)')),
    # routed by the embedded type (act/undo.rb:5-18): a bare id finds a boost, a follow or a block, never a like
    'Undone': union('act/undo.rb:5-18', 'String', 'UndoneFollow', 'UndoneLike', 'UndoneAnnounce', 'UndoneBlock',
                    'UndoneAccept'),
    'UndoneFollow': struct('act/undo.rb:89-101', field('type', 'FollowType', True),
                           field('object', 'ObjectRef', True, source='act/undo.rb:89-90')),
    'UndoneLike': struct('act/undo.rb:103-114', field('type', 'LikeType', True),
                         field('object', 'ObjectRef', True, source='act/undo.rb:103-105')),
    'UndoneAnnounce': struct('act/undo.rb:72-83', field('type', 'AnnounceType', True),
                             field('id', 'String', True, source='act/undo.rb:72-74 (the boost by its uri)')),
    'UndoneBlock': struct('act/undo.rb:116-126', field('type', 'BlockType', True),
                          field('object', 'ObjectRef', True, source='act/undo.rb:116-118')),
    'UndoneAccept': struct('act/undo.rb:85-87', field('type', 'AcceptType', True),
                           field('object', 'ObjectRef', True, source='act/undo.rb:85-87')),
    'Like': activity('LikeType', 'act/like.rb:4-14', field('object', 'ObjectRef', True, source='act/like.rb:5-7')),
    'Announce': activity('AnnounceType', 'act/announce.rb:4-30',
                         field('object', 'Value', True, source='act/announce.rb:6; A:106-123'),
                         TO, CC, field('published', 'Option<String>', False, source='act/announce.rb:22')),
    'Block': activity('BlockType', 'act/block.rb:4-21', field('object', 'ObjectRef', True, source='act/block.rb:5-7')),
    'Flag': activity('FlagType', 'act/flag.rb:6-29',
                     field('object', 'Vec<ObjectRef>', True, 'one_or_many', 'act/flag.rb:36-38'),
                     field('content', 'Option<String>', False, source='act/flag.rb:44-46 (the report comment)')),
    'Add': activity('AddType', 'act/add.rb:4-36',
                    field('target', 'ObjectRef', True, source='act/add.rb:5-8 (the actor\'s featured collection)'),
                    field('object', 'Value', True, source='act/add.rb:25-30')),
    'Remove': activity('RemoveType', 'act/remove.rb:4-41',
                       field('target', 'ObjectRef', True, source='act/remove.rb:5-8'),
                       field('object', 'Value', True, source='act/remove.rb:26-32')),

    # a status: a Note or Question, or a type Mastodon converts (A:9-10). A converted object's text is its name, its
    # summary and a link to it: its `content` is not shown (SP:48-56)
    'Status': struct(
        'act/create.rb:16-128; SP',
        field('type', 'StatusType', True, source='act/create.rb:18; A:86-96'),
        field('id', 'Url', True, source='act/create.rb:18; JLD:83-90 (http(s), of the signer\'s host)'),
        field('content', 'Option<String>', False, source='SP:40-46'),
        field('contentMap', 'Option<Map<String,String>>', False, source='SP:43-44, 198-201'),
        field('name', 'Option<String>', False, source='SP:72-78'),
        field('summary', 'Option<String>', False, source='SP:58-70'),
        field('sensitive', 'Option<Value>', False, source='SP:97-99 (truthy)'),
        field('published', 'Option<String>', False, source='SP:80-85'),
        field('updated', 'Option<String>', False, source='SP:87-91; process_status_update_service.rb:31-37'),
        field('url', 'Option<Value>', False, source='SP:33-38; JLD:30-46'),
        TO, CC,
        field('inReplyTo', 'Option<ObjectRef>', False, source='act/create.rb:434-448'),
        field('tag', 'Option<Vec<Tag>>', False, 'one_or_many', 'act/create.rb:218-234'),
        field('attachment', 'Option<Vec<Attachment>>', False, 'one_or_many', 'act/create.rb:300-345')),
    # a tag of another type is passed over (act/create.rb:218-234): a Hashtag needs a name, a Mention an href
    'Tag': union('act/create.rb:218-266', 'Hashtag', 'Mention', 'Emoji', 'OtherTag'),
    'Hashtag': struct('act/create.rb:245-253', field('type', 'HashtagType', True), field('name', 'String', True)),
    'Mention': struct('act/create.rb:255-266', field('type', 'MentionType', True), field('href', 'Url', True)),
    'Emoji': struct('app/lib/activitypub/parser/custom_emoji_parser.rb:14-20', field('type', 'EmojiType', True),
                    field('name', 'String', True), field('icon', 'Value', True)),
    'OtherTag': struct('act/create.rb:218-234 (read, not used)', field('type', 'OtherTagType', True)),
    # an attachment with an href is a link, made a preview card (act/create.rb:306-310); one with neither an href nor
    # a usable url is passed over, the status kept (media_attachment_parser.rb:17-22)
    'Attachment': struct('act/create.rb:300-330; media_attachment_parser.rb',
                         field('href', 'Option<Value>', False, source='act/create.rb:306-310 (present: a link)'),
                         field('url', 'Option<AttachmentUrl>', False, 'skip_error',
                               'media_attachment_parser.rb:17-22 (none: passed over, tests/mastodon_inbox.py)'),
                         field('mediaType', 'Option<String>', False, source='media_attachment_parser.rb:45-47'),
                         field('name', 'Option<String>', False, source='media_attachment_parser.rb:31-35'),
                         field('summary', 'Option<String>', False, source='media_attachment_parser.rb:31-35')),
    'AttachmentUrl': union('media_attachment_parser.rb:17-22 (a string, a Link, or a list: the first)',
                           'Url', 'Link', 'Vec<Value>'),
    'Link': struct('JLD:30-46', field('href', 'Url', True)),
    'ObjectRef': union('JLD:67-69 (value_or_id)', 'String', 'IdentifiedObject'),
    'IdentifiedObject': struct('JLD:67-69', field('id', 'String', True)),

    # an actor, as Mastodon fetches and stores it (app/services/activitypub/fetch_remote_actor_service.rb:26-38; PAS)
    'Actor': struct(
        'fetch_remote_actor_service.rb:26-38; PAS:15-180',
        field('type', 'ActorType', True, source='fetch_remote_actor_service.rb:9, 28, 75-77'),
        field('id', 'Url', True, source='JLD:194-204 (the URL fetched, no redirect); PAS:228'),
        # one of the two names the account (tests/mastodon_inbox.py)
        field('preferredUsername', 'Option<String>', False,
              source='fetch_remote_actor_service.rb:34; PAS:134-144; app/models/account.rb:85'),
        field('webfinger', 'Option<String>', False, source='PAS:136 (FEP-2c59: user@domain, before preferredUsername)'),
        field('inbox', 'Endpoint', True, source='PAS:222, 234-240 (blank: no account)'),
        field('outbox', 'Option<Endpoint>', False, source='PAS:223'),
        field('followers', 'Option<Endpoint>', False, source='PAS:225'),
        field('following', 'Option<Endpoint>', False, source='PAS:226'),
        field('endpoints', 'Option<Endpoints>', False, source='PAS:224'),
        field('publicKey', 'PublicKeyRef', True, source='PAS:380-411 (missing: no inbox signature of the actor '
                                                         'verifies)'),
        field('name', 'Option<String>', False, source='PAS:249'),
        field('summary', 'Option<String>', False, source='PAS:250'),
        field('url', 'Option<Value>', False, source='PAS:453-462'),
        field('icon', 'Option<ImageRef>', False, 'skip_error', 'PAS:271-293, 353-375'),
        field('image', 'Option<ImageRef>', False, 'skip_error', 'PAS:271-293, 353-375'),
        field('attachment', 'Option<Vec<Value>>', False, 'skip_error', 'PAS:465-469 (an array, or nothing is read)'),
        field('manuallyApprovesFollowers', 'Option<Value>', False, source='PAS:251'),
        field('discoverable', 'Option<Value>', False, source='PAS:254'),
        field('indexable', 'Option<Value>', False, source='PAS:255'),
        field('published', 'Option<String>', False, source='PAS:230'),
        field('featured', 'Option<Value>', False, source='PAS:93, 247')),
    'Endpoint': union('PAS:234-240 (a string, a list: the first, or an object\'s id)', 'Url', 'Vec<Value>',
                      'IdentifiedObject'),
    'Endpoints': struct('PAS:224', field('sharedInbox', 'Option<Endpoint>', False)),
    # an object, up to 10 of them, or a URL of the actor's host fetched; a key whose owner is not the actor is passed
    # over (tests/mastodon_inbox.py), and an HTTP signature verifies only by a key's exact id (key_verifies)
    'PublicKeyRef': union('PAS:380-411', 'PublicKey', 'Vec<PublicKey>', 'Url'),
    'PublicKey': struct('PAS:388-395', field('id', 'String', True, source='PAS:392-395 (read, split on #)'),
                        field('owner', 'String', True, source='PAS:389'),
                        field('publicKeyPem', 'String', True, source='PAS:391')),
    # an image object, or a list of them (the first): a bare URL is fetched as a document, not as an image
    'ImageRef': union('PAS:353-375', 'Image', 'Vec<Image>'),
    'Image': struct('PAS:353-375', field('type', 'ImageType', True), field('url', 'AttachmentUrl', True)),
    'Webfinger': struct('app/lib/webfinger.rb:44-47',
                        field('subject', 'String', True, source='app/lib/webfinger.rb:45'),
                        field('links', 'Vec<WebfingerLink>', True, source='app/lib/webfinger.rb:34-42')),
    'WebfingerLink': struct('app/lib/webfinger.rb:34-42', field('rel', 'Option<String>', False),
                            field('type', 'Option<String>', False), field('href', 'Option<String>', False)),
    # followers, following and outbox: totalItems a number, or it is not counted (PAS:499-510)
    'Collection': struct('PAS:499-510', field('totalItems', 'Option<i64>', False, 'skip_error', 'PAS:506'),
                         field('first', 'Option<Value>', False, source='PAS:507')),
}
for name, accepted in {'CreateType': ['Create'], 'UpdateType': ['Update'], 'DeleteType': ['Delete'],
                       'FollowType': ['Follow'], 'AcceptType': ['Accept'], 'RejectType': ['Reject'],
                       'UndoType': ['Undo'], 'LikeType': ['Like'], 'AnnounceType': ['Announce'],
                       'BlockType': ['Block'], 'FlagType': ['Flag'], 'AddType': ['Add'], 'RemoveType': ['Remove'],
                       'StatusType': ['Note', 'Question', 'Image', 'Audio', 'Video', 'Article', 'Page', 'Event'],
                       'ActorType': ['Application', 'Group', 'Organization', 'Person', 'Service'],
                       'HashtagType': ['Hashtag'], 'MentionType': ['Mention'], 'EmojiType': ['Emoji'],
                       'ImageType': ['Image']}.items():
    TYPES[name] = values('A:9-10, 30-65; fetch_remote_actor_service.rb:9', *accepted)
TYPES['OtherTagType'] = newtype('act/create.rb:218-234', 'String')


def contract() -> dict:
    """The whole contract, as tests/fixtures/ap_contracts/ stores it."""
    return {'server': 'mastodon', 'sources': ['mastodon 5.0.1 (653bf4a2b), read by hand: interop/mastodon_rules.py'],
            'objects': {}, 'types': TYPES}


if __name__ == '__main__':  # pragma: no cover - a command line
    json.dump(contract(), sys.stdout, indent=1)
    sys.stdout.write('\n')
