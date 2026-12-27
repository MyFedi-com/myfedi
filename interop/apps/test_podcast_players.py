"""Castopod's listeners: podcast players, which read a community's Podcasting 2.0 feed and nothing else.

AntennaPod is driven on the emulator: it logs in to PieFed's gpodder sync with an app password of alice's,
fetches the feed itself, given its URL, lists the episode, and syncs the subscription to PieFed.
Pocket Casts and Podcast Addict cannot be pointed at the harness: Pocket Casts' servers fetch the feed, not the device
(an address only the harness resolves never reaches them), and Podcast Addict is closed and Play-only. For them
the feed is checked for what any player needs: an item with an audio enclosure, its length and duration.

The harness instance is private, so the feed URL carries alice's RSS token, as its community page's link does.
"""
import base64
import ssl
import time

import httpx
import pytest

from interop.apps import apks, checks, steps
from interop.apps.conftest import ALICE, EPISODE, episode_items as _items
from interop.apps.matrix import load_matrix
from interop.clients import CA, PieFedWeb, wait_for

MATRIX = load_matrix()
NS = {'itunes': 'http://www.itunes.com/dtds/podcast-1.0.dtd'}



@pytest.fixture
def episode(baseline, world):
    """The feed URL of pod_media, which holds EPISODE: uploaded when the session made its world (conftest.py)."""
    return world['podcast_feed']


RSS_ONLY = sorted(name for name, app in MATRIX.items() if app.get('rss'))


def feed_episode(feed_url: str, label: str) -> str:
    """What any player needs of the feed: an item EPISODE with an audio enclosure, its length and duration."""
    with httpx.Client(verify=ssl.create_default_context(cafile=CA), timeout=15) as http:
        items = _items(http, feed_url + f'&t={label}')
    assert items, f'the feed has no item {EPISODE!r} with an enclosure'
    enclosure = items[0].find('enclosure')
    problems = [f'enclosure {key} missing' for key in ('url', 'length', 'type') if not enclosure.get(key)]
    if not (enclosure.get('type') or '').startswith('audio/'):
        problems.append(f'enclosure type {enclosure.get("type")!r} is not audio')
    if not items[0].findtext('itunes:duration', namespaces=NS):
        problems.append('no itunes:duration')
    assert not problems, '; '.join(problems)
    return f'the feed carries {EPISODE!r} with an audio enclosure, its length and a duration'


class FeedOnly:
    """A player the harness cannot run (the module docstring says why): its steps are untestable but the feed's."""

    def __init__(self, feed_url, name):
        self.feed_url, self.name = feed_url, name

    def episode(self):
        return feed_episode(self.feed_url, self.name) + ' (the app itself was not run)'


@pytest.mark.parametrize('name', RSS_ONLY, ids=RSS_ONLY)
def test_feed_for_a_player_that_cannot_be_driven(episode, name):
    steps.run(name, MATRIX[name], FeedOnly(episode, name), version='feed only')


def _synced(password) -> list[str]:
    """What PieFed's gpodder sync holds as alice's subscriptions, asked as any device of hers asks."""
    auth = base64.b64encode(f'{ALICE[0]}:{password}'.encode()).decode()
    with httpx.Client(verify=ssl.create_default_context(cafile=CA), timeout=15) as http:
        r = http.get(f'https://piefed.test/api/2/subscriptions/{ALICE[0]}/harness.json?since=0',
                     headers={'Authorization': f'Basic {auth}'})
    return r.raise_for_status().json()['add']


def test_antennapod_syncs_with_piefed_and_lists_the_episode(episode, device, tmp_results):
    """AntennaPod logs in to PieFed's gpodder sync (Settings > Synchronization > gpodder.net, with alice's app
    password), subscribes by the feed's address (Subscriptions > Add podcast > Add podcast by RSS address > Subscribe),
    lists the episode, and syncs the subscription: PieFed holds the feed in alice's list."""
    name, app = 'antennapod-android', MATRIX['antennapod-android']
    package = app['package']
    with httpx.Client(timeout=300, follow_redirects=True) as http:
        apk, version = apks.fetch(app['apk'], http)
    device.install(apk, package)
    device.launch(package)
    password = PieFedWeb(*ALICE).app_password('AntennaPod')

    driver = AntennaPod(device, package, episode, password)
    try:
        steps.run(name, app, driver, version=version,
                  on_failure=lambda label: device.screenshot(tmp_results / f'{name}-{label}.png'))
    finally:
        device.stop(app['package'])


class AntennaPod:
    """AntennaPod's screens, one method a step; each starts it afresh (`start`)."""

    def __init__(self, device, package, feed_url, password):
        self.device, self.package, self.feed_url, self.password = device, package, feed_url, password

    def by_id(self, name):
        return self.device.ui(resourceId=f'{self.package}:id/{name}')

    def start(self, step):
        self.device.launch(self.package)

    def open_sync_settings(self):
        device = self.device
        device.launch(self.package)
        if not device.ui(text='Settings').wait(timeout=10):
            device.tap('More', exact=True, timeout=30)
        device.tap('Settings', exact=True, timeout=30)
        device.tap('Synchronization', exact=True, timeout=30)

    def login(self):
        device, by_id = self.device, self.by_id
        self.open_sync_settings()
        device.tap('Choose synchronization provider', exact=True, timeout=30)
        device.tap('gpodder.net', timeout=30)
        device.type_into(by_id('serverUrlText'), 'https://piefed.test')
        for _ in range(3):   # a tap while the keyboard slides away is lost: tap until its login form shows
            device.hide_keyboard()
            by_id('chooseHostButton').click(timeout=30)
            if by_id('etxtUsername').wait(timeout=15):
                break
        device.type_into(by_id('etxtUsername'), ALICE[0])
        device.type_into(by_id('etxtPassword'), self.password)
        device.hide_keyboard()
        for _ in range(3):   # a tap as the keyboard closes is lost: tap until its device page shows
            by_id('butLogin').click(timeout=30)
            if by_id('createDeviceButton').wait(timeout=20):
                break
        by_id('createDeviceButton').click(timeout=60)
        by_id('butSyncNow').click(timeout=60)
        return 'logged in to PieFed\'s gpodder sync as alice, with an app password'

    def subscribe(self):
        device = self.device
        device.tap_tab('Subscriptions', timeout=60)
        device.ui(description='Add podcast').click(timeout=30)
        device.tap('Add podcast by RSS address')
        field = device.ui(className='android.widget.EditText', instance=0)
        field.wait(timeout=30)
        device.type_into(field, self.feed_url)
        device.tap('Confirm', 'OK', exact=True)
        device.tap('Subscribe', exact=True, timeout=60)
        device.wait_text(EPISODE, timeout=60)
        return f'subscribed by RSS address; it lists {EPISODE!r}'

    def _episode(self):
        """The episode's page: Subscriptions > the podcast (pod_media) > the episode."""
        device = self.device
        device.tap_tab('Subscriptions', timeout=60)
        device.tap('pod_media', timeout=60)
        device.tap(EPISODE, timeout=60)

    def episode(self):
        device = self.device
        self._episode()
        # its page names the episode's length (m:ss or h:mm:ss) and, before a download, its size
        assert device.ui(textMatches=r'.*\b\d{1,2}:\d{2}\b.*').wait(timeout=30), 'the episode shows no length'
        return f'its page for {EPISODE!r} shows its length'

    def play(self):
        device = self.device
        self._episode()
        if device.ui(descriptionMatches='(?i)pause').exists or device.showing('Pause', exact=True):
            return 'it plays the episode'
        device.tap('Stream', 'Play', 'Resume', exact=True, timeout=30)
        for confirm in ('Stream', 'Yes', 'Confirm', 'Always'):   # streaming on a metered network asks first
            if device.ui(text=confirm, className='android.widget.Button').exists:
                device.ui(text=confirm, className='android.widget.Button').click()
        assert device.ui(descriptionMatches='(?i)pause').wait(timeout=60) or device.showing('Pause', exact=True), \
            'its player never played the episode'
        return 'it streams the episode'

    def sync_played(self):
        """An episode played reaches the site as read (gpodder's play action). The emulator has no audio (-no-audio),
        so playback never moves and AntennaPod queues no play of its own: played and skipped, the episode is marked
        played, and goes up with a full synchronization, which uploads every played episode."""
        device = self.device
        post = checks.rows("SELECT p.id FROM post p JOIN community c ON c.id = p.community_id WHERE c.name = 'pod_media' "
                           "AND p.title = %s AND p.deleted = false ORDER BY p.id DESC LIMIT 1", EPISODE)[0][0]
        alice = checks.user_id(ALICE[0])
        # its player's Skip episode marks the episode played (AntennaPod keeps no skipped episode unplayed, by
        # default), which a full synchronization uploads
        self.play()
        skip = device.ui(description='Skip episode')
        if not skip.wait(timeout=15):   # the player bar, not the full player: opened by a tap on it
            device.tap(EPISODE, timeout=30)
        skip.click(timeout=30)
        self.open_sync_settings()
        device.tap('Force full synchronization', exact=True, timeout=30)
        read = 'SELECT 1 FROM read_posts WHERE user_id = %s AND read_post_id = %s'
        try:
            checks.eventually(f'episode {post} read', read, alice, post, timeout=90)
        except AssertionError:
            sent = checks.rows("SELECT action FROM gpodder_episode_action WHERE user_id = %s", alice)
            raise AssertionError(f'PieFed never had episode {post} read; the episode actions it was sent: {sent}') \
                from None
        return 'it played and skipped the episode, which marks it played, and synced; PieFed has its post read'

    def sync_subscriptions(self):
        try:   # it syncs a new subscription by itself; Synchronize now if it has not yet
            wait_for(lambda: self.feed_url in _synced(self.password), timeout=60, interval=3)
        except AssertionError:
            self.open_sync_settings()
            self.device.tap('Synchronize now', exact=True, timeout=30)
            wait_for(lambda: self.feed_url in _synced(self.password), timeout=90, interval=3)
        return 'PieFed holds the feed in alice\'s gpodder list'
