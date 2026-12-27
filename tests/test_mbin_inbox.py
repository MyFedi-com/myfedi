"""The Mbin contract (tests/fixtures/ap_contracts/mbin.json, interop/mbin_rules.py) and its inbox routing
(tests/mbin_inbox.py) against Mbin's own verdicts.

What Mbin sends, as its own test snapshots record it, is what another Mbin reads, so each must pass, except those its
inbox has no use for. Then each rule read by hand refuses what Mbin refuses.
"""
import json

import pytest

from interop import mbin_rules
from tests.ap_peer_contract import check, contract
from tests.mbin_inbox import mbin_inbox, mbin_reads, same_origin
from tests.test_ap_contract_mbin_received import DOCUMENTS, Filler, SNAPSHOTS, snapshot_name

K = 'https://kbin.test'


def test_the_contract_file_is_what_the_rules_write():
    """The file is the output of `python3 -m interop.mbin_rules`, never edited by hand."""
    assert contract('mbin') == json.loads(json.dumps(mbin_rules.contract()))


def as_mbin_sends(snapshot: str) -> dict:
    """The snapshot with what Mbin's driver scrubbed put back, on Mbin's own host."""
    name = snapshot_name(snapshot)
    return Filler(name).fill(json.loads((DOCUMENTS / snapshot).read_text()))


def mbin_world(url: str, path: str) -> str | None:
    """What an Mbin server's URLs serve: /u/<name> a Person, /m/<name> a Group."""
    parts = url.removeprefix(f'{K}/').split('/') if url.startswith(f'{K}/') else []
    if len(parts) == 2 and parts[0] == 'u':
        return 'Person'
    if len(parts) == 2 and parts[0] == 'm':
        return 'Group'
    return None


def mbin_collections(url: str) -> str | None:
    """Mbin's own magazine's collections, as its MagazineRepository answers for a local one."""
    return {f'{K}/m/test/moderators': 'moderators', f'{K}/m/test/pinned': 'featured'}.get(url)


# What Mbin sends that its own inbox does nothing with, each with the reason the routing gives.
NOT_TAKEN = {
    'UndoBoostEntry': 'no Undo of an Announce', 'UndoBoostEntryComment': 'no Undo of an Announce',
    'UndoBoostPost': 'no Undo of an Announce', 'UndoBoostPostComment': 'no Undo of an Announce',
    'AnnounceUndoBoostEntry': 'no Undo of an Announce', 'AnnounceUndoBoostEntryComment': 'no Undo of an Announce',
    'AnnounceUndoBoostPost': 'no Undo of an Announce', 'AnnounceUndoBoostPostComment': 'no Undo of an Announce',
    # A magazine's answer to a Follow. Mbin subscribes at once, so it reads no Accept from a Group, and a Reject from
    # one fails its handler, which takes only a User.
    'AcceptFollowMagazine': 'is a Group, not a User', 'RejectFollowMagazine': 'is a Group, not a User',
}


@pytest.mark.parametrize('snapshot', SNAPSHOTS)
def test_mbin_takes_what_mbin_sends(snapshot):
    name = snapshot_name(snapshot)
    problems = mbin_inbox(as_mbin_sends(snapshot), resolve=mbin_world, collections=mbin_collections)
    if name in NOT_TAKEN:
        assert problems and all(NOT_TAKEN[name] in problem for problem in problems), problems
    else:
        assert problems == [], f'{name}: {problems}'


ACTOR = 'https://piefed.example/u/alice'
NOTE = {'id': 'https://piefed.example/comment/1', 'type': 'Note', 'attributedTo': ACTOR,
        'published': '2026-12-01T12:00:00+00:00', 'to': ['https://www.w3.org/ns/activitystreams#Public'],
        'content': '<p>hello</p>', 'inReplyTo': 'https://piefed.example/post/1'}


def create(**changes) -> dict:
    note = {key: value for key, value in dict(NOTE, **changes).items() if value is not None}
    return {'id': 'https://piefed.example/activities/create/1', 'type': 'Create', 'actor': ACTOR, 'object': note}


def people(url: str, path: str) -> str | None:
    """Who the URLs of the hand-written activities are."""
    return {'https://piefed.example/u/alice': 'Person', 'https://piefed.example/c/books': 'Group',
            'https://piefed.example/actor': 'Application'}.get(url)


@pytest.mark.parametrize('document, problem', [
    (create(), None),
    (create(to=['https://piefed.example/u/alice/followers']), None),
    (create(to=[]), 'neither public nor to the followers'),
    (create(attributedTo=[ACTOR]), '$.object: matches no variant of CreatedObject'),
    (create(published=None), '$.object: matches no variant of CreatedObject'),
    (create(content='<p></p>'), 'no body and no image'),
    (create(content=None, source={'content': 'hi', 'mediaType': 'text/markdown'}), None),
    (create(attachment={'type': 'Image', 'url': 'https://piefed.example/a.png'}), 'matches no variant'),
    (create(attachment=[{'type': 'Image', 'url': 'https://piefed.example/a.png'},
                        {'type': 'Image', 'url': 'https://piefed.example/b.png'}]), 'image after the first'),
    (create(attachment=[{'type': 'Image', 'url': 'https://piefed.example/a.png', 'mediaType': 'image/png'},
                        {'type': 'Image', 'url': 'https://piefed.example/b.png', 'mediaType': 'image/png'}]), None),
    (create(attachment=[{'type': 'Document', 'url': 'https://piefed.example/a.mp4'}]), 'video with no mediaType'),
    (create(attachment=[{'type': 'Document'}]), 'a Document with no url'),
    (create(language='en'), 'matches no variant'),
    (create(tag={'type': 'Mention'}), 'matches no variant'),
    (dict(create(), id='https://elsewhere.example/activities/create/1'), 'not of the origin of the id'),
    (dict(create(), id=None), "$.id: missing"),
])
def test_a_create(document, problem):
    problems = mbin_inbox({key: value for key, value in document.items() if value is not None}, resolve=people)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in found for found in problems), problems


def vote(kind='Like', actor=ACTOR) -> dict:
    return {'id': f'https://piefed.example/activities/{kind.lower()}/1', 'type': kind, 'actor': actor,
            'object': 'https://kbin.test/m/test/t/1'}


@pytest.mark.parametrize('document, problem', [
    (vote(), None),
    (vote('Dislike'), None),
    (vote(actor='https://piefed.example/c/books'), 'is a Group, not a User'),
    ({**vote(), 'object': {'type': 'Page'}}, 'matches no variant of ObjectRef'),
    ({'id': 'https://piefed.example/activities/undo/1', 'type': 'Undo', 'actor': ACTOR, 'object': vote()}, None),
    ({'id': 'https://piefed.example/activities/undo/1', 'type': 'Undo', 'actor': ACTOR,
      'object': 'https://piefed.example/activities/like/1'}, 'routes no Undo of a reference'),
    ({'id': 'https://piefed.example/activities/undo/1', 'type': 'Undo', 'actor': ACTOR,
      'object': {**vote(), 'type': 'Delete'}}, 'routes no Undo of Delete'),
    ({'id': 'https://piefed.example/activities/undo/1', 'type': 'Undo', 'actor': ACTOR,
      'object': {**vote(), 'type': 'Announce'}}, 'no Undo of an Announce'),
    ({'id': 'https://piefed.example/activities/accept/1', 'type': 'Accept', 'actor': 'https://piefed.example/c/books',
      'object': {'id': 'https://kbin.test/f/1', 'type': 'Follow', 'actor': 'https://kbin.test/u/user',
                 'object': 'https://piefed.example/c/books'}}, 'is a Group, not a User'),
    ({'id': 'https://piefed.example/activities/follow/1', 'type': 'Follow', 'actor': ACTOR,
      'object': {'id': 'https://kbin.test/m/test'}}, 'not a string'),
    ({'id': 'https://piefed.example/activities/view/1', 'type': 'View', 'actor': ACTOR}, 'no case for a View'),
    ({'id': 'https://piefed.example/activities/flag/1', 'type': 'Flag', 'actor': ACTOR,
      'object': [{'id': 'https://kbin.test/m/test/t/1'}]}, 'names nothing Mbin reports'),
    ({'id': 'https://piefed.example/activities/flag/1', 'type': 'Flag', 'actor': ACTOR,
      'object': ['https://kbin.test/u/user', 'https://kbin.test/m/test/t/1'], 'summary': None}, None),
    ({'id': 'https://piefed.example/activities/block/1', 'type': 'Block', 'actor': ACTOR,
      'object': 'https://kbin.test/u/user'}, '$.target: missing'),
    ({'id': 'https://piefed.example/activities/block/1', 'type': 'Block', 'actor': ACTOR,
      'object': 'https://kbin.test/u/user', 'target': 'https://piefed.example/c/books',
      'expires': '2020-01-01T00:00:00+00:00'}, 'in the past'),
    ({'id': 'https://piefed.example/activities/add/1', 'type': 'Add', 'actor': ACTOR,
      'object': {'id': 'https://kbin.test/u/user'}, 'target': 'https://piefed.example/c/books/moderators'},
     'named by URL'),
    ({'id': 'https://piefed.example/activities/add/1', 'type': 'Add', 'actor': ACTOR,
      'object': 'https://kbin.test/u/user', 'target': 'https://piefed.example/c/books/mods'},
     'neither the Group\'s attributedTo nor its featured'),
    ({'id': 'https://piefed.example/activities/update/1', 'type': 'Update', 'actor': ACTOR,
      'object': {'id': 'https://piefed.example/post/1', 'type': 'Page'}}, 'needs its title'),
])
def test_an_activity(document, problem):
    collections = {'https://piefed.example/c/books/moderators': 'moderators'}.get
    problems = mbin_inbox(document, resolve=people, collections=collections)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in found for found in problems), problems


def test_an_announced_activity_is_read_as_mbin_unwraps_it():
    """A Group's Announce is unwrapped. The activity it holds must pass on its own, and its id's origin is its own
    actor's, not the Group's.
    """
    announce = {'id': 'https://piefed.example/activities/announce/1', 'type': 'Announce',
                'actor': 'https://piefed.example/c/books', 'object': create(content='')}
    assert any('no body' in problem for problem in mbin_inbox(announce, resolve=people))
    announce['object'] = create()
    assert mbin_inbox(announce, resolve=people) == []
    announce['object']['id'] = 'https://elsewhere.example/1'
    assert same_origin(announce) == ['$.object: actor https://piefed.example/u/alice is not of the origin of the id '
                                     'https://elsewhere.example/1 (AH:325-344)']


PERSON = {'id': ACTOR, 'type': 'Person', 'preferredUsername': 'alice', 'inbox': f'{ACTOR}/inbox',
          'publicKey': {'id': f'{ACTOR}#main-key', 'owner': ACTOR, 'publicKeyPem': 'PEM'}}


@pytest.mark.parametrize('changes, problem', [
    ({}, None),
    ({'type': 'Application'}, None),
    ({'inbox': None}, 'no inbox and no endpoints.sharedInbox'),
    ({'inbox': None, 'endpoints': {'sharedInbox': 'https://piefed.example/inbox'}}, None),
    ({'publicKey': None}, '$.publicKey: missing'),
    ({'icon': 'https://piefed.example/a.png'}, 'matches no variant of Images'),
    ({'icon': {'type': 'Image', 'url': 'https://piefed.example/a.png'}}, None),
    ({'url': {'type': 'Link', 'href': ACTOR}}, 'matches no variant of ActorUrl'),
    ({'discoverable': 'true'}, 'not a boolean'),
    ({'preferredUsername': 'al ice'}, 'not a handle Mbin parses'),
    ({'type': ['Person']}, 'is not one of'),
])
def test_a_person(changes, problem):
    person = {key: value for key, value in dict(PERSON, **changes).items() if value is not None}
    problems = mbin_reads(person, 'Person')
    if problem is None:
        assert problems == []
    else:
        assert any(problem in found for found in problems), problems


def test_a_webfinger_answer_needs_the_exact_self_link():
    answer = {'subject': 'acct:alice@piefed.example',
              'links': [{'rel': 'self', 'type': 'application/activity+json', 'href': ACTOR}]}
    assert mbin_reads(answer, 'Webfinger') == []
    answer['links'][0]['type'] = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
    assert mbin_reads(answer, 'Webfinger') == ['$.links: no self link of type application/activity+json '
                                               '(Webfinger/WebFinger.php:86-95)']


def test_every_type_the_contract_names_is_defined():
    """A hole in a hand-written contract raises Incomplete only when a document reaches it: every name used is
    defined here, or is a primitive."""
    model = contract('mbin')
    primitives = {'Url', 'String', 'bool', 'Value', 'ObjectId', 'Option', 'Vec', 'Map', 'User'}
    used = set()
    for declared in model['types'].values():
        kinds = [f['type'] for f in declared.get('fields', [])] + [v['type'] for v in declared.get('variants', [])
                                                                    if 'type' in v] + [declared.get('type', 'Value')]
        for kind in kinds:
            used |= set(part for part in kind.replace('<', ',').replace('>', ',').split(',') if part)
    assert used - primitives - set(model['types']) == set()
    assert check({'publicKeyPem': 'PEM'}, 'PublicKey', model) == ([], [])
