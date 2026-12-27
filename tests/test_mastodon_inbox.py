"""The Mastodon contract (tests/fixtures/ap_contracts/mastodon.json, from interop/mastodon_rules.py) and its inbox
routing (tests/mastodon_inbox.py), checked against Mastodon's own verdicts. What Mastodon 5.0.1 sent in the interop
harness (tests/fixtures/ap_documents/mastodon-5.0.1.recorded.json) is what another Mastodon takes, so each document must
pass, read as the server it was sent to would be. Then each hand-written rule refuses what Mastodon refuses.
"""
import json
from pathlib import Path

import pytest

from interop import mastodon_rules
from tests.ap_peer_contract import check, contract
from tests.mastodon_inbox import Mastodon, fetched, key_verifies, mastodon_inbox, mastodon_reads, visibility, \
    webfinger_loops_back

RECORDING = json.loads((Path(__file__).parent / 'fixtures' / 'ap_documents' / 'mastodon-5.0.1.recorded.json').read_text())
BOB = next(actor['id'] for actor in RECORDING['actors'] if actor['type'] == 'Person')
P = 'https://piefed.test'


def test_the_contract_file_is_what_the_rules_write():
    """tests/fixtures/ap_contracts/mastodon.json is `python3 -m interop.mastodon_rules`'s output."""
    assert contract('mastodon') == json.loads(json.dumps(mastodon_rules.contract()))


def harness_kind(url: str) -> str | None:
    """What the harness's PieFed serves at a URL, as a Mastodon there would find it."""
    path = url.removeprefix(P)
    if path.startswith('/u/'):
        return 'Person'
    if path.startswith('/c/'):
        return 'Note' if '/p/' in path else 'Group'
    return None


def harness_author(url: str) -> str | None:
    """Who wrote the status at a URL in the harness: bob on his server, alice on the harness's PieFed."""
    if url.startswith(f'{BOB}/statuses/'):
        return BOB
    return f'{P}/u/alice' if harness_kind(url) == 'Note' else None


# The harness's PieFed, as the Mastodon receiving what bob's server sent it. Alice follows bob, and a status of hers is
# what bob answered, liked, boosted and reported.
HARNESS = Mastodon('piefed.test', harness_kind, frozenset({BOB}), harness_author)
STEPS = [(name, index) for name, deliveries in RECORDING['steps'].items() for index in range(len(deliveries))]


@pytest.mark.parametrize('name, index', STEPS)
def test_mastodon_takes_what_mastodon_sends(name, index):
    document = RECORDING['steps'][name][index]['document']
    personal = name in ('CreateNoteDirect',)
    server = Mastodon(HARNESS.host, HARNESS.kinds, HARNESS.followed, HARNESS.authors, personal=personal)
    assert mastodon_inbox(document, server) == [], name


def test_every_recorded_type_is_one_the_contract_names():
    kinds = {RECORDING['steps'][name][index]['document']['type'] for name, index in STEPS}
    assert kinds <= set(contract('mastodon')['types'])


def test_mastodon_stores_the_actors_it_sent():
    for actor in RECORDING['actors']:
        assert mastodon_reads(actor, 'Actor', actor['id']) == [], actor['id']


ALICE = 'https://piefed.example/u/alice'
M = 'https://mastodon.example'


def kinds(url: str) -> str | None:
    return {f'{M}/users/bob': 'Person', ALICE: 'Person', 'https://piefed.example/c/books': 'Group',
            f'{M}/users/bob/statuses/1': 'Note'}.get(url)


def server(**changes) -> Mastodon:
    """A Mastodon at mastodon.example where bob lives, alice is followed, and one status of each is held."""
    values = dict(host='mastodon.example', kinds=kinds, followed=frozenset({ALICE}),
                  authors={f'{M}/users/bob/statuses/1': f'{M}/users/bob',
                           'https://piefed.example/post/1': ALICE}.get)
    return Mastodon(**dict(values, **changes))


NOTE = {'id': 'https://piefed.example/comment/1', 'type': 'Note', 'attributedTo': ALICE,
        'to': ['https://www.w3.org/ns/activitystreams#Public'], 'content': '<p>hello</p>',
        'inReplyTo': f'{M}/users/bob/statuses/1'}
CONTEXT = ['https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1']


def create(**changes) -> dict:
    """A Create of a Note by alice answering bob. A field given as None is left out."""
    note = {key: value for key, value in dict(NOTE, **changes).items() if value is not None}
    return {'@context': CONTEXT, 'id': 'https://piefed.example/activities/create/1', 'type': 'Create',
            'actor': ALICE, 'object': note}


@pytest.mark.parametrize('document, receiver, problem', [
    (create(), server(), None),
    (dict(create(), **{'@context': 'https://w3id.org/security/v1'}), server(), 'no AS @context'),
    (create(type='ChatMessage'), server(), 'is not one of'),
    (create(id='https://elsewhere.example/comment/1'), server(), 'not of the signer\'s host'),
    (create(content=''), server(), 'no text and no media'),
    (create(content='', attachment=[{'type': 'Document', 'url': 'https://piefed.example/a.png'}]), server(), None),
    (create(attachment=[{'type': 'Link', 'href': 'https://example.com'}]), server(), None),
    (create(attachment=[{'type': 'Document', 'name': 'a'}]), server(), 'no href and no url: passed over'),
    (create(inReplyTo=None), server(), None),
    (create(inReplyTo=None), server(followed=frozenset()), 'nobody here follows, answers or is addressed'),
    (create(inReplyTo=None, to=[f'{M}/users/bob']), server(followed=frozenset()), None),
    (create(inReplyTo=None, to=['https://piefed.example/c/books']), server(followed=frozenset()),
     'a direct status nobody here'),
    (create(tag=[{'type': 'Mention', 'name': '@bob'}]), server(), None),   # passed over, not refused
])
def test_a_create(document, receiver, problem):
    problems = mastodon_inbox(document, receiver)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in found for found in problems), problems


def test_the_signer_must_be_the_actor():
    assert mastodon_inbox(create(), server(), signer='https://piefed.example/c/books') == [
        f'$.actor: {ALICE} did not sign it (https://piefed.example/c/books did; PActS:42-77, 87-89)']


def activity(kind: str, target, **extra) -> dict:
    return dict({'@context': CONTEXT, 'id': f'https://piefed.example/activities/{kind.lower()}/1', 'type': kind,
                 'actor': ALICE, 'object': target}, **extra)


@pytest.mark.parametrize('document, problem', [
    (activity('Like', f'{M}/users/bob/statuses/1'), None),
    (activity('Like', 'https://piefed.example/post/1'), 'no status of an account here'),
    (activity('Dislike', f'{M}/users/bob/statuses/1'), 'no case for a Dislike'),
    (activity('Undo', activity('Like', f'{M}/users/bob/statuses/1')), None),
    (activity('Undo', activity('Dislike', f'{M}/users/bob/statuses/1')), 'routes no Undo of Dislike'),
    (activity('Undo', activity('Delete', 'https://piefed.example/post/1')), 'routes no Undo of Delete'),
    (activity('Undo', 'https://piefed.example/activities/announce/1'), None),
    (activity('Follow', f'{M}/users/bob'), None),
    (activity('Follow', 'https://piefed.example/c/books'), 'no account here'),
    (activity('Undo', activity('Follow', f'{M}/users/bob')), None),
    (activity('Block', f'{M}/users/bob'), None),
    (activity('Accept', {'type': 'Follow', 'id': f'{M}/f/1', 'actor': f'{M}/users/bob', 'object': ALICE}), None),
    (activity('Accept', {'type': 'Follow', 'actor': ALICE}), 'is no account here'),
    (activity('Accept', f'{M}/f/1'), None),
    (activity('Flag', f'{M}/users/bob/statuses/1', content='spam'), 'names no account here'),
    (activity('Flag', [f'{M}/users/bob', f'{M}/users/bob/statuses/1'], content='spam'), None),
    (activity('Delete', {'id': 'https://piefed.example/post/1', 'type': 'Tombstone'}), None),
    (activity('Delete', ALICE), None),
    (dict(activity('Delete', {'id': 'https://piefed.example/post/1', 'type': 'Tombstone'}),
          actor='https://piefed.example/u/carol'), 'deletes a status only at its author\'s word'),
    (activity('Delete', 'https://piefed.example/post/2'), 'holds no such status'),
    (activity('Update', {'id': ALICE, 'type': 'Person'}), '$.object: matches no variant of UpdatedObject'),
    (activity('Update', {'id': 'https://piefed.example/post/1', 'type': 'Page', 'updated': '2026-12-01T00:00:00Z'}),
     None),
    (activity('Update', {'id': 'https://piefed.example/post/1', 'type': 'Page'}), 'an edit with none changes no text'),
    (activity('Update', {'id': 'https://piefed.example/post/3', 'type': 'Page', 'published': '2020-01-01T00:00:00Z',
                         'updated': '2026-12-01T00:00:00Z'}), 'never had, a day old'),
    (activity('Lock', 'https://piefed.example/post/1'), 'no case for a Lock'),
])
def test_an_activity(document, problem):
    problems = mastodon_inbox(document, server())
    if problem is None:
        assert problems == []
    else:
        assert any(problem in found for found in problems), problems


def test_an_account_updates_only_itself():
    person = {'id': ALICE, 'type': 'Person', 'preferredUsername': 'alice', 'inbox': f'{ALICE}/inbox',
              'publicKey': {'id': f'{ALICE}#main-key', 'owner': ALICE, 'publicKeyPem': 'PEM'}}
    assert mastodon_inbox(activity('Update', person), server()) == []
    assert mastodon_inbox(activity('Update', dict(person, id='https://piefed.example/u/carol')), server()) == [
        '$.object.id: an account updates only itself (act/update.rb:24)']


def served(documents: dict):
    return documents.get


def test_an_announce_is_taken_from_an_actor_followed_here_and_its_object_fetched():
    """The community's Announce of a post's id fetches the post. Its Announce of an activity fetches the activity, which
    must be a Create or an Announce.
    """
    page = {'@context': CONTEXT, 'id': 'https://piefed.example/post/2', 'type': 'Page', 'attributedTo': ALICE,
            'to': ['https://www.w3.org/ns/activitystreams#Public']}
    announce = dict(activity('Announce', page['id']), actor='https://piefed.example/c/books')
    receiver = server(followed=frozenset({'https://piefed.example/c/books'}),
                      fetch=served({page['id']: page}))
    assert mastodon_inbox(announce, receiver) == []
    assert mastodon_inbox(announce, server(fetch=receiver.fetch)) == [
        '$: nobody here follows https://piefed.example/c/books (act/announce.rb:5, 77-87)']
    assert mastodon_inbox(announce, server(followed=receiver.followed, fetch=served({}))) == [
        '$.object: https://piefed.example/post/2 gets nothing Mastodon reads: no 200 of an ActivityPub type at that very URL, a redirect included (JLD:194-204, 236)']
    delete = activity('Delete', {'id': page['id'], 'type': 'Tombstone'})
    announce['object'] = delete
    receiver.fetch = served({delete['id']: delete})
    assert mastodon_inbox(announce, receiver) == [
        f'$.object: {delete["id"]} is a Delete: Mastodon takes only a status, a Create or an Announce there '
        f'(FRSS:28-38, 78-84)']


@pytest.mark.parametrize('document, url, problem', [
    ({'@context': CONTEXT, 'id': 'https://piefed.example/post/2', 'type': 'Page', 'attributedTo': ALICE},
     'https://piefed.example/post/2', None),
    ({'@context': CONTEXT, 'id': 'https://piefed.example/post/2', 'type': 'Page', 'attributedTo': ALICE},
     'https://other.example/post/2', 'answers with the id'),
    ({'id': 'https://piefed.example/post/2', 'type': 'Page', 'attributedTo': ALICE},
     'https://piefed.example/post/2', 'no AS context'),
    ({'@context': CONTEXT, 'id': 'https://piefed.example/post/2', 'type': 'Page',
      'attributedTo': 'https://other.example/u/x'}, 'https://piefed.example/post/2', 'not of its own host'),
    ({'@context': CONTEXT, 'id': 'https://piefed.example/activities/create/1', 'type': 'Create', 'actor': ALICE},
     'https://piefed.example/activities/create/1', None),
])
def test_a_fetched_status(document, url, problem):
    problems = fetched(document, url, '$')
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


def test_visibility_reads_each_of_the_objects_audiences_first():
    assert visibility({'cc': ['as:Public']}, {'to': ['as:Public']}, '') == 'public'   # `to` from the activity
    assert visibility({'to': [], 'cc': ['as:Public']}, {'to': ['as:Public']}, '') == 'unlisted'
    assert visibility({}, {'to': [f'{ALICE}/followers']}, f'{ALICE}/followers') == 'private'
    assert visibility({'to': ['https://piefed.example/c/books']}, {}, f'{ALICE}/followers') == 'direct'


PERSON = {'@context': CONTEXT, 'id': ALICE, 'type': 'Person', 'preferredUsername': 'alice',
          'inbox': f'{ALICE}/inbox', 'publicKey': {'id': f'{ALICE}#main-key', 'owner': ALICE, 'publicKeyPem': 'PEM'}}


@pytest.mark.parametrize('changes, problem', [
    ({}, None),
    ({'type': 'Group'}, None),
    ({'@context': None}, 'no AS @context'),
    ({'id': 'https://piefed.example/u/alice/'}, 'is not the URL fetched'),
    ({'preferredUsername': 'al ice'}, 'not a Mastodon username'),
    ({'preferredUsername': '-alice'}, 'not a Mastodon username'),
    ({'inbox': None}, '$.inbox: missing'),
    ({'inbox': 'acct:alice'}, 'not an http(s) URL'),
    ({'publicKey': None}, '$.publicKey: missing'),
    ({'preferredUsername': None}, 'neither a preferredUsername nor a webfinger'),
    ({'preferredUsername': None, 'webfinger': 'alice@piefed.example'}, None),
    ({'publicKey': {'id': f'{ALICE}#main-key', 'publicKeyPem': 'PEM'}}, '$.publicKey.owner: missing'),
    ({'publicKey': {'id': f'{ALICE}#main-key', 'owner': f'{ALICE}/', 'publicKeyPem': 'PEM'}},
     'no key owned by the actor'),
    ({'publicKey': [{'id': f'{ALICE}#old', 'owner': 'x', 'publicKeyPem': 'P'}, PERSON['publicKey']]}, None),
    ({'icon': 'https://piefed.example/a.png'}, 'matches no variant of ImageRef'),
    ({'icon': {'type': 'Image', 'url': 'https://piefed.example/a.png'}}, None),
    ({'attachment': {'type': 'PropertyValue', 'name': 'a', 'value': 'b'}}, 'not an array'),
    ({'attachment': [{'type': 'PropertyValue', 'name': 'a', 'value': None}]}, 'without a string name and value'),
    ({'url': 'https://elsewhere.example/alice'}, 'replaced by the id'),
    ({'type': 'Tombstone'}, 'is not one of'),
])
def test_a_person(changes, problem):
    person = {key: value for key, value in dict(PERSON, **changes).items() if value is not None}
    problems = mastodon_reads(person, 'Actor', ALICE)
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


def test_a_webfinger_answer_needs_an_exact_self_link_that_loops_back():
    answer = {'subject': 'acct:alice@piefed.example',
              'links': [{'rel': 'self', 'type': 'application/activity+json', 'href': ALICE}]}
    assert mastodon_reads(answer, 'Webfinger') == [] and webfinger_loops_back(answer, PERSON) == []
    answer['links'][0]['type'] = 'application/json'
    assert mastodon_reads(answer, 'Webfinger')
    answer['links'][0]['type'] = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
    assert mastodon_reads(answer, 'Webfinger') == []
    answer['links'][0]['href'] = f'{ALICE}/'
    assert webfinger_loops_back(answer, PERSON) == [
        f'$.links: the self link {ALICE}/ does not loop back to {ALICE} (PAS:163)']
    assert 'Mastodon asks again' in webfinger_loops_back(dict(answer, subject='acct:al@piefed.example'), PERSON)[0]


def test_a_collection_count_must_be_a_number():
    assert check({'totalItems': 3}, 'Collection', contract('mastodon')) == ([], [])
    assert check({'totalItems': '3'}, 'Collection', contract('mastodon'))[1]


def test_every_type_the_contract_names_is_defined():
    model = contract('mastodon')
    primitives = {'Url', 'String', 'bool', 'Value', 'Option', 'Vec', 'Map', 'i64'}
    used = set()
    for declared in model['types'].values():
        kinds_used = [f['type'] for f in declared.get('fields', [])] + [
            v['type'] for v in declared.get('variants', []) if 'type' in v] + [declared.get('type', 'Value')]
        for kind in kinds_used:
            used |= set(part for part in kind.replace('<', ',').replace('>', ',').split(',') if part)
    assert used - primitives - set(model['types']) == set()


def test_a_signature_verifies_only_by_the_exact_id_of_a_key_the_actor_owns():
    assert key_verifies(f'{ALICE}#main-key', PERSON) == []
    assert 'not the id of a key' in key_verifies(f'{ALICE}#other-key', PERSON)[0]
    assert 'not the id of a key' in key_verifies(f'{ALICE}#main-key', dict(PERSON, publicKey=dict(
        PERSON['publicKey'], owner=f'{ALICE}/')))[0]
    assert 'not of the actor\'s host' in key_verifies('https://elsewhere.example/k#main-key', PERSON)[0]
    assert 'no actor document' in key_verifies(f'{ALICE}#main-key', None)[0]
