"""The PeerTube contract (tests/fixtures/ap_contracts/peertube.json, interop/peertube_rules.py) and its inbox routing
(tests/peertube_inbox.py), tested in two ways. What PeerTube 9.0.0 sent in the interop harness is what another PeerTube
takes, so every recorded document must pass. Then the rules must refuse documents that PeerTube refuses.
"""
import json
from pathlib import Path

import pytest

from interop import peertube_rules
from tests.ap_peer_contract import check, contract
from tests.peertube_inbox import activitypub_content_type, PeerTube, peertube_inbox, peertube_reads, thread, url_valid

RECORDING = json.loads((Path(__file__).parent / 'fixtures' / 'ap_documents' / 'peertube-9.0.0.recorded.json')
                       .read_text())
P, T = 'https://piefed.test', 'https://peertube.test'
CAROL = f'{T}/accounts/carol'


def test_the_contract_file_is_what_the_rules_write():
    """Regenerate the file with `python3 -m interop.peertube_rules`."""
    assert contract('peertube') == json.loads(json.dumps(peertube_rules.contract()))


def harness_kind(url: str) -> str | None:
    """What the harness's PieFed and PeerTube serve, as a PeerTube in the PieFed's place would see it."""
    if url.startswith(f'{P}/c/'):
        return 'Video' if '/p/' in url else 'Group'
    if url.startswith(f'{P}/u/'):
        return 'Person'
    if url.startswith(f'{T}/videos/watch/'):
        return 'Comment' if '/comments/' in url else 'Video'
    if url.startswith(f'{T}/accounts/'):
        return 'Application' if url.endswith('/peertube') else 'Person'
    if url.startswith(f'{T}/video-channels/'):
        return 'Group'
    return None


def harness_author(url: str) -> str | None:
    return CAROL if url.startswith(f'{T}/videos/watch/') else None


STEPS = [(name, index) for name, deliveries in RECORDING['steps'].items() for index in range(len(deliveries))]


@pytest.mark.parametrize('name, index', STEPS)
def test_peertube_takes_what_peertube_sends(name, index):
    document = RECORDING['steps'][name][index]['document']
    # PeerTube answers a follow at the follower's own inbox, and the Follow it answers is the one the follower sent.
    answered = document['object'] if document['type'] == 'Accept' else {}
    server = PeerTube('piefed.test', harness_kind, harness_author, personal=document['type'] == 'Accept',
                      follow=answered.get('id'), follower=answered.get('actor'))
    assert peertube_inbox(document, server) == [], name


def test_peertube_creates_the_actors_it_sent():
    owners = {actor['id']: actor for actor in RECORDING['actors']}
    server = PeerTube('piefed.test', harness_kind, fetch=owners.get)
    for actor in RECORDING['actors']:
        assert peertube_reads(actor, 'Actor', server, actor['id']) == [], actor['id']


ALICE = 'https://piefed.example/u/alice'
VIDEO = 'https://peertube.example/videos/watch/1'
COMMENT = 'https://piefed.example/comment/1'
BOB = 'https://peertube.example/accounts/bob'
FOLLOW = 'https://peertube.example/accounts/bob/follows/1'   # the Follow that bob's PeerTube sent alice
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


def kinds(url: str) -> str | None:
    return {VIDEO: 'Video', 'https://peertube.example/accounts/bob': 'Person', ALICE: 'Person',
            'https://piefed.example/c/books': 'Group', 'https://peertube.example/video-channels/bobs': 'Group',
            'https://peertube.example/videos/watch/1/comments/2': 'Comment', 'https://piefed.example/post/9': 'Page',
            }.get(url)


def holding(url: str) -> str | None:
    """`kinds`, plus our comment as one that PeerTube already holds."""
    return 'Comment' if url == COMMENT else kinds(url)


NOTE = {'id': COMMENT, 'type': 'Note', 'attributedTo': ALICE, 'to': [PUBLIC], 'content': '<p>hello</p>',
        'inReplyTo': VIDEO, 'published': '2026-12-01T12:00:00+00:00'}


def server(documents: dict | None = None, **changes) -> PeerTube:
    values = dict(host='peertube.example', kinds=kinds, fetch=({COMMENT: NOTE} if documents is None else documents).get,
                  authors={'https://peertube.example/videos/watch/1/comments/2': 'https://peertube.example/accounts/bob',
                           COMMENT: ALICE}.get)
    return PeerTube(**dict(values, **changes))


def create(**changes) -> dict:
    note = {key: value for key, value in dict(NOTE, **changes).items() if value is not None}
    return {'id': 'https://piefed.example/activities/create/1', 'type': 'Create', 'actor': ALICE, 'object': note,
            'to': [PUBLIC]}


@pytest.mark.parametrize('document, problem', [
    (create(), None),
    (create(type='Page'), 'matches no variant of CreatedObject'),
    (create(inReplyTo=None), '$.object: matches no variant'),
    (create(inReplyTo=[VIDEO]), '$.object: matches no variant'),
    (create(content=''), 'empty'),
    (create(published='yesterday'), 'not an ISO 8601 date'),
    (create(to=['https://piefed.example/c/books']), 'neither public nor unlisted'),
    (create(to=['as:Public']), None),
    (dict(create(), to=['as:Public']), 'a URL or a list of URLs only'),
    (dict(create(), to=None), 'a URL or a list of URLs only'),
    (dict(create(), id='urn:uuid:1'), 'not a URL PeerTube takes'),
])
def test_a_create(document, problem):
    problems = peertube_inbox(document, server())
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


def test_a_comment_is_fetched_and_walked_to_a_video():
    """PeerTube fetches the comment and walks its parents to a video it can fetch."""
    reply = dict(NOTE, id='https://piefed.example/comment/2', inReplyTo=COMMENT)
    assert thread(reply['id'], server({reply['id']: reply, COMMENT: NOTE}), '$') == []
    on_a_post = dict(NOTE, inReplyTo='https://piefed.example/post/9')
    assert thread(COMMENT, server({COMMENT: on_a_post}), '$') == [
        '$.inReplyTo: https://piefed.example/post/9 is neither a video nor a comment PeerTube can fetch '
        '(VC:81-101, 257-261)']
    assert 'not of the host' in thread(COMMENT, server({COMMENT: dict(NOTE, attributedTo='https://x.example/u/a')}),
                                       '$')[0]
    assert thread(COMMENT, server({COMMENT: dict(NOTE, attributedTo=[ALICE])}), '$')
    assert thread(COMMENT, server({}), '$')
    assert thread(COMMENT, server({COMMENT: {'id': COMMENT, 'type': 'Video'}}), '$') == []


def activity(kind: str, target, **extra) -> dict:
    """An activity by alice, on `target`."""
    return dict({'id': f'https://piefed.example/activities/{kind.lower()}/1', 'type': kind, 'actor': ALICE,
                 'object': target}, **extra)


@pytest.mark.parametrize('document, receiver, problem', [
    (activity('Like', VIDEO), server(), None),
    (activity('Like', 'https://peertube.example/videos/watch/1/comments/2'), server(), 'no video here'),
    (dict(activity('Like', VIDEO), actor='https://piefed.example/c/books'), server(), 'only from an account'),
    (activity('Dislike', VIDEO), server(), None),
    (activity('Undo', activity('Like', VIDEO)), server(), None),
    (activity('Undo', activity('Dislike', VIDEO)), server(), None),
    (activity('Undo', activity('Like', VIDEO, to=None)), server(), '$.object.to'),
    (activity('Undo', 'https://piefed.example/activities/like/1'), server(), 'holds no such rate, share or follow'),
    (activity('Undo', 'https://piefed.example/activities/like/1'),
     server(kinds={'https://piefed.example/activities/like/1': 'Like'}.get), None),
    (activity('Undo', 'https://elsewhere.example/activities/like/1'), server(), 'not of the actor\'s host'),
    (activity('Undo', activity('Like', VIDEO, id='https://elsewhere.example/like/1')), server(),
     'the Like is not of the actor\'s host'),
    (activity('Like', VIDEO, id='https://elsewhere.example/like/1'), server(), '$.id: not of the actor\'s host'),
    (activity('Follow', 'https://peertube.example/video-channels/bobs', id='https://elsewhere.example/f/1'),
     server(), '$.id: not of the actor\'s host'),
    (activity('Undo', activity('Delete', COMMENT)), server(), 'takes no Undo of Delete'),
    (activity('Undo', activity('Follow', 'https://peertube.example/accounts/bob')), server(), None),
    (activity('Undo', activity('Follow', {'id': 'https://peertube.example/accounts/bob'})), server(), None),
    (activity('Follow', 'https://peertube.example/video-channels/bobs'), server(), None),
    (activity('Follow', 'https://piefed.example/c/books'), server(), 'no account or channel here'),
    (activity('Accept', {'type': 'Follow', 'actor': BOB, 'object': ALICE}), server(personal=True, follower=BOB), None),
    (activity('Accept', {'type': 'Follow', 'actor': BOB, 'object': ALICE}), server(follower=BOB),
     'only at the follower\'s own inbox'),
    (activity('Accept', {'type': 'Follow', 'actor': 'https://peertube.example/accounts/carol', 'object': ALICE}), server(personal=True, follower=BOB),
     'does not answer the Follow'),
    (activity('Accept', {'type': 'Like', 'actor': BOB, 'object': ALICE}), server(personal=True, follower=BOB),
     'does not answer the Follow'),
    (activity('Accept', {'id': FOLLOW}), server(personal=True, follow=FOLLOW), None),
    (activity('Reject', FOLLOW), server(personal=True, follow=FOLLOW), None),
    (activity('Reject', 'https://peertube.example/follows/2'), server(personal=True, follow=FOLLOW),
     'does not answer the Follow'),
    (activity('Reject', None), server(personal=True, follow=FOLLOW), 'matches no variant of FollowAnswered'),
    (activity('Flag', VIDEO, content='spam'), server(), None),
    (activity('Flag', VIDEO, summary='spam'), server(), None),   # the reason is the first of content and summary
    (activity('Flag', VIDEO, content='x'), server(), None),   # too short, so PeerTube uses its default reason
    (activity('Flag', [ALICE, VIDEO], content='spam'), server(), None),
    (activity('Flag', [VIDEO], content='spam'), server(), None),
    (activity('Flag', 'https://peertube.example/video-channels/bobs'), server(), None),   # its account
    (activity('Flag', [], content='spam'), server(), 'not one or more URLs'),
    (activity('Flag', ['urn:x'], content='spam'), server(), 'not one or more URLs'),
    (activity('Flag', 'https://piefed.example/post/9', content='spam'), server(),
     'no video, comment, account or channel'),
    (activity('Delete', {'id': COMMENT, 'type': 'Tombstone'}), server(kinds=holding), None),
    (dict(activity('Delete', COMMENT), actor='https://piefed.example/u/carol'), server(kinds=holding), 'is not'),
    (activity('Delete', 'https://piefed.example/comment/7'), server(), 'holds no such'),
    (activity('Delete', ALICE), server(), None),
    (activity('Update', {'id': COMMENT, 'type': 'Note'}), server(), 'matches no variant of UpdatedObject'),
    (activity('Announce', VIDEO), server(), 'takes no Announce from a Person'),
    (dict(activity('Announce', VIDEO), actor='https://piefed.example/c/books'), server(), None),
    (dict(activity('Announce', 'https://piefed.example/post/9'), actor='https://piefed.example/c/books'), server(),
     'shares only videos'),
    (activity('Lock', VIDEO), server(), 'no case for a Lock'),
    (activity('Block', ALICE), server(), 'no case for a Block'),
])
def test_an_activity(document, receiver, problem):
    problems = peertube_inbox(document, receiver)
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


def test_the_signer_must_be_the_actor():
    assert peertube_inbox(create(), server(), signer='https://piefed.example/c/books')[0] == (
        f'$.actor: {ALICE} did not sign it (https://piefed.example/c/books did; P/process.ts:83-90)')


PEM = '-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----\n'
PERSON = {'id': ALICE, 'type': 'Person', 'preferredUsername': 'alice', 'inbox': f'{ALICE}/inbox',
          'publicKey': {'id': f'{ALICE}#main-key', 'owner': ALICE, 'publicKeyPem': PEM}}
GROUP = dict(PERSON, id='https://piefed.example/c/books', type='Group', preferredUsername='books',
             inbox='https://piefed.example/c/books/inbox',
             publicKey={'id': 'https://piefed.example/c/books#main-key', 'owner': 'https://piefed.example/c/books',
                        'publicKeyPem': PEM})

WEBP = {'type': 'Image', 'url': 'https://piefed.example/a.webp'}

@pytest.mark.parametrize('document, problem', [
    (PERSON, None),
    (dict(PERSON, preferredUsername='al ice'), 'not a PeerTube actor name'),
    (dict(PERSON, publicKey=dict(PERSON['publicKey'], owner='https://piefed.example/u/bob')), 'not the actor\'s id'),
    (dict(PERSON, publicKey=dict(PERSON['publicKey'], publicKeyPem='-----BEGIN RSA PUBLIC KEY-----')),
     'not a PEM public key'),
    (dict(PERSON, outbox='/u/alice/outbox'), 'not a URL PeerTube takes'),
    (dict(PERSON, icon={'type': 'Image', 'url': 'https://piefed.example/a.webp'}), None),
    (dict(PERSON, icon={'type': 'Image', 'url': 'https://piefed.example/a.jpeg'}), 'an image PeerTube cannot take'),
    (dict(PERSON, icon={'type': 'Image', 'url': 'https://piefed.example/a.svg', 'mediaType': 'image/svg+xml'}),
     'an image PeerTube cannot take'),
    (dict(GROUP, attributedTo=[{'type': 'Person', 'id': ALICE}]), None),
    (dict(GROUP, attributedTo='https://piefed.example/c/books/moderators'), 'no Person of the Group\'s host'),
    (GROUP, 'names no account'),
    (dict(GROUP, attributedTo=[{'type': 'Person', 'id': ALICE}], name='x' * 121), 'a channel\'s is 1 to 120'),
    # Since PeerTube 9.0.0 collections must be of the actor's host, and an inbox must not be of PeerTube's own.
    (dict(PERSON, outbox='https://other.example/u/alice/outbox'), 'outbox: not of the actor\'s host'),
    (dict(PERSON, followers='https://other.example/u/alice/followers'), 'followers: not of the actor\'s host'),
    (dict(PERSON, inbox='https://peertube.example/inbox'), 'inbox: of PeerTube\'s own host'),
    (dict(PERSON, endpoints={'sharedInbox': 'https://peertube.example/inbox'}), 'sharedInbox: of PeerTube\'s own'),
    (dict(PERSON, inbox='https://relay.example/inbox'), None),
    # Since 9.0.0: the first 10 images, dimensions 0 to 10000, one per width.
    (dict(PERSON, icon=[dict(WEBP, width=w) for w in range(11)]), 'past the first 10: dropped'),
    (dict(PERSON, icon=dict(WEBP, width=10001)), 'an image PeerTube cannot take'),
    (dict(PERSON, icon=dict(WEBP, height='tall')), 'an image PeerTube cannot take'),
    (dict(PERSON, icon=[dict(WEBP, width=50), dict(WEBP, width=50)]), 'a second image 50 width'),
    (dict(PERSON, icon=[WEBP, WEBP]), 'a second image without a width'),
    (dict(PERSON, icon=[dict(WEBP, width=50), dict(WEBP, width=100)]), None),
    # Since 9.0.0 only the first five candidates of the Group's host are fetched.
    (dict(GROUP, attributedTo=[f'https://piefed.example/u/m{n}' for n in range(5)] + [ALICE]),
     'no Person of the Group\'s host'),
    (dict(GROUP, attributedTo=['https://other.example/u/m', ALICE]), None),
    (dict(GROUP, attributedTo=[{'type': 'Person', 'id': 'https://other.example/u/alice'}]),
     'no Person of the Group\'s host'),
])
def test_an_actor(document, problem):
    served = {ALICE: PERSON, 'https://piefed.example/c/books/moderators': {'type': 'OrderedCollection'}}.get
    problems = peertube_reads(document, 'Actor', PeerTube('peertube.example', kinds, fetch=served), document['id'])
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


@pytest.mark.parametrize('fetched, problem', [
    ({COMMENT: NOTE}, None),
    ({COMMENT: dict(NOTE, id='https://other.example/comment/1')}, 'answers an id of another host'),
    ({}, 'gets nothing PeerTube reads'),
    ({COMMENT: dict(NOTE, content='')}, 'empty'),
])
def test_a_create_naming_its_object_by_url_is_fetched(fetched, problem):
    """The object is fetched and checked as an embedded one would be."""
    problems = peertube_inbox(dict(create(), object=COMMENT), server(fetched))
    assert (problems == []) if problem is None else any(problem in found for found in problems), problems


def test_a_create_naming_a_known_video_is_taken():
    assert peertube_inbox(dict(create(), object=VIDEO), server({})) == []


def test_a_comment_past_100000_characters_is_cut():
    assert any('cut to 100000' in problem for problem in peertube_inbox(create(content='x' * 100_001), server()))


@pytest.mark.parametrize('content_type, taken', [
    ('application/activity+json', True), ('application/activity+json; charset=utf-8', True),
    ('application/ld+json; profile="https://www.w3.org/ns/activitystreams"', True),
    ('application/ld+json; profile="https://www.w3.org/ns/activitystreams https://example.com/x"', True),
    ('application/ld+json', False), ('application/json', False), ('text/html', False), ('', False), (None, False),
    ('application/ld+json; profile', False)])
def test_peertube_takes_a_fetched_document_only_of_an_activitypub_type(content_type, taken):
    assert activitypub_content_type(content_type) is taken


def test_an_actor_must_be_of_the_host_it_was_fetched_from():
    assert 'not of the host it was fetched from' in peertube_reads(PERSON, 'Actor', None,
                                                                   'https://other.example/u/alice')[0]


def test_a_webfinger_answer_needs_a_self_link():
    answer = {'links': [{'rel': 'self', 'href': ALICE}]}
    assert peertube_reads(answer, 'Webfinger') == []
    assert peertube_reads({'links': [{'rel': 'alternate', 'href': ALICE}]}, 'Webfinger')


def test_a_collection_count_that_is_no_count_is_counted_0():
    """PeerTube counts such a total as 0; it no longer refuses the actor."""
    assert check({'totalItems': 3}, 'Collection', contract('peertube')) == ([], [])
    assert check({'totalItems': -1}, 'Collection', contract('peertube'))[1]
    assert peertube_reads({'totalItems': 2 ** 31}, 'Collection') == [
        '$.totalItems: past 2147483647: counted 0 (lib/activitypub/crawl.ts:81-85)']


@pytest.mark.parametrize('url, valid', [
    ('https://piefed.example/u/alice', True), ('as:Public', False), ('https://localhost/x', False),
    ('ftp://piefed.example/x', False), ('https://piefed.example/' + 'x' * 2000, False), (None, False)])
def test_what_a_url_is_to_peertube(url, valid):
    assert url_valid(url) is valid


def test_every_type_the_contract_names_is_defined():
    model = contract('peertube')
    primitives = {'Url', 'String', 'Value', 'Option', 'Vec', 'u32'}
    used = set()
    for declared in model['types'].values():
        kinds_used = [f['type'] for f in declared.get('fields', [])] + [
            v['type'] for v in declared.get('variants', []) if 'type' in v] + [declared.get('type', 'Value')]
        for kind in kinds_used:
            used |= set(part for part in kind.replace('<', ',').replace('>', ',').split(',') if part)
    assert used - primitives - set(model['types']) == set()
