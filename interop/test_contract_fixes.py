"""What the Mastodon and PeerTube contracts ask of PieFed, against the real servers:

- a comment in a local community reaches Mastodon through the community, which announces the comment's id; its edit
  reaches it as the author's Update, and its removal, by its author or by a moderator, as the author's Delete;
- a report of a Mastodon status files a Mastodon report against its author, with the reason as the comment;
- a report of a PeerTube video files a PeerTube abuse report with the reason.

bob follows the community, so the comment comes to him as the community's boost. Its author is the admin, whom bob
does not follow, so nothing reaches him by another way."""
import os
import uuid

import httpx
import psycopg2
import pytest

from interop.clients import PeerTube, PieFed, tokens, wait_for

pytestmark = pytest.mark.interop

MASTODON_DB = dict(host='mastodon-db', dbname='mastodon', user='mastodon', password='mastodon')
PEERTUBE_DB = dict(host='peertube-db', dbname='peertube', user='peertube', password='peertube')
FIXTURES = os.path.join(os.path.dirname(__file__), '..', 'tests', 'fixtures', 'media')
PIEFED_DB = dict(host='piefed-db', dbname='piefed', user='piefed', password='piefed')


def _rows(database: dict, sql: str, *args) -> list:
    with psycopg2.connect(**database) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()


def _post_of(piefed, url: str):
    """PieFed's post for a remote URL, fetching it; None until the peer serves it."""
    try:
        return piefed.resolve(url).get('post')
    except httpx.HTTPStatusError:
        return None


@pytest.fixture(scope='module')
def admin():
    return PieFed('admin', 'interop-admin-pw')


@pytest.fixture(scope='module')
def bob_follows_microblogs(mastodon):
    community = wait_for(lambda: mastodon.resolve_account('microblogs@piefed.test'))
    mastodon.follow(community['id'])
    wait_for(lambda: mastodon.relationship(community['id'])['following'], timeout=60)
    return community


def _boosted(mastodon, ap_id: str):
    """The status bob's home timeline shows of ap_id, boosted by the community he follows."""
    def find():
        return next((s['reblog'] for s in mastodon.home() if s.get('reblog') and s['reblog']['uri'] == ap_id), None)
    find.__name__ = f'home has a boost of {ap_id}'
    return wait_for(find, timeout=60)


@pytest.fixture
def comment(admin, mastodon, bob_follows_microblogs):
    """The admin's post and comment in microblogs, and the comment as Mastodon shows it."""
    marker = uuid.uuid4().hex[:8]
    post = admin.post(f'Contract {marker}', f'Body {marker}', admin.microblogs_id())['post']
    _boosted(mastodon, post['ap_id'])
    reply = admin.reply(post['id'], f'Comment {marker}')['comment']
    return reply, _boosted(mastodon, reply['ap_id']), marker


def test_a_comment_in_our_community_reaches_mastodon(comment):
    reply, status, marker = comment
    assert f'Comment {marker}' in status['content']
    assert status['account']['acct'] == 'admin@piefed.test'


def test_its_edit_reaches_mastodon(comment, admin, mastodon):
    reply, status, marker = comment
    admin.http.put('/comment', json={'comment_id': reply['id'], 'body': f'Edited {marker}'}).raise_for_status()
    wait_for(lambda: f'Edited {marker}' in (mastodon.status(status['id']) or {}).get('content', ''), timeout=60)


def test_its_authors_delete_reaches_mastodon(comment, admin, mastodon):
    reply, status, marker = comment
    admin.http.post('/comment/delete', json={'comment_id': reply['id'], 'deleted': True}).raise_for_status()
    wait_for(lambda: mastodon.status(status['id']) is None, timeout=60)


def test_a_moderators_removal_reaches_mastodon(admin, piefed, mastodon, bob_follows_microblogs):
    """alice's comment, removed by the admin: Mastodon takes the removal only as alice's own Delete."""
    marker = uuid.uuid4().hex[:8]
    post = admin.post(f'Removal {marker}', f'Body {marker}', admin.microblogs_id())['post']
    _boosted(mastodon, post['ap_id'])
    reply = piefed.reply(post['id'], f'To be removed {marker}')['comment']
    status = _boosted(mastodon, reply['ap_id'])
    admin.http.post('/comment/remove', json={'comment_id': reply['id'], 'removed': True,
                                             'reason': 'off topic'}).raise_for_status()
    wait_for(lambda: mastodon.status(status['id']) is None, timeout=60)


def test_a_report_of_a_mastodon_status_files_a_report_against_its_author(piefed, mastodon, bob_follows_alice):
    """Mastodon files a report only against an account the Flag names, with its `content` as the comment."""
    marker = uuid.uuid4().hex[:8]
    status = mastodon.http.post('/api/v1/statuses', data={'status': f'Reportable {marker}'}).raise_for_status().json()
    found = wait_for(lambda: _post_of(piefed, status['uri']), timeout=60)
    piefed.http.post('/post/report', json={'post_id': found['post']['id'], 'reason': f'Spam {marker}'}
                     ).raise_for_status()
    rows = wait_for(lambda: _rows(MASTODON_DB, 'SELECT r.comment, a.username, r.status_ids FROM reports r JOIN accounts a '
                                  'ON a.id = r.target_account_id WHERE r.comment LIKE %s', f'%{marker}%'), timeout=60)
    comment, target, status_ids = rows[0]
    assert target == 'bob' and int(status['id']) in status_ids, rows


def test_a_report_of_a_peertube_video_files_an_abuse_report(piefed):
    """PeerTube refuses a report without a reason of 2 to 3000 characters in `content`."""
    carol = PeerTube(tokens()['peertube_carol'])
    channel = carol.me()['videoChannels'][0]
    handle = f'{channel["name"]}@peertube.test'
    community = piefed.resolve(f'!{handle}')['community']['community']['id']
    piefed.http.post('/community/follow', json={'community_id': community, 'follow': True}).raise_for_status()
    wait_for(lambda: _rows(PIEFED_DB, 'SELECT 1 FROM community_member WHERE community_id = %s', community), timeout=60)
    marker = uuid.uuid4().hex[:8]
    with open(os.path.join(FIXTURES, 'video_h264.mp4'), 'rb') as f:
        video = carol.http.post('/videos/upload', timeout=120, data={
            'channelId': str(channel['id']), 'name': f'Reportable {marker}', 'privacy': '1'},
            files={'videofile': ('video_h264.mp4', f, 'video/mp4')}).raise_for_status().json()['video']
    url = f'https://peertube.test/videos/watch/{video["uuid"]}'
    found = wait_for(lambda: _post_of(piefed, url), timeout=180, interval=5)
    piefed.http.post('/post/report', json={'post_id': found['post']['id'], 'reason': f'Spam {marker}'}
                     ).raise_for_status()
    wait_for(lambda: _rows(PEERTUBE_DB, 'SELECT reason FROM abuse WHERE reason LIKE %s', f'%{marker}%'), timeout=60)
