"""The client-app harness's PieFed world, made through PieFed's API, its web forms and its database on the fresh PieFed
each run starts with (run.sh's fresh_piefed): among the rest, dora's community `apps`, with a post the apps must show,
which alice (the account the apps log in as) has joined; dora's photo; tess's video on tube.test; the podcast episode
in pod_media.

Every test starts from the same state and leaves nothing behind. Once the world is made,
`baseline` snapshots PieFed (stack_state.py); `clean_state`, around every test, restores it before the test and again in
its teardown, and checks the restore. On the emulator, `device` takes away, before and after each test, every app
installed since the session began, Chrome's data and the media a driver pushed."""
import os
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
import ssl
import struct
import time
import zlib

import httpx
import pytest

from interop.apps import stack_state
from interop.apps.android_device import Device
from interop.apps.matrix import RESULTS
from interop.clients import CA, PieFed, PieFedWeb, form_errors, wait_for

ALICE = ('alice', 'interop-alice-pw')
DORA = ('dora', 'interop-dora-pw')
FINN = ('finn', 'interop-finn-pw')
GUS = ('gus', 'interop-gus-pw')
COMMUNITY = 'apps'
SEED_TITLE = 'Interop apps: a post every app must show'
# Pixelfed's app shows a profile's photos alone, by pf_type: dora needs a photo post
PHOTO_TITLE = 'Interop apps photo'
# piefed.test is private: the apps with no account browse this public domain
TUBE, TESS = 'tube.test', ('tess', 'interop-tess-pw')
TUBE_TITLE = 'Interop apps video'
VIDEO_FIXTURE = '/app/tests/fixtures/media/video_720p.mp4'   # 720p: PieFed makes 480p and 360p renditions of it
EPISODE = 'Interop apps episode'
EPISODE_FIXTURE = '/app/tests/fixtures/media/audio.mp3'
NS = {'itunes': 'http://www.itunes.com/dtds/podcast-1.0.dtd'}
RUN = os.environ.get('APPS_RUN_ID') or time.strftime('%Y%m%d%H%M%S')
# None of what follows is in the community apps, and no title shares a word with SEED_TITLE: the first steps find the
# seeded post by search and on apps' first screen
MORE = 'apps_more'
DORA_COMMENT = "Harness: dora's comment"
ALICE_COMMENT = "Harness: alice's comment"
DORA_REPLY = "Harness: dora's reply to alice"
MESSAGE = 'Harness: a message for alice'
GALLERY_TITLE = 'Harness gallery'
POLL_TITLE = 'Harness poll'
EVENT_TITLE = 'Harness event'
NSFW_TITLE = 'Harness NSFW'
FLAIR, FLAIR_TITLE = 'Harness flair', 'Harness flaired'
JOIN_COMMUNITY, JOIN_TITLE = 'apps_join', 'Harness joinable'
MOD_COMMUNITY, MOD_TITLE = 'apps_mod', 'Harness removable'
MICRO_TITLE = 'Harness microblog #interopapps'
HASHTAG = 'interopapps'
QUOTE_TITLE = 'Harness quote'
FINN_PHOTO = 'Harness finn photo'
GUS_TITLE = 'Harness gus'
FEED, TOPIC = 'apps-feed', 'apps-topic'


def _community(piefed, name=COMMUNITY):
    """The community `name` as the API shows it to `piefed`'s account; None if there is none."""
    found = piefed.http.get('/community', params={'name': name})
    return found.json()['community_view']['community'] if found.status_code == 200 else None


def _post_titled(piefed, community_id, title):
    """The live post titled so in the community, as the API shows it to `piefed`'s account. Found by the database: the
    API's lists leave out what the account hides (an NSFW post, by default), and a second session would seed it again."""
    import psycopg
    with psycopg.connect(stack_state.DSN, autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute('SELECT id FROM post WHERE community_id = %s AND title = %s AND deleted = false ORDER BY id LIMIT 1',
                       (community_id, title))
        row = cursor.fetchone()
    return piefed.get_post(row[0])['post'] if row else None


@pytest.fixture(scope='session')
def world():
    """Made the first time, found again after: run.sh runs the web apps and the Android apps as two sessions against
    one PieFed (web first, before the emulator boots), and the second must not make a second community or seed."""
    alice, dora = _signed_in(ALICE), _signed_in(DORA)
    community = _community(dora)
    if community is None:
        dora.http.post('/community', json={'name': COMMUNITY, 'title': 'Interop apps',
                                           'description': 'Third-party app checks'}).raise_for_status()
        community = wait_for(lambda: _community(dora))
    seed = _post_titled(dora, community['id'], SEED_TITLE) \
        or dora.post(SEED_TITLE, 'Seeded by interop/apps/conftest.py.', community['id'])['post']
    # dora's photo is a microblog post, as a Pixelfed member's photos are: a profile shows microblog posts alone unless
    # its owner opts in to the rest (profile privacy), and the photo apps open it from her profile
    microblogs = dora.microblogs_id()
    photo = _post_titled(dora, microblogs, PHOTO_TITLE)
    if photo is None:
        uploaded = dora.http.post('/upload/image', files={'file': ('photo.png', png(), 'image/png')})
        photo = dora.post(PHOTO_TITLE, '', microblogs, url=uploaded.raise_for_status().json()['url'])['post']
    # a link to the picture until PieFed's media pipeline makes it an image post: the baseline must hold the image post,
    # or every restore puts back the link, which no photo app's grid shows
    wait_for(lambda: dora.get_post(photo['id'])['post']['post_type'] == 'Image', timeout=180, interval=2)
    alice.http.post('/community/follow', json={'community_id': community['id'], 'follow': True}).raise_for_status()
    world = {'alice': alice, 'dora': dora, 'community': community, 'seed': seed, 'photo': photo}
    world.update(_features_world(alice, dora, seed))
    return world


def _signed_in(account, timeout: float = 180.0) -> PieFed:
    """A PieFed client signed in as `account`, once PieFed answers: Caddy says 502 while PieFed's web container is
    still starting after run.sh's fresh_piefed."""
    def attempt():
        try:
            return PieFed(*account)
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (502, 503, 504):
                return None
            raise
        except httpx.TransportError:
            return None
    return wait_for(attempt, timeout=timeout, interval=3)


def user_id(piefed, name):
    """A PieFed account's id, by its user name."""
    return piefed.http.get('/user', params={'username': name}).raise_for_status().json()['person_view']['person']['id']


def _comment_by(piefed, post_id, text):
    """The comment on a post whose text is exactly `text`, or None: how a second session finds what the first one made.
    """
    replies = piefed.http.get('/comment/list', params={'post_id': post_id, 'limit': 50, 'sort': 'New'})
    return next((c['comment'] for c in replies.raise_for_status().json()['comments'] if c['comment']['body'] == text), None)


def _community_named(piefed, name, title):
    """The community `name`, made the first time."""
    found = _community(piefed, name)
    if found is None:
        piefed.http.post('/community', json={'name': name, 'title': title, 'description': 'Interop apps'}) \
            .raise_for_status()
        found = wait_for(lambda: _community(piefed, name))
    return found


def _upload(piefed, name, width=64, height=48):
    """A plain picture uploaded as `piefed`'s account; its URL."""
    uploaded = piefed.http.post('/upload/image', files={'file': (name, png(width, height), 'image/png')})
    return uploaded.raise_for_status().json()['url']


def _features_world(alice, dora, seed) -> dict:
    """What the steps beyond the first three need (features.json), made once, found again after: comments on the
    seeded post, a reply and a message waiting for alice, and in apps_more (which alice has not joined) a gallery, a
    poll, an event, an NSFW post and a post with flair; a community alice has not joined, one she moderates, finn's
    microblog post with a hashtag (alice follows finn), and apps_more in a feed and a topic. The ids of what a step acts
    on are in the world it returns."""
    found = {}
    found['dora_comment'] = _comment_by(dora, seed['id'], DORA_COMMENT) or dora.reply(seed['id'], DORA_COMMENT)['comment']
    mine = _comment_by(alice, seed['id'], ALICE_COMMENT) or alice.reply(seed['id'], ALICE_COMMENT)['comment']
    found['alice_comment'] = mine
    found['dora_reply'] = _comment_by(dora, seed['id'], DORA_REPLY) \
        or dora.reply(seed['id'], DORA_REPLY, parent_id=mine['id'])['comment']
    found['alice_id'], found['dora_id'], found['finn_id'], found['gus_id'] = \
        (user_id(dora, name) for name in ('alice', 'dora', 'finn', 'gus'))
    sent = dora.http.get('/private_message/list', params={'limit': 50}).raise_for_status().json()['private_messages']
    if not any(pm['private_message']['content'] == MESSAGE for pm in sent):
        dora.http.post('/private_message', json={'recipient_id': found['alice_id'], 'content': MESSAGE}) \
            .raise_for_status()
    tomorrow = datetime.now(UTC).replace(tzinfo=None, hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
    stamp = lambda moment: moment.strftime('%Y-%m-%dT%H:%M:%S.000000Z')   # noqa: E731
    posts = {
        'gallery': (GALLERY_TITLE, lambda: {'gallery': [{'url': _upload(finn, 'one.png'), 'alt_text': 'first'},
                                                        {'url': _upload(finn, 'two.png', 48, 64), 'alt_text': 'second'}]}),
        'poll': (POLL_TITLE, lambda: {'poll': {'mode': 'single', 'subscribe': False, 'end_poll': stamp(tomorrow + timedelta(days=6)),
                                               'choices': [{'id': 1, 'choice_text': 'Yes', 'sort_order': 0},
                                                           {'id': 2, 'choice_text': 'No', 'sort_order': 1}]}}),
        'event': (EVENT_TITLE, lambda: {'event': {'start': stamp(tomorrow), 'end': stamp(tomorrow + timedelta(hours=2)),
                                                  'timezone': 'UTC', 'join_mode': 'free'}}),
        'nsfw': (NSFW_TITLE, lambda: {'nsfw': True}),
        'flair_post': (FLAIR_TITLE, dict),
    }
    more = _community_named(dora, MORE, 'Harness more')
    found['more'], cid = more, more['id']
    finn = _signed_in(FINN)   # the gallery is finn's: dora's profile grid shows her photo first (the Pixelfed apps)
    finn.http.post('/community/follow', json={'community_id': cid, 'follow': True}).raise_for_status()
    found['event_start'] = stamp(tomorrow).replace('Z', '+00:00')
    for key, (title, extra) in posts.items():
        author = finn if key == 'gallery' else dora
        found[key] = _post_titled(author, cid, title) or author.post(title, 'Seeded by interop/apps/conftest.py.', cid,
                                                                     **extra())['post']
    flairs = dora.http.get('/community', params={'id': cid}).raise_for_status().json()['community_view']
    flair = next((f for f in flairs.get('flair_list') or [] if f['flair_title'] == FLAIR), None)
    if flair is None:
        flair = dora.http.post('/community/flair', json={'community_id': cid, 'flair_title': FLAIR}).raise_for_status().json()
    dora.http.post('/post/assign_flair', json={'post_id': found['flair_post']['id'], 'flair_id_list': [flair['id']]}) \
        .raise_for_status()
    gus = _signed_in(GUS)
    gus.http.post('/community/follow', json={'community_id': cid, 'follow': True}).raise_for_status()
    found['gus_post'] = _post_titled(gus, cid, GUS_TITLE) or gus.post(GUS_TITLE, 'Seeded by interop/apps/conftest.py.',
                                                                       cid)['post']
    join = _community_named(dora, JOIN_COMMUNITY, 'Interop apps to join')
    found['join_community'] = join
    found['join_post'] = _post_titled(dora, join['id'], JOIN_TITLE) or dora.post(JOIN_TITLE, '', join['id'])['post']
    moderated = _community_named(alice, MOD_COMMUNITY, 'Interop apps alice moderates')
    found['mod_community'] = moderated
    dora.http.post('/community/follow', json={'community_id': moderated['id'], 'follow': True}).raise_for_status()
    found['mod_post'] = _post_titled(dora, moderated['id'], MOD_TITLE) or dora.post(MOD_TITLE, '', moderated['id'])['post']
    microblogs = finn.microblogs_id()
    found['finn'] = finn
    # his photo first, his text post after it: the Mastodon apps' home timelines lead with the text post
    found['finn_photo'] = _post_titled(finn, microblogs, FINN_PHOTO) \
        or finn.post(FINN_PHOTO, '', microblogs, url=_upload(finn, 'finn.png', 96, 96))['post']
    wait_for(lambda: finn.get_post(found['finn_photo']['id'])['post']['post_type'] == 'Image', timeout=180, interval=2)
    found['micro'] = _post_titled(finn, microblogs, MICRO_TITLE) \
        or finn.post(MICRO_TITLE, f'Seeded by interop/apps/conftest.py. #{HASHTAG}', microblogs)['post']
    alice.follow_user(found['finn_id'])
    dora_microblogs = dora.microblogs_id()
    found['quote'] = _post_titled(dora, dora_microblogs, QUOTE_TITLE) \
        or dora.post(QUOTE_TITLE, 'Seeded by interop/apps/conftest.py: it quotes the seeded post.', dora_microblogs)['post']
    _quotes(found['quote']['id'], seed['id'])
    _feed_and_topic(cid)
    _show_nsfw_blurred(found['alice_id'])
    return found


def _quotes(post: int, quoted: int) -> None:
    """`post` made a quote of `quoted`: PieFed shows the quotes that arrive from other servers, and its members
    write none, so the harness sets the quoted id as an inbound quote has it."""
    import psycopg
    with psycopg.connect(stack_state.DSN, autocommit=True) as connection:
        connection.execute('UPDATE post SET quote_ap_id = (SELECT ap_id FROM post WHERE id = %s) WHERE id = %s',
                           (quoted, post))


def _show_nsfw_blurred(user: int) -> None:
    """alice sees NSFW posts blurred (hide_nsfw 2), as a member who opted in does: a new account hides them
    completely, and the nsfw step looks for one behind its warning."""
    import psycopg
    with psycopg.connect(stack_state.DSN, autocommit=True) as connection:
        connection.execute('UPDATE "user" SET hide_nsfw = 2 WHERE id = %s', (user,))


def _feed_and_topic(community_id: int) -> None:
    """apps_more in the feed and topic seed_piefed.py made: no API adds a community to either (an admin's form does)."""
    import psycopg
    with psycopg.connect(stack_state.DSN, autocommit=True) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM feed WHERE machine_name = %s", (FEED,))
        feed = cursor.fetchone()[0]
        cursor.execute("INSERT INTO feed_item (feed_id, community_id) SELECT %s, %s WHERE NOT EXISTS "
                       "(SELECT 1 FROM feed_item WHERE feed_id = %s AND community_id = %s)",
                       (feed, community_id, feed, community_id))
        cursor.execute("UPDATE feed SET num_communities = (SELECT count(*) FROM feed_item WHERE feed_id = %s) "
                       "WHERE id = %s", (feed, feed))
        cursor.execute("SELECT id FROM topic WHERE machine_name = %s", (TOPIC,))
        topic = cursor.fetchone()[0]
        cursor.execute("UPDATE community SET topic_id = %s WHERE id = %s", (topic, community_id))
        cursor.execute("UPDATE topic SET num_communities = (SELECT count(*) FROM community WHERE topic_id = %s) "
                       "WHERE id = %s", (topic, topic))


@pytest.fixture(scope='session')
def baseline(world):
    """PieFed once the session's world is made, the video transcoded and the episode in its feed: what every test
    starts from and is put back to."""
    world['video'] = tube_video()
    tess_avatar()
    world['podcast_feed'] = podcast_feed()
    return stack_state.take()


@pytest.fixture(autouse=True)
def clean_state(baseline):
    """PieFed as `baseline` before the test and again after it, whatever the test did or left half done."""
    stack_state.restore(baseline)
    yield
    stack_state.restore(baseline)


def png(width: int = 64, height: int = 48) -> bytes:
    """A plain blue PNG, made without an imaging library (the apps runner has none)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    rows = b''.join(b'\x00' + b'\x30\x60\xc0' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def status_id(post: dict) -> str:
    """The Mastodon status id PieFed gives a post from the alpha API (app/mastodon/ids.py): the second since 2000 it
    was posted, above the table bit (0: a post) and its row id."""
    published = datetime.fromisoformat(post['published'].rstrip('Z'))
    return str(int((published - datetime(2000, 1, 1)).total_seconds()) << 32 | post['id'])


def loose(text: str) -> re.Pattern:
    """`text` as a pattern that also matches it as PieFed renders it: an apostrophe becomes a typographic one (’) in
    a post's or comment's HTML, which a Mastodon app shows as it is."""
    return re.compile(re.escape(text).replace("'", "['’]"))


def marker(app: str) -> str:
    """A string unique to this app in this run, for the app to post and the test to find."""
    return f'interop-{app}-{RUN}'


def find_comment(piefed: PieFed, post_id: int, text: str, timeout: float = 30.0):
    """Wait for the comment holding `text` on a post: the proof that an app's reply reached PieFed."""
    def look():
        replies = piefed.http.get('/comment/list', params={'post_id': post_id, 'limit': 50, 'sort': 'New'})
        return next((c for c in replies.raise_for_status().json()['comments'] if text in c['comment']['body']), None)
    return wait_for(look, timeout=timeout)


def find_post(piefed: PieFed, community_id: int, text: str, timeout: float = 30.0):
    """Wait for the post whose title holds `text` in a community: the proof that an app's post reached PieFed."""
    def look():
        posts = piefed.http.get('/post/list', params={'community_id': community_id, 'sort': 'New', 'limit': 50})
        return next((p for p in posts.raise_for_status().json()['posts'] if text in p['post']['title']), None)
    return wait_for(look, timeout=timeout)


@pytest.fixture(scope='session')
def emulator():
    """The emulator (android_device.py), connected on first use (a web-only run never touches adb), and the apps it
    had when the session began."""
    found = Device()
    found.session_packages = set(found.adb.list_packages())
    return found


@pytest.fixture
def device(emulator):
    """The emulator for one test: before it and in its teardown, every app installed since the session began is
    uninstalled (with its data and accounts), and Chrome's data and the pushed media are taken away."""
    emulator.reset(emulator.session_packages)
    yield emulator
    emulator.reset(emulator.session_packages)


@pytest.fixture(scope='session')
def tmp_results():
    """Where screenshots of a failing step go, beside the results."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    return RESULTS


@pytest.fixture(scope='session')
def http():
    """A plain client for piefed.test, as an app with no account sees it."""
    return httpx.Client(base_url='https://piefed.test', verify=ssl.create_default_context(cafile=CA), timeout=15)


def _listed_video(http):
    """TUBE_TITLE as PeerTube's API lists it, or None while it is not listed."""
    found = http.get('/api/v1/videos', params={'sort': '-publishedAt', 'count': 100}).raise_for_status().json()
    return next((video for video in found['data'] if video['name'] == TUBE_TITLE), None)


def tube_video() -> dict:
    """TUBE_TITLE on tube.test, as PeerTube's API shows it: uploaded by tess to her community the first time, then
    reused. Listed once PieFed's media pipeline has made it ready; returned once its renditions and HLS copies are
    listed too."""
    with httpx.Client(base_url=f'https://{TUBE}', verify=ssl.create_default_context(cafile=CA), timeout=15) as http:
        video = _listed_video(http)
        if video is None:
            r = PieFedWeb(*TESS, host=TUBE).submit_media('tube', 'video', TUBE_TITLE, VIDEO_FIXTURE, 'video/mp4')
            assert r.status_code == 302, f'upload answered {r.status_code}: {form_errors(r.text)}'
            video = wait_for(lambda: _listed_video(http), timeout=120, interval=2)
        return wait_for(lambda: _with_renditions(http, video['id']), timeout=180, interval=2)


def tess_avatar() -> None:
    """tess with an avatar, as an uploader has: P2Play reads an account's first avatar unguarded and stops on one
    with none (its AccountBanner), as it would against PeerTube itself."""
    tess = PieFed(*TESS, host=TUBE)
    uploaded = tess.http.post('/upload/user_image', files={'file': ('tess.png', png(96, 96), 'image/png')})
    tess.http.put('/user/save_user_settings', json={'avatar': uploaded.raise_for_status().json()['url']}) \
        .raise_for_status()


def _with_renditions(http, video_id):
    """The video once its renditions are listed and its HLS copies offered (the stack offers HLS)."""
    video = http.get(f'/api/v1/videos/{video_id}').raise_for_status().json()
    labels = {entry['resolution']['label'] for entry in video['files']}
    return video if {'480p', '360p'} <= labels and video['streamingPlaylists'] else None


def episode_items(http, feed_url):
    """The feed's items titled EPISODE with an enclosure."""
    feed = ET.fromstring(http.get(feed_url).raise_for_status().content)
    return [item for item in feed.iter('item') if item.findtext('title') == EPISODE and item.find('enclosure') is not None]


def podcast_feed() -> str:
    """The feed URL of pod_media, once EPISODE is in it. The harness instance is private, so the URL carries
    alice's RSS token, as its community page's link does."""
    web = PieFedWeb(*ALICE)
    link = re.search(r'/community/pod_media/feed\?token=([\w-]+)', web.http.get('/c/pod_media').text)
    assert link, 'the pod_media page has no feed link carrying the member token'
    feed_url = f'https://piefed.test/community/pod_media/feed?token={link[1]}'
    looks = iter(range(10_000))   # the feed is cached per URL and query string: a fresh query each look
    with httpx.Client(verify=ssl.create_default_context(cafile=CA), timeout=15) as http:
        if episode_items(http, f'{feed_url}&t=first'):   # the run's earlier session uploaded it
            return feed_url
        r = web.submit_media('pod_media', 'audio', EPISODE, EPISODE_FIXTURE, 'audio/mpeg')
        assert r.status_code == 302, f'upload answered {r.status_code}: {form_errors(r.text)}'
        wait_for(lambda: episode_items(http, f'{feed_url}&t=wait{next(looks)}'), timeout=90, interval=2)
    return feed_url
