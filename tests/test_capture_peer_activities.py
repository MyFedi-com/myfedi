"""interop/capture_peer_activities.py turns what a harness peer sent into a whole recording: the peer's version, the
actors it served and the steps.
"""
import json

import pytest

from interop.capture_peer_activities import actor_ids, recording, split

BOB = 'https://mastodon.test/ap/users/1'
CAROL = 'https://peertube.test/accounts/carol'
CHANNEL = 'https://peertube.test/video-channels/carol_channel'


def entry(document):
    """One captured activity, as the harness stores it."""
    return {'document': document, 'result': 'success', 'message': None}


def test_the_actors_are_the_instance_actor_then_each_actor_and_video_owner_once():
    steps = {'Like': [entry({'type': 'Like', 'actor': BOB})], 'Undo': [entry({'type': 'Undo', 'actor': {'id': BOB}})]}
    assert actor_ids('mastodon', steps) == ['https://mastodon.test/actor', BOB]
    video = {'type': 'Video', 'attributedTo': [{'type': 'Person', 'id': CAROL}, {'type': 'Group', 'id': CHANNEL}]}
    steps = {'CreateVideo': [entry({'type': 'Create', 'actor': CHANNEL, 'object': video})],
             'Note': [entry({'type': 'Create', 'actor': CAROL, 'object': {'type': 'Note', 'attributedTo': 'x'}})]}
    assert actor_ids('peertube', steps) == ['https://peertube.test/accounts/peertube', CHANNEL, CAROL]


class Answer:
    """Stands in for an HTTP response: `raise_for_status` and `json` are all `recording` uses."""
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        return self

    def json(self):
        return self.body


def test_a_recording_names_the_peers_version_and_holds_the_actors_it_served():
    links = [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0', 'href': 'https://mastodon.test/nodeinfo/2.0'},
             {'rel': 'https://www.w3.org/ns/activitystreams#Application', 'href': 'https://mastodon.test/actor'}]
    served = {'https://mastodon.test/.well-known/nodeinfo': {'links': links},
              'https://mastodon.test/nodeinfo/2.0': {'software': {'name': 'mastodon', 'version': '5.0.1'}},
              'https://mastodon.test/actor': {'id': 'https://mastodon.test/actor', 'type': 'Application'},
              BOB: {'id': BOB, 'type': 'Person'}}
    asked = []

    def get(url, headers=None):
        asked.append((url, headers))
        return Answer(served[url])

    steps = {'Like': [entry({'type': 'Like', 'actor': BOB})]}
    assert recording('mastodon', steps, get) == {
        'recorded_by': 'interop/capture_peer_activities.py', 'peer': 'mastodon 5.0.1',
        'actors': [served['https://mastodon.test/actor'], served[BOB]], 'steps': steps}
    assert asked[-1] == (BOB, {'Accept': 'application/activity+json'})


def test_split_writes_each_recording_under_the_peer_and_version(tmp_path):
    out = tmp_path / 'out.json'
    out.write_text(json.dumps({'mastodon': {'peer': 'mastodon 5.0.1', 'steps': {}},
                               'peertube': {'peer': 'peertube 9.0.0', 'steps': {}}}))
    written = split(str(out), str(tmp_path))
    assert [path.rsplit('/', 1)[1] for path in written] == ['mastodon-5.0.1.recorded.json',
                                                            'peertube-9.0.0.recorded.json']
    assert json.loads((tmp_path / 'peertube-9.0.0.recorded.json').read_text())['peer'] == 'peertube 9.0.0'


def test_main_splits_without_touching_the_harness(tmp_path, capsys):
    from interop import capture_peer_activities
    out = tmp_path / 'out.json'
    out.write_text(json.dumps({'mastodon': {'peer': 'mastodon 5.0.1'}}))
    capture_peer_activities.main(['--split', str(out), str(tmp_path)])
    assert capsys.readouterr().out.strip().endswith('mastodon-5.0.1.recorded.json')


@pytest.mark.parametrize('name', ['mastodon', 'peertube'])
def test_every_peer_has_an_instance_actor(name):
    assert actor_ids(name, {})[0].startswith(f'https://{name}.test/')


def test_a_fetch_is_signed_so_the_signer_s_public_key_verifies_it():
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    from interop.capture_peer_activities import signature_headers
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    headers = signature_headers(BOB, pem, 'https://piefed.test/actor#main-key', date='Sat, 12 Dec 2026 06:00:00 GMT')
    assert headers['Host'] == 'mastodon.test'
    fields = dict(part.split('=', 1) for part in headers['Signature'].split(','))
    assert fields['keyId'] == '"https://piefed.test/actor#main-key"'
    assert fields['headers'] == '"(request-target) host date"'
    signed = b'(request-target): get /ap/users/1\nhost: mastodon.test\ndate: Sat, 12 Dec 2026 06:00:00 GMT'
    key.public_key().verify(base64.b64decode(fields['signature'].strip('"')), signed, padding.PKCS1v15(),
                            hashes.SHA256())
