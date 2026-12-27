"""The PieFed-capable Android apps, each the newest release (apks.py), installed clean on the emulator and driven as
alice: log in, show the seeded post, comment on it. The comment carries a marker found afterwards through PieFed's API.

Viewing is a search for the seeded post, as on a busy instance: a feed's first screen holds whatever else the
stack carries (after `interop/run.sh test` it is full of Loops, Mastodon and Pixelfed posts).

The emulator trusts the harness CA as a system CA (android/boot.sh) and resolves piefed.test through the stack's DNS,
so the apps reach PieFed exactly as they would a public instance. Controls are found by resource id where the app has
them (native apps) and by the text or content description they show otherwise.
"""
import io
import os
import re
import xml.etree.ElementTree as ET
import ssl
import time

import httpx
import pytest

from interop.apps import apks, steps
from interop.apps import checks
from interop.apps.conftest import ALICE, DORA, DORA_COMMENT, MOD_COMMUNITY, QUOTE_TITLE, DORA_REPLY, FLAIR, HASHTAG, FLAIR_TITLE, GUS_TITLE, JOIN_COMMUNITY, JOIN_TITLE, MESSAGE, MORE, \
    NSFW_TITLE, POLL_TITLE, PHOTO_TITLE, SEED_TITLE, TESS, TUBE, TUBE_TITLE, VIDEO_FIXTURE, find_comment, find_post, \
    marker, png, tube_video
from interop.apps.matrix import RESULTS, load_matrix
from interop.clients import CA, PieFedWeb, wait_for

MATRIX = load_matrix()
# what the apps search for: a prefix of the seeded title, so that only a result, never the search field still holding
# the query, shows the whole title the post step taps
QUERY = SEED_TITLE[:20]


class AndroidDriver:
    """What every Android driver shares: `start` starts the app afresh before each step (it stays signed in), and
    `recover` takes a failed login back to a clean install (steps.py)."""
    # steps that go on from the screen the step before left, rather than from a fresh start
    CONTINUES: tuple[str, ...] = ()

    def __init__(self, device, package, world, apk=None, name=''):
        self.device, self.package, self.world, self.apk, self.name = device, package, world, apk, name
        self.id = lambda name: f'{package}:id/{name}'
        self.done = {}   # outcomes of steps checked within an earlier step's flow (`_within`, `_from`)

    PICKERS = ('com.google.android.documentsui', 'com.android.documentsui', 'com.google.android.providers.media.module',
               'com.android.providers.media.module')

    def _close_pickers(self):
        """A file or photo picker a step left open stays on top of its app's task, even with the app stopped: the
        next launch would come back to it."""
        for package in self.PICKERS:
            self.device.ui.app_stop(package)
        self.device.ui.press('home')

    def start(self, step):
        if step not in self.CONTINUES:
            self._close_pickers()
            self.device.launch(self.package)

    def recover(self, step):
        if step == 'login' and self.apk is not None:   # from a clean install: no half-made login left behind
            self.device.stop(self.package)
            self.device.reset(self.device.session_packages)
            self.device.install(self.apk, self.package)
        self._close_pickers()
        self.device.launch(self.package)

    def _pick_picture(self, name: str):
        """The picture pushed as `name` (.png in Pictures), from whichever picker the app opened: Android's photo
        picker (its tiles "Photo taken on ..."), or the Files app's document picker (its rows by file name)."""
        d = self.device
        photo, document = d.ui(descriptionContains='Photo taken'), d.ui(textStartsWith=name)
        deadline, searched = time.monotonic() + 60, False
        while time.monotonic() < deadline:
            if not searched and d.ui(textContains='No matches').exists and d.ui(description='Search').exists:
                d.ui(description='Search').click()   # the Files picker opened on an empty Recent: its own search
                d.type_focused(name)
                d.ui.press('enter')
                searched = True
            if photo.exists:
                photo.click()
                if d.ui(textStartsWith='Add (').wait(timeout=5):
                    d.ui(textStartsWith='Add (').click()
                return
            if document.exists:
                document.click()
                return
            time.sleep(1)
        raise AssertionError(f'no picker showed {name}; on screen: {d.screen_text()[:400]}')

    def _choose_language(self, pattern: str):
        """A language from an open list of them, scrolled to (its names run alphabetically, French past the
        screen)."""
        d = self.device
        wanted = d.ui(textMatches=f'(?i).*({pattern}).*')
        if not wanted.exists and d.ui(scrollable=True).exists:
            d.ui(scrollable=True).scroll.to(textMatches=f'(?i).*({pattern}).*')
        wanted.click(timeout=30)

    def _switch_on(self, label_pattern: str):
        """The switch or checkbox on the row of the label matching `label_pattern`, turned on (a tap on the label
        alone may not toggle it), and checked to be on."""
        d = self.device
        label = d.ui(textMatches=label_pattern)
        if not label.exists and d.ui(scrollable=True).exists:
            d.ui(scrollable=True).scroll.to(textMatches=label_pattern)
        box = label.info['bounds']
        middle = (box['top'] + box['bottom']) // 2
        toggles = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                   if node.get('checkable') == 'true'
                   and int(re.findall(r'\d+', node.get('bounds'))[1]) <= middle
                   <= int(re.findall(r'\d+', node.get('bounds'))[3])]
        assert toggles, f'no switch beside {label_pattern!r}'
        toggle = toggles[0]
        if toggle.get('checked') != 'true':
            left, top, right, bottom = map(int, re.findall(r'\d+', toggle.get('bounds')))
            d.ui.click((left + right) // 2, (top + bottom) // 2)
            time.sleep(1)
            again = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                     if node.get('checkable') == 'true' and node.get('bounds') == toggle.get('bounds')]
            assert again and again[0].get('checked') == 'true', f'{label_pattern!r} did not turn on'

    def _absent(self, query: str, *args, wait: float = 30) -> bool:
        """Whether `query` still answers no rows after `wait` seconds: what an app sent and PieFed did not take."""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if checks.rows(query, *args):
                return False
            time.sleep(2)
        return True

    def _click_dumped(self, label: str):
        """Click the clickable element labelled `label` where the screen's dump has it: a dialog over the keyboard
        that uiautomator's selectors do not reach (Thunder's report dialog) is still in the dump."""
        d = self.device
        for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node'):
            if node.get('clickable') == 'true' and label in (node.get('text'), node.get('content-desc')):
                left, top, right, bottom = map(int, re.findall(r'\d+', node.get('bounds')))
                d.ui.click((left + right) // 2, (top + bottom) // 2)
                return
        raise AssertionError(f'no clickable {label!r} on screen: {d.screen_text()[:400]}')

    @staticmethod
    def _loose(text: str) -> str:
        """`text` as a uiautomator textMatches pattern that also takes a typographic apostrophe (PieFed renders ' as
        ’ in a post's or comment's HTML) and anything after it."""
        return '(?s)' + re.escape(text).replace("'", "['’]") + '.*'

    def _row(self, anchor) -> list[dict]:
        """The clickable elements on `anchor`'s row, left to right: an app's icon buttons with no label or id."""
        box = anchor.info['bounds']
        middle = (box['top'] + box['bottom']) // 2
        found = []
        for node in ET.fromstring(self.device.ui.dump_hierarchy()).iter('node'):
            if node.get('clickable') != 'true':
                continue
            left, top, right, bottom = map(int, re.findall(r'\d+', node.get('bounds')))
            if top <= middle <= bottom and bottom - top < 3 * (box['bottom'] - box['top']):
                found.append({'left': left, 'top': top, 'right': right, 'bottom': bottom,
                              'label': node.get('content-desc') or node.get('text') or '',
                              'id': node.get('resource-id') or ''})
        return sorted(found, key=lambda element: element['left'])

    def _tap_after(self, anchor, n: int = 1):
        """Tap the `n`th clickable element right of `anchor` on its row."""
        box = anchor.info['bounds']
        right = [element for element in self._row(anchor) if element['left'] >= box['right'] - 2]
        assert len(right) >= n, f'only {len(right)} element(s) right of {anchor.info.get("resourceName")} on its row'
        element = right[n - 1]
        self.device.ui.click((element['left'] + element['right']) // 2, (element['top'] + element['bottom']) // 2)

    def _within(self, step, check) -> bool:
        """Run `check`, a later step's part of an earlier step's flow through the app's own screens (a conversation's
        answer read on the screen the message was sent from), and keep its outcome for that step (`_from`)."""
        try:
            self.done[step] = (True, check())
        except Exception as error:
            self.done[step] = (False, f'{type(error).__name__}: {error}')
        return self.done[step][0]

    def _from(self, step):
        """The outcome `_within` kept for `step`: its detail, or its error raised again."""
        if step not in self.done:
            raise AssertionError(f'{step} is checked within an earlier step, which did not get so far')
        passed, detail = self.done[step]
        if not passed:
            raise AssertionError(detail)
        return detail


class Summit(AndroidDriver):
    """Summit (idunnololz/summit): native. You > Sign in or sign up > instance, username, password > Login. After the
    login its home feed is All@piefed.test; a post's reply action opens the comment editor."""


    def login(self):
        d = self.device
        d.ui(description='You').click(timeout=30)
        d.tap('Sign in or sign up')
        d.type_into(d.ui(resourceId=self.id('instance_edit_text')), 'piefed.test')
        d.type_into(d.ui(resourceId=self.id('username_edit_text')), ALICE[0])
        d.type_into(d.ui(resourceId=self.id('password_edit_text')), ALICE[1])
        d.hide_keyboard()   # it covers the Login button
        d.ui(resourceId=self.id('login')).click(timeout=15)
        d.wait_text('alice@piefed.test', timeout=60)
        return 'logged in as alice@piefed.test'

    def search(self):
        d = self.device
        d.tap_tab('Search')
        field = d.ui(className='android.widget.EditText', instance=0)
        d.type_into(field, QUERY)
        # The keyboard, just shown, can swallow the first enter: no search runs, and the query sits in the field. A
        # repeated enter must go to the field: with focus elsewhere it activated the You tab, whose accounts sheet
        # then covered the results. Focus the field again before each.
        d.tap_until(lambda: (field.click(), d.ui.press('enter')), SEED_TITLE, wait=20)   # in the Posts results
        return 'its search finds the seeded post'

    def _seed(self):
        """The seeded post's page, from its search."""
        self.search()
        self.device.tap(SEED_TITLE)
        self.device.ui(resourceId=self.id('pa_reply')).wait(timeout=30)

    def _open_community(self, name: str, title: str):
        """Its search, Communities, the community by its name (its list shows names, not titles)."""
        d = self.device
        d.tap_tab('Search')
        d.type_into(d.ui(className='android.widget.EditText', instance=0), name)
        d.ui.press('enter')
        d.hide_keyboard()   # it stays up over the results
        if d.ui(text='Communities').exists:
            d.ui(text='Communities').click()
        # its results name each community (apps_join, or apps_join@piefed.test once it is joined); a tap as the list
        # settles is lost: again, until its page (its Subscribe button) opens
        result = d.ui(resourceId=self.id('title'), textMatches=f'{re.escape(name)}(@piefed\\.test)?')
        for _ in range(3):
            result.click(timeout=60)
            if d.ui(resourceId=self.id('subscribe')).wait(timeout=10) or not result.exists:
                break
        del title

    def _menu(self, holder_id: str, item: str):
        """A post's or comment's More (pa_more, ca_more), then its menu's item."""
        self.device.ui(resourceId=self.id(holder_id)).click(timeout=30)
        self.device.tap(item, timeout=30)

    def _comment_actions(self, text):
        """A comment's actions show under it once it is tapped: the comment whose text is `text` (dora's comment, not
        her reply to alice, which starts the same)."""
        d = self.device
        comment = d.ui(textMatches=self._loose(text))
        for _ in range(6):
            if comment.exists:
                break
            d.ui.swipe_ext('up', scale=0.4)
        d.tap_until(lambda: comment.click(timeout=15), 'Reply', wait=10)

    def _confirm(self):
        if self.device.ui(resourceId='android:id/button1').wait(timeout=10):
            self.device.ui(resourceId='android:id/button1').click()

    def view(self):
        self._open_community('apps', 'Interop apps')
        self.device.wait_text(SEED_TITLE, timeout=60)
        return 'its community search opens apps, which lists the seeded post'

    def home(self):
        d = self.device
        d.ui(resourceId=self.id('mainFragment')).click(timeout=30)
        d.ui(resourceId=self.id('change_feed')).click(timeout=30)
        d.tap('Subscribed', exact=True, timeout=30)
        d.wait_text(SEED_TITLE, timeout=60)
        return 'its home feed, set to Subscribed, shows the seeded post'

    def _inbox(self, tab: str):
        d = self.device
        d.ui(resourceId=self.id('inboxTabbedFragment')).click(timeout=30)
        if tab:
            d.tap(tab, exact=True, timeout=30)

    def inbox(self):
        self._inbox('')
        d = self.device
        reply = d.ui(textMatches=self._loose(DORA_REPLY))
        for _ in range(4):   # under the unread message
            if reply.wait(timeout=10):
                break
            d.ui.swipe_ext('up', scale=0.4)
        assert reply.exists, "its inbox has no reply of dora's"
        return "its inbox shows dora's reply to alice's comment"

    def read_message(self):
        self._inbox('')
        self.device.wait_text(MESSAGE, timeout=60)
        return f"its inbox shows dora's message {MESSAGE!r}"

    def send_message(self):
        """dora's profile > its menu (the floating button) > Send message > the message's field > send."""
        d, text = self.device, marker('summit-android-message')
        self._seed()
        d.tap('@dora', timeout=30)
        d.wait_text(PHOTO_TITLE, 'dora', timeout=60)
        d.ui(resourceId=self.id('fab')).click(timeout=30)
        d.tap('Send message', exact=True, timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        field.wait(timeout=30)
        d.type_into(field, text)
        d.hide_keyboard()
        send = d.ui(descriptionMatches='(?i)^send.*')
        (send if send.exists else d.ui(textMatches='(?i)^send.*')).click(timeout=15)
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return f'messaged dora {text!r} from her profile; she has it'

    def moderate(self):
        """dora's post in the community alice moderates > its menu > Mod tools > Remove post > a reason."""
        d = self.device
        title = checks.rows('SELECT title FROM post WHERE id = %s', self.world['mod_post']['id'])[0][0]
        self._open_community(MOD_COMMUNITY, 'Interop apps alice moderates')
        d.tap(title, timeout=60)
        d.ui(resourceId=self.id('pa_more')).click(timeout=30)
        d.reveal('Mod tools', swipes=6)
        d.tap('Mod tools', exact=True, timeout=30)
        d.tap('Remove post', exact=True, timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.wait(timeout=10):
            d.type_into(field, 'Removed by the interop harness')
            d.hide_keyboard()
        d.ui(resourceId=self.id('positive_button')).click(timeout=15)
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"

    def profile(self):
        d = self.device
        self._seed()
        d.tap('@dora', timeout=30)
        d.wait_text(PHOTO_TITLE, timeout=60)
        return "dora's profile, opened from her post, shows her photo"

    def block_community(self):
        d = self.device
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        d.ui(resourceId=self.id('fab')).click(timeout=30)
        d.reveal('Block this community', swipes=4)
        d.tap('Block this community', timeout=30)
        self._confirm()
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f'blocked {JOIN_COMMUNITY} from its options; PieFed has the block'

    def nsfw(self):
        d = self.device
        self._open_community(MORE, 'Harness more')
        d.wait_text(NSFW_TITLE, timeout=60)
        assert d.ui(textStartsWith='NSFW').exists, 'the NSFW post is not marked NSFW'
        d.tap(NSFW_TITLE)
        d.ui(resourceId=self.id('pa_reply')).wait(timeout=30)
        return 'the NSFW post is marked NSFW in its community, and opens'

    def flair(self):
        d = self.device
        self._open_community(MORE, 'Harness more')
        d.tap(FLAIR_TITLE, timeout=60)
        d.wait_text(FLAIR, timeout=30)
        return f'the post shows its flair {FLAIR!r}'

    def poll(self):
        d = self.device
        self._open_community(MORE, 'Harness more')
        d.tap(POLL_TITLE, timeout=60)
        d.tap('Yes', exact=True, timeout=30)
        if d.ui(textMatches='(?i)vote|submit').exists:
            d.ui(textMatches='(?i)vote|submit').click()
        checks.poll_vote(self.world['alice_id'], self.world['poll']['id'])
        return 'voted Yes in the poll; PieFed counts it'


    def reply(self):
        d, text = self.device, marker('summit-android-reply')
        self._seed()
        self._comment_actions(DORA_COMMENT)
        d.ui(resourceId=self.id('ca_reply')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('comment_edit_text')), text)
        d.ui(resourceId=self.id('send_comment')).click(timeout=15)
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._seed()
        self._tap_after(self.device.ui(resourceId=self.id('pa_reply')), 1)   # its upvote, unlabelled, after Reply
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._seed()
        self._comment_actions(DORA_COMMENT)
        self._tap_after(self.device.ui(resourceId=self.id('ca_reply')), 1)
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment; PieFed counts it"

    def save(self):
        self._seed()
        self.device.ui(resourceId=self.id('pa_save_toggle')).click(timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post; it is in her saved posts'

    def _create(self, title: str, body: str = '', url: str = ''):
        d = self.device
        self._open_community('apps', 'Interop apps')
        d.ui(resourceId=self.id('fab')).click(timeout=30)
        d.tap('Create post', exact=True, timeout=30)
        d.type_into(d.ui(resourceId=self.id('title_edit_text')), title)
        if url:
            d.type_into(d.ui(resourceId=self.id('url_edit_text')), url)
        if body:
            d.type_into(d.ui(resourceId=self.id('post_edit_text')), body)
        d.hide_keyboard()
        d.ui(resourceId=self.id('create_post')).click(timeout=30)
        self._confirm()
        return checks.post_titled(title, type='type', url='url')

    def create_post(self):
        title = marker('summit-android-post')
        found = self._create(title, body='Written in Summit.')
        self.created = {'id': found[0], 'title': title}
        return f'wrote the text post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('summit-android-link'), f"https://example.com/{marker('summit-android-link')}"
        found = self._create(title, url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def _own_post(self):
        self._open_community('apps', 'Interop apps')
        self.device.tap(self.created['title'], timeout=60)
        self.device.ui(resourceId=self.id('pa_more')).wait(timeout=30)

    def edit_post(self):
        d, text = self.device, marker('summit-android-edited')
        self._own_post()
        self._menu('pa_more', 'Edit post')
        d.type_into(d.ui(resourceId=self.id('post_edit_text')), text)
        d.hide_keyboard()
        d.ui(resourceId=self.id('update_post')).click(timeout=30)
        checks.post_body(self.created['id'], text)
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_post()
        self._menu('pa_more', 'Delete post')
        self._confirm()
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def edit_comment(self):
        d = self.device
        edited = self.commented + '-edited'
        self._seed()
        self._comment_actions(self.commented)
        self._menu('ca_more', 'Edit comment')
        d.type_into(d.ui(resourceId=self.id('comment_edit_text')), edited)
        d.hide_keyboard()
        d.ui(resourceId=self.id('update_comment')).click(timeout=15)
        comment = checks.comment_with(self.world['seed']['id'], edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text (comment {comment})'

    def delete_comment(self):
        comment = checks.comment_with(self.world['seed']['id'], self.commented)
        self._seed()
        self._comment_actions(self.commented)
        self._menu('ca_more', 'Delete comment')
        self._confirm()
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def find_community(self):
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        self.device.wait_text(JOIN_TITLE, timeout=60)
        return f'its community search finds {JOIN_COMMUNITY}, which opens'

    def join(self):
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        self.device.ui(resourceId=self.id('subscribe')).click(timeout=30)
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY}; PieFed has alice as a member'

    def leave(self):
        d = self.device
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        button = d.ui(resourceId=self.id('subscribe'))
        # its page may show the state it last loaded: pulled to refresh until it shows her as subscribed
        for _ in range(3):
            if button.wait(timeout=10) and button.get_text() != 'Subscribe':
                break
            d.ui.swipe_ext('down', scale=0.6)
            time.sleep(3)
        assert button.get_text() != 'Subscribe', 'its community page shows Subscribe for a community alice has joined'
        button.click()
        self._confirm()
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def report(self):
        d = self.device
        self._seed()
        self._menu('pa_more', 'Report post')
        d.type_into(d.ui(resourceId=self.id('reason_edit_text')), 'Reported by the interop harness')
        d.hide_keyboard()
        d.ui(resourceId=self.id('report')).click(timeout=30)
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def block_user(self):
        self._open_community(MORE, 'Harness more')
        self.device.hide_keyboard()
        self.device.tap(GUS_TITLE, timeout=60)
        self.device.ui(resourceId=self.id('pa_reply')).wait(timeout=30)
        self.device.ui(resourceId=self.id('pa_more')).click(timeout=30)
        self.device.reveal('Block this user', swipes=6)
        self.device.tap('Block this user', timeout=30)
        self._confirm()
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return "blocked gus from his post's menu; PieFed has the block"

    def comment(self):
        d, text = self.device, marker('summit-android')
        self.search()
        d.tap(SEED_TITLE)
        d.tap_until(lambda: d.ui(resourceId=self.id('pa_reply')).click(timeout=30), 'Send comment')   # can be swallowed
        d.type_into(d.ui(resourceId=self.id('comment_edit_text')), text)
        d.ui(resourceId=self.id('send_comment')).click(timeout=15)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        d.wait_text(text, timeout=30)
        self.commented = text
        return f'commented {text!r} on the seeded post; PieFed has it'


class VoyagerAndroid(AndroidDriver):
    """Voyager's Android build (Capacitor: the web app in the system WebView, which needs Blink 140 or newer). The
    WebView's accessibility tree is what uiautomator sees; buttons show their labels in capitals. The account tab is
    named after the default server (lemmy.zip) until a login."""


    def login(self):
        d = self.device
        d.tap_tab('lemmy.zip', timeout=60)   # the account tab, not a feed post naming the server
        # the account tab shows a guest page with Get Started, or goes straight to the Welcome sheet
        d.wait_text('Get Started', 'Pick another server', timeout=30)
        if d.showing('Get Started', exact=True):
            d.tap('Get Started', exact=True)
        d.tap('Log In', exact=True)   # not the guest page's "Log in to vote, comment and post!"
        d.type_into(d.ui(className='android.widget.EditText', instance=0), 'piefed.test')
        d.tap('Next')
        d.tap('I understand')
        # The form's inputs reach the WebView's accessibility tree late (after Ionic's page transition) and without
        # their labels: wait for both, longer than an element's implicit wait.
        d.wait_text('You are logging in to', timeout=30)
        d.hide_keyboard()   # the server field's keyboard, still up, kept the form's second input out of the tree once
        password = d.ui(className='android.widget.EditText', instance=1)
        if not password.wait(timeout=60):
            raise AssertionError(f'android: the login form never showed two inputs; on screen: {d.screen_text()[:400]}')
        d.type_into(d.ui(className='android.widget.EditText', instance=0), ALICE[0])
        d.type_into(password, ALICE[1])
        d.hide_keyboard()
        d.tap('Confirm', exact=True)
        # it lands on the profile or on the feed; either way the account tab is now named after piefed.test
        # (a tap while it is still navigating there is swallowed)
        d.tap_until(lambda: d.tap_tab('piefed.test', timeout=60), 'alice@piefed.test', wait=20)
        time.sleep(10)   # its WebView writes the account to storage after this: a restart sooner lost it (lemmy.zip)
        return 'logged in as alice@piefed.test'

    def start(self, step):
        """Started afresh, and the text a composer kept discarded ("Text Recovered") over whatever it opens on."""
        super().start(step)
        d = self.device
        if d.ui(textMatches='(?i)text recovered').wait(timeout=3):
            d.tap('Delete', exact=True)

    def search(self):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(3):   # a tap on the open Search tab takes it back to its field (it keeps the last results)
            d.tap_tab('Search')
            if field.wait(timeout=8):
                break
        d.type_into(field, QUERY)
        # submitting the search opens its posts results (src/routes/pages/search/SearchPage.tsx: router.push of the
        # posts link), which a tap on the "Posts with" suggestion did not do reliably; a second submit is harmless
        d.tap_until(lambda: d.ui.press('enter'), SEED_TITLE, wait=20)
        return 'its search finds the seeded post'

    def _seed(self):
        self.search()
        self.device.tap(SEED_TITLE)
        self.device.ui(text='Upvote').wait(timeout=30)

    def _options_of(self, text: str):
        """The "Open comment options" of the comment that says `text`: the last such button above its text (each
        comment's header, with its options, comes before its body)."""
        d = self.device
        pattern = re.compile(self._loose(text))
        for _ in range(6):
            nodes = list(ET.fromstring(d.ui.dump_hierarchy()).iter('node'))
            body = next((node for node in nodes if pattern.match(node.get('text') or node.get('content-desc') or '')),
                        None)
            if body is not None:
                break
            d.ui.swipe_ext('up', scale=0.4)
        assert body is not None, f'no comment {text!r} on screen'
        top = int(re.findall(r'\d+', body.get('bounds'))[1])
        options = [tuple(map(int, re.findall(r'\d+', node.get('bounds')))) for node in nodes
                   if node.get('content-desc') == 'Open comment options']
        above = [box for box in options if box[1] <= top]
        assert above, f'no comment options above {text!r}'
        left, upper, right, lower = max(above, key=lambda box: box[1])
        d.ui.click((left + right) // 2, (upper + lower) // 2)

    def _sheet(self, item: str, timeout: float = 30) -> bool:
        """An item of the open action sheet or alert (the WebView's buttons, by their whole label in any case). Its
        WebView hands the sheet to the accessibility tree late: the screen is read again until the item is there.
        False if it never shows."""
        d = self.device
        pattern = re.compile(f'(?i){re.escape(item)}')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # a sheet's own button (Ionic's ids: action-sheet-button-<sheet>-<row>, alert-button-...): the page under
            # it has buttons with the same labels (Upvote, Reply), and the sheet reaches the tree after the page
            found = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                     for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                     if pattern.fullmatch((node.get('text') or node.get('content-desc') or '').strip())
                     and re.match(r'(action-sheet|alert)-button', node.get('resource-id') or '')]
            if found:
                time.sleep(1.5)   # it slides up: read again once it has settled, and tap where it now is
                settled = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                           for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                           if pattern.fullmatch((node.get('text') or node.get('content-desc') or '').strip())
                           and re.match(r'(action-sheet|alert)-button', node.get('resource-id') or '')] or found
                left, top, right, bottom = max(settled, key=lambda box: box[1])
                d.ui.click((left + right) // 2, (top + bottom) // 2)
                return True
            time.sleep(2)
        return False

    def _sheet_row(self, above_cancel: int):
        """A row of an open action sheet by its place: some of its sheets (a confirmation, the report's reasons)
        never reach the accessibility tree. Ionic's rows are 137 px high (at the emulator's 2.625 density), Cancel
        last, 133 px above the screen's bottom; `above_cancel` counts up from it."""
        height = self.device.ui.info['displayHeight']
        time.sleep(2)   # the sheet slides up
        self.device.ui.click(540, height - 133 - 137 * above_cancel)

    def _compose(self, text: str):
        """The open composer: its editor (the WebView's contenteditable), then Post."""
        d = self.device
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        editor.click()
        d.ui.send_keys(text)
        for _ in range(3):
            if d.ui(textContains=text).wait(timeout=5):
                break
            editor.click()
            d.type_focused(text)
        d.tap('Post', exact=True)

    def _go_search(self, query: str, kind: str):
        """Its Search tab with `query` typed: its suggestions ("Posts with", "Communities with", "Users with") open
        that kind's results."""
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(3):
            d.tap_tab('Search')
            if field.wait(timeout=8):
                break
        d.type_into(field, query)
        d.tap_until(lambda: d.ui(textStartsWith=f'{kind} with').click(timeout=15), query, wait=20)

    def _go_user(self, name: str):
        """A person's profile, from its search's suggestion Go to User."""
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(3):
            d.tap_tab('Search')
            if field.wait(timeout=8):
                break
        d.type_into(field, name)
        d.ui(descriptionStartsWith='Go to User', clickable=True).click(timeout=30)
        d.wait_text('More options', 'Change sort', timeout=30)

    def _community(self, name: str):
        """A community's page, from its search's Communities results."""
        d = self.device
        self._go_search(name, 'Communities')
        d.ui(descriptionMatches=f'(?s)A {re.escape(name)} .*', clickable=True).click(timeout=60)
        d.wait_text('Change sort', timeout=30)

    def _tap_desc(self, label: str):
        """The first element described `label`, tapped where it is (its WebView re-renders under a held handle)."""
        box = self.device.ui(description=label).info['bounds']
        self.device.ui.click((box['left'] + box['right']) // 2, (box['top'] + box['bottom']) // 2)

    def _header_menu(self, item: str):
        """The open page's header menu (its More options) > `item`."""
        for _ in range(3):
            try:
                self._tap_desc('More options')
            except Exception:   # re-rendered under the handle (StaleObjectException)
                time.sleep(2)
                continue
            if self._sheet(item, timeout=15):
                return
        raise AssertionError(f'its menu never showed {item!r}')

    def home(self):
        d = self.device
        d.tap_tab('Posts')
        d.tap('Home', exact=True, timeout=30)
        d.reveal(SEED_TITLE, swipes=10)
        return 'its home feed, her subscriptions, shows the seeded post'

    def find_community(self):
        self._community(JOIN_COMMUNITY)
        self.device.reveal(JOIN_TITLE, swipes=4)
        return f'its search finds {JOIN_COMMUNITY}, which opens'

    def join(self):
        self._community(JOIN_COMMUNITY)
        self._header_menu('Subscribe')
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY} from its menu; PieFed has alice as a member'

    def leave(self):
        self._community(JOIN_COMMUNITY)
        self._header_menu('Unsubscribe')
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def block_community(self):
        self._community(JOIN_COMMUNITY)
        self._header_menu('Block Community')
        self._sheet('Block', timeout=10)
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f'blocked {JOIN_COMMUNITY} from its menu; PieFed has the block'

    def profile(self):
        d = self.device
        self._go_user('dora')
        d.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile shows her photo"

    def block_user(self):
        self._go_user('gus')
        self._header_menu('Block User')
        self._sheet('Block', timeout=10)
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def nsfw(self):
        d = self.device
        self._community(MORE)
        d.reveal(NSFW_TITLE, swipes=6)
        # its tag follows the title in the same text ("Harness NSFWNSFW")
        assert d.ui(textMatches=f'(?s){re.escape(NSFW_TITLE)}.*NSFW.*').exists, 'the NSFW post is not marked NSFW'
        return 'the NSFW post is marked NSFW in its community'

    def flair(self):
        d = self.device
        self._community(MORE)
        d.reveal(FLAIR_TITLE, swipes=6)
        d.tap(FLAIR_TITLE)
        d.wait_text(FLAIR, timeout=30)
        return f'the post shows its flair {FLAIR!r}'

    def moderate(self):
        d = self.device
        title = checks.rows('SELECT title FROM post WHERE id = %s', self.world['mod_post']['id'])[0][0]
        self._community(MOD_COMMUNITY)
        d.reveal(title, swipes=4)
        # the post's own Moderator actions, below its title (the page's header has one too, for the Mod Queue)
        top = d.ui(textStartsWith=title).info['bounds']['top']
        actions = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                   for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                   if node.get('content-desc') == 'Moderator actions']
        below = [box for box in actions if box[1] > top]
        assert below, 'no Moderator actions under the post'
        left, upper, right, lower = min(below, key=lambda box: box[1])
        d.ui.click((left + right) // 2, (upper + lower) // 2)
        assert self._sheet('Remove'), 'its moderator actions have no Remove'
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"

    def view(self):
        d = self.device
        self._seed()
        d.tap('apps', timeout=30)
        d.wait_text(SEED_TITLE, timeout=60)
        return "the seeded post's community link opens apps, which lists it"

    def reply(self):
        text = marker('voyager-android-reply')
        self._seed()
        self._options_of(DORA_COMMENT)
        assert self._sheet('Reply'), 'its sheet has no Reply'
        self._compose(text)
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._seed()
        voted = 'SELECT 1 FROM post_vote WHERE user_id = %s AND post_id = %s AND effect > 0'
        for _ in range(3):   # a tap while the page still settles is lost, or finds the button re-rendered (stale)
            try:
                box = self.device.ui(text='Upvote').info['bounds']
                self.device.ui.click((box['left'] + box['right']) // 2, (box['top'] + box['bottom']) // 2)
            except Exception:   # uiautomator's StaleObjectException, as an RPC error
                time.sleep(2)
                continue
            if not self._absent(voted, self.world['alice_id'], self.world['seed']['id'], wait=15):
                break
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._seed()
        self._options_of(DORA_COMMENT)
        assert self._sheet('Upvote'), 'its sheet has no Upvote'
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment from its options; PieFed counts it"

    def save(self):
        self._seed()
        self.device.ui(text='Save').click(timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post; it is in her saved posts'

    def edit_comment(self):
        d = self.device
        edited = self.commented + '-edited'
        comment = checks.comment_with(self.world['seed']['id'], self.commented)
        self._seed()
        self._options_of(self.commented)
        assert self._sheet('Edit'), 'its sheet has no Edit'
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        editor.click()
        d.ui.send_keys(edited, clear=True)
        d.tap('Save', 'Post', exact=True, timeout=30)
        checks.comment_body(comment, edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text'

    def delete_comment(self):
        comment = checks.comment_with(self.world['seed']['id'], self.commented)
        self._seed()
        self._options_of(self.commented)
        assert self._sheet('Delete'), 'its comment sheet has no Delete'
        if not self._sheet('Delete Comment', timeout=10):
            self._sheet_row(1)
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def inbox(self):
        d = self.device
        d.tap_tab('Inbox')
        d.wait_text("replied to your comment", timeout=60)
        assert d.ui(textContains='reply to alice').wait(timeout=30), "its inbox has no reply of dora's"
        return "its inbox shows dora's reply"

    def read_message(self):
        d = self.device
        d.tap_tab('Inbox')
        d.wait_text('sent you a private message', timeout=60)
        d.wait_text(MESSAGE[:20], timeout=30)
        return f"its inbox shows dora's message {MESSAGE!r}"

    def report(self):
        self._seed()
        for _ in range(3):   # a tap while the page still loads opens nothing, or finds the button re-rendered
            try:
                self._tap_desc('More options')
            except Exception:   # uiautomator's StaleObjectException, as an RPC error
                time.sleep(2)
                continue
            if self._sheet('Report', timeout=15):
                break
        else:
            raise AssertionError('its post menu never showed Report')
        if not self._sheet('Breaks Community Rules', timeout=10):
            self._sheet_row(3)
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'


    def comment(self):
        d, text = self.device, marker('voyager-android')
        self.search()
        d.tap(SEED_TITLE)
        d.tap_until(lambda: d.tap('Reply', exact=True), 'New Comment')   # can be swallowed
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        editor.click()
        d.ui.send_keys(text)
        # a cold run's send_keys left the editor empty (the WebView's editor not yet taking input), and Post sends
        # nothing then: type again through the keyboard until the text shows
        for _ in range(3):
            if d.ui(textContains=text).wait(timeout=5):
                break
            editor.click()
            d.type_focused(text)
        d.wait_text(text, timeout=10)
        d.tap('Post')
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        d.wait_text(text, timeout=30)
        self.commented = text
        return f'commented {text!r} on the seeded post; PieFed has it'


class Thunder(AndroidDriver):
    """Thunder (thunder-app/thunder): Flutter, whose semantics give uiautomator content descriptions and hint-only
    fields. Offline, its "Unable to load" page's Account Settings > Add Account: instance (it then says "PieFed support is
    currently in beta"), username, password > Log in. Its sheet closes on back, so the keyboard is left up."""


    def login(self):
        d = self.device
        # Offline (the emulator reaches only the harness) it cannot load its default instance, lemmy.world, and every
        # tab shows "Unable to load lemmy.world" with an Account Settings link: the way to its accounts sheet. A tap
        # just after launch can be swallowed.
        d.wait_text('Unable to load', timeout=60)
        d.tap_until(lambda: d.tap('Account Settings', exact=True), 'Add Account')
        d.tap('Add Account', exact=True)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), 'piefed.test')
        d.wait_text('PieFed support', timeout=30)   # it recognised PieFed (nodeinfo)
        # The beta notice pushes the form under the keyboard, out of Flutter's hierarchy, on a cold start: type by focus,
        # Tab from field to field, rather than finding each field
        d.next_field()
        d.type_focused(ALICE[0])
        d.next_field()
        d.type_focused(ALICE[1])
        d.reveal('Log in')   # under the keyboard
        d.tap('Log in')
        d.wait_text('Subscriptions', timeout=60)   # the logged-in home feed
        return 'logged in as alice; its feed is her subscriptions'

    def search(self):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for attempt in range(3):   # a tab tapped while it is still starting is swallowed
            d.tap_tab('Search')
            if field.wait(timeout=10):
                break
        d.type_into(field, QUERY)
        d.ui.press('enter')
        d.tap('Posts', exact=True)   # it searches communities first
        d.wait_text(SEED_TITLE, timeout=60)
        return 'its search finds the seeded post'

    def _desc(self, start: str):
        """An element whose content description starts with `start` (Flutter's labels: "Upvote\\n1")."""
        return self.device.ui(descriptionStartsWith=start)

    def _results(self, query: str, kind: str):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for attempt in range(3):   # a tab tapped while it is still starting is swallowed
            d.tap_tab('Search')
            if field.wait(timeout=10):
                break
        d.type_into(field, query)
        d.ui.press('enter')
        d.tap(kind, exact=True)
        if d.ui(text='Select Search Type').wait(timeout=5) or d.ui(description='Select Search Type').exists:
            d.tap(kind, exact=True)

    def _seed(self):
        self._results(QUERY, 'Posts')
        self.device.tap(SEED_TITLE, timeout=60)
        self._desc('Reply').wait(timeout=30)

    def _open_community(self, name: str, title: str):
        """Its search's Communities result for `name`: the item labelled "<title>\\n<name> · piefed.test" (a tap on
        the bare title would also match a longer title it starts, Interop apps to join for Interop apps)."""
        self._results(name, 'Communities')
        self.device.ui(descriptionStartsWith=f'{title}\n{name} ').click(timeout=60)

    def _sheet(self, item: str):
        self.device.tap(item, exact=True, timeout=30)
        self._confirm()

    def _confirm(self):
        """Its confirming dialog's button, when one comes (it takes a moment to show)."""
        d = self.device
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            for label in ('Confirm', 'Delete', 'Block', 'Report', 'Submit', 'OK', 'Yes'):
                # the button, not a title that says the same (its dialog is titled Confirm too)
                for button in (d.ui(description=label, clickable=True), d.ui(text=label, clickable=True)):
                    if button.exists:
                        button.click()
                        return
            time.sleep(1)

    def _comment_sheet(self, text: str):
        """A comment's actions: a long press on it opens its sheet."""
        d = self.device
        d.reveal(text[:24], swipes=6)
        item = d.ui(descriptionContains=text[:24])
        item.long_click(timeout=30)
        d.wait_text('Comment Actions', 'Reply', 'Edit Comment', timeout=15)

    def _create(self, title: str, url: str = ''):
        d = self.device
        self._open_community('apps', 'Interop apps')
        d.ui(description='Create Post').click(timeout=30)
        fields = d.ui(className='android.widget.EditText')
        fields.wait(timeout=30)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), title)
        if url:
            d.type_into(d.ui(className='android.widget.EditText', instance=1), url)
        d.hide_keyboard()
        d.ui(className='android.widget.Button', description='Create Post').click(timeout=15)
        return checks.post_titled(title, type='type', url='url')

    def create_post(self):
        title = marker('thunder-android-post')
        found = self._create(title)
        self.created = {'id': found[0], 'title': title}
        return f'wrote the post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('thunder-android-link'), f"https://example.com/{marker('thunder-android-link')}"
        found = self._create(title, url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def _own_post_actions(self):
        d = self.device
        self._results(self.created['title'], 'Posts')
        d.ui(description='Actions').click(timeout=60)
        d.tap('Post', exact=True, timeout=30)

    def edit_post(self):
        d, text = self.device, marker('thunder-android-edited')
        self._own_post_actions()
        d.tap('Edit Post', exact=True, timeout=30)
        title = d.ui(className='android.widget.EditText', instance=0)
        title.wait(timeout=30)
        title.clear_text()
        d.type_into(title, text)
        d.hide_keyboard()
        d.ui(className='android.widget.Button', description='Edit Post').click(timeout=15)
        checks.post_body(self.created['id'], text)
        self.created['title'] = text   # its first field is the title: the post is called so now
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_post_actions()
        self._sheet('Delete Post')
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def start(self, step):
        """Started afresh: it reopens on a create form a failed step left (its Advanced options show), which back and
        its discard close."""
        super().start(step)
        d = self.device
        for _ in range(3):
            if not d.ui(description='Advanced').wait(timeout=3):
                return
            d.ui.press('back')
            for label in ('Discard', 'Yes', 'OK'):
                if d.ui(description=label).exists or d.ui(text=label).exists:
                    (d.ui(description=label) if d.ui(description=label).exists else d.ui(text=label)).click()

    def _inbox(self):
        """Its Inbox tab, whose label starts with its unread count ("2\nInbox\nTab 4 of 5"): a tap as it starts is
        swallowed, so tapped until its Replies show."""
        d = self.device
        d.tap_until(lambda: d.ui(descriptionContains='Inbox\nTab').click(timeout=30), 'Replies', 'Messages', wait=10)

    def home(self):
        """Its feed, switched to Subscriptions from its navigation menu."""
        d = self.device
        d.tap_tab('Feed')
        d.ui(description='Open navigation menu').click(timeout=30)
        d.tap('Subscriptions', exact=True, timeout=30)
        d.reveal(SEED_TITLE, swipes=10)
        return 'its feed of her subscriptions shows the seeded post'

    def _post_actions(self, title: str, kind: str, item: str):
        """`title`'s search result's Actions > `kind` (Post, User, Community) > `item`, then its confirmation."""
        d = self.device
        self._results(title, 'Posts')
        d.wait_text(title, timeout=60)
        d.ui(description='Actions').click(timeout=30)
        entry = d.ui(descriptionStartsWith=f'{kind}\n')
        (entry if entry.wait(timeout=15) else d.ui(description=kind)).click(timeout=15)
        self._sheet(item)

    def join(self):
        d = self.device
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        d.tap('Subscribe', exact=True, timeout=60)
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY}; PieFed has alice as a member'

    def leave(self):
        d = self.device
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        d.tap('Unsubscribe', 'Subscribed', exact=True, timeout=60)
        self._confirm()
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def profile(self):
        d = self.device
        self._seed()
        d.tap('dora', exact=True, timeout=30)
        d.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile, opened from her post, shows her photo"

    def block_user(self):
        self._post_actions(GUS_TITLE, 'User', 'Block User')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return "blocked gus from his post's actions; PieFed has the block"

    def block_community(self):
        self._post_actions(JOIN_TITLE, 'Community', 'Block Community')
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f"blocked {JOIN_COMMUNITY} from its post's actions; PieFed has the block"

    def nsfw(self):
        d = self.device
        self._open_community(MORE, 'Harness more')
        d.reveal(NSFW_TITLE, swipes=6)
        assert d.ui(descriptionContains='NSFW').exists or d.ui(textContains='NSFW').exists, \
            'the NSFW post is not marked NSFW'
        d.tap(NSFW_TITLE)
        self._desc('Reply').wait(timeout=30)
        return 'the NSFW post is marked NSFW in its community, and opens'

    def flair(self):
        d = self.device
        self._open_community(MORE, 'Harness more')
        d.reveal(FLAIR_TITLE, swipes=6)
        d.tap(FLAIR_TITLE)
        d.wait_text(FLAIR, timeout=30)
        return f'the post shows its flair {FLAIR!r}'

    def moderate(self):
        """Its moderator's Remove Post, from the post's actions: a reason, then Remove."""
        d = self.device
        title = checks.rows('SELECT title FROM post WHERE id = %s', self.world['mod_post']['id'])[0][0]
        self._results(title, 'Posts')
        d.wait_text(title, timeout=60)
        d.ui(description='Actions').click(timeout=30)
        d.tap('Post', exact=True, timeout=30)
        d.tap('Remove Post', exact=True, timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.wait(timeout=10):
            field.click()
            d.type_focused('Removed by the interop harness')
        d.tap('Remove', exact=True, timeout=30)
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"

    def view(self):
        self._open_community('apps', 'Interop apps')
        self.device.wait_text(SEED_TITLE, timeout=60)
        return 'its community search opens apps, which lists the seeded post'

    def reply(self):
        d, text = self.device, marker('thunder-android-reply')
        self._seed()
        self._comment_sheet("Harness: dora's comment")
        d.tap('Reply', exact=True, timeout=30)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), text)
        d.ui(className='android.widget.Button', description='Create Comment').click(timeout=15)
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._seed()
        self._desc('Upvote').click(timeout=30)
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._seed()
        self._comment_sheet("Harness: dora's comment")
        self.device.tap('Upvote', timeout=30)
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment from its actions; PieFed counts it"

    def save(self):
        self._seed()
        self.device.ui(description='Save').click(timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post; it is in her saved posts'

    def _own_comment_sheet(self):
        self._seed()
        self._comment_sheet(self.commented)

    def edit_comment(self):
        d = self.device
        edited = self.commented + '-edited'
        self._own_comment_sheet()
        d.tap('Edit', exact=True, timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        field.wait(timeout=30)
        field.clear_text()
        d.type_into(field, edited)
        d.ui(className='android.widget.Button', descriptionMatches='(Edit|Save|Update) Comment|Save').click(timeout=15)
        comment = checks.comment_with(self.world['seed']['id'], edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text (comment {comment})'

    def delete_comment(self):
        comment = checks.comment_with(self.world['seed']['id'], self.commented)
        d = self.device
        self._own_comment_sheet()
        if not (d.showing('Delete Comment', exact=True) or d.showing('Delete', exact=True)):
            d.tap('Comment', exact=True, timeout=15)
        d.tap('Delete Comment', 'Delete', exact=True, timeout=30)
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def find_community(self):
        self._open_community(JOIN_COMMUNITY, 'Interop apps to join')
        self.device.wait_text(JOIN_TITLE, timeout=60)
        return f'its community search finds {JOIN_COMMUNITY}, which opens'

    def inbox(self):
        d = self.device
        self._inbox()
        d.tap('Replies', timeout=30)
        d.wait_text("Harness: dora's reply", "Harness: dora’s reply", timeout=60)
        return "its inbox's Replies show dora's reply to alice's comment"

    def read_message(self):
        d = self.device
        self._inbox()
        d.tap('Messages', timeout=30)
        d.wait_text(MESSAGE, timeout=60)
        return f"its inbox's Messages show dora's {MESSAGE!r}"

    def report(self):
        d = self.device
        self._results(QUERY, 'Posts')
        d.ui(description='Actions').click(timeout=30)
        d.tap('Post', exact=True, timeout=30)
        d.tap('Report', timeout=30)
        # set, not typed: with the keyboard up its dialog's Report is out of reach, and a back for the keyboard closes
        # the dialog
        field = d.ui(className='android.widget.EditText', instance=0)
        field.click()
        d.type_focused('Reported by the interop harness')
        # its dialog's Report, which Flutter leaves out of the tree while the keyboard shows: under the message
        # field, at its right (from the dialog's layout: 127 px below the field, 122 px in from its right edge)
        box = field.info['bounds']
        d.ui.click(box['right'] - 122, box['bottom'] + 127)
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def comment(self):
        d, text = self.device, marker('thunder-android')
        self.search()
        d.tap(SEED_TITLE)
        d.tap_until(lambda: d.ui(description='Reply').click(timeout=30), 'Create Comment')   # can be swallowed
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        d.type_into(editor, text)
        d.ui(className='android.widget.Button', description='Create Comment').click(timeout=15)
        # not looked for on screen: the thread sorts by Top, so a new comment lands below the fold
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        self.commented = text
        return f'commented {text!r} on the seeded post; PieFed has it'


def piefed_consent(d, package, signed_in=None):
    """PieFed's half of an OAuth login, in the browser the app opened: its login page as alice, the consent
    page's Allow, and then the app itself back on screen, holding the code PieFed sent it, and signed in. The login
    form's fields are found by order: they are the page's only inputs (its nav has no search box logged out)."""
    d.wait_text('Log In', 'Allow', timeout=60, contains=False)   # PieFed's buttons, not an app's "Log in with…"
    if not d.showing('Allow', exact=True):
        d.type_into(d.ui(className='android.widget.EditText', instance=0), ALICE[0])
        d.type_into(d.ui(className='android.widget.EditText', instance=1), ALICE[1])
        # the keyboard's go key submits the form from its password field: a fresh Chrome's keyboard, with its
        # autofill strip, can stay up over the Log In button, and a tap as it goes down can be swallowed
        d.ui.press('enter')
        try:
            d.wait_text('to use your account', timeout=30)
        except AssertionError:   # the key did not submit: the button, once the keyboard is down (not before: back
            # while the next page loads would take Chrome back to the form)
            log_in = d.ui(className='android.widget.Button', text='Log In')   # not the "Log in" heading

            def submit():
                if log_in.exists:   # gone once the form went: the next page is only slow
                    d.hide_keyboard()
                    log_in.click()
            d.tap_until(submit, 'to use your account', wait=30)
    # an app asking many scopes (Pixelfed's eight) pushes Allow below the fold: it is scrolled into view, the button
    # and not the heading "Allow <app> to use your account?", and clear of PieFed's fixed bottom nav on a phone
    d.wait_text('to use your account', timeout=60)
    d.reveal('Allow', swipes=6, exact=True, above=0.8)
    # Chrome can swallow a tap while the consent page settles: PieFed then gets no POST and the page stays. Tap
    # again while it still shows Allow; once the POST goes, the app comes back.
    for attempt in range(3):
        d.tap('Allow', exact=True, timeout=60)
        try:
            d.wait_foreground(package, timeout=20)
            break
        except AssertionError:
            if attempt == 2 or not d.showing('Allow', exact=True):
                raise
    d.wait_text(*(signed_in or SIGNED_IN), timeout=60)


def chrome_first_run(d):
    """A fresh Chrome may ask about itself before it shows the custom tab (android/boot.sh turns most of it off)."""
    for question in ('Use without an account', 'Accept & continue', 'No thanks'):
        if d.showing(question, exact=True):
            d.tap(question, exact=True)


# what a Mastodon app shows once it holds a token (and only then): its home screen's tabs, or alice's handle
SIGNED_IN = ('@alice', 'Notifications', 'Home')


class Tusky(AndroidDriver):
    """Tusky (tuskyapp/Tusky): native. Its login screen takes the server; its menu's Login with Browser opens PieFed's
    pages in a Chrome custom tab (its default, its own WebView, cannot pass: android/boot.sh), and PieFed sends the code
    back to oauth2redirect://, which Tusky catches."""


    def start(self, step):
        """Started afresh, and the "Upload failed" a refused post (a direct one) leaves behind dismissed."""
        super().start(step)
        if self.device.ui(text='Upload failed').wait(timeout=3):
            self.device.tap('Dismiss', exact=True)

    def login(self):
        d = self.device
        d.type_into(d.ui(resourceId=self.id('domainEditText')), 'piefed.test')
        d.hide_keyboard()
        d.ui(description='More options').click(timeout=30)
        d.tap('Login with Browser')
        chrome_first_run(d)
        piefed_consent(d, self.package)
        return 'logged in as alice through OAuth'

    # a detailed status's five buttons (item_status_detailed: reply, boost, favourite, bookmark, more), 52dp wide and
    # spread across the item; uiautomator sees only the item, its buttons folded into accessibility actions
    BUTTONS = ('reply', 'boost', 'favourite', 'bookmark', 'more')

    def _thread(self):
        d = self.device
        self.search()
        d.tap(SEED_TITLE)
        d.wait_text('Favorite', timeout=30)

    def _press(self, button: str):
        d = self.device
        item = d.ui(className='android.view.View', clickable=True, instance=0).info['bounds']
        half = 68   # 52dp at the emulator's density (2.625), halved: the reply button's centre is 75px in
        slot = (item['right'] - item['left'] - 2 * 7 - 2 * half) / 4
        x = item['left'] + 7 + half + self.BUTTONS.index(button) * slot
        d.ui.click(int(x), item['bottom'] - 60)

    def thread(self):
        self._thread()
        self.device.reveal('Harness: dora', swipes=4)
        return "the seeded post's thread shows dora's comment"

    def favourite(self):
        self._thread()
        self._press('favourite')
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'favourited the seeded post; PieFed counts it as an upvote'

    def boost(self):
        d = self.device
        self._thread()
        self._press('boost')
        if d.ui(textMatches='(?i)^boost$').wait(timeout=5):
            d.ui(textMatches='(?i)^boost$').click()
        checks.boosted(self.world['alice_id'], self.world['seed']['id'])
        return 'boosted the seeded post; PieFed has the boost'

    def bookmark(self):
        self._thread()
        self._press('bookmark')
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def _tab(self, label: str):
        self.device.ui(description=label).click(timeout=30)

    def home(self):
        self._tab('Home')
        self.device.wait_text('Harness microblog', timeout=60)
        return "its home timeline shows finn's microblog post (alice follows finn)"

    def notifications(self):
        self._tab('Notifications')
        self.device.wait_text('Harness: dora', timeout=60)
        return "its notifications show dora's reply"

    def _compose(self, text: str, warning: str = '', visibility: str = '', language: str = '', alt: str = ''):
        d = self.device
        if alt:   # a picture for Android's photo picker, which lists what the media store has indexed
            d.adb.sync.push(io.BytesIO(png(320, 240)), f'/sdcard/Pictures/{text}.png')
            d.scan_media()
        d.ui(description='Compose').click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('composeEditField')), text)
        if alt:   # its media button's sheet > Add media > the picker; the preview's menu > Set caption > its dialog
            d.ui(resourceId=self.id('composeAddMediaButton')).click(timeout=15)
            d.tap('Add media', exact=True, timeout=15)
            self._pick_picture(text)
            preview = d.ui(resourceId=self.id('composeMediaPreviewBar')).child(clickable=True)   # its ProgressImageView
            preview.click(timeout=90)
            d.tap('Set caption', exact=True, timeout=30)
            d.type_into(d.ui(resourceId=self.id('imageDescriptionText')), alt)
            d.ui(resourceId='android:id/button1').click(timeout=15)
        if language:
            d.ui(resourceId=self.id('composePostLanguageButton')).click(timeout=15)
            self._choose_language(language)
        if warning:
            d.ui(resourceId=self.id('composeContentWarningButton')).click(timeout=15)
            d.type_into(d.ui(resourceId=self.id('composeContentWarningField')), warning)
        if visibility:   # its bottom bar rides above the keyboard: a back for it would close the composer
            d.ui(description='Post visibility').click(timeout=15)
            # its option, by the start of its label in any case (the composed text may hold the word too)
            d.ui(textMatches=f'(?i)^{re.escape(visibility)}.*', className='android.widget.RadioButton').click(timeout=15)
        d.ui(resourceId=self.id('composeTootButton')).click(timeout=30)

    def compose(self):
        text = marker('tusky-android-post')
        self._compose(text)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['alice'].microblogs_id(), f'PieFed has it in community {found[5]}'
        return f'posted {text!r}; PieFed has it as her microblog post {found[0]}'

    def compose_community(self):
        text = marker('tusky-android-community')
        self._compose(f'!apps@piefed.test {text}')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['community']['id'], f'PieFed has it in community {found[5]}, not apps'
        return f'posted {text!r} naming !apps; PieFed has it in apps as post {found[0]}'

    def cw(self):
        text, warning = marker('tusky-android-cw'), 'Harness warning'
        self._compose(text, warning=warning)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[3] == warning, f'PieFed has the warning {found[3]!r}'
        return f'posted behind the warning {warning!r}; PieFed has it'

    def followers_only(self):
        text = marker('tusky-android-followers')
        self._compose(text, visibility='Followers-only')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[2] == 'followers', f'PieFed has it as {found[2]!r}'
        return 'posted to followers only; PieFed has it as followers-only'

    def media(self):
        text = marker('tusky-android-media')
        self._compose(text, alt=f'{text} alt')
        found = checks.post_with(text, self.world['alice_id'])
        wait_for(lambda: checks.rows('SELECT 1 FROM post WHERE id = %s AND type = 3', found[0]), timeout=120)
        assert checks.post_alt_text(found[0]) == f'{text} alt', 'PieFed does not have its alt text'
        return f'posted a photo with its caption; PieFed has image post {found[0]} with it as alt text'

    def language(self):
        text = marker('tusky-android-language')
        self._compose(text, language='français|french')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[4] == checks.language_id('fr'), f'PieFed has it in language {found[4]}'
        return 'posted in French; PieFed has it in French'

    def poll(self):
        d = self.device
        text = marker('tusky-android-poll')
        d.ui(description='Compose').click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('composeEditField')), text)
        d.ui(resourceId=self.id('composeAddMediaButton')).click(timeout=15)
        d.tap('Add poll', exact=True, timeout=15)
        choices = d.ui(resourceId=self.id('pollChoices')).child(className='android.widget.EditText')
        choices.wait(timeout=30)
        d.type_into(choices[0], 'Yes')
        d.type_into(choices[1], 'No')
        d.ui(resourceId='android:id/button1').click(timeout=15)
        d.ui(resourceId=self.id('composeTootButton')).click(timeout=30)
        found = checks.post_with(text, self.world['alice_id'])
        if found[1] != 5:   # POST_TYPE_POLL
            raise AssertionError(f'PieFed has the status as a {found[1]}, not a poll post')
        return f'posted a poll; PieFed has it as poll post {found[0]}'

    def direct(self):
        text = marker('tusky-android-direct')
        self._compose(f'@dora@piefed.test {text}', visibility='Direct')
        if self._absent('SELECT 1 FROM chat_message WHERE body LIKE %s', f'%{text}%') \
                and not checks.rows('SELECT 1 FROM post WHERE body LIKE %s', f'%{text}%'):
            raise AssertionError('PieFed has the direct status as neither a chat message nor a post')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return 'wrote a direct post to dora; PieFed has it as a message to her'

    def _own(self, text: str):
        """Its own post, from its search, detailed, and the post's More menu."""
        d = self.device
        self.search(text)
        d.tap(text, timeout=60)
        d.wait_text('Favorite', timeout=30)
        self._press('more')

    def edit(self):
        d = self.device
        text = marker('tusky-android-post')
        edited = text + '-edited'
        post = checks.post_with(text, self.world['alice_id'])[0]
        self._own(text)
        d.tap('Edit', exact=True, timeout=30)
        field = d.ui(resourceId=self.id('composeEditField'))
        field.wait(timeout=30)
        field.clear_text()
        d.type_into(field, edited)
        d.ui(resourceId=self.id('composeTootButton')).click(timeout=30)
        checks.post_body(post, edited)
        return f'edited its post to {edited!r}; PieFed has the new text'

    def delete(self):
        d = self.device
        text = marker('tusky-android-post')
        post = checks.post_with(text, self.world['alice_id'])[0]
        self._own(text)
        d.tap('Delete', exact=True, timeout=30)
        d.wait_text('Delete this post?', timeout=15)
        d.tap('OK', exact=True, timeout=15)
        checks.post_gone(post)
        return 'deleted its post; PieFed has removed it'

    def report(self):
        d = self.device
        self._thread()
        self._press('more')
        d.tap('Report', timeout=30)
        d.ui(resourceId=self.id('report_category_spam')).click(timeout=60)
        d.ui(resourceId=self.id('buttonContinue')).click(timeout=30)
        d.ui(resourceId=self.id('buttonContinue')).click(timeout=60)
        d.type_into(d.ui(resourceId=self.id('editNote')), 'Reported by the interop harness')
        d.hide_keyboard()
        d.ui(resourceId=self.id('buttonReport')).click(timeout=30)
        if self._absent('SELECT 1 FROM report WHERE reporter_id = %s AND suspect_post_id = %s',
                        self.world['alice_id'], self.world['seed']['id']):
            raise AssertionError(f'PieFed has no report; on screen: {self.device.screen_text()[:500]}')
        return 'reported the seeded post; its moderators have the report'

    def edit_profile(self):
        """Its drawer (the avatar, top left) > Edit profile > the bio's field > Save (the toolbar's)."""
        d, text = self.device, marker('tusky-android-bio')
        d.ui(description='Open drawer').click(timeout=30) if d.ui(description='Open drawer').exists else \
            d.ui.swipe_ext('right', scale=0.8)
        d.tap('Edit profile', exact=True, timeout=30)
        field = d.ui(resourceId=self.id('noteEditText'))
        field.wait(timeout=60)
        field.clear_text()
        d.type_into(field, text)
        d.hide_keyboard()
        d.ui(description='Save').click(timeout=15) if d.ui(description='Save').exists else d.tap('Save', exact=True)
        checks.bio(self.world['alice_id'], text)
        return f'changed her bio to {text!r}; PieFed has it'

    def _profile(self, name: str):
        d = self.device
        d.ui(description='Search').click(timeout=30)
        d.wait_text('Posts', timeout=30)
        d.type_focused(name)
        d.ui.press('enter')
        d.tap('Accounts', exact=True, timeout=30)
        d.hide_keyboard()
        # its account rows show the display name and the bare username, as the search field shows the query
        d.ui(className='android.widget.TextView', textMatches=f'(?i)^@?{name}$').click(timeout=60)
        d.ui(resourceId=self.id('accountFollowButton')).wait(timeout=60)

    def profile(self):
        self._profile('dora')
        self.device.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile shows her photo"

    def follow(self):
        self._profile('dora')
        self.device.ui(resourceId=self.id('accountFollowButton')).click(timeout=30)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def unfollow(self):
        d = self.device
        self._profile('dora')
        d.ui(resourceId=self.id('accountFollowButton')).click(timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=10):
            d.ui(resourceId='android:id/button1').click()
        checks.not_follows(self.world['alice_id'], self.world['dora_id'])
        return 'unfollowed dora; PieFed has no follow'

    def _profile_menu(self, name: str, item: str):
        d = self.device
        self._profile(name)
        d.ui(description='More options').click(timeout=30)
        d.tap(item, timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=10):
            d.ui(resourceId='android:id/button1').click()

    def mute(self):
        self._profile_menu('gus', 'Mute')
        checks.mutes_user(self.world['alice_id'], self.world['gus_id'])
        return 'muted gus from his profile; PieFed has the mute'

    def block(self):
        self._profile_menu('gus', 'Block')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def hashtag(self):
        d = self.device
        d.ui(description='Search').click(timeout=30)
        d.wait_text('Posts', timeout=30)
        d.type_focused(f'#{HASHTAG}')
        d.ui.press('enter')
        d.tap('Hashtags', exact=True, timeout=30)
        d.hide_keyboard()
        d.ui(className='android.widget.TextView', textStartsWith=f'#{HASHTAG}').click(timeout=60)
        d.wait_text('Harness microblog', timeout=60)
        return f"#{HASHTAG} shows finn's post"


    def search(self, query: str = QUERY):
        d = self.device
        d.ui(description='Search').click(timeout=30)
        d.wait_text('Posts', timeout=30)
        d.type_focused(query)
        d.ui.press('enter')
        d.wait_text(SEED_TITLE if query == QUERY else query, timeout=60)
        return 'its search finds the seeded post'

    def reply(self):
        d, text = self.device, marker('tusky-android')
        self.search()
        d.tap(SEED_TITLE)
        # A thread item is one accessible view, its buttons folded into accessibility actions uiautomator cannot run:
        # the seeded post's reply icon is at its item's bottom left (item_status_detailed's action row)
        d.wait_text('Favorite', timeout=30)
        first = d.ui(className='android.view.View', clickable=True, instance=0).info['bounds']
        d.ui.click(first['left'] + 75, first['bottom'] - 60)
        d.type_into(d.ui(resourceId=self.package + ':id/composeEditField'), text)
        # its send button sits above the keyboard; back would close the composer (and ask to save a draft)
        d.ui(resourceId=self.package + ':id/composeTootButton').click(timeout=30)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'

    def quote(self):
        """dora's post that quotes the seeded post, found by its search: the quoted post shows in it, or PieFed sends
        none to show."""
        d = self.device
        self.search(QUOTE_TITLE)
        d.tap(QUOTE_TITLE, timeout=60)
        if not d.ui(textContains=SEED_TITLE[:30]).wait(timeout=30):
            raise AssertionError(f'the quoted post does not show; on screen: {d.screen_text()[:500]}')
        return 'the quote post shows the post it quotes'


class MastodonAppSteps:
    """The steps the official Mastodon app and its fork Moshidon share: their screens have the same ids (a status's
    reply_btn, boost_btn, favorite_btn, bookmark_btn and more; the composer's toot_text, btn_spoiler, btn_visibility,
    btn_poll, btn_media; the tabs tab_home, tab_search, tab_notifications, tab_profile; the New post fab)."""

    def _thread(self):
        d = self.device
        self.search()
        d.tap(SEED_TITLE)
        d.ui(resourceId=self.id('reply_btn')).wait(timeout=30)

    def _first(self, name: str):
        """The main status's control: on a thread, the first of its id."""
        return self.device.ui(resourceId=self.id(name), instance=0)

    def thread(self):
        self._thread()
        self.device.reveal("Harness: dora", swipes=4)
        return "the seeded post's thread shows dora's comment"

    def favourite(self):
        self._thread()
        self._first('favorite_btn').click(timeout=30)
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'favourited the seeded post; PieFed counts it as an upvote'

    def boost(self):
        d = self.device
        self._thread()
        self._first('boost_btn').click(timeout=30)
        if d.ui(text='Quote').wait(timeout=5):   # the official app asks, Boost or Quote, in a sheet; Moshidon boosts
            d.ui(text='Boost', className='android.widget.TextView').click()
        checks.boosted(self.world['alice_id'], self.world['seed']['id'])
        return 'boosted the seeded post; PieFed has the boost'

    def bookmark(self):
        d = self.device
        self._thread()
        if d.ui(resourceId=self.id('bookmark_btn')).exists:
            self._first('bookmark_btn').click(timeout=30)
        else:   # the official app keeps it in the status's menu
            self._first('more').click(timeout=30)
            d.tap('Bookmark', exact=True, timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def home(self):
        d = self.device
        d.ui(resourceId=self.id('tab_home')).click(timeout=30)
        for _ in range(3):   # Moshidon's home pages through Home, Local and more: back to Home, its first
            if d.ui(textContains='Harness microblog').wait(timeout=15):
                break
            d.ui.swipe_ext('right', scale=0.8)
        d.wait_text('Harness microblog', timeout=45)
        return "its home timeline shows finn's microblog post (alice follows finn)"

    def notifications(self):
        d = self.device
        d.ui(resourceId=self.id('tab_notifications')).click(timeout=30)
        d.wait_text("Harness: dora", timeout=60)
        return "its notifications show dora's reply"

    def _compose(self, text: str, warning: str = '', visibility: str = '', language: str = '', alt: str = ''):
        d = self.device
        if alt:   # a picture for Android's photo picker, which lists what the media store has indexed
            d.adb.sync.push(io.BytesIO(png(320, 240)), f'/sdcard/Pictures/{text}.png')
            d.scan_media()
        d.ui(resourceId=self.id('tab_home')).click(timeout=30)
        d.ui(resourceId=self.id('fab')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('toot_text')), text)
        if alt:   # Add media > the picker's newest photo; its thumbnail's edit button opens the alt text screen,
            # which hands its text back when it is left
            d.hide_keyboard()
            media = d.ui(resourceId=self.id('btn_media'))
            (media if media.exists else d.ui(description='Add media')).click(timeout=15)
            if d.ui(text='Attach file').wait(timeout=5):   # Moshidon's sheet: Attach file or Take picture
                d.tap('Attach file', exact=True)
            self._pick_picture(text)
            # its thumbnail's button cancels while the upload runs: it edits once the title says Add alt text
            d.ui(text='Add alt text').wait(timeout=90)
            for target in (d.ui(resourceId=self.id('edit')), d.ui(text='Add alt text')):
                target.click(timeout=15)   # its alt text screen, which the composer's field is not on
                if d.ui(resourceId=self.id('toot_text')).wait_gone(timeout=10):
                    break
            else:
                raise AssertionError(f'its alt text screen never opened; on screen: {d.screen_text()[:400]}')
            field = d.ui(className='android.widget.EditText', instance=0)
            d.type_into(field, alt)
            # back to the composer by its toolbar's arrow (a back key closes the keyboard first, and one too many
            # asks to discard the draft); it hands the alt text back as it closes
            d.hide_keyboard()
            # its toolbar's arrow, at the top (the keyboard's own Back, bottom left, only hides the keyboard)
            ups = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                   for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                   if re.fullmatch('(?i)navigate up|back', node.get('content-desc') or '')
                   and int(re.findall(r'\d+', node.get('bounds'))[1]) < 400]
            if ups:
                left, top, right, bottom = ups[0]
                d.ui.click((left + right) // 2, (top + bottom) // 2)
            else:
                d.ui.press('back')
            d.ui(resourceId=self.id('btn_media')).wait(timeout=30)   # the composer again
        if language:
            d.hide_keyboard()
            button = d.ui(resourceId=self.id('btn_language'))
            (button if button.exists else d.ui(text='English', clickable=True)).click(timeout=15)
            self._choose_language(language)
            if d.showing('OK', exact=True):
                d.tap('OK', exact=True)
        if warning:
            d.ui(resourceId=self.id('btn_spoiler')).click(timeout=15)
            d.type_into(d.ui(resourceId=self.id('content_warning')), warning)
        if visibility:
            d.ui(resourceId=self.id('btn_visibility')).click(timeout=15)
            d.ui(textMatches=f'(?i)^({visibility}).*').click(timeout=15)   # a whole-text match, as uiautomator's are
        d.hide_keyboard()
        publish = d.ui(description='Publish') if d.ui(description='Publish').exists else d.ui(text='Publish')
        publish.click(timeout=15)
        if not language and d.ui(text='Language').wait(timeout=3) and d.showing('OK', exact=True):
            # Moshidon asks a post's language first when it detected none, and an OK with none chosen asks again
            d.ui(text='English (English)').click(timeout=15)
            d.tap('OK', exact=True)
            publish.click(timeout=15)

    def compose(self):
        text = marker(f'{self.name}-post')
        self._compose(text)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['alice'].microblogs_id(), f'PieFed has it in community {found[5]}'
        return f'posted {text!r}; PieFed has it as her microblog post {found[0]}'

    def media(self):
        text = marker(f'{self.name}-media')
        self._compose(text, alt=f'{text} alt')
        found = checks.post_with(text, self.world['alice_id'])
        wait_for(lambda: checks.rows('SELECT 1 FROM post WHERE id = %s AND type = 3', found[0]), timeout=120)
        assert checks.post_alt_text(found[0]) == f'{text} alt', 'PieFed does not have its alt text'
        return f'posted a photo with its alt text; PieFed has image post {found[0]} with it'

    def language(self):
        text = marker(f'{self.name}-language')
        self._compose(text, language='français|french')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[4] == checks.language_id('fr'), f'PieFed has it in language {found[4]}'
        return 'posted in French; PieFed has it in French'

    def compose_community(self):
        text = marker(f'{self.name}-community')
        self._compose(f'!apps@piefed.test {text}')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['community']['id'], f'PieFed has it in community {found[5]}, not apps'
        return f'posted {text!r} naming !apps; PieFed has it in apps as post {found[0]}'

    def cw(self):
        text, warning = marker(f'{self.name}-cw'), 'Harness warning'
        self._compose(text, warning=warning)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[3] == warning, f'PieFed has the warning {found[3]!r}'
        return f'posted behind the warning {warning!r}; PieFed has it'

    def followers_only(self):
        text = marker(f'{self.name}-followers')
        self._compose(text, visibility='Followers')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[2] == 'followers', f'PieFed has it as {found[2]!r}'
        return 'posted to followers only; PieFed has it as followers-only'

    def poll(self):
        d = self.device
        text = marker(f'{self.name}-poll')
        d.ui(resourceId=self.id('tab_home')).click(timeout=30)
        d.ui(resourceId=self.id('fab')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('toot_text')), text)
        d.ui(resourceId=self.id('btn_poll')).click(timeout=15)
        options = d.ui(resourceId=self.id('poll_options')).child(className='android.widget.EditText')
        d.type_into(options[0], 'Yes')
        d.type_into(options[1], 'No')
        d.hide_keyboard()
        (d.ui(description='Publish') if d.ui(description='Publish').exists else d.ui(text='Publish')).click(timeout=15)
        found = checks.post_with(text, self.world['alice_id'])
        if found[1] != 5:   # POST_TYPE_POLL
            raise AssertionError(f'PieFed has the status as a {found[1]}, not a poll post')
        return f'posted a poll; PieFed has it as poll post {found[0]}'

    def direct(self):
        text = marker(f'{self.name}-direct')
        self._compose(f'@dora@piefed.test {text}', visibility='Private mention|Only people mentioned|Mentioned|Direct')
        if self._absent('SELECT 1 FROM chat_message WHERE body LIKE %s', f'%{text}%') \
                and not checks.rows('SELECT 1 FROM post WHERE body LIKE %s', f'%{text}%'):
            raise AssertionError('PieFed has the direct status as neither a chat message nor a post')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return 'wrote a direct post to dora; PieFed has it as a message to her'

    def report(self):
        d = self.device
        self._thread()
        self._first('more').click(timeout=30)
        d.tap('Report', timeout=30)
        for _ in range(5):   # its report flow: a reason, Next past the posts and the rules, then Submit
            # its reasons, by the start of their label (a typographic apostrophe in some: "It’s spam")
            for label in ("It['’]s spam", 'Spam', 'Something else', 'Other'):
                reason = d.ui(textMatches=f'(?s){label}.*')
                if reason.exists:
                    reason.click()
                    break
            nxt = d.ui(textMatches='(?i)^(next|submit|send|continue|done)$')
            if not nxt.wait(timeout=10):
                break
            label = nxt.get_text()
            nxt.click()
            if re.match('(?i)submit|send|done', label or ''):
                break
        if self._absent('SELECT 1 FROM report WHERE reporter_id = %s AND suspect_post_id = %s',
                        self.world['alice_id'], self.world['seed']['id']):
            raise AssertionError(f'PieFed has no report; on screen: {self.device.screen_text()[:500]}')
        return 'reported the seeded post; its moderators have the report'

    def _own_status(self, text: str):
        """Its own post, found by its search (the Mastodon app's own profile stops at the featured_tags PieFed does
        not serve), and the post's More."""
        d = self.device
        d.ui(resourceId=self.id('tab_search')).click(timeout=30)
        if d.ui(resourceId=self.id('search_text')).exists:
            d.ui(resourceId=self.id('search_text')).click()
        elif d.ui(text='Search Mastodon').exists:
            d.tap('Search Mastodon', exact=True)
        d.type_focused(text)
        d.ui.press('enter')
        d.hide_keyboard()
        d.ui(className='android.widget.TextView', textContains=text, resourceIdMatches='.*:id/text').click(timeout=60)
        d.ui(resourceId=self.id('more')).wait(timeout=30)
        self._first('more').click(timeout=30)

    def edit(self):
        d = self.device
        text = marker(f'{self.name}-post')
        edited = text + '-edited'
        self._own_status(text)
        d.tap('Edit', exact=True, timeout=30)
        field = d.ui(resourceId=self.id('toot_text'))
        field.wait(timeout=30)
        field.clear_text()
        d.type_into(field, edited)
        d.hide_keyboard()
        # its Save or Publish, by label: in Moshidon the id publish is the toolbar's language button
        labelled = d.ui(textMatches='(?i)^(save|publish|update)$')
        if not labelled.exists:
            labelled = d.ui(descriptionMatches='(?i)^(save|publish|update)$')
        (labelled if labelled.exists else d.ui(resourceId=self.id('publish'))).click(timeout=15)
        post = checks.post_with(text, self.world['alice_id'])[0]
        checks.post_body(post, edited)
        return f'edited its post to {edited!r}; PieFed has the new text'

    def delete(self):
        d = self.device
        text = marker(f'{self.name}-post')
        post = checks.post_with(text, self.world['alice_id'])[0]
        self._own_status(text)
        d.tap('Delete', exact=True, timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=10):
            d.ui(resourceId='android:id/button1').click()
        checks.post_gone(post)
        return 'deleted its post; PieFed has removed it'


    def _profile(self, name: str):
        d = self.device
        d.ui(resourceId=self.id('tab_search')).click(timeout=30)
        if d.ui(resourceId=self.id('search_text')).exists:
            d.ui(resourceId=self.id('search_text')).click()
        elif d.ui(text='Search Mastodon').exists:
            d.tap('Search Mastodon', exact=True)
        d.type_focused(name)
        d.ui.press('enter')
        d.ui(textContains=f'@{name}').click(timeout=60)
        d.wait_text('Follow', 'Following', timeout=60)

    def profile(self):
        d = self.device
        self._profile('dora')
        if d.ui(textContains='could’ve been deleted').wait(timeout=10):
            raise AssertionError("its profile shows \"It could've been deleted\" where it lists the posts")
        d.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile shows her photo"

    def _action_button(self):
        """Its profile's Follow / Following button (not the Following count, which opens the list)."""
        d = self.device
        button = d.ui(resourceId=self.id('profile_action_btn'))
        return button if button.exists else d.ui(className='android.widget.Button', textMatches='Follow|Following')

    def follow(self):
        self._profile('dora')
        self._action_button().click(timeout=30)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def unfollow(self):
        d = self.device
        self._profile('dora')
        self._action_button().click(timeout=30)
        # its confirmation: a dialog (Moshidon: "Unfollow @dora?", whose title says Unfollow too) or a sheet
        if d.ui(resourceId='android:id/button1').wait(timeout=10):
            d.ui(resourceId='android:id/button1').click()
        elif d.ui(className='android.widget.Button', textMatches='(?i)^unfollow').exists:
            d.ui(className='android.widget.Button', textMatches='(?i)^unfollow').click()
        checks.not_follows(self.world['alice_id'], self.world['dora_id'])
        return 'unfollowed dora; PieFed has no follow'

    def _profile_menu(self, name: str, item: str, confirm: str):
        d = self.device
        self._profile(name)
        d.ui(description='More options').click(timeout=30)
        d.tap(item, timeout=30)
        if d.ui(textMatches=f'(?i)^{confirm}$').wait(timeout=10):
            d.ui(textMatches=f'(?i)^{confirm}$').click()

    def mute(self):
        self._profile_menu('gus', 'Mute', 'Mute')
        checks.mutes_user(self.world['alice_id'], self.world['gus_id'])
        return 'muted gus from his profile; PieFed has the mute'

    def block(self):
        self._profile_menu('gus', 'Block', 'Block')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def hashtag(self):
        d = self.device
        d.ui(resourceId=self.id('tab_search')).click(timeout=30)
        if d.ui(resourceId=self.id('search_text')).exists:
            d.ui(resourceId=self.id('search_text')).click()
        elif d.ui(text='Search Mastodon').exists:
            d.tap('Search Mastodon', exact=True)
        d.type_focused(f'#{HASHTAG}')
        # its suggestions as it is typed into: a row titled #interopapps (Moshidon) or interopapps (Mastodon), not
        # the search field (the Mastodon app's Hashtags results, after enter, came back empty)
        row = d.ui(resourceId=self.id('title'), textMatches=f'#?{HASHTAG}')
        if not row.wait(timeout=15):
            d.ui.press('enter')
        d.hide_keyboard()
        row.click(timeout=60)
        d.wait_text('Harness microblog', timeout=60)
        return f"#{HASHTAG} shows finn's post"

    def quote(self):
        """dora's post that quotes the seeded post, found by its search: the quoted post shows in it, or PieFed sends
        none to show."""
        d = self.device
        self.search(QUOTE_TITLE)
        suggestion = d.ui(textStartsWith='Posts with')   # its search suggests by kind: the posts', then the post
        if suggestion.wait(timeout=10):
            suggestion.click()
        # the post itself (its text view), not the search field that holds the same words
        d.ui(resourceIdMatches='.*:id/text', textContains=QUOTE_TITLE).click(timeout=60)
        if not d.ui(textContains=SEED_TITLE[:30]).wait(timeout=30):
            raise AssertionError(f'the quoted post does not show; on screen: {d.screen_text()[:500]}')
        return 'the quote post shows the post it quotes'


class MastodonAndroid(MastodonAppSteps, AndroidDriver):
    """Mastodon's own app (mastodon/mastodon-android): Log in > the server, typed into its picker > Next; PieFed's pages
    open in a Chrome custom tab, and PieFed sends the code back to mastodon-android-auth://."""


    def login(self):
        d = self.device
        d.tap('Log in', exact=True, timeout=60)
        # the picker looks the typed server up and lists it under the field: the listed row (a TextView, not the field
        # showing the same text) chooses it, and Next goes on to its login
        d.type_into(d.ui(className='android.widget.EditText', instance=0), 'piefed.test')
        d.ui(className='android.widget.TextView', text='piefed.test').click(timeout=30)
        d.hide_keyboard()
        d.tap('Next', exact=True)
        chrome_first_run(d)
        piefed_consent(d, self.package)
        return 'logged in as alice through OAuth'

    def search(self, query: str = QUERY):
        d = self.device
        d.tap_tab('Explore')
        d.tap('Search Mastodon', exact=True)   # a button until tapped, which opens the search field focused
        d.type_focused(query)
        d.ui.press('enter')
        d.wait_text(SEED_TITLE if query == QUERY else query, timeout=60)
        return 'its search finds the seeded post'

    def edit_profile(self):
        """Profile > Edit profile > its Bio item (Add bio while there is none) > the bio's field > Save."""
        d, text = self.device, marker('mastodon-android-bio')
        d.ui(resourceId=self.id('tab_profile')).click(timeout=30)
        d.tap('Edit profile', exact=True, timeout=60)
        d.tap('Add bio', 'Edit bio', 'Bio', exact=True, timeout=60)
        field = d.ui(resourceId=self.id('edit'))
        field.wait(timeout=30)
        field.clear_text()
        d.type_into(field, text)
        d.hide_keyboard()
        d.tap('Save', exact=True, timeout=15)
        checks.bio(self.world['alice_id'], text)
        return f'changed her bio to {text!r}; PieFed has it'

    def reply(self):
        d, text = self.device, marker('mastodon-android')
        self.search()
        d.tap(SEED_TITLE)
        # the thread's reply bar ("Reply to dora"), which opens the composer; a tap as the thread loads is swallowed
        field = d.ui(className='android.widget.EditText', instance=0)
        for attempt in range(3):
            d.tap('Reply to dora', timeout=30)
            if field.wait(timeout=10):
                break
        # set, not typed: typing after the @dora it holds lost its keys, and the bare mention it then posted was a
        # duplicate the next time
        d.type_into(field, text)
        # Publish is in the composer's top bar, above the keyboard: a back press for the keyboard could close the
        # composer instead while it is still animating
        d.tap('Publish', exact=True)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'


class Moshidon(MastodonAppSteps, AndroidDriver):
    """Moshidon (LucasGGamerM/moshidon, a fork of Mastodon's app; package ...moshinda): its welcome screen takes the
    instance, which it looks up and lists under the field > Next; PieFed's pages open in a Chrome custom tab, as for
    Mastodon's app. It searches from its Search tab and replies from a post's Reply button."""


    def login(self):
        d = self.device
        d.type_into(d.ui(resourceId=self.id('search_edit')), 'piefed.test')
        d.ui(resourceId=self.id('title'), text='piefed.test').wait(timeout=30)
        d.hide_keyboard()
        d.ui(resourceId=self.id('btn_next')).click(timeout=30)
        chrome_first_run(d)
        piefed_consent(d, self.package)
        d.ui(resourceId=self.id('tab_home')).wait(timeout=60)
        return 'logged in as alice through OAuth'

    def search(self, query: str = QUERY):
        d = self.device
        d.ui(resourceId=self.id('tab_search')).click(timeout=30)
        d.ui(resourceId=self.id('search_text')).click(timeout=30)   # opens the search field focused
        d.type_focused(query)
        d.ui.press('enter')
        d.wait_text(SEED_TITLE if query == QUERY else query, timeout=60)
        return 'its search finds the seeded post'

    def reply(self):
        d, text = self.device, marker('moshidon-android')
        self.search()
        d.ui(resourceId=self.id('reply_btn')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('toot_text')), text)
        d.hide_keyboard()   # with it up, the composer's bar moves and a tap meant for Publish opens Language
        d.ui(description='Publish').click(timeout=30)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'


class P2Play(AndroidDriver):
    """P2Play (agosto182/p2play, F-Droid org.libre.agosto.p2play):
    a PeerTube client in Compose. Its first screen takes an instance; it browses tube.test, which is public, as NewPipe
    does: it stops on the 401 piefed.test (private) answers its first, signed-out listing. It logs in with
    PeerTube's password grant as tess, and loads that login on its next start only (its main screen reloads a session
    once one was loaded before), so it is started again. Its post is a comment on tess's video: it cannot upload."""


    def _rightmost_button(self):
        buttons = [self.device.ui(className='android.widget.Button', instance=i)
                   for i in range(self.device.ui(className='android.widget.Button').count)]
        return max(buttons, key=lambda button: button.info['bounds']['right'])

    CONTINUES = ('login',)   # its login goes on from the instance the browse chose

    def browse(self):
        d = self.device
        d.ui(className='android.widget.EditText', instance=0).click(timeout=60)
        d.type_focused(TUBE)
        d.hide_keyboard()
        self._rightmost_button().click()   # the arrow at the field's end
        d.wait_text('Videos', timeout=60)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'it browses {TUBE} and lists {TUBE_TITLE!r}'

    def login(self):
        d = self.device
        d.tap('You', exact=True)
        d.tap('Login', exact=True)
        d.type_into(d.ui(resourceId=self.id('userText')), TESS[0])
        d.type_into(d.ui(resourceId=self.id('passwordText')), TESS[1])
        d.hide_keyboard()
        d.ui(resourceId=self.id('loginBtn')).click(timeout=30)
        assert d.ui(resourceId=self.id('loginBtn')).wait_gone(timeout=30), 'its login screen stayed'
        d.stop(self.package)
        d.launch(self.package)
        d.tap('You', exact=True, timeout=60)
        d.wait_text('Logout', timeout=60, contains=False)
        d.wait_text(TESS[0], timeout=30, contains=False)
        return f'logged in to {TUBE} as tess with PeerTube\'s password grant'

    def _ids(self):
        return checks.user_id(TESS[0]), tube_video()['id']

    def play(self):
        d = self.device
        self._open_video()
        assert d.ui(descriptionMatches='(?i)pause').wait(timeout=60) or d.ui(className='android.view.SurfaceView').exists \
            or d.ui(className='android.view.TextureView').exists, 'its player never showed'
        return f'it opens {TUBE_TITLE!r} and its player plays it'

    def rate(self):
        tess, video = self._ids()
        self._open_video()
        self.device.tap('Like', exact=True, timeout=30)
        checks.post_vote(tess, video)
        return 'liked the video; PieFed counts it as an upvote'

    def report(self):
        d = self.device
        tess, video = self._ids()
        self._open_video()
        # its Report icon opens an input dialog: "Reason to report this video:", the reason, Confirm
        d.tap_until(lambda: d.ui(description='Report').click(timeout=30), 'Reason to report', wait=15)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), 'Reported by the interop harness')
        d.tap('Confirm', exact=True, timeout=30)
        checks.reported_post(tess, video)
        return 'reported the video; its moderators have the report'

    def history(self):
        d = self.device
        self._open_video()
        time.sleep(35)   # watched: an app reports a view once some of the video has played
        d.ui.press('back')
        d.tap('You', exact=True, timeout=30)
        d.tap('History', exact=True, timeout=30)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'its history lists {TUBE_TITLE!r}, which it watched'

    def search(self):
        d = self.device
        d.wait_text('Videos', timeout=60)
        # its top bar's icons have no labels: search, then (signed in) notifications, then its menu; search is the
        # leftmost of them, right of the title
        top = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node') if node.get('clickable') == 'true']
        boxes = [tuple(map(int, re.findall(r'\d+', node.get('bounds')))) for node in top]
        width = d.ui.info['displayWidth']
        boxes = [box for box in boxes if box[1] < 280 and box[3] - box[1] < 200 and box[0] > width // 2]
        assert boxes, f'no icons in its top bar; on screen: {d.screen_text()[:300]}'
        left, upper, right, lower = min(boxes, key=lambda box: box[0])
        d.ui.click((left + right) // 2, (upper + lower) // 2)
        field = d.ui(className='android.widget.EditText', instance=0)
        field.click(timeout=30)
        d.type_focused(TUBE_TITLE)
        d.ui.press('enter')
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'its search finds {TUBE_TITLE!r}'


    def _open_video(self):
        d = self.device
        d.tap('Videos', exact=True)
        d.tap(TUBE_TITLE, exact=True, timeout=60)
        d.wait_text('Comments', timeout=60)

    def comment(self):
        d, text = self.device, marker('p2play-android')
        self._open_video()
        d.tap('Comment', exact=True)
        field = d.ui(className='android.widget.EditText', instance=0)
        field.click(timeout=30)
        d.type_focused(text)
        self._send_beside(field)
        find_comment(self.world['alice'], self.world['video']['id'], text, timeout=60)
        return f'commented {text!r} on tess\'s video; PieFed has it as a comment'

    def _send_beside(self, field):
        """The box's send, an unlabelled control on its row to its right (it rides up with the keyboard)."""
        box = field.info['bounds']
        middle = (box['top'] + box['bottom']) // 2
        for index in range(self.device.ui(className='android.view.View', clickable=True).count):
            control = self.device.ui(className='android.view.View', clickable=True, instance=index)
            bounds = control.info['bounds']
            if bounds['left'] >= box['right'] - 1 and bounds['top'] <= middle <= bounds['bottom']:
                control.click()
                return
        raise AssertionError('no send beside the comment box')


class NewPipe(AndroidDriver):
    """NewPipe (TeamNewPipe/NewPipe): native, with no accounts. Settings > Content > PeerTube instances takes an
    instance's URL (it reads /api/v1/config) and makes it the PeerTube service's; the drawer's service picker lists that
    service under the instance's name, and it opens on its Trending kiosk, /api/v1/videos?sort=-trending. The video's
    page plays its file. It browses tube.test: piefed.test is private, and NewPipe cannot sign in."""


    # it plays from the list the browse showed, picks a quality as it plays, and searches, opens the channel and
    # the account from the service the browse chose (a fresh start keeps the service, not the screen)
    CONTINUES = ('play', 'quality', 'search', 'channel', 'account')

    def search(self):
        d = self.device
        d.ui.press('back')
        d.ui(description='Search').click(timeout=30)
        d.type_focused(TUBE_TITLE)
        d.ui.press('enter')
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'its search of {TUBE} finds {TUBE_TITLE!r}'

    def channel(self):
        d = self.device
        d.tap(TUBE_TITLE, timeout=60)
        d.tap('Tube', exact=True, timeout=60)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f"the video's channel Tube lists {TUBE_TITLE!r}"

    def account(self):
        d = self.device
        d.ui.press('back')
        d.tap(TUBE_TITLE, timeout=60)
        d.tap(TESS[0], timeout=60)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f"the video's uploader tess lists {TUBE_TITLE!r}"

    def _first_run(self):
        """NewPipe opens on a notice dialog ("Keep Android Open"), shown a moment after launch: wait for it, accept it.
        A version that shows none gets on with it once the drawer shows."""
        d = self.device
        d.wait_text('Keep Android Open', 'Open Drawer', timeout=60)
        while d.ui(resourceId='android:id/button1').exists:
            d.ui(resourceId='android:id/button1').click()
            d.ui(resourceId='android:id/button1').wait_gone(timeout=10)

    def _add_instance(self):
        d = self.device
        d.ui(description='Open Drawer').click(timeout=30)
        d.tap('Settings', exact=True)
        d.tap('Content', exact=True)
        d.reveal('PeerTube instances')
        d.tap('PeerTube instances', exact=True)
        d.ui(resourceId=self.id('addInstanceButton')).click(timeout=30)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), f'https://{TUBE}')
        d.tap('OK', exact=True)
        d.wait_text(TUBE, timeout=60)   # validated: PieFed answered /api/v1/config
        d.ui(text=TUBE).sibling(className='android.widget.RadioButton').click(timeout=30)
        for _ in range(3):
            d.ui.press('back')

    def _choose_peertube(self):
        d = self.device
        d.ui(description='Open Drawer').click(timeout=30)
        d.ui(resourceId=self.id('drawer_header_action_button')).click(timeout=30)
        d.tap(TUBE, exact=True)

    def browse(self):
        d = self.device
        self._first_run()
        self._add_instance()
        self._choose_peertube()
        d.wait_text(TUBE_TITLE, timeout=90)
        return f'its PeerTube service, set to {TUBE}, lists {TUBE_TITLE!r} on its Trending kiosk'

    def play(self):
        video = tube_video()
        d = self.device
        d.tap(TUBE_TITLE)
        d.wait_text(video['account']['displayName'], timeout=60)
        d.ui(resourceId=self.id('surfaceView')).wait(timeout=60)
        return f'it opens {TUBE_TITLE!r} and its player shows'

    def quality(self):
        d = self.device
        # its quality menu offers the renditions: the controls show on a tap, the menu on the quality button
        # (NewPipe may start below 720p on mobile data, so the button may show any of them)
        d.tap_until(lambda: d.ui(resourceId=self.id('surfaceView')).click(), '720p', '480p', '360p', wait=10)
        d.ui(resourceId=self.id('qualityTextView')).click(timeout=15)
        for label in ('720p', '480p', '360p'):
            d.wait_text(label, timeout=15)
        return 'its quality menu offers 720p, 480p and 360p'


class PeerTubeApp(AndroidDriver):
    """PeerTube's own app (Framasoft, framasoft/peertube/mobile-application; Flutter, so its labels are content
    descriptions). Its onboarding's "I know where to go" opens the platform list with a login offer to follow; the
    unlabelled plus ("Add a platform") takes a host, which it checks against /api/v1/config (serverVersion >= 7.2.0);
    the platform's page offers "Login to <name>" (the password grant). It browses tube.test, where tess and
    her video live: piefed.test is private, and an account belongs to its own domain."""


    def _type(self, field, text: str) -> None:
        """Its fields take no set_text: focus one with a tap and type through the keyboard."""
        field.click(timeout=30)
        time.sleep(0.5)
        self.device.type_focused(text)

    def _add_platform(self):
        d = self.device
        d.wait_text('I know where to go', timeout=90, contains=False)
        time.sleep(2)   # its picture loads and moves the buttons: a tap too soon lands on "Discover content" above
        d.tap('I know where to go', exact=True)
        add = d.ui(description='Add a platform')
        if not add.wait(timeout=15):   # it went to Explore all the same, whose platform list is empty offline
            d.tap_tab('Platforms')
        add.click(timeout=30)
        self._type(d.ui(className='android.widget.EditText', instance=0), TUBE)
        d.hide_keyboard()
        d.tap('Connect', exact=True)
        d.wait_text('Confirm', 'Login to', timeout=60)   # a confirm dialog first, unless told not to show it again
        if d.showing('Confirm', exact=True):
            d.tap('Confirm', exact=True)

    CONTINUES = ('login',)   # its login is offered on the platform's page the browse opened

    def browse(self):
        d = self.device
        tube_video()
        self._add_platform()
        # the platform opens under a sheet ("You are currently on the platform", Login to, Search for another
        # platform), which Dismiss closes on its page of videos
        d.wait_text('Login to', timeout=60)
        if d.ui(description='Cancel').wait(timeout=15):   # the sheet's own Cancel (Dismiss is its scrim)
            d.ui(description='Cancel').click()
        d.tap_until(lambda: d.ui.swipe_ext('down', scale=0.6), TUBE_TITLE, wait=15)   # loaded again if seeded late
        return f'it adds {TUBE} as a platform and lists {TUBE_TITLE!r}'

    def recover(self, step):
        """Its onboarding shows once: a failed browse or login starts again from a clean install. Any other step
        tries again from the platform's page."""
        if step in ('browse', 'login'):
            self.device.stop(self.package)
            self.device.reset(self.device.session_packages)
            self.device.install(self.apk, self.package)
            self.device.launch(self.package)

    def login(self):
        d = self.device
        if d.ui(text='I know where to go').wait(timeout=10):   # a clean install, after a failed try
            self._add_platform()
        if not d.ui(textContains='Login to').wait(timeout=15):
            # the platform's page, its sheet dismissed: the account sheet offers the login
            d.ui(description='Manage accounts').click(timeout=30)
        d.tap('Login to', timeout=60)   # "Login to <the instance's name>", offered once the platform opens
        d.wait_text('Or e-mail address', timeout=30)   # the login screen: its fields show their helper text alone
        self._type(d.ui(className='android.widget.EditText', instance=0), TESS[0])
        self._type(d.ui(className='android.widget.EditText', instance=1), TESS[1])   # Tab does not reach it
        d.hide_keyboard()
        d.tap_tab('Login')   # the button, the lowest "Login": the screen's heading says it too
        forgotten = d.wait_text("I've forgotten my password", timeout=10)
        assert forgotten.wait_gone(timeout=60), f'the login screen stayed; on screen: {d.screen_text()[:600]}'
        d.ui(description='Manage accounts').click(timeout=60)   # the account sheet names who is signed in
        d.wait_text(f'{TESS[0]}@{TUBE}', TESS[0], timeout=30)
        d.ui.press('back')
        return f'logged in to {TUBE} as {TESS[0]} with its username and password'

    def start(self, step):
        """Its steps run in one session: restarted, it selects no platform ("No platform selected") and keeps none
        it was given. So the app is only brought to the front, never restarted, and each step begins on the
        platform's page, from its Platforms tab."""
        d = self.device
        if step in ('browse', 'login'):
            return
        d.ui.app_start(self.package)   # without stop: to the front, as it was
        time.sleep(2)
        self._clear_search()
        for _ in range(3):   # a video's page (or its player) over the tabs: back to them, staying in the app
            if d.ui(descriptionContains='Platforms').exists:
                break
            d.ui.press('back')
            time.sleep(1)
            d.ui.app_start(self.package)
        d.tap_tab('Platforms')
        if d.ui(description='Back to Explore').wait(timeout=5):   # it lost the platform after all: added again
            d.ui(description='Back to Explore').click()
            d.ui(description='Add a platform').click(timeout=30)
            self._type(d.ui(className='android.widget.EditText', instance=0), TUBE)
            d.hide_keyboard()
            d.tap('Connect', exact=True)
            d.wait_text('Confirm', 'Login to', timeout=60)
            if d.showing('Confirm', exact=True):
                d.tap('Confirm', exact=True)
            if d.ui(description='Cancel').wait(timeout=10):
                d.ui(description='Cancel').click()

    def _video(self):
        """tess's video's page, from the platform's list."""
        d = self.device
        tube_video()
        d.tap_tab('Platforms')
        d.tap_until(lambda: d.ui.swipe_ext('down', scale=0.6), 'Online videos', wait=15)   # loaded again
        d.reveal(TUBE_TITLE, swipes=6)   # under the newer uploads
        d.tap(TUBE_TITLE)
        d.wait_text('comment', 'Comments', timeout=60)

    def _clear_search(self):
        """The platform page's search field emptied and let go: a search's text, left in it, filters the page's
        videos, and its keyboard hides the tabs. Flutter's fields take no clear_text: the end, then deletes."""
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.exists and (field.info.get('text') or '').strip():
            field.click()
            d.adb.shell(['input', 'keyevent', '123'])   # to the end
            d.adb.shell(['input', 'keyevent'] + ['67'] * 40)   # deletes
        d.adb.shell(['input', 'keyevent', '111'])   # Escape: the keyboard goes, the page stays
        time.sleep(1)

    def _row_icon(self, index: int):
        """The video page's row of icons under its title, which Flutter leaves unlabelled: like, dislike, then (by
        their place across the screen) add to a playlist, download, report, and edit for its owner. Like and dislike
        sit left of their counts, the first two numbers on the row."""
        d = self.device
        counts = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                  if re.fullmatch(r'\d+', node.get('content-desc') or node.get('text') or '')]
        assert len(counts) >= 2, f'no like and dislike counts; on screen: {d.screen_text()[:400]}'
        boxes = [tuple(map(int, re.findall(r'\d+', node.get('bounds')))) for node in counts[:2]]
        middle = (boxes[0][1] + boxes[0][3]) // 2
        if index < 2:
            d.ui.click(boxes[index][0] - 100, middle)
        else:   # the rest share the row's right part: 0.53, 0.67, 0.80 of the width
            d.ui.click(int(d.ui.info['displayWidth'] * (0.532, 0.668, 0.805)[index - 2]), middle)

    def _ids(self):
        tess = checks.user_id(TESS[0])
        return tess, tube_video()['id']

    def play(self):
        tess, video = self._ids()
        self._video()
        # its player (no labels): it plays on opening, and reports the view (POST videos/:id/views), which marks
        # the post read for tess
        checks.eventually(f'video {video} watched', 'SELECT 1 FROM read_posts WHERE user_id = %s AND '
                          'read_post_id = %s', tess, video, timeout=60)
        return f'it opens {TUBE_TITLE!r} and plays it; PieFed has the view (the post read)'

    def quality(self):
        d = self.device
        self._video()
        d.ui(descriptionMatches='(?i)settings|more|options').click(timeout=30)
        d.tap('Quality', timeout=30)
        for label in ('720p', '480p', '360p'):
            d.wait_text(label, timeout=15)
        return 'its quality menu offers 720p, 480p and 360p'

    def search(self):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(4):
            if field.exists:
                break
            d.ui.swipe_ext('up', scale=0.4)
        self._type(field, TUBE_TITLE)
        d.ui.press('enter')
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'its search finds {TUBE_TITLE!r}'

    def channel(self):
        d = self.device
        self._video()
        d.tap('Tube', exact=True, timeout=30)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f"the video's channel lists {TUBE_TITLE!r}"

    def account(self):
        d = self.device
        self._video()
        d.tap(TESS[0], exact=True, timeout=30)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f"the video's uploader lists {TUBE_TITLE!r}"

    def rate(self):
        tess, video = self._ids()
        self._video()
        voted = 'SELECT 1 FROM post_vote WHERE user_id = %s AND post_id = %s AND effect > 0'
        self._row_icon(0)
        if self._absent(voted, tess, video, wait=15):   # it was liked already: that tap took it back
            self._row_icon(0)
        checks.post_vote(tess, video)
        return 'liked the video; PieFed counts it as an upvote'

    def _channel_more(self):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(4):
            if field.exists:
                break
            d.ui.swipe_ext('up', scale=0.4)
        self._clear_search()
        self._type(field, 'Tube more')
        d.ui.press('enter')
        d.tap('Channels', exact=True, timeout=30) if d.showing('Channels', exact=True) else None
        d.tap('Tube more', timeout=60)

    def subscribe(self):
        tess = checks.user_id(TESS[0])
        self._channel_more()
        self.device.tap('Subscribe', exact=True, timeout=30)
        more = checks.rows("SELECT id FROM community WHERE name = 'tube_more'")[0][0]
        checks.member(tess, more)
        return 'subscribed to the channel Tube more; tess has joined its community'

    def unsubscribe(self):
        tess = checks.user_id(TESS[0])
        self._channel_more()
        self.device.tap('Unsubscribe', 'Subscribed', exact=True, timeout=30)
        if self.device.ui(description='Unsubscribe').wait(timeout=5):
            self.device.ui(description='Unsubscribe').click()
        more = checks.rows("SELECT id FROM community WHERE name = 'tube_more'")[0][0]
        checks.not_member(tess, more)
        return 'unsubscribed again; tess has left its community'

    def history(self):
        d = self.device
        self._video()   # watched: PieFed marks it read
        d.ui.press('back')
        d.tap_tab('Library') if d.showing('Library') else None
        d.tap('History', timeout=30)
        d.wait_text(TUBE_TITLE, timeout=60)
        return f'its history lists {TUBE_TITLE!r}, which it watched'

    def report(self):
        d = self.device
        tess, video = self._ids()
        self._video()
        self._row_icon(4)
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.wait(timeout=15):
            self._type(field, 'Reported by the interop harness')
            d.hide_keyboard()
        d.tap('Report', 'Send', 'Submit', exact=True, timeout=30)
        checks.reported_post(tess, video)
        return 'reported the video; its moderators have the report'

    def playlist(self):
        d = self.device
        tess, video = self._ids()
        self._video()
        self._row_icon(2)
        d.tap('Watch later', timeout=30)
        checks.saved(tess, video)
        return 'saved the video to Watch later; PieFed has it saved'


    def comment(self):
        d = self.device
        video = tube_video()
        d.tap_tab('Platforms')
        # seeded after the page loaded, on a cold stack: pull it down to load again
        d.tap_until(lambda: d.ui.swipe_ext('down', scale=0.6), TUBE_TITLE, wait=15)
        d.tap(TUBE_TITLE)
        d.wait_text('comment', 'Comments', timeout=60)
        text = self._comment(video)
        return f'it opens {TUBE_TITLE!r} and comments {text!r}, which PieFed has'

    def _comment(self, video) -> str:
        d, text = self.device, marker('peertube-android-comment')
        # the comment list loads as it scrolls into view, under the description; its button is "Comment" exactly
        # (reveal would stop at the "0 comment" tab)
        for _ in range(6):
            if d.showing('Comment', exact=True):
                break
            d.ui.swipe_ext('up', scale=0.4)
            time.sleep(1)
        d.tap('Comment', exact=True, timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        self._type(field, text)
        bounds = field.info['bounds']
        middle = (bounds['top'] + bounds['bottom']) // 2
        # the send button has no label: the button right of the field, at its height (Flutter marks it focusable, not
        # clickable)
        send = [element.info['bounds'] for element in d.ui(className='android.widget.Button')
                if element.info['bounds']['left'] >= bounds['right'] - 5
                and element.info['bounds']['top'] <= middle <= element.info['bounds']['bottom']]
        assert send, f'no send button right of the comment field; on screen: {d.screen_text()[:600]}'
        d.ui.click((send[0]['left'] + send[0]['right']) // 2, (send[0]['top'] + send[0]['bottom']) // 2)
        find_comment(self.world['alice'], video['id'], text, timeout=60)
        d.wait_text(text, timeout=30)
        return text

    def upload(self):
        """Upload a clip to tess's channel through the app's own screens: Creator > Publish >
        Upload file opens Android's photo picker on the clip put in Movies; its preview > Next; the channel >
        Start upload; the details (the title, from the file's name, set again) > Next > Publish my video. PieFed
        lists the video once its media pipeline has made it ready."""
        d, text = self.device, marker('peertube-android')
        clip = f'/sdcard/Movies/{text}.mp4'
        d.adb.sync.push(VIDEO_FIXTURE, clip)
        d.scan_media()
        d.tap_tab('Creator')
        d.tap('Publish', exact=True, timeout=30)
        d.tap('Upload file', exact=True)
        picked = d.ui(descriptionContains='Video')
        picked.click(timeout=60)
        d.tap('Next', exact=True, timeout=60)
        d.wait_text('Select a video channel', timeout=60)
        d.tap('tube', exact=True)
        d.tap('Start upload', exact=True)
        title = d.ui(className='android.widget.EditText', instance=0)
        title.wait(timeout=90)
        # the picker hands the app a copy with a name of its own, which the title is made from: cleared with the
        # field's own Clear (Flutter's fields take no clear_text), then typed
        d.ui(description='Clear').click(timeout=15)
        self._type(title, text)
        d.hide_keyboard()
        d.tap('Next', exact=True)
        d.tap('Publish my video', exact=True, timeout=60)
        with httpx.Client(base_url=f'https://{TUBE}', verify=ssl.create_default_context(cafile=CA), timeout=15) as http:
            def listed():
                found = http.get('/api/v1/videos', params={'sort': '-publishedAt', 'count': 100})
                return next((video for video in found.raise_for_status().json()['data'] if video['name'] == text),
                            None)
            video = wait_for(listed, timeout=300, interval=3)
        return f"uploaded {text!r} to tess's channel with PeerTube's resumable upload; PieFed lists it as video " \
               f"{video['uuid']}"


class Jerboa(AndroidDriver):
    """Jerboa (LemmyNet/jerboa; Jetpack Compose). It asks nodeinfo who a server is and refuses one that is not Lemmy;
    PieFed tells it Lemmy 0.19.11 and serves /api/v3. Its login is in the drawer: Menu, the
    account header ("Anonymous") > Add account > Instance, Email or username, Password > Login, the
    lowest (the screen's title says it too). Its search finds communities only: the seeded post is found in alice's
    home feed, her subscriptions, which hold dora's community."""


    def _startup_dialogs(self):
        """A fresh install opens on dialogs over its feed, one after another: the F-Droid build's notice about Google's
        developer verification (OK) and its changelog (Done). Each is closed until the feed's Menu shows."""
        d = self.device
        for _ in range(4):
            if d.ui(description='Menu').wait(timeout=15) and not d.showing('OK', exact=True) \
                    and not d.showing('Done', exact=True):
                return
            for button in ('OK', 'Done'):
                if d.showing(button, exact=True):
                    d.tap(button, exact=True)
                    time.sleep(1)

    def login(self):
        d = self.device
        self._startup_dialogs()
        d.ui(description='Menu').click(timeout=60)
        # the account header ("Anonymous") opens the account list; its arrow's description is no guide to its state
        d.tap_until(lambda: d.tap('Anonymous', exact=True), 'Add account')
        d.tap('Add account', exact=True)
        d.wait_text('Email or username', timeout=30)
        for index, text in enumerate(('piefed.test', ALICE[0], ALICE[1])):
            d.type_into(d.ui(className='android.widget.EditText', instance=index), text)
        d.hide_keyboard()
        d.tap_tab('Login')   # the button, the lowest "Login"
        # it goes back to the feed with its drawer still open, whose header names her once the site document has
        # (my_user, read with no null check)
        d.wait_text(f'{ALICE[0]}@piefed.test', timeout=90)
        if d.showing('Close navigation menu'):
            d.ui(description='Close navigation menu').click(timeout=15)
        return 'logged in as alice@piefed.test; nodeinfo told it Lemmy'

    def home(self):
        d = self.device
        d.reveal(SEED_TITLE, swipes=14)
        return 'its home feed, her subscriptions, shows the seeded post'

    def _seed(self):
        """The seeded post, from its community's page (its home feed is long, and sorted by activity)."""
        self._community('apps')
        self.device.tap(SEED_TITLE, timeout=60)
        self.device.ui(description='Reply to post').wait(timeout=30)

    def _row_of(self, text: str, description: str):
        """`description`'s icon in the row under the post or comment that shows `text` (its icons follow its text)."""
        d = self.device
        d.reveal(text[:24], swipes=6)
        anchor = d.ui(textContains=text[:24]).info['bounds']
        below = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                 if node.get('content-desc') == description]
        boxes = [tuple(map(int, re.findall(r'\d+', node.get('bounds')))) for node in below]
        boxes = [box for box in boxes if box[1] >= anchor['bottom'] - 2]
        assert boxes, f'no {description} under {text!r}'
        left, top, right, bottom = min(boxes, key=lambda box: box[1])
        d.ui.click((left + right) // 2, (top + bottom) // 2)

    def _menu_item(self, item: str):
        self.device.tap(item, timeout=30)

    def _search(self, query: str):
        d = self.device
        d.ui(description='Search').click(timeout=30) if d.ui(description='Search').exists else d.tap_tab('Search')
        field = d.ui(className='android.widget.EditText', instance=0)
        d.type_into(field, query)
        d.ui.press('enter')
        d.hide_keyboard()

    TITLES = {'apps': 'Interop apps', JOIN_COMMUNITY: 'Interop apps to join', MORE: 'Harness more',
              MOD_COMMUNITY: 'Interop apps alice moderates'}

    def _community(self, name: str):
        """Its search's result for `name`, a row showing the community's title (the search field shows the name)."""
        d = self.device
        self._search(name)
        d.hide_keyboard()
        d.tap(self.TITLES[name], exact=True, timeout=60)
        d.wait_text(f'{name}@piefed.test', timeout=30)
        d.ui.swipe_ext('down', scale=0.6)   # its list can show the last screen's posts until it loads its own
        time.sleep(2)

    def _create(self, title: str, url: str = ''):
        d = self.device
        self._community('apps')
        d.ui(description='Create post').click(timeout=30)
        d.wait_text('Title', timeout=30)
        d.type_into(d.ui(className='android.widget.EditText', instance=0), title)
        if url:
            d.type_into(d.ui(className='android.widget.EditText', instance=1), url)
        d.hide_keyboard()
        d.ui(descriptionMatches='(?i)submit|create post').click(timeout=15)
        return checks.post_titled(title, type='type', url='url')

    def create_post(self):
        title = marker('jerboa-android-post')
        found = self._create(title)
        self.created = {'id': found[0], 'title': title}
        return f'wrote the post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('jerboa-android-link'), f"https://example.com/{marker('jerboa-android-link')}"
        found = self._create(title, url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def _own_post(self):
        self._community('apps')
        self.device.tap(self.created['title'], timeout=60)
        self.device.ui(description='More options').click(timeout=30)

    def edit_post(self):
        d, text = self.device, marker('jerboa-android-edited')
        self._own_post()
        self._menu_item('Edit')
        title = d.ui(className='android.widget.EditText', instance=0)
        title.wait(timeout=30)
        title.clear_text()
        d.type_into(title, text)
        d.hide_keyboard()
        d.ui(descriptionMatches='(?i)save|submit|update').click(timeout=15)
        checks.post_body(self.created['id'], text)
        self.created['title'] = text   # its first field is the title: the post is called so now
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_post()
        self._menu_item('Delete')
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def view(self):
        self._community('apps')
        self.device.wait_text(SEED_TITLE, timeout=60)
        return 'its search finds apps, which lists the seeded post'

    def reply(self):
        d, text = self.device, marker('jerboa-android-reply')
        self._seed()
        self._row_of("Harness: dora's comment", 'Reply to this comment')
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        d.type_into(editor, text)
        d.ui(description='Send reply').click(timeout=15)
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._seed()
        self.device.ui(description='Upvote').click(timeout=30)
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._seed()
        self._row_of("Harness: dora's comment", 'Upvote')
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment; PieFed counts it"

    def save(self):
        self._seed()
        self.device.ui(description='Add to bookmarks').click(timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def edit_comment(self):
        d = self.device
        edited = self.commented + '-edited'
        self._seed()
        self._row_of(self.commented, 'More options')
        self._menu_item('Edit')
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        editor.clear_text()
        d.type_into(editor, edited)
        d.ui(description='Save comment edit').click(timeout=15)
        comment = checks.comment_with(self.world['seed']['id'], edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text (comment {comment})'

    def delete_comment(self):
        comment = checks.comment_with(self.world['seed']['id'], self.commented)
        self._seed()
        self._row_of(self.commented, 'More options')
        self._menu_item('Delete')
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def find_community(self):
        self._community(JOIN_COMMUNITY)
        self.device.wait_text(JOIN_TITLE, timeout=60)
        return f'its search finds {JOIN_COMMUNITY}, which opens'

    def join(self):
        self._community(JOIN_COMMUNITY)
        self.device.tap('Subscribe', exact=True, timeout=30)
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY}; PieFed has alice as a member'

    def leave(self):
        self._community(JOIN_COMMUNITY)
        self.device.tap('Joined', 'Subscribed', 'Unsubscribe', exact=True, timeout=30)
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def inbox(self):
        d = self.device
        d.tap_tab('Inbox')
        d.tap('Replies', exact=True, timeout=30)
        d.wait_text("Harness: dora's reply", "Harness: dora’s reply", timeout=60)
        return "its inbox's Replies show dora's reply"

    def read_message(self):
        d = self.device
        d.tap_tab('Inbox')
        d.tap('Messages', exact=True, timeout=30)
        d.wait_text(MESSAGE, timeout=60)
        return f"its inbox's Messages show dora's {MESSAGE!r}"

    def report(self):
        d = self.device
        self._seed()
        self.device.ui(description='More options').click(timeout=30)
        self._menu_item('Report')
        d.type_into(d.ui(className='android.widget.EditText', instance=0), 'Reported by the interop harness')
        d.hide_keyboard()
        d.ui(descriptionMatches='Submit|Report').click(timeout=30) if d.ui(descriptionMatches='Submit|Report').exists \
            else d.tap('Submit', 'Report', exact=True)
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def search(self):
        self._search(QUERY)
        self.device.wait_text(SEED_TITLE, timeout=60)
        return 'its search finds the seeded post'

    def profile(self):
        d = self.device
        self._seed()
        d.tap('dora', exact=True, timeout=30)
        d.tap('Posts', exact=True, timeout=30)
        d.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile, opened from her post, lists her photo"

    def send_message(self):
        d, text = self.device, marker('jerboa-android-message')
        self._seed()
        d.tap('dora', exact=True, timeout=30)
        d.ui(description='More options').click(timeout=30)
        d.tap('Send a message', timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        field.wait(timeout=30)
        d.type_into(field, text)
        d.hide_keyboard()
        d.ui(description='Submit').click(timeout=15)
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return f'messaged dora {text!r} from her profile; she has it'

    def block_community(self):
        self._community(JOIN_COMMUNITY)
        self._row_of(JOIN_TITLE, 'More options')
        self._menu_item('Block')
        if self.device.ui(textContains=JOIN_COMMUNITY).wait(timeout=10):   # it asks whom: dora or the community
            self.device.tap(JOIN_COMMUNITY, timeout=15)
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f"blocked {JOIN_COMMUNITY} from its post's menu; PieFed has the block"

    def moderate(self):
        d = self.device
        title = checks.rows('SELECT title FROM post WHERE id = %s', self.world['mod_post']['id'])[0][0]
        self._community(MOD_COMMUNITY)
        self._row_of(title, 'More options')
        self._menu_item('Moderation')
        self._menu_item('Remove post')
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.wait(timeout=10):
            d.type_into(field, 'Removed by the interop harness')
            d.hide_keyboard()
        d.ui(description='Submit').click(timeout=30)
        if self._absent('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.world['mod_post']['id']):
            raise AssertionError(f'PieFed has not removed the post; on screen: {d.screen_text()[:400]}')
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"

    def block_user(self):
        self._community(MORE)
        self._row_of(GUS_TITLE, 'More options')
        self._menu_item('Block')
        if self.device.ui(textContains='gus').wait(timeout=10):   # it asks whom: gus or the community
            self.device.tap('gus', timeout=15)
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return "blocked gus from his post's menu; PieFed has the block"

    def comment(self):
        d, text = self.device, marker('jerboa-android')
        self.home()
        d.tap(SEED_TITLE)
        d.tap_until(lambda: d.ui(description='Reply to post').click(timeout=30), 'Type your comment')
        editor = d.ui(className='android.widget.EditText', instance=0)
        editor.wait(timeout=30)
        d.type_into(editor, text)
        d.ui(description='Send reply').click(timeout=15)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        d.wait_text(text, timeout=30)
        self.commented = text
        return f'commented {text!r} on the seeded post with the Lemmy API; PieFed has it'


class PixelfedApp(AndroidDriver):
    """Pixelfed's own app (pixelfed/pixelfed-rn, React Native). Its release reads /api/v2.1/config before
    signing in and goes on only for a Pixelfed of 0.14.4 or later, which PieFed says on Pixelfed's paths alone.
    Its welcome screen's SERVER button > the server > Sign in; PieFed's pages open in the browser, and PieFed sends the
    code back to pixelfed://. Its tabs are icons labelled Home, Trending, Notifications, Search and Profile; the
    camera is the home screen's top left. A profile shows only its photos and videos (pf_type, `_pe=1`)."""



    def login(self):
        d = self.device
        server = d.ui(descriptionContains='SERVER')
        server.wait(timeout=90)
        # its server sheet opens with the current server selected and the keyboard up; the sheet's field is not
        # always in the hierarchy, so the server is typed through the keyboard, over the selection
        d.tap_until(lambda: server.click(timeout=15), 'Pick your server', wait=10)   # a tap can be swallowed
        for _ in range(3):
            d.type_focused('piefed.test')
            if d.ui(text='Use piefed.test').wait(timeout=10):
                break
            field = d.ui(className='android.widget.EditText', instance=0)
            if field.exists:   # a keyboard that added or kept a character: set the field itself
                field.set_text('piefed.test')
                if d.ui(text='Use piefed.test').wait(timeout=10):
                    break
        d.hide_keyboard()
        d.wait_text('Use piefed.test', timeout=30, contains=False)
        d.tap_until(lambda: d.tap('Use piefed.test', exact=True), 'Sign in', wait=15)   # a tap can be swallowed
        # Sign in reads /api/v2.1/config (a Pixelfed of 0.14.4 or later) and opens PieFed's pages in the browser
        d.tap_until(lambda: d.tap('Sign in', exact=True), 'Log In', 'Allow', wait=30)
        chrome_first_run(d)
        piefed_consent(d, self.package, signed_in=('Your story', 'Trending'))
        return 'logged in as alice through OAuth; its /api/v2.1/config check was told Pixelfed 0.15.2'

    def photo(self):
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(3):   # a tab tap while its home feed still loads is swallowed
            d.tap_tab('Search')
            if field.wait(timeout=10):
                break
        # its search screen: one field, whose results (/api/v2/search) come as it is typed into
        d.type_into(field, 'dora')
        d.hide_keyboard()   # its suggestion strip offers a "dora" too
        d.ui(descriptionStartsWith='dora, @dora').click(timeout=60)
        # the grid's tiles carry no label: its first tile is the first thing to tap below the Posts and Reposts tabs
        d.wait_text('Reposts', timeout=60)
        tabs_bottom = d.ui(description='Reposts').info['bounds']['bottom']
        d.tap_until(lambda: d.ui.click(d.ui.info['displayWidth'] // 6, tabs_bottom + d.ui.info['displayWidth'] // 6),
                    PHOTO_TITLE, wait=20)
        d.wait_text(PHOTO_TITLE, timeout=60)
        return f"dora's profile shows her photo {PHOTO_TITLE!r} in its grid (pf_type photo), and it opens"

    ACTIONS = ('like', 'comment', 'share')   # its post's icons, left to right (Feather glyphs, no labels)

    def _action(self, action: str):
        """One of the open post's action icons: the clickable private-use glyphs (\\ue000-\\uf8ff) on its action row,
        taken in order. The row is the one holding the most of them."""
        d = self.device
        glyphs = []
        for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node'):
            label = node.get('content-desc') or node.get('text') or ''
            if node.get('clickable') == 'true' and len(label) == 1 and '' <= label <= '':
                left, top, right, bottom = map(int, re.findall(r'\d+', node.get('bounds')))
                glyphs.append((top, left, right, bottom))
        rows = []   # glyphs within a few pixels of each other's top are one row (they differ by a few)
        for top, left, right, bottom in sorted(glyphs):
            if rows and abs(rows[-1][0][1] - top) <= 15:
                rows[-1].append((left, top, right, bottom))
            else:
                rows.append([(left, top, right, bottom)])
        row = sorted(max(rows, key=len))
        assert len(row) >= 3, f'no row of three action icons: {row}'
        left, top, right, bottom = row[self.ACTIONS.index(action)]
        d.ui.click((left + right) // 2, (top + bottom) // 2)

    def like(self):
        self.photo()
        self._action('like')
        checks.post_vote(self.world['alice_id'], self.world['photo']['id'])
        return "liked dora's photo; PieFed counts it as an upvote"

    def share(self):
        d = self.device
        self.photo()
        self._action('share')
        for confirm in ('Share', 'Boost', 'Reblog', 'Yes', 'OK'):
            if d.ui(text=confirm).exists:
                d.ui(text=confirm).click()
                break
        checks.boosted(self.world['alice_id'], self.world['photo']['id'])
        return "shared dora's photo; PieFed has the boost"

    def comment(self):
        d, text = self.device, marker('pixelfed-android-comment')
        self.photo()
        d.tap('Add a comment…', timeout=30)
        d.type_focused(text)
        self._click_dumped('Post')   # its send, the clickable Post (the screen's title says Post too)
        checks.comment_with(self.world['photo']['id'], text)
        return f"commented {text!r} on dora's photo; PieFed has it"

    def feed(self):
        d = self.device
        d.tap_tab('Home')
        d.reveal('finn', swipes=8, exact=True)
        return "its home feed shows finn's photo (alice follows finn)"

    def discover(self):
        d = self.device
        d.tap_until(lambda: d.tap_tab('Trending'), 'Today', wait=20)
        for _ in range(20):   # its grid of today's photos: tiles with no label, below the range chips
            tiles = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                     for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                     if not (node.get('content-desc') or node.get('text'))]
            tiles = [box for box in tiles if box[1] > 400 and box[3] < 2100 and box[2] - box[0] > 200]
            if tiles:
                break
            time.sleep(3)
        assert tiles, 'its trending screen shows no photo'
        left, top, right, bottom = tiles[0]
        d.ui.click((left + right) // 2, (top + bottom) // 2)
        assert d.ui(textMatches='(?i).*(dora|finn).*').wait(timeout=60), 'its trending photo is no harness photo'
        return "its trending screen shows a harness member's photo, which opens"

    def notifications(self):
        d = self.device
        d.tap_until(lambda: d.tap_tab('Notifications'), 'dora', wait=30)
        return "its notifications show dora's activity"


    def post_photo(self):
        text = marker('pixelfed-android')
        found = self._post_photo(text)
        return f"posted a photo captioned {text!r} through its camera; PieFed has it as alice's image post {found}"

    def sensitive(self):
        text = marker('pixelfed-android-sensitive')
        found = self._post_photo(text, sensitive=True)
        assert checks.rows('SELECT nsfw FROM post WHERE id = %s', found)[0][0], 'PieFed has it without a warning'
        return f'posted a photo marked sensitive; PieFed has post {found} behind a warning (NSFW)'

    def followers_only(self):
        text = marker('pixelfed-android-followers')
        found = self._post_photo(text, scope='followers')
        visibility = checks.rows('SELECT visibility FROM post WHERE id = %s', found)[0][0]
        assert visibility == 'followers', f'PieFed has it as {visibility!r}'
        return f'posted a photo to followers only; PieFed has post {found} as followers-only'

    def delete(self):
        """Its own photo, from its profile's grid > the post's menu (its header's right) > Delete > its confirm."""
        d = self.device
        text = marker('pixelfed-android')
        post = checks.post_with(text, self.world['alice_id'])[0]
        d.tap_until(lambda: d.tap_tab('Profile'), 'Posts', wait=20)
        tabs_bottom = d.ui(description='Reposts').info['bounds']['bottom']
        width = d.ui.info['displayWidth']
        for index in range(6):   # its grid, newest first, three across: the tile whose post says `text`
            column, row = index % 3, index // 3
            d.ui.click(width * (2 * column + 1) // 6, tabs_bottom + width * (2 * row + 1) // 6)
            if d.ui(textContains=text).wait(timeout=10):
                break
            d.ui.press('back')
            d.wait_text('Reposts', timeout=30)
        else:
            raise AssertionError(f'no tile of its grid opens {text!r}')
        self._post_menu()
        d.tap('Delete', exact=True, timeout=30)
        d.ui(textMatches='(?i)^delete$', clickable=True).click(timeout=15)
        checks.post_gone(post)
        return 'deleted its photo post; PieFed has removed it'

    def _post_menu(self):
        """The open post's menu: the glyph at its header's right, beside the author's name."""
        d = self.device
        glyphs = [node for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                  if node.get('clickable') == 'true' and len(node.get('content-desc') or '') == 1]
        top = [node for node in glyphs if int(re.findall(r'\d+', node.get('bounds'))[1]) < 400]
        header = max(top, key=lambda node: int(re.findall(r'\d+', node.get('bounds'))[0]))
        left, upper, right, lower = map(int, re.findall(r'\d+', header.get('bounds')))
        d.ui.click((left + right) // 2, (upper + lower) // 2)

    def follow(self):
        """dora's profile, from its search (the photo step's way), and its Follow."""
        d = self.device
        field = d.ui(className='android.widget.EditText', instance=0)
        for _ in range(3):
            d.tap_tab('Search')
            if field.wait(timeout=10):
                break
        d.type_into(field, 'dora')
        d.hide_keyboard()
        d.ui(descriptionStartsWith='dora, @dora').click(timeout=60)
        follow = d.ui(description='Follow')
        if not follow.wait(timeout=60):
            follow = d.ui(text='Follow')
        follow.click(timeout=15)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def report(self):
        """dora's photo > its menu > Report > a reason > its submit."""
        d = self.device
        self.photo()
        self._post_menu()
        d.tap('Report', exact=True, timeout=30)
        for _ in range(4):   # a reason, then its submit, by whichever the screen shows
            reason = d.ui(textMatches="(?i)^(spam|it's spam|sensitive content|other)$")
            if reason.wait(timeout=10):
                reason.click()
            submit = d.ui(textMatches='(?i)^(submit|send|report|next)$')
            if not submit.wait(timeout=10):
                break
            submit.click()
        if self._absent('SELECT 1 FROM report WHERE reporter_id = %s AND suspect_post_id = %s',
                        self.world['alice_id'], self.world['photo']['id']):
            raise AssertionError(f'PieFed has no report; on screen: {self.device.screen_text()[:500]}')
        return "reported dora's photo; its moderators have the report"

    def _post_photo(self, text: str, sensitive: bool = False, scope: str = '') -> int:
        """A photo post through its camera, as its people post: the home screen's camera (top left) > its gallery >
        Android's photo picker on a picture put in Pictures > Add > its Edit screen's Next > a caption > Share. The
        app uploads the photo (/api/v2/media) and posts it (/api/v1/statuses); PieFed has it in alice's microblog as
        an image post."""
        d = self.device
        d.adb.sync.push(io.BytesIO(png(320, 240)), f'/sdcard/Pictures/{text}.png')
        d.scan_media()
        d.tap_tab('Home')
        # the home screen's camera, top left of its header, is an unlabelled icon
        width, height = d.ui.info['displayWidth'], d.ui.info['displayHeight']
        d.tap_until(lambda: d.ui.click(width * 0.075, height * 0.08), 'Photo', wait=20)
        # its camera: the gallery, bottom left, is an icon font's glyph (Ionicons' images)
        d.ui(description='\uf391').click(timeout=30)
        d.ui(descriptionContains='Photo taken').click(timeout=60)   # the photo picker's tile of the pushed picture
        d.tap('Add (1)', exact=True, timeout=30)   # the picker takes several: its Add confirms the one
        d.wait_text('Filter', 'Crop', timeout=60)
        d.tap('Next', exact=True)
        # New Post opens with the keyboard up, and its fields are out of the hierarchy while it shows
        d.wait_text('New Post', timeout=30)
        # its fields, the photo's alt text then the caption, are below the photo, where the keyboard it opens with
        # covers them, and a list leaves what it does not show out of the hierarchy: the form is scrolled up to them
        caption = d.ui(className='android.widget.EditText', instance=1)
        for _ in range(6):
            if caption.wait(timeout=3):
                break
            d.ui.swipe(width // 2, int(height * 0.45), width // 2, int(height * 0.15), duration=0.3)
        # the field leaves the hierarchy again as the layout shifts: tapped where it was, and typed through the keyboard
        bounds = caption.info['bounds']
        d.ui.click((bounds['left'] + bounds['right']) // 2, (bounds['top'] + bounds['bottom']) // 2)
        time.sleep(1)
        d.type_focused(text)   # not to be seen in the hierarchy while the keyboard shows: PieFed's post says it
        time.sleep(1)
        if sensitive or scope:
            d.hide_keyboard()
            if sensitive:
                self._switch_on('Mark as sensitive')
            if scope:
                d.ui(descriptionContains='Visibility').click(timeout=30)
                d.ui(descriptionMatches=f'(?i).*({scope}).*', clickable=True).click(timeout=30)
        d.tap('Share', exact=True)   # in the header, above the keyboard
        # from the database: a community's listing shows public posts only (a followers-only one is not there)
        found = checks.post_with(text, self.world['alice_id'])[0]
        # a photo, not words alone: an image post once PieFed's media pipeline has the upload (a link until then)
        wait_for(lambda: checks.rows('SELECT 1 FROM post WHERE id = %s AND type = 3', found),   # type 3: image
                 timeout=120, interval=3)
        return found

    def story_view(self) -> str:
        """A story: a microblog photo of finn's from the last day, while alice follows him (as the world has
        it), is in the home screen's carousel under finn's name, and opens."""
        d, finn, title = self.device, self.world['finn'], marker('pixelfed-android-story')
        uploaded = finn.http.post('/upload/image', files={'file': ('story.png', png(240, 320), 'image/png')})
        story = finn.post(title, '', finn.microblogs_id(), url=uploaded.raise_for_status().json()['url'])['post']
        wait_for(lambda: finn.get_post(story['id'])['post']['post_type'] == 'Image', timeout=120, interval=3)
        # the carousel is read when the home screen is built, not on its pull to refresh: the app is started again
        d.ui.app_start(self.package, wait=True, stop=True)
        own = d.ui(text='Your story')
        own.wait(timeout=60)
        # finn's node: his name in the carousel's row, beside "Your story" (his feed post's header names him too)
        row = own.info['bounds']
        node = d.ui(text='finn')
        assert node.wait(timeout=30), 'the carousel has no story of finn\'s'
        shown = [found.info['bounds'] for found in node]
        assert any(abs(bounds['top'] - row['top']) < 40 for bounds in shown), \
            f'finn is not in the carousel beside Your story ({row}): {shown}'
        in_row = next(found for found in node if abs(found.info['bounds']['top'] - row['top']) < 40)
        in_row.click()
        time.sleep(5)
        d.ui.screenshot(str(RESULTS / 'pixelfed-android-story.png'))
        (RESULTS / 'pixelfed-android-story.xml').write_text(d.ui.dump_hierarchy())
        return f"finn's microblog photo {title!r} is a story in its home carousel, and opens"

    def send_message(self) -> str:
        """A direct message: Home's paper plane > Messages > New message > dora, found by the search (direct
        lookup) > Chat (a conversation started: a request of dora's, who does not follow alice) > the message > Send.
        dora answers through alpha, which accepts it, and her answer shows in the conversation, polled by min_id. Then a
        photo with a caption, which dora's web chat shows."""
        d, dora, text = self.device, self.world['dora'], marker('pixelfed-android-dm')
        d.tap_tab('Home')
        width, height = d.ui.info['displayWidth'], d.ui.info['displayHeight']
        # Messages: the unlabelled paper plane at the home header's right; a tap can be swallowed
        d.tap_until(lambda: d.ui.click(width * 0.925, height * 0.08), 'New message', wait=15)
        d.ui(description='New message').click(timeout=30)
        search = d.ui(className='android.widget.EditText', instance=0)
        search.click(timeout=30)
        time.sleep(1)
        d.type_focused('dora')
        person = d.ui(className='android.widget.CheckBox', descriptionStartsWith='dora')   # a result: "dora, dora"
        person.wait(timeout=30)
        d.hide_keyboard()
        d.tap_until(lambda: person.click(timeout=15), '1 of 9', wait=10)
        d.tap('Chat', exact=True)
        # dora's message (the world's) waits as a request: it is accepted, as its screen asks, before alice can write
        if d.ui(text='Accept message request from dora?').wait(timeout=15):
            d.tap('Accept', exact=True)
        field = d.ui(className='android.widget.EditText', description='Message')
        field.click(timeout=60)
        time.sleep(1)
        d.type_focused(text)
        d.ui(description='Send').click(timeout=15)

        def received(content):
            listed = dora.http.get('/private_message/list', params={'limit': 20}).raise_for_status().json()
            return next((pm for pm in listed['private_messages'] if pm['private_message']['content'] == content),
                        None)
        message = wait_for(lambda: received(text), timeout=60, interval=2)
        sent = f'messaged dora {text!r} from its chat; she has it'
        # the conversation goes on in the same screens: dora's answer, then a photo, recorded as the steps read-message
        # and message-photo (AndroidDriver._from)
        answer = f'{text}-answer'

        def read():
            dora.http.post('/private_message', json={'recipient_id': message['creator']['id'],
                                                     'content': answer}).raise_for_status()
            d.wait_text(answer, timeout=60)
            return f'her answer {answer!r} shows in the conversation, polled by min_id'
        if self._within('read-message', read):
            self._within('message-photo', lambda: self._message_photo(d, text, field, received))
        return sent

    def read_message(self) -> str:
        return self._from('read-message')

    def message_photo(self) -> str:
        return self._from('message-photo')

    def _message_photo(self, d, text, field, received):
        # a photo: the attach button opens Android's photo picker on a picture put in Pictures; the app
        # uploads it at once (/api/v2/media) and shows it above the field; its caption names the message
        d.adb.sync.push(io.BytesIO(png(200, 150)), f'/sdcard/Pictures/{text}-pic.png')
        d.scan_media()
        d.ui(description='Add photos or videos').click(timeout=15)
        d.ui(descriptionContains='Photo taken').click(timeout=60)
        if d.ui(text='Add (1)').wait(timeout=5):   # a picker that takes several asks to confirm
            d.tap('Add (1)', exact=True)
        d.ui(description='Remove attachment').wait(timeout=60)
        caption = f'{text}-photo'
        field.click(timeout=15)
        time.sleep(1)
        d.type_focused(caption)
        d.ui(description='Send').click(timeout=15)
        photo = wait_for(lambda: received(caption), timeout=60, interval=2)
        page = PieFedWeb(*DORA).http.get(f"/chat/{photo['conversation_id']}").raise_for_status().text
        shown = page[page.index(caption):]
        shown = shown.split('id="message_')[0]   # the photo's own message, to the next one
        assert 'message_picture' in shown and '<img' in shown, 'dora\'s web chat does not show the photo'
        return f'a photo captioned {caption!r} reached her, and her web chat shows it'


class PixelDroid(AndroidDriver):
    """PixelDroid (pixeldroid/PixelDroid, F-Droid org.pixeldroid.app): native, Pixelfed's API where it
    differs from Mastodon's. Its login screen takes the domain; it reads the standard nodeinfo, which tells its agent
    Pixelfed, and opens PieFed's pages in the browser, which send the code back to oauth2redirect://. A
    first login asks about a tutorial. Its tabs are Home, Search, Create, Updates and Public."""


    def login(self):
        d = self.device
        d.adb.shell(['pm', 'grant', self.package, 'android.permission.CAMERA'])   # its Create tab opens the camera
        d.type_into(d.ui(resourceId=self.id('editText')), 'piefed.test')
        d.hide_keyboard()
        d.ui(resourceId=self.id('connect_instance_button')).click(timeout=30)
        chrome_first_run(d)
        piefed_consent(d, self.package, signed_in=('No, continue',))
        d.tap('No, continue', exact=True)
        d.wait_text('Home', timeout=60)
        return 'logged in as alice through OAuth; its nodeinfo check was told Pixelfed (S6), so it did not warn'

    def photo(self):
        d = self.device
        d.tap_tab('Search')
        d.ui(resourceId=self.id('search')).click(timeout=30)
        d.type_focused('dora')
        d.ui.press('enter')
        d.tap('ACCOUNTS', exact=True, timeout=60)
        d.tap('@dora', exact=True, timeout=60)   # her row (the field says dora too): her profile
        tiles = d.ui(resourceId=self.id('postPreview'))
        tiles.wait(timeout=60)
        for index in range(4):   # her grid, newest first: her photo is among its tiles (her quote post is newer)
            d.ui(resourceId=self.id('postPreview'), instance=index).click(timeout=30)
            if d.ui(textContains=PHOTO_TITLE).wait(timeout=15):
                break
            d.ui.press('back')
            tiles.wait(timeout=30)
        d.wait_text(PHOTO_TITLE, timeout=30)
        return f"its search finds dora; her profile's grid shows her photo {PHOTO_TITLE!r}, and it opens"

    def _dora_photo(self):
        """dora's photo, opened from her profile's grid (the photo step's way)."""
        self.photo()
        self.device.ui(resourceId=self.id('liker')).wait(timeout=30)

    def like(self):
        self._dora_photo()
        self.device.ui(resourceId=self.id('liker')).click(timeout=30)
        checks.post_vote(self.world['alice_id'], self.world['photo']['id'])
        return "liked dora's photo; PieFed counts it as an upvote"

    def share(self):
        d = self.device
        self._dora_photo()
        d.ui(resourceId=self.id('reblogger')).click(timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=5):
            d.ui(resourceId='android:id/button1').click()
        checks.boosted(self.world['alice_id'], self.world['photo']['id'])
        return "shared dora's photo; PieFed has the boost"

    def comment(self):
        d, text = self.device, marker('pixeldroid-android-comment')
        self._dora_photo()
        d.type_into(d.ui(resourceId=self.id('editComment')), text)
        d.ui(resourceId=self.id('submitComment')).click(timeout=30)
        checks.comment_with(self.world['photo']['id'], text)
        return f"commented {text!r} on dora's photo; PieFed has it"

    def bookmark(self):
        d = self.device
        self._dora_photo()
        d.ui(resourceId=self.id('status_more')).click(timeout=30)
        d.tap('Bookmark', timeout=30)
        checks.saved(self.world['alice_id'], self.world['photo']['id'])
        return "bookmarked dora's photo; it is in her saved posts"

    def report(self):
        d = self.device
        self._dora_photo()
        d.ui(resourceId=self.id('status_more')).click(timeout=30)
        d.tap('Report', timeout=30)
        field = d.ui(className='android.widget.EditText', instance=0)
        if field.wait(timeout=15):
            d.type_into(field, 'Reported by the interop harness')
            d.hide_keyboard()
        d.ui(resourceId=self.id('reportButton')).click(timeout=30)
        if self._absent('SELECT 1 FROM report WHERE reporter_id = %s AND suspect_post_id = %s',
                        self.world['alice_id'], self.world['photo']['id']):
            raise AssertionError(f'PieFed has no report; on screen: {self.device.screen_text()[:500]}')
        return "reported dora's photo; its moderators have the report"

    def feed(self):
        d = self.device
        d.tap_tab('Home')
        d.reveal('Harness finn photo', swipes=6)
        return "its home feed shows finn's photo (alice follows finn)"

    def discover(self):
        d = self.device
        d.tap_tab('Public')
        d.reveal('finn', swipes=12, exact=True)   # the instance's posts, newest first: finn's photo among them
        return "its public feed shows finn's photo"

    def notifications(self):
        d = self.device
        d.tap_tab('Updates')
        d.wait_text('dora', timeout=60)
        return 'its updates show activity of dora\'s'


    def _pick_photo(self, name: str) -> None:
        """Create > its camera's gallery > Android's photo picker on a picture put in Pictures."""
        d = self.device
        d.adb.sync.push(io.BytesIO(png(320, 240)), f'/sdcard/Pictures/{name}.png')
        d.scan_media()
        d.launch(self.package)   # afresh on its Home tab, whatever the last step left open (it stays logged in)
        d.ui(resourceId=self.id('tabsId')).wait(timeout=60)
        d.tap_tab('Create')
        d.ui(resourceId=self.id('photo_view_button')).click(timeout=30)
        d.ui(descriptionContains='Photo taken').click(timeout=60)
        if d.ui(textStartsWith='Add').wait(timeout=5):   # a picker that takes several confirms the one
            d.ui(textStartsWith='Add').click()

    def _account(self, name: str):
        """`name`'s profile, from its search's Accounts (the photo step's way)."""
        d = self.device
        d.tap_tab('Search')
        d.ui(resourceId=self.id('search')).click(timeout=30)
        d.type_focused(name)
        d.ui.press('enter')
        d.tap('ACCOUNTS', exact=True, timeout=60)
        d.tap(f'@{name}', exact=True, timeout=60)

    def follow(self):
        d = self.device
        self._account('dora')
        d.ui(textMatches='(?i)^follow$').click(timeout=60)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def delete(self):
        """Its own photo post, from its profile's grid (its newest tile) > its menu > Delete > its confirmation."""
        d = self.device
        text = marker('pixeldroid-android')
        post = checks.post_with(text, self.world['alice_id'])[0]
        # its home feed, where her own post shows: the post's menu is the status_more above its description
        d.tap_tab('Home')
        d.reveal(text, swipes=8)
        description = d.ui(textContains=text).info['bounds']['top']
        menus = [tuple(map(int, re.findall(r'\d+', node.get('bounds'))))
                 for node in ET.fromstring(d.ui.dump_hierarchy()).iter('node')
                 if (node.get('resource-id') or '').endswith(':id/status_more')]
        above = [box for box in menus if box[1] < description]
        assert above, 'no menu above its post'
        left, top, right, bottom = max(above, key=lambda box: box[1])
        d.ui.click((left + right) // 2, (top + bottom) // 2)
        d.tap('Delete', exact=True, timeout=30)
        for label in ('(?i)^delete$', '(?i)^ok$', '(?i)^yes$'):
            if d.ui(textMatches=label, clickable=True).wait(timeout=5):
                d.ui(textMatches=label, clickable=True).click()
                break
        checks.post_gone(post)
        return 'deleted its photo post; PieFed has removed it'

    def _post(self, text: str, sensitive: bool = False) -> int:
        """A photo post through its Create tab, with its post screen's NSFW switch as asked."""
        d, alice = self.device, self.world['alice']
        self._pick_photo(text)
        d.ui(resourceId=self.id('post_creation_next_button')).click(timeout=60)
        d.type_into(d.ui(resourceId=self.id('new_post_description_input_field')), text)
        d.hide_keyboard()
        if sensitive:
            switch = d.ui(resourceId=self.id('nsfwSwitch'))
            switch.click(timeout=30)
            assert switch.info['checked'], 'its NSFW switch did not turn on'
        d.ui(resourceId=self.id('post_submission_send_button')).click(timeout=60)
        found = find_post(alice, alice.microblogs_id(), text, timeout=90)['post']
        wait_for(lambda: alice.get_post(found['id'])['post']['post_type'] == 'Image', timeout=120, interval=3)
        return found['id']

    def sensitive(self):
        text = marker('pixeldroid-android-sensitive')
        found = self._post(text, sensitive=True)
        assert checks.rows('SELECT nsfw FROM post WHERE id = %s', found)[0][0], 'PieFed has it without a warning'
        return f'posted a photo marked sensitive; PieFed has post {found} behind a warning (NSFW)'

    def post_photo(self):
        """A photo post (/api/v2/media, then /api/v1/statuses) through its Create tab; PieFed has it as alice's image
        post in her microblog."""
        d, text = self.device, marker('pixeldroid-android')
        alice = self.world['alice']
        self._pick_photo(text)
        d.ui(resourceId=self.id('post_creation_next_button')).click(timeout=60)
        d.type_into(d.ui(resourceId=self.id('new_post_description_input_field')), text)
        d.hide_keyboard()
        d.ui(resourceId=self.id('post_submission_send_button')).click(timeout=60)
        found = find_post(alice, alice.microblogs_id(), text, timeout=90)['post']
        wait_for(lambda: alice.get_post(found['id'])['post']['post_type'] == 'Image', timeout=120, interval=3)
        return f"posted a photo captioned {text!r}; PieFed has it as alice's image post {found['id']}"

    def story_post(self):
        """A story (stories/add, then stories/publish) through its Create tab; PieFed has it as alice's image post
        in her microblog."""
        d, text, alice = self.device, marker('pixeldroid-android'), self.world['alice']
        before = {post['post']['id'] for post in alice.http.get('/post/list', params={
            'community_id': alice.microblogs_id(), 'sort': 'New', 'limit': 50}).raise_for_status().json()['posts']}
        self._pick_photo(f'{text}-story')
        d.ui(resourceId=self.id('buttonStory')).click(timeout=60)
        d.ui(resourceId=self.id('post_creation_next_button')).click(timeout=60)
        d.ui(resourceId=self.id('post_submission_send_button')).click(timeout=60)

        def story():
            posts = alice.http.get('/post/list', params={'community_id': alice.microblogs_id(), 'sort': 'New',
                                                         'limit': 50}).raise_for_status().json()['posts']
            return next((post['post'] for post in posts if post['post']['id'] not in before
                         and post['creator']['user_name'] == ALICE[0]), None)
        published = wait_for(story, timeout=90, interval=3)
        return f"published a story, which PieFed has as alice's post {published['id']}"


class Fedilab(AndroidDriver):
    """Fedilab (tom79/Fedilab, F-Droid fr.gouv.etalab.mastodon): native. It reads nodeinfo, which says
    piefed, and speaks Mastodon's API to any software it does not know. Its login screen takes the instance >
    Continue; PieFed's pages open in a Chrome custom tab, and PieFed sends the code back to fedilab://."""


    def login(self):
        d = self.device
        d.type_into(d.ui(resourceId=self.id('login_instance')), 'piefed.test')
        d.hide_keyboard()
        for _ in range(3):   # a tap as the keyboard closes is lost, or lands on the instance list: until PieFed's page
            d.hide_keyboard()
            d.ui(resourceId=self.id('continue_button')).click(timeout=30)
            if not d.ui(resourceId=self.id('login_instance')).wait_gone(timeout=15):
                continue
            if d.ui(textContains='Select a category').wait(timeout=3):   # its instance list: back, and again
                d.ui.press('back')
                d.ui(resourceId=self.id('login_instance')).wait(timeout=15)
                continue
            break
        chrome_first_run(d)
        piefed_consent(d, self.package)
        # a new install shows its release notes, and a warning that no push distributor is installed (Disable turns
        # push off, so it does not come back), over the home screen, in either order
        button = d.ui(textMatches='^(Disable|Close)$', clickable=True)
        for _ in range(4):
            if not button.wait(timeout=20):
                break
            try:   # whichever is there as it is tapped: one dialog may give way to the other between look and tap
                button.click(timeout=5)
            except Exception:
                pass
        return 'logged in as alice through OAuth'

    def _thread(self):
        d = self.device
        self.search()
        d.tap(SEED_TITLE)
        d.ui(resourceId=self.id('action_button_reply')).wait(timeout=30)

    def _first(self, name: str):
        return self.device.ui(resourceId=self.id(name), instance=0)

    def thread(self):
        self._thread()
        self.device.reveal('Harness: dora', swipes=4)
        return "the seeded post's thread shows dora's comment"

    def favourite(self):
        self._thread()
        self._first('action_button_favorite').click(timeout=30)
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'favourited the seeded post; PieFed counts it as an upvote'

    def boost(self):
        d = self.device
        self._thread()
        self._first('action_button_boost').click(timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=5):   # it may confirm a boost
            d.ui(resourceId='android:id/button1').click()
        checks.boosted(self.world['alice_id'], self.world['seed']['id'])
        return 'boosted the seeded post; PieFed has the boost'

    def bookmark(self):
        self._thread()
        self._first('action_button_bookmark').click(timeout=30)
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def _compose(self, text: str, warning: str = '', visibility: str = '', poll: bool = False):
        d = self.device
        d.ui(resourceId=self.id('compose')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('content')), text)
        if warning:
            d.ui(resourceId=self.id('button_sensitive')).click(timeout=15)
            d.type_into(d.ui(resourceId=self.id('content_spoiler')), warning)
        if visibility:
            d.hide_keyboard()
            d.ui(resourceId=self.id('button_visibility')).click(timeout=15)
            d.ui(resourceId=self.id(f'button_visibility_{visibility}')).click(timeout=15)
        if poll:
            d.hide_keyboard()
            d.ui(resourceId=self.id('button_attach')).click(timeout=15)
            d.ui(resourceId=self.id('button_poll')).click(timeout=15)
            d.ui(text='Choice 1').set_text('Yes')
            d.ui(text='Choice 2').set_text('No')
            d.hide_keyboard()
            d.tap('Save', exact=True, timeout=15)
        d.hide_keyboard()
        d.ui(resourceId=self.id('button_post')).click(timeout=30)

    def compose(self):
        text = marker('fedilab-android-post')
        self._compose(text)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['alice'].microblogs_id(), f'PieFed has it in community {found[5]}'
        return f'posted {text!r}; PieFed has it as her microblog post {found[0]}'

    def compose_community(self):
        text = marker('fedilab-android-community')
        self._compose(f'!apps@piefed.test {text}')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['community']['id'], f'PieFed has it in community {found[5]}, not apps'
        return f'posted {text!r} naming !apps; PieFed has it in apps as post {found[0]}'

    def cw(self):
        text, warning = marker('fedilab-android-cw'), 'Harness warning'
        self._compose(text, warning=warning)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[3] == warning, f'PieFed has the warning {found[3]!r}'
        return f'posted behind the warning {warning!r}; PieFed has it'

    def followers_only(self):
        text = marker('fedilab-android-followers')
        self._compose(text, visibility='private')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[2] == 'followers', f'PieFed has it as {found[2]!r}'
        return 'posted to followers only; PieFed has it as followers-only'

    def poll(self):
        text = marker('fedilab-android-poll')
        self._compose(text, poll=True)
        found = checks.post_with(text, self.world['alice_id'])
        if found[1] != 5:   # POST_TYPE_POLL
            raise AssertionError(f'PieFed has the status as a {found[1]}, not a poll post')
        return f'posted a poll; PieFed has it as poll post {found[0]}'

    def direct(self):
        text = marker('fedilab-android-direct')
        self._compose(f'@dora@piefed.test {text}', visibility='direct')
        if not checks.rows('SELECT 1 FROM chat_message WHERE body LIKE %s', f'%{text}%'):
            time.sleep(15)
        if not checks.rows('SELECT 1 FROM chat_message WHERE body LIKE %s', f'%{text}%') \
                and not checks.rows('SELECT 1 FROM post WHERE body LIKE %s', f'%{text}%'):
            raise AssertionError('PieFed has the direct status as neither a chat message nor a post')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return 'wrote a direct post to dora; PieFed has it as a message to her'

    def home(self):
        d = self.device
        d.ui(descriptionMatches='(?i)^home$').click(timeout=30) if d.ui(descriptionMatches='(?i)^home$').exists \
            else None   # its bottom bar's first tab, where it opens
        d.reveal('Harness microblog', swipes=6)
        return "its home timeline shows finn's microblog post (alice follows finn)"

    def notifications(self):
        d = self.device
        tab = d.ui(descriptionMatches='(?i)^notifications$')
        (tab if tab.exists else d.ui(textMatches='(?i)^notifications$')).click(timeout=30)
        d.wait_text('Harness: dora', 'dora', timeout=60)
        return "its notifications show dora's reply"

    def _more_of(self, title: str):
        """The More menu of the post titled `title`, found by its search and opened."""
        d = self.device
        self.search(title)
        d.tap(title, timeout=60)
        d.ui(resourceId=self.id('action_button_reply')).wait(timeout=30)
        self._first('action_button_more').click(timeout=30)

    def _confirm(self):
        if self.device.ui(resourceId='android:id/button1').wait(timeout=10):
            self.device.ui(resourceId='android:id/button1').click()

    def mute(self):
        d = self.device
        self._more_of(GUS_TITLE)
        d.tap('Mute', exact=True, timeout=30)   # its submenu, titled Mute too: its first item, Mute, under the title
        d.ui(text='Mute conversation').wait(timeout=15)
        d.ui(text='Mute', instance=1).click(timeout=15)
        self._confirm()
        checks.mutes_user(self.world['alice_id'], self.world['gus_id'])
        return "muted gus from his post's menu; PieFed has the mute"

    def block(self):
        """gus's profile, from his post's avatar (a post's menu offers no Block) > its menu > Block."""
        d = self.device
        self.search(GUS_TITLE)
        d.tap(GUS_TITLE, timeout=60)
        d.ui(resourceId=self.id('action_button_reply')).wait(timeout=30)
        self._first('avatar').click(timeout=30)
        d.ui(resourceId=self.id('account_follow')).wait(timeout=60)
        d.ui(description='More options').click(timeout=30)
        d.tap('Block', exact=True, timeout=30)
        self._confirm()
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def report(self):
        d = self.device
        self._more_of(SEED_TITLE)
        d.tap('Report', exact=True, timeout=30)
        if d.ui(text='Block').wait(timeout=5):   # its submenu, titled Report: Block, Report
            d.ui(text='Report', instance=1).click(timeout=15)
        for _ in range(5):   # its report flow: a reason, the posts, a comment, then submit
            # its reasons, by the start of their label (a typographic apostrophe in some: "It’s spam")
            for label in ("It['’]s spam", 'Spam', 'Something else', 'Other'):
                reason = d.ui(textMatches=f'(?s){label}.*')
                if reason.exists:
                    reason.click()
                    break
            nxt = d.ui(textMatches='(?i)^(next|submit|send|continue|done|report)$')
            if not nxt.wait(timeout=10):
                break
            nxt.click()
        if self._absent('SELECT 1 FROM report WHERE reporter_id = %s AND suspect_post_id = %s',
                        self.world['alice_id'], self.world['seed']['id']):
            raise AssertionError(f'PieFed has no report; on screen: {self.device.screen_text()[:500]}')
        return 'reported the seeded post; its moderators have the report'

    def edit(self):
        d = self.device
        text = marker('fedilab-android-post')
        edited = text + '-edited'
        post = checks.post_with(text, self.world['alice_id'])[0]
        self._more_of(text)
        d.tap('Edit message', exact=True, timeout=30)
        field = d.ui(resourceId=self.id('content'))
        field.wait(timeout=30)
        field.clear_text()
        d.type_into(field, edited)
        d.hide_keyboard()
        d.ui(resourceId=self.id('button_post')).click(timeout=30)
        checks.post_body(post, edited)
        return f'edited its post to {edited!r}; PieFed has the new text'

    def delete(self):
        d = self.device
        text = marker('fedilab-android-post')
        post = checks.post_with(text, self.world['alice_id'])[0]
        self._more_of(text)
        d.tap('Delete', exact=True, timeout=30)
        self._confirm()
        checks.post_gone(post)
        return 'deleted its post; PieFed has removed it'

    def _profile(self, name: str):
        """dora's profile, from her seeded post's author: its account search asks GET /api/v1/accounts/search, which
        PieFed does not serve (results/unserved.txt)."""
        d = self.device
        assert name == 'dora', 'only dora has a post the search finds'
        self.search()
        d.ui(resourceId=self.id('avatar')).click(timeout=30) if d.ui(resourceId=self.id('avatar')).exists \
            else d.tap('@dora', timeout=30)
        d.ui(resourceId=self.id('account_follow')).wait(timeout=60)

    def profile(self):
        self._profile('dora')
        self.device.reveal(PHOTO_TITLE, swipes=6)
        return "dora's profile shows her photo"

    def follow(self):
        self._profile('dora')
        self.device.ui(resourceId=self.id('account_follow')).click(timeout=30)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def unfollow(self):
        d = self.device
        self._profile('dora')
        d.ui(resourceId=self.id('account_follow')).click(timeout=30)
        if d.ui(resourceId='android:id/button1').wait(timeout=10):
            d.ui(resourceId='android:id/button1').click()
        checks.not_follows(self.world['alice_id'], self.world['dora_id'])
        return 'unfollowed dora; PieFed has no follow'

    def hashtag(self):
        d = self.device
        d.ui(resourceId=self.id('toolbar_search')).click(timeout=30)
        d.type_focused(f'#{HASHTAG}')
        d.ui.press('enter')
        d.hide_keyboard()
        d.tap('Tags', 'Hashtags', exact=True, timeout=30)
        d.ui(className='android.widget.TextView', textMatches=f'#?{HASHTAG}').click(timeout=60)
        d.wait_text('Harness microblog', timeout=60)
        return f"#{HASHTAG} shows finn's post"


    def search(self, query: str = QUERY):
        d = self.device
        d.ui(resourceId=self.id('toolbar_search')).click(timeout=30)
        d.type_focused(query)
        d.ui.press('enter')
        d.wait_text(SEED_TITLE if query == QUERY else query, timeout=60)
        return 'its search finds the seeded post'

    def reply(self):
        d, text = self.device, marker('fedilab-android')
        self.search()
        d.tap(SEED_TITLE)
        d.ui(resourceId=self.id('action_button_reply')).click(timeout=30)
        d.type_into(d.ui(resourceId=self.id('content')), text)
        d.hide_keyboard()
        d.ui(resourceId=self.id('button_post')).click(timeout=30)
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'

    def quote(self):
        """dora's post that quotes the seeded post, found by its search: the quoted post shows in it, or PieFed sends
        none to show."""
        d = self.device
        self.search(QUOTE_TITLE)
        d.tap(QUOTE_TITLE, timeout=60)
        if not d.ui(textContains=SEED_TITLE[:30]).wait(timeout=30):
            raise AssertionError(f'the quoted post does not show; on screen: {d.screen_text()[:500]}')
        return 'the quote post shows the post it quotes'


DRIVERS = {'newpipe-android': NewPipe, 'summit-android': Summit, 'voyager-android': VoyagerAndroid, 'thunder-android': Thunder,
           'tusky-android': Tusky, 'mastodon-android': MastodonAndroid, 'peertube-android': PeerTubeApp,
           'jerboa-android': Jerboa, 'pixelfed-android': PixelfedApp, 'pixeldroid-android': PixelDroid,
           'fedilab-android': Fedilab, 'moshidon-android': Moshidon,
           'p2play-android': P2Play}


@pytest.mark.parametrize('name', sorted(DRIVERS), ids=sorted(DRIVERS))
def test_android_app(world, device, baseline, name):
    """Every step of the app's family, through its own screens: installed clean, then started afresh before each step
    (AndroidDriver.start), a failed login reinstalled before its second try (AndroidDriver.recover)."""
    app = MATRIX[name]
    with httpx.Client(timeout=300, follow_redirects=True) as http:
        apk, version = apks.fetch(app['apk'], http)
    if app['apk'].get('extract_native_libs'):
        apk = apks.with_native_libs_extracted(apk)
    device.install(apk, app['package'])
    driver = DRIVERS[name](device, app['package'], world, apk=apk, name=name)
    try:
        steps.run(name, app, driver, version=version,
                  on_failure=lambda label: device.screenshot(RESULTS / f'{name}-{label}.png'))
    finally:
        device.stop(app['package'])


# --- exploration (APPS_EXPLORE=1): each app's screens around the seeded post, its menus and its tabs, into
# results/explore (hierarchy, clickable labels, screenshot). A tool for writing drivers: it checks nothing.
explore = pytest.mark.skipif(not os.environ.get('APPS_EXPLORE'), reason='exploration runs with APPS_EXPLORE=1')
EXPLORE_ANDROID = ['summit-android', 'thunder-android', 'voyager-android', 'jerboa-android', 'tusky-android',
                   'mastodon-android', 'moshidon-android', 'fedilab-android', 'pixelfed-android', 'pixeldroid-android',
                   'peertube-android', 'p2play-android']
MENU_WORDS = re.compile(r'more|option|menu|action|overflow|⋮', re.I)


def _labels(d):
    """Every clickable element's text or description, with its bounds, on the screen now."""
    import xml.etree.ElementTree as _ET
    root = _ET.fromstring(d.ui.dump_hierarchy())
    found = []
    for node in root.iter('node'):
        if node.get('clickable') == 'true' or node.get('long-clickable') == 'true':
            label = (node.get('content-desc') or node.get('text') or '').strip()
            found.append((label, node.get('resource-id') or '', node.get('bounds')))
    return found


@explore
@pytest.mark.parametrize('name', EXPLORE_ANDROID, ids=EXPLORE_ANDROID)
def test_explore_android(world, device, baseline, name):
    out = RESULTS / 'explore'
    out.mkdir(parents=True, exist_ok=True)
    app = MATRIX[name]
    with httpx.Client(timeout=300, follow_redirects=True) as http:
        apk, version = apks.fetch(app['apk'], http)
    if app['apk'].get('extract_native_libs'):
        apk = apks.with_native_libs_extracted(apk)
    device.install(apk, app['package'])
    driver = DRIVERS[name](device, app['package'], world, apk=apk)
    d = device

    def snap(label):
        time.sleep(2)
        try:
            (out / f'{name}--{label}.xml').write_text(d.ui.dump_hierarchy())
            (out / f'{name}--{label}.txt').write_text('\n'.join(f'{text!r} {rid} {box}' for text, rid, box in _labels(d)))
            d.screenshot(out / f'{name}--{label}.png')
        except Exception as error:
            (out / f'{name}--{label}.err').write_text(str(error))

    try:
        driver.start('login')
        first = 'browse' if hasattr(driver, 'browse') else 'login'
        getattr(driver, first)()
        if first == 'browse':
            driver.start('login')
            driver.login()
        snap('home')
        opener = next((getattr(driver, m) for m in ('search', 'home', 'lists', 'photo') if hasattr(driver, m)), None)
        if opener is not None:
            driver.start('x')
            opener()
            snap('opened')
            if d.showing(SEED_TITLE):
                d.tap(SEED_TITLE)
                snap('post')
                for index, (label, rid, _bounds) in enumerate(_labels(d)):
                    if MENU_WORDS.search(label) or MENU_WORDS.search(rid):
                        try:
                            d.ui(description=label).click(timeout=5) if label else None
                            snap(f'post-menu-{index}')
                            d.ui.press('back')
                        except Exception:
                            pass
        driver.start('x')
        snap('start')
        for index, (label, rid, _bounds) in enumerate(_labels(d)):
            if label and ('Tab' in label or rid.endswith(('tab', 'Tab')) or label in (
                    'Inbox', 'Notifications', 'Profile', 'You', 'Account', 'Settings', 'Search', 'Explore', 'Home',
                    'Communities', 'Messages', 'Create', 'Updates', 'Public', 'Trending', 'Creator', 'Platforms')):
                try:
                    d.ui(description=label).click(timeout=5) if d.ui(description=label).exists else d.tap(label, exact=True)
                    snap(f'tab-{index}-{re.sub(r"[^A-Za-z]+", "", label)[:20]}')
                except Exception:
                    pass
    finally:
        device.stop(app['package'])
