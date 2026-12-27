"""Record what Mastodon and PeerTube send PieFed's inbox, for the contract tests that replay it
(tests/test_ap_contract_mastodon_received.py, tests/test_ap_contract_peertube_received.py).

Run in the harness, after `interop/run.sh up`:

    podman-compose -f compose.interop.yaml --profile runner run --rm interop-runner python -m interop.capture_peer_activities > out.json
    python3 -m interop.capture_peer_activities --split out.json tests/fixtures/ap_documents

Each step drives a real Mastodon (bob) or PeerTube (carol) through its API and waits for the activity it sends to
land in PieFed's incoming-activity log, which keeps the whole document while `site.log_activitypub_json` is on (this
turns it on). Prints a JSON object: step name -> the documents logged for it, in order, each with the outcome PieFed
gave it. A step whose activity never arrived maps to an empty list, so a gap shows in the output rather than
stopping the run.

Per peer, the output is a whole recording: the peer's name and version (from its NodeInfo), the actor documents it
served (its instance actor and every actor of a recorded document, with a Video's attributedTo), and the steps.
`--split` writes each to tests/fixtures/ap_documents/<peer>-<version>.recorded.json, where the tests read them."""
import base64
import email.utils
import json
import os
import ssl
import sys
import time
import uuid

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from interop.clients import CA, Mastodon, PeerTube, PieFed, PieFedWeb, tokens, wait_for

PIEFED_DB = dict(host='piefed-db', dbname='piefed', user='piefed', password='piefed')
PEERS = ('https://mastodon.test/', 'https://peertube.test/')
INSTANCE_ACTORS = {'mastodon': 'https://mastodon.test/actor', 'peertube': 'https://peertube.test/accounts/peertube'}
AP_ACCEPT = 'application/activity+json'
PIEFED_ACTOR_KEY = 'https://piefed.test/actor#main-key'   # the instance actor: Site row 1's key (app/federation_urls.py)
FIXTURES = os.path.join(os.path.dirname(__file__), '..', 'tests', 'fixtures', 'media')


def _db(sql, *args):
    """Run one SQL statement in the harness PieFed's database and return its rows, if it has any."""
    import psycopg2   # here: --split runs outside the harness, without the database driver
    with psycopg2.connect(**PIEFED_DB) as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall() if cur.description else None


def _last_log_id():
    """Where the incoming-activity log stands: what comes after it belongs to the step about to run."""
    return _db('SELECT coalesce(max(id), 0) FROM activity_pub_log')[0][0]


def _logged_since(start):
    """What Mastodon and PeerTube sent since log id `start`, in order, each with the outcome PieFed gave it. Other
    senders are left out."""
    rows = _db("SELECT id, activity_json, result, exception_message FROM activity_pub_log "
               "WHERE id > %s AND direction = 'in' AND activity_json IS NOT NULL ORDER BY id", start)
    found = []
    for _id, document, result, message in rows:
        document = json.loads(document)
        actor = document.get('actor') if isinstance(document, dict) else None
        actor = actor.get('id') if isinstance(actor, dict) else actor
        if isinstance(actor, str) and actor.startswith(PEERS):
            found.append({'document': document, 'result': result, 'message': message})
    return found


class Recorder:
    """Collects one peer's steps, by name. A step that fails is recorded with whatever arrived, and the run goes on."""
    def __init__(self):
        self.steps = {}

    def step(self, name, action, wanted, timeout=90):
        """Do the action; record what arrived until a document for which `wanted` is true has."""
        start = _last_log_id()
        try:
            action()
            wait_for(lambda: any(wanted(entry['document']) for entry in _logged_since(start)), timeout=timeout)
        except Exception as e:
            print(f'capture: {name}: {type(e).__name__}: {e}', file=sys.stderr)
        time.sleep(2)   # what the peer sends with it (an Announce after a Create) lands too
        self.steps[name] = _logged_since(start)
        print(f'capture: {name}: {len(self.steps[name])} logged', file=sys.stderr)


def _typed(kind, inner=None):
    """A test for Recorder.step: a document of type `kind`, holding an object of type `inner` if that is given."""
    def wanted(document):
        if document.get('type') != kind:
            return False
        if inner is None:
            return True
        obj = document.get('object')
        return isinstance(obj, dict) and obj.get('type') == inner
    return wanted


def _http(token, base):
    """A signed-in API client for the calls interop.clients does not offer."""
    return httpx.Client(base_url=base, verify=ssl.create_default_context(cafile=CA), timeout=30,
                        headers={'Authorization': f'Bearer {token}'})


def capture_mastodon(record: Recorder, piefed: PieFed):
    """Drive bob through everything Mastodon sends a PieFed member, community and post. The order matters: later steps
    use the follows, the reply and the mention that earlier ones made."""
    bob = Mastodon(tokens()['mastodon_bob'])
    api = _http(tokens()['mastodon_bob'], 'https://mastodon.test/api/v1')
    alice = bob.resolve_account('alice@piefed.test')
    microblogs = bob.resolve_account('microblogs@piefed.test')
    bob_on_piefed = piefed.resolve('@bob@mastodon.test')['person']['person']['id']
    marker = uuid.uuid4().hex[:8]

    bob.unfollow(alice['id'])
    time.sleep(3)
    record.step('FollowPerson', lambda: bob.follow(alice['id']), _typed('Follow'))
    record.step('UndoFollowPerson', lambda: bob.unfollow(alice['id']), _typed('Undo', 'Follow'))
    bob.follow(alice['id'])
    record.step('FollowGroup', lambda: bob.follow(microblogs['id']), _typed('Follow'))
    record.step('UndoFollowGroup', lambda: bob.unfollow(microblogs['id']), _typed('Undo', 'Follow'))

    post = piefed.post(f'Capture {marker}', f'Body {marker}', piefed.microblogs_id())['post']
    status = wait_for(lambda: bob.search_status(post['ap_id']))
    reply = {}
    record.step('CreateNoteReply', lambda: reply.update(bob.reply(status['id'], f'@alice@piefed.test reply {marker}')),
                _typed('Create', 'Note'))
    record.step('UpdateNoteReply', lambda: api.put(f'/statuses/{reply["id"]}', data={
        'status': f'@alice@piefed.test edited reply {marker}'}).raise_for_status(), _typed('Update', 'Note'))
    record.step('LikePost', lambda: bob.favourite(status['id']), _typed('Like'))
    record.step('UndoLikePost', lambda: api.post(f'/statuses/{status["id"]}/unfavourite').raise_for_status(),
                _typed('Undo', 'Like'))
    record.step('AnnouncePost', lambda: bob.reblog(status['id']), _typed('Announce'))
    record.step('UndoAnnouncePost', lambda: api.post(f'/statuses/{status["id"]}/unreblog').raise_for_status(),
                _typed('Undo', 'Announce'))
    record.step('DeleteNoteReply', lambda: api.delete(f'/statuses/{reply["id"]}').raise_for_status(),
                _typed('Delete'))

    mention = {}
    record.step('CreateNoteMention', lambda: mention.update(api.post('/statuses', data={
        'status': f'@alice@piefed.test a mention {marker}'}).raise_for_status().json()), _typed('Create', 'Note'))
    record.step('CreateNoteDirect', lambda: api.post('/statuses', data={
        'status': f'@alice@piefed.test a direct message {marker}', 'visibility': 'direct'}).raise_for_status(),
        _typed('Create', 'Note'))

    piefed.follow_user(bob_on_piefed)
    wait_for(lambda: _db("SELECT 1 FROM user_follower uf WHERE uf.remote_user_id = %s AND NOT uf.is_inward "
                         "AND uf.is_accepted", bob_on_piefed), timeout=60)
    question = {}
    record.step('CreateQuestion', lambda: question.update(api.post('/statuses', json={
        'status': f'A poll {marker}', 'poll': {'options': ['yes', 'no'], 'expires_in': 3600}}).raise_for_status().json()),
        _typed('Create', 'Question'))
    record.step('CreateNotePublic', lambda: api.post('/statuses', data={'status': f'A status {marker}'}).raise_for_status(),
                _typed('Create', 'Note'))
    record.step('UpdatePerson', lambda: api.patch('/accounts/update_credentials', data={
        'note': f'Profile {marker}'}).raise_for_status(), _typed('Update', 'Person'))
    record.step('RejectFollow', lambda: bob.remove_follower(
        bob.resolve_account('alice@piefed.test')['id']), _typed('Reject'))
    record.step('Flag', lambda: api.post('/reports', data={
        'account_id': alice['id'], 'status_ids[]': status['id'], 'comment': f'Report {marker}',
        'forward': 'true'}).raise_for_status(), _typed('Flag'))
    record.step('BlockPerson', lambda: api.post(f'/accounts/{alice["id"]}/block').raise_for_status(), _typed('Block'))
    record.step('UndoBlockPerson', lambda: api.post(f'/accounts/{alice["id"]}/unblock').raise_for_status(),
                _typed('Undo', 'Block'))
    record.step('DeleteNoteMention', lambda: api.delete(f'/statuses/{mention["id"]}').raise_for_status(),
                _typed('Delete'))


def capture_peertube(record: Recorder, piefed: PieFed):
    """Drive carol through what PeerTube sends a followed community, then what her own channel sends its followers. It
    uploads a video to PieFed and one to PeerTube."""
    carol = PeerTube(tokens()['peertube_carol'])
    api = _http(tokens()['peertube_carol'], 'https://peertube.test/api/v1')
    channel = carol.me()['videoChannels'][0]
    marker = uuid.uuid4().hex[:8]

    carol.unsubscribe('vc_media@piefed.test')
    time.sleep(3)
    record.step('FollowGroup', lambda: carol.subscribe('vc_media@piefed.test'), _typed('Follow'))

    from interop.test_media_pipeline import _upload   # here: importing a test module at the top registers its marks
    alice_web = PieFedWeb('alice', 'interop-alice-pw')
    _url, post_id, _media = _upload(alice_web, 'vc_media', 'video', 'video_h264.mp4', 'video/mp4',
                                    title=f'capture video {marker}')
    ap_id = _db('SELECT ap_id FROM post WHERE id = %s', post_id)[0][0]
    video = wait_for(lambda: api.get('/search/videos', params={'search': ap_id}).raise_for_status().json()['data'],
                     timeout=120)[0]
    record.step('LikeVideo', lambda: carol.rate(video['uuid'], 'like'), _typed('Like'))
    record.step('DislikeVideo', lambda: carol.rate(video['uuid'], 'dislike'), _typed('Dislike'))
    record.step('UndoDislikeVideo', lambda: carol.rate(video['uuid'], 'none'), _typed('Undo'))
    comment = {}
    record.step('CreateNoteComment', lambda: comment.update(api.post(f'/videos/{video["uuid"]}/comment-threads', json={
        'text': f'A comment {marker}'}).raise_for_status().json()['comment']), _typed('Create', 'Note'))
    record.step('DeleteNoteComment', lambda: api.delete(
        f'/videos/{video["uuid"]}/comments/{comment["id"]}').raise_for_status(), _typed('Delete'))
    record.step('UndoFollowGroup', lambda: carol.unsubscribe('vc_media@piefed.test'), _typed('Undo', 'Follow'))

    handle = f'{channel["name"]}@peertube.test'
    community = piefed.resolve(f'!{handle}')['community']['community']['id']
    piefed.http.post('/community/follow', json={'community_id': community, 'follow': True}).raise_for_status()
    wait_for(lambda: _db('SELECT 1 FROM community_member WHERE community_id = %s', community), timeout=60)
    uploaded = {}

    def upload():
        with open(os.path.join(FIXTURES, 'video_h264.mp4'), 'rb') as f:
            uploaded.update(api.post('/videos/upload', data={
                'channelId': str(channel['id']), 'name': f'PeerTube video {marker}', 'privacy': '1'},
                files={'videofile': ('video_h264.mp4', f, 'video/mp4')}).raise_for_status().json()['video'])
    record.step('CreateVideo', upload, lambda d: d.get('type') in ('Create', 'Announce'), timeout=180)
    record.step('UpdateVideo', lambda: api.put(f'/videos/{uploaded["uuid"]}', json={
        'name': f'PeerTube video renamed {marker}'}).raise_for_status(), _typed('Update', 'Video'), timeout=120)
    own_comment = {}
    record.step('CreateNoteOwnVideo', lambda: own_comment.update(api.post(
        f'/videos/{uploaded["uuid"]}/comment-threads', json={'text': f'On my video {marker}'}).raise_for_status()
        .json()['comment']), _typed('Create', 'Note'))
    record.step('UpdateGroup', lambda: api.put(f'/video-channels/{channel["name"]}', json={
        'description': f'Channel {marker}'}).raise_for_status(), _typed('Update', 'Group'))
    record.step('UpdatePerson', lambda: api.put('/users/me', json={
        'description': f'Account {marker}'}).raise_for_status(), _typed('Update', 'Person'))
    record.step('DeleteVideo', lambda: api.delete(f'/videos/{uploaded["uuid"]}').raise_for_status(), _typed('Delete'))


def actor_ids(name: str, steps: dict) -> list[str]:
    """The instance actor, then each actor of a recorded document and the attributedTo of a Video, in order."""
    ids = [INSTANCE_ACTORS[name]]
    for entries in steps.values():
        for entry in entries:
            document = entry['document']
            found = [document.get('actor')]
            inner = document.get('object')
            if isinstance(inner, dict) and inner.get('type') == 'Video':
                found += inner.get('attributedTo') or []
            for actor in found:
                actor = actor.get('id') if isinstance(actor, dict) else actor
                if isinstance(actor, str) and actor not in ids:
                    ids.append(actor)
    return ids


def signature_headers(url: str, private_key_pem: str, key_id: str, date: str | None = None) -> dict:
    """An HTTP signature (draft-cavage, rsa-sha256) over a GET's request target, host and date."""
    _scheme, _, host, path = url.split('/', 3)
    date = date or email.utils.formatdate(usegmt=True)
    signed = f'(request-target): get /{path}\nhost: {host}\ndate: {date}'
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    signature = base64.b64encode(key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()
    return {'Host': host, 'Date': date, 'Signature': f'keyId="{key_id}",algorithm="rsa-sha256",'
                                                     f'headers="(request-target) host date",signature="{signature}"'}


def signed_get():
    """A GET signed as PieFed's instance actor, as PieFed fetches: Mastodon serves an account only to a signed fetch
    unless its admin turned that off (authorized_fetch_helper.rb:4-21)."""
    client = httpx.Client(verify=ssl.create_default_context(cafile=CA), timeout=30)
    private_key = _db('SELECT private_key FROM site WHERE id = 1')[0][0]

    def get(url, headers=None):
        return client.get(url, headers=dict(headers or {}, **signature_headers(url, private_key, PIEFED_ACTOR_KEY)))
    return get


def recording(name: str, steps: dict, get=None) -> dict:
    """One peer's whole recording: its name and version, the actor documents it serves now, and the steps."""
    get = get or signed_get()
    base = INSTANCE_ACTORS[name].split('/', 3)[:3]
    links = get('/'.join(base) + '/.well-known/nodeinfo').raise_for_status().json()['links']
    schema = next(link['href'] for link in links if 'nodeinfo.diaspora.software/ns/schema/' in link.get('rel', ''))
    version = get(schema).raise_for_status().json()['software']['version']
    actors = [get(url, headers={'Accept': AP_ACCEPT}).raise_for_status().json() for url in actor_ids(name, steps)]
    return {'recorded_by': 'interop/capture_peer_activities.py', 'peer': f'{name} {version}', 'actors': actors,
            'steps': steps}


def split(out_path: str, directory: str) -> list[str]:
    """Write each peer's recording to <directory>/<peer>-<version>.recorded.json; answer the paths written."""
    with open(out_path) as handle:
        recordings = json.load(handle)
    written = []
    for recorded in recordings.values():
        path = os.path.join(directory, recorded['peer'].replace(' ', '-') + '.recorded.json')
        with open(path, 'w') as handle:
            json.dump(recorded, handle, indent=1)
            handle.write('\n')
        written.append(path)
    return written


def main(argv=None):
    """Record both peers and print the result, or with `--split` divide a printed result into the fixture files."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--split']:
        for path in split(*argv[1:3]):
            print(path)
        return
    _db('UPDATE site SET log_activitypub_json = true')
    piefed = PieFed('alice', 'interop-alice-pw')
    out = {}
    for name, capture in (('mastodon', capture_mastodon), ('peertube', capture_peertube)):
        record = Recorder()
        capture(record, piefed)
        out[name] = recording(name, record.steps)
    json.dump(out, sys.stdout, indent=1)


if __name__ == '__main__':
    main()
