"""The PieFed-capable web apps, driven in Chromium (Playwright) as alice: log in, show the seeded post in c/apps, and
comment on it. Each comment carries a marker unique to the app and run, found afterwards through PieFed's own API.

Each app is the newest image its project publishes (run.sh records which: results/images.txt), served by Caddy on a
name of its own. The browser trusts the harness CA by ignoring certificate errors: Chromium reads no CA bundle file,
and the apps' TLS handling is not under test (their Android builds are, against a system CA). Selectors are the
accessible names the apps give their controls, so a renamed button fails here with what the screen showed instead.
"""
import os
import re
from datetime import datetime
from urllib.parse import quote

import pytest
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout, expect, sync_playwright

from interop.apps import checks, steps
from interop.apps.conftest import ALICE, DORA_COMMENT, HASHTAG, PHOTO_TITLE, loose, DORA_REPLY, FLAIR, JOIN_COMMUNITY, JOIN_TITLE, MESSAGE, \
    FEED, MOD_COMMUNITY, MORE, NSFW_TITLE, POLL_TITLE, SEED_TITLE, find_comment, marker, png, status_id
from interop.apps.matrix import RESULTS, load_matrix
from interop.clients import wait_for

MATRIX = load_matrix()
TIMEOUT = 30_000


@pytest.fixture(scope='module')
def browser():
    """The headless Chromium every web app runs in."""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


def new_page(browser) -> Page:
    """A page in a context of its own: nothing an earlier try stored carries over."""
    # a phone-sized window: the apps are mobile-first, and their desktop layouts hide controls behind other menus
    context = browser.new_context(ignore_https_errors=True, viewport={'width': 412, 'height': 915})
    context.set_default_timeout(TIMEOUT)
    page = context.new_page()
    page.trouble = []
    page.on('console', lambda message: message.type == 'error' and page.trouble.append(f'console: {message.text}'))
    page.on('requestfailed', lambda request: page.trouble.append(
        f'failed: {request.method} {request.url} {request.failure}'))
    page.on('response', lambda response: (response.status >= 400 or 'piefed.test' in response.url)
            and page.trouble.append(f'{response.status}: {response.request.method} {response.url}'))
    return page


def _screenshot(page: Page, name: str):
    """What steps.run calls on a failed try: it saves the screenshot, the page's console and network trouble, its
    localStorage and its accessibility tree in the results folder."""
    def capture(step):
        RESULTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(RESULTS / f'{name}-{step}.png'))
        stored = page.evaluate('Object.keys(localStorage).map(k => k + "=" + localStorage.getItem(k).slice(0, 300))')
        try:   # what the screen offered, by role and name: what a driver's locators are written against
            tree = page.locator('body').aria_snapshot()
        except Exception as error:
            tree = f'(no accessibility snapshot: {error})'
        (RESULTS / f'{name}-{step}.log').write_text('\n'.join([f'at: {page.url}', *page.trouble, *stored, '--- screen',
                                                               tree]) + '\n')
    return capture


def _on_screen(page: Page) -> str:
    """What the page shows now, for a failure's detail."""
    return page.locator('body').aria_snapshot()[:1500]


class WebDriver:
    """What every web driver shares: each step loads the pages it needs itself; a failed login is tried again in a
    fresh browser context, with nothing stored (steps.py)."""

    def __init__(self, page: Page, base: str, world: dict, browser=None, pages: list | None = None):
        self.page, self.base, self.world, self.browser, self.pages = page, base, world, browser, pages

    def gap(self, path: str, what: str) -> None:
        """Raise steps.Unsupported when PieFed answered the app's call to `path` (a regex of its URL path) with 404 or
        405 since the step began: the app has the feature, and PieFed does not serve the API it uses."""
        refused = [line for line in self.page.trouble
                   if re.match(r'(404|405): \S+ https://piefed\.test' + path, line)]
        if refused:
            raise steps.Unsupported(f'{what}: PieFed does not serve {" ".join(refused[0].split(" ")[1:3])}')

    def start(self, step):
        """Each step's evidence and gaps are its own: what went wrong underneath the screen is kept from here."""
        self.page.trouble.clear()

    def reported(self, send) -> str:
        """`send()` sends a report through the app's screens: PieFed has it, or the app's POST /api/v1/reports is
        refused, the Mastodon API's report that PieFed does not serve (a gap, not a failure of the app)."""
        with self.page.expect_response(lambda r: '/api/v1/reports' in r.url and r.request.method == 'POST',
                                       timeout=60_000) as answered:
            send()
        if answered.value.status in (404, 405):
            raise steps.Unsupported(f'a report: PieFed does not serve POST /api/v1/reports ({answered.value.status})')
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def recover(self, step):
        if step == 'login' and self.browser is not None:
            self.page = new_page(self.browser)
            if self.pages is not None:
                self.pages.append(self.page)


class Voyager(WebDriver):
    """Voyager (aeharding/voyager): Ionic. Accounts tab > Get Started > Log In > server > (PieFed's experimental-support
    alert) > credentials > Confirm. A post's page is /posts/piefed.test/c/<community>/comments/<id>: the post's Upvote,
    Downvote, Save and Reply, and each comment's "Open comment options", an action sheet (Upvote, Reply, Save, Report,
    and Edit and Delete for one's own). It has no poll, gallery or event view (matrix.json)."""

    def login(self):
        page = self.page
        page.goto(self.base + '/', wait_until='networkidle')
        # Ionic can take the tab's click before its router is ready and stay on Posts: click again, a bounded number of
        # times, until the accounts page shows
        get_started = page.get_by_role('button', name='Get Started')
        for attempt in range(3):
            page.get_by_role('tab', name='piefed.test').click()
            try:
                get_started.wait_for(timeout=10_000)
                break
            except PlaywrightTimeout:
                if attempt == 2:
                    raise
        get_started.click()
        page.get_by_role('button', name='Log In', exact=True).click()
        page.get_by_role('searchbox', name='search text').first.fill('piefed.test')
        page.get_by_role('button', name='Next').click()
        page.get_by_role('button', name='I understand').click()
        page.get_by_role('textbox', name='Username or email').fill(ALICE[0])
        page.get_by_role('textbox', name='Password').fill(ALICE[1])
        page.get_by_role('button', name='Confirm').click()
        expect(page.get_by_text('alice@piefed.test').first).to_be_visible()
        return 'logged in as alice@piefed.test'

    def _go(self, path: str):
        self.page.goto(self.base + path, wait_until='networkidle')
        self._discard_recovered()

    def _discard_recovered(self):
        """Voyager keeps a composer's text and offers it back ("Text Recovered") over the next page it opens, in the
        way of what the step taps: the harness's composers all sent theirs, so the copy is discarded."""
        alert = self.page.get_by_role('alertdialog', name='Text Recovered')
        try:
            alert.wait_for(timeout=2_000)
        except PlaywrightTimeout:
            return
        alert.get_by_role('button', name='Delete').click()
        expect(alert).to_be_hidden()

    def _post(self, post: dict, community: str = 'apps'):
        self._go(f"/posts/piefed.test/c/{community}/comments/{post['id']}")
        expect(self.page.get_by_text(post['title']).first).to_be_visible()

    def _sheet(self, item: str):
        """A button of the open action sheet (Ionic keeps closed sheets in the DOM: the shown one's)."""
        self.page.locator('ion-action-sheet:not(.overlay-hidden)').get_by_role('button', name=item, exact=True).click()

    def _comment_options(self, text: str):
        holder = self.page.get_by_text(text, exact=True).first.locator(
            'xpath=ancestor::*[.//button[@aria-label="Open comment options"]][1]')
        holder.get_by_role('button', name='Open comment options').first.click()

    def _compose(self, title: str, text: str):
        """The open composer sheet (a reply's or an edit's): its contenteditable editor and its submit."""
        modal = self.page.locator('ion-modal.show-modal').filter(has_text=title)
        modal.locator('[contenteditable="true"]').fill(text)
        modal.locator('ion-button[type="submit"]').click()

    def view(self):
        self._go('/posts/piefed.test/c/apps')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'c/apps lists the seeded post'

    def home(self):
        self._go('/posts/piefed.test/home')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its home feed, her subscriptions, shows the seeded post'

    def search(self):
        self._go(f'/search/posts/{quote(SEED_TITLE[:20])}')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its post search finds the seeded post'

    def comment(self):
        page, text = self.page, marker('voyager-web')
        self._post(self.world['seed'])
        page.get_by_role('button', name='Reply').first.click()
        self._compose('New Comment', text)
        expect(page.get_by_text(text).first).to_be_visible()
        self.commented = text
        checks.comment_with(self.world['seed']['id'], text)
        return f'commented {text!r} on the seeded post; PieFed has it'

    def reply(self):
        text = marker('voyager-web-reply')
        self._post(self.world['seed'])
        self._comment_options(DORA_COMMENT)
        self._sheet('Reply')
        self._compose('New Comment', text)
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._post(self.world['seed'])
        self.page.get_by_role('button', name='Upvote').locator('visible=true').first.click()
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._post(self.world['seed'])
        self._comment_options(DORA_COMMENT)
        self._sheet('Upvote')
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment from its options; PieFed counts it"

    def save(self):
        self._post(self.world['seed'])
        self.page.get_by_role('button', name='Save').locator('visible=true').first.click()
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post; it is in her saved posts'

    def _own_comment(self):
        text = getattr(self, 'commented', None)
        assert text, 'no comment of its own to change'
        self._post(self.world['seed'])
        return text, checks.comment_with(self.world['seed']['id'], text)

    def _gone_already(self, step: str) -> str | None:
        """A first try that deleted and then missed its confirmation leaves nothing to delete on the second: the app
        did it, which PieFed shows."""
        comment = getattr(self, 'comment_id', None)
        if comment and checks.rows('SELECT 1 FROM post_reply WHERE id = %s AND deleted = true', comment):
            return f'{step}: its first try deleted it; PieFed has removed it'
        return None

    def edit_comment(self):
        text, comment = self._own_comment()
        edited = text + '-edited'
        self._comment_options(text)
        self._sheet('Edit')
        modal = self.page.locator('ion-modal.show-modal').last
        modal.locator('[contenteditable="true"]').fill(edited)
        modal.locator('ion-button[type="submit"]').click()
        checks.comment_body(comment, edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text'

    def delete_comment(self):
        if done := self._gone_already('delete-comment'):
            return done
        text, comment = self._own_comment()
        self.comment_id = comment
        self._comment_options(text)
        self._sheet('Delete')
        confirm = self.page.locator('ion-alert:not(.overlay-hidden), ion-action-sheet:not(.overlay-hidden)')
        confirm.get_by_role('button', name=re.compile('^(Delete|Yes)')).last.click()
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def profile(self):
        self._go('/posts/piefed.test/u/dora')
        expect(self.page.get_by_text(PHOTO_TITLE).first).to_be_visible()
        return "dora's profile shows her microblog photo (a profile shows microblog posts alone by default)"

    def inbox(self):
        self._go('/inbox/comment-replies')
        expect(self.page.get_by_text(DORA_REPLY).first).to_be_visible()
        return "its comment replies show dora's reply to alice's comment"

    def read_message(self):
        self._go('/inbox/messages')
        self.page.get_by_role('heading', name='dora').first.click()
        expect(self.page.get_by_text(MESSAGE).first).to_be_visible()
        return f'it opens the conversation with dora and shows {MESSAGE!r}'

    def send_message(self):
        page, text = self.page, marker('voyager-web-message')
        self._go('/inbox/messages')
        page.get_by_role('heading', name='dora').first.click()
        page.get_by_role('textbox').last.fill(text)
        page.get_by_role('button', name=re.compile('^Send', re.I)).last.click()
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return f'messaged dora {text!r} in their conversation; she has it'

    def report(self):
        page = self.page
        self._post(self.world['seed'])
        page.get_by_role('button', name='More options').locator('visible=true').last.click()
        self._sheet('Report')
        page.get_by_role('dialog', name='Report Post').get_by_role('button', name='Breaks Community Rules').click()
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def _menu(self, path: str, item: str):
        """A community's or person's More options sheet, then its item."""
        self._go(path)
        self.page.get_by_role('button', name='More options').locator('visible=true').last.click()
        self._sheet(item)

    def join(self):
        self._menu(f'/posts/piefed.test/c/{JOIN_COMMUNITY}', 'Subscribe')
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY} from its options; PieFed has alice as a member'

    def leave(self):
        self._menu(f'/posts/piefed.test/c/{JOIN_COMMUNITY}', 'Unsubscribe')
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def block_community(self):
        self._menu(f'/posts/piefed.test/c/{JOIN_COMMUNITY}', 'Block Community')
        confirm = self.page.locator('ion-alert:not(.overlay-hidden)').get_by_role('button', name=re.compile('^(Block|OK)'))
        if confirm.count():
            confirm.last.click()
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f'blocked {JOIN_COMMUNITY}; PieFed has the block'

    def block_user(self):
        self._menu('/posts/piefed.test/u/gus', 'Block User')
        confirm = self.page.locator('ion-alert:not(.overlay-hidden)').get_by_role('button', name=re.compile('^(Block|OK)'))
        if confirm.count():
            confirm.last.click()
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def find_community(self):
        self._go(f'/search/communities/{JOIN_COMMUNITY}')
        self.page.locator(f'a[href$="/c/{JOIN_COMMUNITY}"]').locator('visible=true').first.click()
        expect(self.page.get_by_text(JOIN_TITLE).locator('visible=true').first).to_be_visible()
        return f'its community search finds {JOIN_COMMUNITY}, which opens'

    def _submit(self, kind: str, title: str, url: str = '', image: bool = False):
        """Its composer (the community's Submit Post): Media, Link or Text, a title, then the link or the picture."""
        page = self.page
        self._menu('/posts/piefed.test/c/apps', 'Submit Post')
        modal = page.locator('ion-modal.show-modal')
        modal.get_by_text(kind, exact=True).click()
        fields = modal.locator('input:not([type=hidden]):not([type=file]):visible')
        fields.first.fill(title)
        if url:
            fields.nth(1).fill(url)
        if image:
            modal.locator('input[type=file]').first.set_input_files(
                files=[{'name': 'photo.png', 'mimeType': 'image/png', 'buffer': png(320, 240)}])
            expect(modal.locator('img[src^="blob:"], img[src*="piefed.test"]').first).to_be_visible(timeout=60_000)
        modal.get_by_role('button', name='Post', exact=True).click()
        return checks.post_titled(title, type='type', url='url')

    def create_post(self):
        title = marker('voyager-web-post')
        found = self._submit('Text', title)
        self.created = {'id': found[0], 'title': title}
        return f'wrote the text post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('voyager-web-link'), f"https://example.com/{marker('voyager-web-link')}"
        found = self._submit('Link', title, url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def create_image(self):
        title = marker('voyager-web-image')
        found = self._submit('Media', title, image=True)
        assert found[1] == 3, f'PieFed has the post as type {found[1]}, not an image post'   # POST_TYPE_IMAGE
        return f'posted a picture as {title!r}; PieFed has it as image post {found[0]}'

    def _own_post_menu(self):
        post = {'id': self.created['id'], 'title': self.created['title']}
        self._post(post)
        self.page.get_by_role('button', name='More options').locator('visible=true').last.click()

    def edit_post(self):
        page, text = self.page, marker('voyager-web-edited')
        self._own_post_menu()
        self._sheet('Edit')
        modal = page.locator('ion-modal.show-modal')
        title = modal.locator('input:not([type=hidden]):not([type=file]):visible').first
        title.fill(text)
        modal.get_by_role('button', name=re.compile('^(Save|Post|Update)$')).click()
        checks.post_body(self.created['id'], text)
        self.created['title'] = text
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_post_menu()
        self._sheet('Delete')
        confirm = page.get_by_role('button', name='Delete Post').locator('visible=true')
        confirm.last.wait_for(timeout=15_000)
        confirm.last.click()
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def nsfw(self):
        page = self.page
        self._go(f'/posts/piefed.test/c/{MORE}')
        expect(page.get_by_text(NSFW_TITLE).first).to_be_attached()
        expect(page.get_by_text('NSFW', exact=True).locator('visible=true').first).to_be_visible()
        self._post(self.world['nsfw'], MORE)
        return 'the NSFW post is marked NSFW in its community, and opens'

    def flair(self):
        self._post(self.world['flair_post'], MORE)
        expect(self.page.get_by_text(FLAIR, exact=True).first).to_be_visible()
        return f'the post shows its flair {FLAIR!r}'

    def moderate(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.world['mod_post']['id']):
            return f"its first try removed dora's post from {MOD_COMMUNITY}; PieFed has removed it"
        self._post(self.world['mod_post'], MOD_COMMUNITY)
        page.get_by_role('button', name='Moderator actions').locator('visible=true').first.click()
        self._sheet('Remove')
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"


class Blorp(WebDriver):
    """Blorp (blorp-labs/blorp): the account menu > Login / Signup / Change instance (the default instance is
    piefed.test, REACT_APP_DEFAULT_INSTANCE) > credentials > Sign In. Comments in a rich-text sheet. Its vote buttons
    are icons whose SVG carries the label (upvote on a post, Upvote on a comment); a post's other actions are under
    "Post actions", a comment's under "Comment actions". Its post pages are named by the post's ActivityPub id, so the
    driver reaches them by their title in their community."""

    def login(self):
        page = self.page
        page.goto(self.base + '/', wait_until='networkidle')
        page.get_by_role('button', name='Open account/app settings menu').click()
        page.get_by_role('button', name='Login / Signup / Change instance').click()
        expect(page.get_by_text('Login to piefed.test')).to_be_visible()
        page.get_by_role('textbox', name='Username').fill(ALICE[0])
        page.get_by_role('textbox', name='Enter password').fill(ALICE[1])
        page.get_by_role('button', name='Sign In').click()
        page.get_by_role('button', name='Open account/app settings menu').click()
        expect(page.get_by_text('alice').first).to_be_visible()
        page.keyboard.press('Escape')
        return 'logged in as alice'

    def _community(self, name: str):
        self.page.goto(f'{self.base}/home/c/{name}@piefed.test', wait_until='networkidle')

    def _post(self, post: dict, community: str = 'apps'):
        self._community(community)
        self.page.get_by_text(post['title'], exact=True).first.click()
        expect(self.page.get_by_role('button', name='Add a comment...')).to_be_visible()

    def _comment(self, text: str):
        return self.page.get_by_text(text, exact=True).first.locator(
            'xpath=ancestor::*[.//button[@aria-label="Comment actions"]][1]')

    def _menu(self, button: str, item: str, within=None):
        (within or self.page).get_by_role('button', name=button).first.click()
        self.page.get_by_role('menuitem', name=item).or_(self.page.get_by_role('button', name=item, exact=True)).last.click()

    def view(self):
        self._community('apps')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'c/apps lists the seeded post'

    def comment(self):
        page, text = self.page, marker('blorp-web')
        self._post(self.world['seed'])
        page.get_by_role('button', name='Add a comment...').click()
        # a TipTap editor, rendered in a portal outside the sheet's dialog element
        page.locator('.ProseMirror[contenteditable="true"]').last.fill(text)
        page.get_by_role('button', name='Confirm', exact=True).last.click()
        expect(page.get_by_text(text).first).to_be_visible()
        self.commented = text
        checks.comment_with(self.world['seed']['id'], text)
        return f'commented {text!r} on the seeded post; PieFed has it'

    def reply(self):
        page, text = self.page, marker('blorp-web-reply')
        self._post(self.world['seed'])
        self._comment(DORA_COMMENT).get_by_role('button', name='Reply').first.click()
        page.locator('.ProseMirror[contenteditable="true"]').last.fill(text)
        page.get_by_role('button', name='Confirm', exact=True).last.click()
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._post(self.world['seed'])
        self.page.locator('button:has(svg[aria-label="upvote"])').first.click()
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._post(self.world['seed'])
        self._comment(DORA_COMMENT).locator('button:has(svg[aria-label="Upvote"])').first.click()
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment; PieFed counts it"

    def save(self):
        self._post(self.world['seed'])
        self._menu('Post actions', 'Save post')
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post from its actions; it is in her saved posts'

    def _create(self, title: str, kind: str = 'Text', body: str = '', url: str = '', image: bool = False,
                nsfw: bool = False):
        page = self.page
        page.goto(self.base + '/create_post', wait_until='networkidle')
        page.get_by_role('button', name=re.compile(r'@piefed\.test \d+ members')).first.click()
        page.get_by_role('textbox', name='Search communities').fill('apps')
        page.get_by_role('button', name=re.compile(r'^a apps@piefed\.test ')).locator('visible=true').first.click()
        page.get_by_role('radio', name=kind).check()
        page.get_by_role('textbox', name='Title').fill(title)
        if url:
            page.get_by_role('textbox', name=re.compile('URL|Link', re.I)).first.fill(url)
        if image:
            # its Image button is the label of a hidden file input, which takes the file directly; it uploads at once
            with page.expect_response(lambda r: '/upload' in r.url and r.request.method == 'POST', timeout=60_000):
                page.locator('input[type=file][accept^="image"]').first.set_input_files(
                    files=[{'name': f'{title}.png', 'mimeType': 'image/png', 'buffer': png(320, 240)}])
            page.get_by_role('textbox', name='Alt text').fill(f'{title} alt')
        if body:
            page.locator('.ProseMirror[contenteditable="true"]').last.fill(body)
        if nsfw:
            page.get_by_role('checkbox', name='NSFW').check()
        page.get_by_role('button', name='Post', exact=True).click()
        return checks.post_titled(title, type='type', url='url')

    def create_post(self):
        title = marker('blorp-web-post')
        found = self._create(title, body='Written in Blorp.')
        self.created = {'id': found[0], 'title': title}
        return f'wrote the text post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('blorp-web-link'), f"https://example.com/{marker('blorp-web-link')}"
        found = self._create(title, kind='Link', url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def create_image(self):
        title = marker('blorp-web-image')
        found = self._create(title, kind='Image', image=True)
        assert found[1] == 3, f'PieFed has the post as type {found[1]}, not an image post'   # POST_TYPE_IMAGE
        return f'posted a picture as {title!r}; PieFed has it as image post {found[0]}'

    def _own_comment(self):
        text = getattr(self, 'commented', None)
        assert text, 'no comment of its own to change'
        self._post(self.world['seed'])
        return text, checks.comment_with(self.world['seed']['id'], text)

    def _gone_already(self, step: str) -> str | None:
        """A first try that deleted and then missed its confirmation leaves nothing to delete on the second: the app
        did it, which PieFed shows."""
        comment = getattr(self, 'comment_id', None)
        if comment and checks.rows('SELECT 1 FROM post_reply WHERE id = %s AND deleted = true', comment):
            return f'{step}: its first try deleted it; PieFed has removed it'
        return None

    def edit_comment(self):
        text, comment = self._own_comment()
        edited = text + '-edited'
        self._menu('Comment actions', 'Edit', within=self._comment(text))
        self.page.locator('.ProseMirror[contenteditable="true"]').last.fill(edited)
        self.page.get_by_role('button', name=re.compile('^(Confirm|Save)$')).last.click()
        checks.comment_body(comment, edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text'

    def delete_comment(self):
        if done := self._gone_already('delete-comment'):
            return done
        text, comment = self._own_comment()
        self.comment_id = comment
        self._menu('Comment actions', 'Delete', within=self._comment(text))
        confirm = self.page.get_by_role('button', name=re.compile('^(Delete|Confirm|Yes)$'))
        if confirm.count():
            confirm.last.click()
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def join(self):
        self._community(JOIN_COMMUNITY)
        self.page.get_by_role('button', name='Join', exact=True).click()
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        # its page says Joined, and it keeps its query cache (persisted, a moment later) to open the next page from:
        # a step ended sooner left it the page from before the join
        expect(self.page.get_by_role('button', name='Joined', exact=True)).to_be_visible()
        self.page.wait_for_timeout(3_000)
        return f'joined {JOIN_COMMUNITY}; PieFed has alice as a member'

    def leave(self):
        self._community(JOIN_COMMUNITY)
        joined = self.page.get_by_role('button', name='Joined', exact=True)
        for _ in range(4):   # its cache can show the page from before the join for a while: loaded again until not
            try:
                joined.wait_for(timeout=15_000)
                break
            except PlaywrightTimeout:
                self.page.reload(wait_until='networkidle')
        joined.click()
        self.page.get_by_role('alertdialog').get_by_role('button', name='Leave').click()
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def inbox(self):
        self.page.goto(self.base + '/inbox', wait_until='networkidle')
        expect(self.page.get_by_text(DORA_REPLY).first).to_be_visible()
        return "its inbox shows dora's reply to alice's comment"

    def _person(self, name: str):
        self.page.goto(f"{self.base}/home/u/{quote(f'https://piefed.test/u/{name}', safe='')}", wait_until='networkidle')

    def profile(self):
        self._person('dora')
        expect(self.page.get_by_text(PHOTO_TITLE).locator('visible=true').first).to_be_visible()
        return "dora's profile shows her microblog photo (a profile shows microblog posts alone by default)"

    def nsfw(self):
        self._community(MORE)
        expect(self.page.get_by_text(NSFW_TITLE, exact=True).locator('visible=true').first).to_be_visible()
        self._post(self.world['nsfw'], MORE)
        expect(self.page.get_by_text('NSFW', exact=True).locator('visible=true').first).to_be_visible()
        return 'the NSFW post is listed, and opens marked NSFW'

    def _actions(self, button: str, item: str):
        page = self.page
        page.get_by_role('button', name=button).locator('visible=true').first.click()
        page.get_by_role('menuitem', name=re.compile(item, re.I)).or_(
            page.get_by_role('button', name=re.compile(item, re.I))).locator('visible=true').first.click()
        confirm = page.get_by_role('alertdialog').get_by_role('button', name=re.compile('^(Block|Confirm|Yes|OK)'))
        try:
            confirm.first.wait_for(timeout=3_000)
            confirm.first.click()
        except PlaywrightTimeout:
            pass

    def block_user(self):
        self._person('gus')
        self._actions('User actions', '^Block')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def block_community(self):
        self._community(JOIN_COMMUNITY)
        self._actions('Community actions', '^Block')
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f'blocked {JOIN_COMMUNITY}; PieFed has the block'

    def home(self):
        page = self.page
        page.goto(self.base + '/home', wait_until='networkidle')
        page.get_by_role('button', name=re.compile(r'^All')).first.click()
        page.get_by_text('Subscribed', exact=True).locator('visible=true').last.click()
        expect(page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its home, set to Subscribed, shows the seeded post'

    def search(self):
        page = self.page
        page.goto(self.base + '/home/s', wait_until='networkidle')
        field = page.locator('input:not([type=hidden])').locator('visible=true').first
        field.fill(SEED_TITLE[:20])
        field.press('Enter')
        expect(page.get_by_text(SEED_TITLE).locator('visible=true').first).to_be_visible()
        return 'its search finds the seeded post'

    def find_community(self):
        page = self.page
        page.goto(self.base + '/home/s', wait_until='networkidle')
        page.get_by_text('Communities', exact=True).locator('visible=true').first.click()
        field = page.locator('input:not([type=hidden])').locator('visible=true').first
        field.fill(JOIN_COMMUNITY)
        field.press('Enter')
        page.get_by_text(re.compile(f'{JOIN_COMMUNITY}')).locator('visible=true').first.click()
        expect(page.get_by_text(JOIN_TITLE).first).to_be_visible()
        return f'its search finds {JOIN_COMMUNITY}, which opens'

    def _own_post(self):
        self._community('apps')
        self.page.get_by_text(self.created['title'], exact=True).first.click()
        expect(self.page.get_by_role('button', name='Add a comment...')).to_be_visible()

    def edit_post(self):
        page, text = self.page, marker('blorp-web-edited')
        self._own_post()
        self._menu('Post actions', 'Edit post')
        page.locator('.ProseMirror[contenteditable="true"]').last.fill(text)
        page.get_by_role('button', name=re.compile('^(Post|Save|Update)$')).last.click()
        checks.post_body(self.created['id'], text)
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_post()
        self._menu('Post actions', 'Delete post')
        confirm = page.get_by_role('alertdialog').get_by_role('button', name=re.compile('^(Delete|Confirm|Yes)'))
        try:
            confirm.first.wait_for(timeout=3_000)
            confirm.first.click()
        except PlaywrightTimeout:
            pass
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def report(self):
        page = self.page
        self._post(self.world['seed'])
        self._menu('Post actions', 'Report post')
        page.get_by_role('textbox').last.fill('Reported by the interop harness')
        page.get_by_role('button', name=re.compile('^(Report|Submit|Send)')).last.click()
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def moderate(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.world['mod_post']['id']):
            return f"its first try removed dora's post from {MOD_COMMUNITY}; PieFed has removed it"
        self._post(self.world['mod_post'], MOD_COMMUNITY)
        self._menu('Post actions', 'Moderation')
        page.get_by_role('menuitem', name='Remove post').or_(page.get_by_role('button', name='Remove post')).last.click()
        reason = page.get_by_role('textbox').locator('visible=true')
        if reason.count():
            reason.last.fill('Removed by the interop harness')
        page.get_by_role('button', name=re.compile('^(Remove|Confirm|Submit)')).last.click()
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"

    def read_message(self):
        page = self.page
        page.goto(self.base + '/messages', wait_until='networkidle')
        page.get_by_text('dora').first.click()
        expect(page.get_by_text(MESSAGE).first).to_be_visible()
        return f'it opens the conversation with dora and shows {MESSAGE!r}'

    def send_message(self):
        page, text = self.page, marker('blorp-web-message')
        page.goto(self.base + '/messages', wait_until='networkidle')
        page.get_by_text('dora').first.click()
        field = page.get_by_placeholder('Message')
        field.fill(text)
        field.locator('xpath=ancestor::form').get_by_role('button').click()
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return f'messaged dora {text!r}; she has it'

    def feeds(self):
        page = self.page
        page.goto(self.base + '/communities', wait_until='networkidle')
        page.get_by_text('Multi Community Feeds').locator('xpath=../..').get_by_role('link', name='Show more').click()
        expect(page.get_by_text('Feeds', exact=True).locator('visible=true').first).to_be_visible()
        page.locator(f'a[href*="{FEED}"]').locator('visible=true').last.click()
        expect(page.get_by_text(POLL_TITLE).first).to_be_visible()
        return 'the feed apps-feed shows a post of apps_more'

    def edit_profile(self):
        page, text = self.page, marker('blorp-web-bio')
        page.goto(self.base + '/settings/update-profile/0', wait_until='networkidle')
        bio = page.get_by_text('Bio', exact=True).locator('xpath=..').locator('[contenteditable="true"]').first
        bio.click()
        bio.press_sequentially(text)
        page.get_by_role('button', name='Save profile').click()
        checks.bio(self.world['alice_id'], text)
        return f'changed her bio to {text!r}; PieFed has it'


    def poll(self):
        self._post(self.world['poll'], MORE)
        self.page.get_by_role('radio', name='Yes').locator('visible=true').first.check()
        self.page.get_by_role('button', name='Cast vote').click()
        checks.poll_vote(self.world['alice_id'], self.world['poll']['id'])
        return 'voted Yes in the poll; PieFed counts it'

    def flair(self):
        self._post(self.world['flair_post'], MORE)
        expect(self.page.get_by_text(FLAIR, exact=True).first).to_be_visible()
        return f'the post shows its flair {FLAIR!r}'


class Photon(WebDriver):
    """Photon (xyphyn/photon): SvelteKit, its instance fixed to piefed.test as PieFed (PUBLIC_INSTANCE_URL and
    PUBLIC_INSTANCE_TYPE=piefedalpha), so it speaks PieFed's own API. /login > credentials > Log in. A post's page is
    /post/piefed.test/<id>: the post's article (Upvote, Save, More actions) and its comments as list items (Upvote,
    Reply, Actions)."""

    def login(self):
        page = self.page
        page.goto(self.base + '/login', wait_until='networkidle')
        page.get_by_role('textbox', name='Username *').fill(ALICE[0])
        page.get_by_role('textbox', name='Password *').fill(ALICE[1])
        page.get_by_role('button', name='Log in').click()
        page.wait_for_url(lambda url: not url.rstrip('/').endswith('/login'))
        return 'logged in as alice'

    def _go(self, path: str):
        self.page.goto(self.base + path, wait_until='networkidle')

    def _post(self, post: dict):
        self._go(f"/post/piefed.test/{post['id']}")
        expect(self.page.get_by_role('heading', name=post['title'], level=1)).to_be_visible()
        return self.page.locator('main article').first   # the post's own: its body is an article inside it

    def _comment(self, text: str):
        return self.page.get_by_role('listitem').filter(has_text=text).last

    def _menu(self, holder, item: str):
        """`holder`'s More actions (a post) or Actions (a comment) menu, then its item."""
        holder.get_by_role('button', name=re.compile(r'^(More actions|Actions)$')).first.click()
        self.page.get_by_role('menuitem', name=re.compile(item, re.I)).locator('visible=true').first.click()

    def view(self):
        self._go('/c/apps@piefed.test')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'c/apps lists the seeded post'

    def _choose(self, label: str, value: str):
        """One of its dropdowns (a select named by its label, e.g. Location showing Local), set to `value`."""
        page = self.page
        page.get_by_role('combobox', name=label).select_option(label=value)

    def home(self):
        self._go('/')
        self._choose('Location', 'Subscriptions')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its frontpage, set to Subscribed, shows the seeded post'

    def search(self):
        self._go(f'/search?q={quote(SEED_TITLE[:20])}')
        expect(self.page.get_by_role('heading', name=SEED_TITLE).first).to_be_visible()
        return 'its search finds the seeded post'

    def comment(self):
        page, text = self.page, marker('photon-web')
        self._post(self.world['seed'])
        page.get_by_role('button', name='Add a comment').click()
        page.get_by_role('textbox', name='Join the conversation').fill(text)
        page.get_by_role('button', name='Submit').click()
        expect(page.get_by_text(text).first).to_be_visible()
        self.commented = text
        checks.comment_with(self.world['seed']['id'], text)
        return f'commented {text!r} on the seeded post; PieFed has it'

    def reply(self):
        page, text = self.page, marker('photon-web-reply')
        self._post(self.world['seed'])
        self._comment(DORA_COMMENT).get_by_role('button', name='Reply').first.click()
        page.get_by_role('textbox').last.fill(text)
        page.get_by_role('button', name='Submit').last.click()
        checks.comment_with(self.world['seed']['id'], text, parent=self.world['dora_comment']['id'])
        return f"replied {text!r} to dora's comment; PieFed has it under it"

    def vote_post(self):
        self._post(self.world['seed']).get_by_role('button', name='Upvote').first.click()
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'upvoted the seeded post; PieFed counts it'

    def vote_comment(self):
        self._post(self.world['seed'])
        self._comment(DORA_COMMENT).get_by_role('button', name='Upvote').first.click()
        checks.comment_vote(self.world['alice_id'], self.world['dora_comment']['id'])
        return "upvoted dora's comment; PieFed counts it"

    def save(self):
        self._post(self.world['seed']).get_by_role('button', name='Save').first.click()
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'saved the seeded post; it is in her saved posts'

    def _create(self, title: str, body: str = '', url: str = '', image: bool = False, language: str = ''):
        page = self.page
        self._go('/create/post')
        # its community picker shows the last community chosen, apps from the comment's post on; otherwise it is a
        # field to search in
        picker = page.get_by_role('textbox', name='Community *')
        if picker.count():
            picker.fill('apps')
            page.locator('span:text-is("Interop apps"):visible').first.click()   # the suggestion, not a hidden copy
        else:
            expect(page.get_by_text('apps', exact=True).first).to_be_visible()
        page.get_by_role('textbox', name='Title *').fill(title)
        if url:
            page.get_by_role('textbox', name='URL').fill(url)
        if body:
            page.get_by_role('textbox', name='What do you have to say?').fill(body)
        if image:
            page.get_by_role('button', name='Upload image').click()
            dialog = page.get_by_role('dialog')
            dialog.locator('input[type=file]').set_input_files(
                files=[{'name': f'{title}.png', 'mimeType': 'image/png', 'buffer': png(320, 240)}])
            dialog.get_by_role('button', name='Upload').click()
            expect(dialog).to_be_hidden()
        if language:
            page.get_by_role('button', name='Set language').click()
            page.get_by_role('combobox', name='Language').select_option(label=language)
        page.get_by_role('button', name='Submit').last.click()
        return checks.post_titled(title, type='type', url='url', language_id='language_id')

    def create_post(self):
        title = marker('photon-web-post')
        found = self._create(title, body='Written in Photon.')
        self.created = {'id': found[0], 'title': title}
        return f'wrote the text post {title!r}; PieFed has it as post {found[0]}'

    def create_link(self):
        title, url = marker('photon-web-link'), f"https://example.com/{marker('photon-web-link')}"
        found = self._create(title, url=url)
        assert found[2] == url, f'PieFed has the post with url {found[2]!r}'
        return f'shared the link {url}; PieFed has it as post {found[0]}'

    def create_image(self):
        title = marker('photon-web-image')
        found = self._create(title, image=True)
        assert found[1] == 3, f'PieFed has the post as type {found[1]}, not an image post'   # POST_TYPE_IMAGE
        return f'posted a picture as {title!r}; PieFed has it as image post {found[0]}'

    def language(self):
        title = marker('photon-web-language')
        found = self._create(title, body='Écrit dans Photon.', language='Français')
        french = checks.rows("SELECT id FROM language WHERE code = 'fr'")[0][0]
        assert found[3] == french, f'PieFed has the post in language {found[3]}, not French ({french})'
        return f'wrote {title!r} marked French; PieFed has it in French'

    def edit_post(self):
        text = marker('photon-web-edited')
        self._menu(self._post(self.created), 'edit')
        self.page.get_by_role('textbox', name='What do you have to say?').fill(text)
        self.page.get_by_role('button', name=re.compile('^(Save|Submit)$')).last.click()
        checks.post_body(self.created['id'], text)
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete_post(self):
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created['id']):
            return 'its first try deleted the post; PieFed has removed it'
        self._menu(self._post(self.created), '^delete')
        checks.post_gone(self.created['id'])
        return 'deleted its post; PieFed has removed it'

    def _own_comment(self):
        text = getattr(self, 'commented', None)
        assert text, 'no comment of its own to change'
        self._post(self.world['seed'])
        return text, checks.comment_with(self.world['seed']['id'], text)

    def _gone_already(self, step: str) -> str | None:
        """A first try that deleted and then missed its confirmation leaves nothing to delete on the second: the app
        did it, which PieFed shows."""
        comment = getattr(self, 'comment_id', None)
        if comment and checks.rows('SELECT 1 FROM post_reply WHERE id = %s AND deleted = true', comment):
            return f'{step}: its first try deleted it; PieFed has removed it'
        return None

    def edit_comment(self):
        text, comment = self._own_comment()
        edited = text + '-edited'
        self._menu(self._comment(text), 'edit')
        self.page.get_by_role('textbox').last.fill(edited)
        self.page.get_by_role('button', name=re.compile('^(Save|Submit)$')).last.click()
        checks.comment_body(comment, edited)
        self.commented = edited
        return f'edited its comment to {edited!r}; PieFed has the new text'

    def delete_comment(self):
        if done := self._gone_already('delete-comment'):
            return done
        text, comment = self._own_comment()
        self.comment_id = comment
        self._menu(self._comment(text), 'delete')
        self.page.get_by_role('button', name=re.compile('^(Delete|Confirm|Yes)$')).last.click()
        checks.comment_gone(comment)
        return 'deleted its comment; PieFed has removed it'

    def find_community(self):
        page = self.page
        self._go(f'/search?q={JOIN_COMMUNITY}')
        self._choose('Type', 'Communities')
        page.get_by_role('link', name=re.compile('Interop apps to join')).first.click()
        expect(page.get_by_text(JOIN_TITLE).first).to_be_visible()
        return f'its search finds {JOIN_COMMUNITY}, which opens'

    def join(self):
        self._go(f'/c/{JOIN_COMMUNITY}@piefed.test')
        self.page.get_by_role('button', name='Subscribe', exact=True).click()
        checks.member(self.world['alice_id'], self.world['join_community']['id'])
        return f'joined {JOIN_COMMUNITY}; PieFed has alice as a member'

    def leave(self):
        self._go(f'/c/{JOIN_COMMUNITY}@piefed.test')
        self.page.get_by_role('button', name='Subscribed', exact=True).click()
        confirm = self.page.get_by_role('button', name=re.compile('^(Unsubscribe|Confirm|Yes)$'))
        if confirm.count():
            confirm.last.click()
        checks.not_member(self.world['alice_id'], self.world['join_community']['id'])
        return f'left {JOIN_COMMUNITY}; PieFed has her membership gone'

    def profile(self):
        self._go('/u/dora@piefed.test')
        expect(self.page.get_by_role('heading', name='dora', level=1).first).to_be_visible()
        expect(self.page.get_by_text(PHOTO_TITLE).first).to_be_visible()
        return "dora's profile shows her microblog photo (a profile shows microblog posts alone by default)"

    def edit_profile(self):
        text = marker('photon-web-bio')
        self._go('/profile/settings')
        bio = self.page.get_by_role('heading', name='Bio').locator('xpath=following::textarea[1]')
        bio.fill(text)
        self.page.get_by_role('button', name='Save').last.click()
        checks.bio(self.world['alice_id'], text)
        return f'changed her bio to {text!r}; PieFed has it'

    def inbox(self):
        self._go('/inbox')
        expect(self.page.get_by_text(DORA_REPLY).first).to_be_visible()
        return "its inbox shows dora's reply to alice's comment"

    def read_message(self):
        self._go('/inbox/messages')
        self.page.get_by_role('link', name=re.compile(re.escape(MESSAGE))).first.click()
        expect(self.page.get_by_text(MESSAGE).first).to_be_visible()
        return f'it opens the conversation with dora and shows {MESSAGE!r}'

    def send_message(self):
        page, text = self.page, marker('photon-web-message')
        self._go('/u/dora@piefed.test')
        page.get_by_role('button', name='Message').or_(page.get_by_role('link', name='Message')).first.click()
        page.get_by_role('textbox').last.fill(text)
        page.keyboard.press('Enter')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return f'messaged dora {text!r}; she has it'

    def block_user(self):
        self._go('/u/gus@piefed.test')
        self._menu(self.page.locator('main'), '^block$')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def block_community(self):
        self._go(f'/c/{JOIN_COMMUNITY}@piefed.test')
        # the community's own menu: the unlabelled button after Set my flair (More actions are its posts')
        self.page.get_by_role('button', name='Set my flair').locator('xpath=following::button[1]').click()
        self.page.get_by_role('menuitem', name=re.compile('^block$', re.I)).or_(
            self.page.get_by_role('button', name=re.compile('^block$', re.I))).locator('visible=true').first.click()
        checks.blocks_community(self.world['alice_id'], self.world['join_community']['id'])
        return f'blocked {JOIN_COMMUNITY}; PieFed has the block'

    def report(self):
        text = marker('photon-web-report')
        self._menu(self._post(self.world['seed']), 'report')
        self.page.get_by_role('textbox').last.fill(text)
        self.page.get_by_role('button', name=re.compile('^(Report|Submit)$')).last.click()
        checks.reported_post(self.world['alice_id'], self.world['seed']['id'])
        return 'reported the seeded post; its moderators have the report'

    def poll(self):
        self._post(self.world['poll'])
        self.page.locator('label:visible').filter(has_text=re.compile('^\\s*Yes')).first.click()
        self.page.get_by_role('button', name='Submit').locator('visible=true').first.click()
        checks.poll_vote(self.world['alice_id'], self.world['poll']['id'])
        return 'voted Yes in the poll; PieFed counts it'

    def gallery(self):
        self._post(self.world['gallery'])
        expect(self.page.get_by_role('img', name='second').or_(
            self.page.get_by_role('button', name=re.compile('second'))).first).to_be_attached()
        return "the gallery post shows its second picture (alt text 'second')"

    def nsfw(self):
        self._go(f'/c/{MORE}@piefed.test')
        item = self.page.get_by_role('article').filter(has_text=NSFW_TITLE).first
        expect(item.get_by_text('NSFW', exact=True)).to_be_visible()
        self._post(self.world['nsfw'])
        return 'the NSFW post is marked NSFW in the community, and opens'

    def event(self):
        self._post(self.world['event'])
        when = datetime.fromisoformat(self.world['event_start'])
        expect(self.page.get_by_text(when.strftime('%B %-d, %Y')).first).to_be_visible()
        return f"the event post shows its day, {when.strftime('%B %-d, %Y')}"

    def flair(self):
        self._post(self.world['flair_post'])
        expect(self.page.get_by_text(FLAIR, exact=True).first).to_be_visible()
        return f'the post shows its flair {FLAIR!r}'

    def feeds(self):
        self._go('/explore/feeds')
        self.page.get_by_role('link', name=re.compile('Interop apps feed')).first.click()
        expect(self.page.get_by_text(POLL_TITLE).first).to_be_visible()
        return f'the feed apps-feed shows a post of {MORE}'

    def topics(self):
        self._go('/explore/topics')
        self.page.get_by_role('link', name=re.compile('Interop apps topic')).first.click()
        expect(self.page.get_by_text(POLL_TITLE).first).to_be_visible()
        return f'the topic apps-topic shows a post of {MORE}'

    def moderate(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.world['mod_post']['id']):
            return f"its first try removed dora's post from {MOD_COMMUNITY}; PieFed has removed it"
        post = self._post(self.world['mod_post'])
        # its moderation menu: the unlabelled shield after Downvote
        post.get_by_role('button', name='Downvote').locator('xpath=following::button[1]').click()
        page.get_by_role('menuitem', name=re.compile('^remove', re.I)).or_(
            page.get_by_role('button', name=re.compile('^remove', re.I))).first.click()
        reason = page.get_by_role('textbox')
        if reason.count():
            reason.last.fill('Removed by the interop harness')
        page.get_by_role('button', name=re.compile('^(Remove|Confirm|Submit)$')).last.click()
        checks.post_gone(self.world['mod_post']['id'])
        return f"removed dora's post from {MOD_COMMUNITY} as its moderator; PieFed has removed it"


def piefed_consent(page: Page):
    """PieFed's half of an OAuth login: its login page, as alice, then the consent page's Allow."""
    page.wait_for_url(lambda url: 'piefed.test/auth/login' in url or 'piefed.test/oauth/authorize' in url)
    if '/auth/login' in page.url:
        page.get_by_role('textbox', name='User name').fill(ALICE[0])
        page.get_by_role('textbox', name='Password').fill(ALICE[1])
        page.get_by_role('button', name='Log In', exact=True).click()
        page.wait_for_url(lambda url: 'piefed.test/oauth/authorize' in url)
    page.get_by_role('button', name='Allow').click()


# Whether any localStorage value names the account, as a JSON string or the whole value, bare or with its domain:
# Mastodon apps keep the signed-in account (and its token) there, which no layout change moves
HOLDS_ACCOUNT = """(name) => {
    const named = new RegExp('(^|")' + name + '(@piefed\\.test)?("|$)');
    return Object.keys(localStorage).some(key => named.test(localStorage.getItem(key) || ''));
}"""


def holds_account(page: Page, name: str):
    """Wait until the page's localStorage holds the account `name`: a Mastodon app is then signed in."""
    page.wait_for_function(HOLDS_ACCOUNT, arg=name, timeout=TIMEOUT)


class Phanpy(WebDriver):
    """Phanpy (cheeaun/phanpy): a static Mastodon app. Log in > instance > PieFed's login and consent in a popup >
    back with a code, which the browser trades for a token at /oauth/token (with PKCE: PieFed's RFC 8414 metadata
    offers S256). Its composer (Compose) has Add media, Add content warning, Add poll, a visibility select (Public,
    Quiet public, Followers, Private mention), a language select and Post; a status's own actions are Reply, Boost,
    Like, Bookmark and More."""

    def start(self, step):
        super().start(step)
        page = self.page
        if not getattr(page, 'accepts_dialogs', False):
            # it asks with the browser's confirm() (discard a draft, unfollow), which Playwright would dismiss
            page.on('dialog', lambda dialog: dialog.accept())
            page.accepts_dialogs = True
        if step != 'login':
            self._go('/')

    def _go(self, path: str):
        self.page.goto(f'{self.base}/#{path}', wait_until='domcontentloaded')
        self._close_composers()

    def _close_composers(self):
        """Its composer stays open in a window of its own after a post or reply is sent (and keeps its draft across
        page loads), over every page after: each is closed, its draft discarded, so the step's taps reach the page."""
        page = self.page
        windows = page.get_by_role('button', name='Pop out')
        for _ in range(4):
            try:
                windows.first.wait_for(timeout=2_000)
            except PlaywrightTimeout:
                return
            page.get_by_role('button', name='Close', exact=True).locator('visible=true').first.click(force=True)
            page.wait_for_timeout(500)

    def _status(self, post: dict):
        self._go(f'/piefed.test/s/{status_id(post)}')
        expect(self.page.get_by_text(post['title']).first).to_be_visible()

    def _own(self, post_id: int) -> dict:
        return self.world['alice'].get_post(post_id)['post']

    def _compose(self, text: str, *, media: bool = False, warning: str = '', visibility: str = '', language: str = '',
                 poll: bool = False):
        page = self.page
        self._go('/')
        # its floating button, over the timeline (a click checks it is not covered, which the timeline's moving
        # items can make it seem)
        page.locator('#compose-button').click(force=True)
        expect(page.get_by_role('textbox', name='What are you doing?')).to_be_visible()
        if warning:   # its toolbar's buttons: forced, as the composer's window still settles when they are reached
            page.get_by_role('button', name='Add content warning').dispatch_event('click')
            page.get_by_role('textbox', name=re.compile('content warning', re.I)).fill(warning)
        page.get_by_role('textbox', name='What are you doing?').fill(text)
        if media:
            page.locator('input[type=file]').first.set_input_files(
                files=[{'name': 'photo.png', 'mimeType': 'image/png', 'buffer': png(320, 240)}])
            # typed key by key, then left: its attachment keeps what its textarea's input events gave it
            description = page.get_by_placeholder('Image description').locator('visible=true').first
            description.fill(f'{text} alt')   # one input event: its 250 ms debounce then hands the whole text over
            page.wait_for_timeout(1_500)
            assert description.input_value() == f'{text} alt', 'its description field lost what was typed'
        if poll:
            page.get_by_role('button', name='Add poll').dispatch_event('click')
            choices = page.get_by_role('textbox', name=re.compile('choice', re.I))
            choices.nth(0).fill('Yes')
            choices.nth(1).fill('No')
        if visibility:
            page.get_by_role('combobox', name='Public').select_option(label=visibility)
        if language:
            page.get_by_role('combobox', name='English').select_option(value=language)
        page.get_by_role('button', name='Post', exact=True).click()

    def home(self):
        self._go('/')
        expect(self.page.get_by_text(re.compile('Harness microblog')).first).to_be_visible()
        return "its home timeline shows finn's microblog post (alice follows finn)"

    def search(self):
        self._go(f'/search?q={quote(SEED_TITLE[:20])}')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its search finds the seeded post'

    def thread(self):
        self._status(self.world['seed'])
        self.page.get_by_role('button', name=re.compile('^Comments')).first.click()
        expect(self.page.get_by_text(loose(DORA_COMMENT)).first).to_be_visible()
        return "the seeded post's thread shows dora's comment"

    def _action(self, name: str):
        """The status's own action. Its More is the page's second: the page's header has the first, and each reply in
        the thread one of its own after it."""
        found = self.page.get_by_role('button', name=re.compile(f'^{name}')).locator('visible=true')
        # its status's buttons slide as the thread settles; the click event reaches their handler all the same
        (found.nth(1) if name == 'More' else found.first).dispatch_event('click')

    def favourite(self):
        self._status(self.world['seed'])
        self._action('Like')
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'liked the seeded post; PieFed counts it as an upvote'

    def boost(self):
        page = self.page
        self._status(self.world['seed'])
        self._action('Boost')
        menu = page.get_by_role('menuitem', name=re.compile('^Boost')).locator('visible=true')
        if menu.count():
            menu.first.click()
        checks.boosted(self.world['alice_id'], self.world['seed']['id'])
        return 'boosted the seeded post; PieFed has the boost'

    def bookmark(self):
        self._status(self.world['seed'])
        self._action('Bookmark')
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def compose(self):
        text = marker('phanpy-web-post')
        self._compose(text)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['alice'].microblogs_id(), f'PieFed has it in community {found[5]}'
        self.created = found[0]
        return f'posted {text!r}; PieFed has it as her microblog post {found[0]}'

    def compose_community(self):
        text = marker('phanpy-web-community')
        self._compose(f'!apps@piefed.test {text}')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['community']['id'], f'PieFed has it in community {found[5]}, not apps'
        return f'posted {text!r} naming !apps; PieFed has it in apps as post {found[0]}'

    def media(self):
        text = marker('phanpy-web-media')
        self._compose(text, media=True)   # (its upload's multipart body is out of Playwright's sight: PieFed decides)
        found = checks.post_with(text, self.world['alice_id'])
        wait_for(lambda: checks.rows('SELECT 1 FROM post WHERE id = %s AND type = 3', found[0]), timeout=120)
        assert checks.post_alt_text(found[0]) == f'{text} alt', 'PieFed does not have its alt text'
        return f'posted a photo with its alt text; PieFed has image post {found[0]} with it'

    def cw(self):
        text, warning = marker('phanpy-web-cw'), 'Harness warning'
        self._compose(text, warning=warning)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[3] == warning, f'PieFed has the warning {found[3]!r}'
        return f'posted behind the warning {warning!r}; PieFed has it'

    def followers_only(self):
        text = marker('phanpy-web-followers')
        self._compose(text, visibility='Followers')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[2] == 'followers', f'PieFed has it as {found[2]!r}'
        return 'posted to followers only; PieFed has it as followers-only'

    def language(self):
        text = marker('phanpy-web-language')
        self._compose(text, language='fr')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[4] == checks.language_id('fr'), f'PieFed has it in language {found[4]}'
        return 'posted in French; PieFed has it in French'

    def poll(self):
        text = marker('phanpy-web-poll')
        self._compose(text, poll=True)
        self.gap(r'/api/v1/statuses', 'a status with a poll')
        found = checks.post_with(text, self.world['alice_id'])
        if found[1] != 5:   # POST_TYPE_POLL
            raise steps.Unsupported('PieFed takes the status but not its poll: its /api/v1/statuses reads no poll')
        return f'posted a poll; PieFed has it as poll post {found[0]}'

    def edit(self):
        page, text = self.page, marker('phanpy-web-edited')
        self._status(self._own(self.created))
        self._action('More')
        page.get_by_role('menuitem', name=re.compile('^Edit')).first.click()
        page.get_by_role('textbox', name='Edit your post').fill(text)
        page.get_by_role('button', name=re.compile('^(Update|Post)$')).click()
        checks.post_body(self.created, text)
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created):
            return 'its first try deleted the post; PieFed has removed it'
        self._status(self._own(self.created))
        self._action('More')
        page.get_by_role('menuitem', name=re.compile('^Delete')).first.click()
        # it confirms with a menu item, or the browser's confirm() (accepted by start)
        confirm = page.get_by_role('menuitem', name=re.compile(r'^Delete.*\?$')).or_(
            page.get_by_role('button', name=re.compile(r'^Delete')).locator('visible=true'))
        try:
            confirm.first.wait_for(timeout=3_000)
            confirm.first.click()
        except PlaywrightTimeout:
            pass
        checks.post_gone(self.created)
        return 'deleted its post; PieFed has removed it'

    def _profile(self, name: str):
        self._go(f'/search?q={name}&type=accounts')
        self.page.get_by_role('link', name=re.compile(f'^{name} @{name}')).first.click(force=True, timeout=60_000)
        expect(self.page.get_by_role('button', name='Close').locator('visible=true').first).to_be_visible()

    def profile(self):
        # the account's own page (its sheet over the search shows no posts): PieFed's account id is the member's id
        self._go(f"/piefed.test/a/{self.world['dora_id']}")
        expect(self.page.get_by_text(PHOTO_TITLE).first).to_be_visible()
        return "dora's profile shows her microblog photo (a profile shows microblog posts alone by default)"

    def follow(self):
        self._profile('dora')
        self.page.get_by_role('button', name='Follow', exact=True).click()
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def unfollow(self):
        page = self.page
        self._profile('dora')
        page.get_by_role('button', name=re.compile('^(Following|Unfollow)')).first.click()
        page.get_by_role('menuitem', name=re.compile('^Unfollow @dora')).click()
        checks.not_follows(self.world['alice_id'], self.world['dora_id'])
        return 'unfollowed dora; PieFed has no follow'

    def notifications(self):
        self._go('/notifications')
        notice = self.page.get_by_text(re.compile('repl', re.I)).locator('visible=true')
        expect(notice.first).to_be_visible()
        expect(self.page.get_by_role('link', name='dora').first).to_be_visible()
        return "its notifications show dora's reply to alice"

    def hashtag(self):
        # the tag's own timeline, as the app asked for it: the page keeps the home column beside it, which shows
        # finn's post too
        with self.page.expect_response(lambda r: f'/api/v1/timelines/tag/{HASHTAG}' in r.url) as asked:
            self._go(f'/piefed.test/t/{HASHTAG}')
        assert 'Harness microblog' in asked.value.text(), f'the #{HASHTAG} timeline PieFed gave holds no post of finn\'s'
        expect(self.page.get_by_text(re.compile('Harness microblog')).first).to_be_visible()
        return f'#{HASHTAG} shows finn\'s post'

    def _profile_menu(self, name: str, item: str):
        page = self.page
        self._profile(name)
        page.get_by_role('button', name='More', exact=True).locator('visible=true').last.click()
        page.get_by_role('menuitem', name=re.compile(item)).first.click()
        then = page.get_by_role('menuitem', name=re.compile(r'(\?$|indefinite|forever|hour)', re.I)).locator('visible=true')
        then.first.click()

    def mute(self):
        self._profile_menu('gus', '^Mute')
        checks.mutes_user(self.world['alice_id'], self.world['gus_id'])
        return 'muted gus from his profile; PieFed has the mute'

    def block(self):
        self._profile_menu('gus', '^Block')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def report(self):
        page = self.page
        self._status(self.world['seed'])
        self._action('More')
        page.get_by_role('menuitem', name=re.compile('^Report')).first.dispatch_event('click')

        def send():   # a reason (Spam), then Send Report alone: the form also offers to mute or block dora with it
            page.get_by_role('radio', name=re.compile('^Spam')).check()
            page.get_by_role('button', name='Send Report', exact=True).click()
        return self.reported(send)

    def direct(self):
        text = marker('phanpy-web-direct')
        with self.page.expect_response(lambda r: r.url.endswith('/api/v1/statuses') and r.request.method == 'POST') as sent:
            self._compose(f'@dora@piefed.test {text}', visibility='Private mention')
        if sent.value.status == 422:
            raise steps.Unsupported('PieFed refuses a direct status (422: "direct messages are not statuses here"): its '
                                    'private messages are its chat, which Mastodon apps do not speak')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], text)
        return 'wrote a private mention to dora; PieFed has it as a message to her'

    def login(self):
        page = self.page
        page.goto(self.base + '/#/login', wait_until='networkidle')
        page.get_by_role('textbox').first.fill('piefed.test')
        # PieFed's pages open in a popup, which Phanpy watches for the code it comes back with
        with page.expect_popup() as opened:
            page.get_by_role('button', name='Continue with piefed.test').click()
        piefed_consent(opened.value)
        page.wait_for_url(lambda url: url.startswith(self.base) and '?code=' not in url)
        holds_account(page, ALICE[0])
        return 'logged in as alice through OAuth'

    def lists(self):
        # c/apps, which alice joined, is one of her lists; only comments are added to it, so
        # the seeded post leads it
        self._go(f"/l/{self.world['community']['id']}")
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'the c/apps list shows the seeded post'

    def reply(self):
        page, text = self.page, marker('phanpy-web')
        # the seeded post's own page: in the list its item's link is covered by its content against a click, and a
        # reply's item quotes the seeded post's title too
        self._go(f"/piefed.test/s/{status_id(self.world['seed'])}")
        # its own Reply, full size: a comment's is `small` and shows on hover only
        page.locator('button.reply-button:not(.small)').first.click()
        page.get_by_role('textbox').last.fill(text)
        page.get_by_role('button', name='Reply').last.click()
        # PieFed's API is the check: Phanpy does not always redraw the thread with the reply it sent
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'

    def quote(self):
        """dora's post that quotes the seeded post: the quoted post shows in it, or PieFed sends none to show."""
        page = self.page
        post = self.world['quote']
        self._go(f'/piefed.test/s/{status_id(post)}')
        expect(page.get_by_text(re.compile('Harness quote')).first).to_be_visible()
        if not page.get_by_text(SEED_TITLE).locator('visible=true').count():
            raise steps.Unsupported("PieFed's Mastodon statuses carry no quote: the quoted post does not show")
        return 'the quote post shows the post it quotes'

    def edit_profile(self):
        page, text = self.page, marker('phanpy-web-bio')
        self._go(f"/piefed.test/a/{self.world['alice_id']}")
        page.get_by_role('button', name='Edit profile').locator('visible=true').first.click()
        page.locator('textarea[name="note"]').fill(text)
        page.locator('form button[type="submit"]').locator('visible=true').last.click()
        checks.bio(self.world['alice_id'], text)
        return f'changed her bio to {text!r}; PieFed has it'

    def filter(self):
        page, keyword = self.page, 'harnessfilterword'
        self._go('/ft')
        page.get_by_role('button', name='New filter').or_(page.get_by_role('link', name='New filter')).first.click()
        page.locator('input[name="title"]').fill('Harness filter')
        page.get_by_role('button', name=re.compile('Add keyword')).first.click()
        page.locator('input[name="keyword_attributes[][keyword]"]').last.fill(keyword)
        with page.expect_response(lambda r: '/filters' in r.url and r.request.method == 'POST', timeout=60_000) as sent:
            page.get_by_role('button', name='Create').click()
        if sent.value.status in (404, 405):
            raise steps.Unsupported(f'a filter: PieFed does not serve POST /api/v2/filters ({sent.value.status})')
        checks.filter_with(self.world['alice_id'], keyword)
        return f'added a filter of {keyword!r}; PieFed has it'


class Elk(WebDriver):
    """Elk (elk-zone/elk): Nuxt, whose server registers the app and trades the code. Sign in > server (its default is
    piefed.test, NUXT_PUBLIC_DEFAULT_SERVER) > PieFed's login and consent > back. A status's actions are Reply, Boost,
    Favorite, Bookmark and More; its composer's Publish is button.publish-button."""

    def _go(self, path: str):
        """A page of its, reached inside the app: a full load of most of its pages is rendered by its server, which
        holds no login (Elk keeps it in the browser), and sends the visitor to a public timeline signed out. Its router
        (vue-router) follows the history entry pushed here."""
        page = self.page
        if not page.url.startswith(self.base):
            page.goto(self.base + '/', wait_until='domcontentloaded')
        page.evaluate("path => { history.pushState({}, '', path); dispatchEvent(new PopStateEvent('popstate')); }",
                      path)
        page.wait_for_url(lambda url: url.startswith(self.base + path.split('?')[0]))
        expect(page.get_by_role('button', name='Sign in')).to_have_count(0)

    def _status(self, post: dict, author: str = 'dora'):
        self._go(f'/piefed.test/@{author}/{status_id(post)}')
        expect(self.page.get_by_text(post['title']).first).to_be_visible()

    # browser-fs-access, which its composer opens files with, uses Chromium's showOpenFilePicker, which no automation
    # can answer; without it, the library takes an <input type=file>, as it does in Firefox and Safari
    NO_FS_ACCESS = 'delete window.showOpenFilePicker;'

    def __init__(self, page, base, world, browser=None, pages=None):
        super().__init__(page, base, world, browser=browser, pages=pages)
        page.add_init_script(self.NO_FS_ACCESS)

    def recover(self, step):
        super().recover(step)
        self.page.add_init_script(self.NO_FS_ACCESS)

    def start(self, step):
        """A dialog an earlier step left open (its report wizard stays up when the report is refused) is closed: its
        pages change inside the app, under whatever dialog is up."""
        super().start(step)
        close = self.page.get_by_role('button', name='Close', exact=True).locator('visible=true')
        for _ in range(3):
            if not close.count():
                return
            self._tap(close.first)
            self.page.wait_for_timeout(500)

    @staticmethod
    def _tap(locator):
        """A click, or the click event itself when the element never holds still for one: its pages keep loading
        and moving under a status's buttons and menus."""
        try:
            locator.click(timeout=5_000)
        except PlaywrightTimeout:
            locator.dispatch_event('click')

    def _action(self, name: str):
        self._tap(self.page.get_by_role('button', name=re.compile(f'^{name}')).locator('visible=true').first)

    def _compose(self, text: str, *, warning: str = '', visibility: str = '', media: bool = False, language: str = '',
                 poll: bool = False):
        page = self.page
        self._go('/compose')
        editor = page.locator('.ProseMirror[contenteditable="true"]').last
        editor.fill(text)
        if warning:
            page.get_by_role('button', name=re.compile('content warning', re.I)).locator('visible=true').first.click()
            page.get_by_role('textbox', name=re.compile('warning', re.I)).locator('visible=true').first.fill(warning)
        if media:
            with page.expect_response(lambda r: re.search(r'/api/v[12]/media', r.url), timeout=60_000):
                with page.expect_file_chooser() as chooser:
                    self._tap(page.get_by_role('button', name='Add images, a video or an audio file'))
                chooser.value.set_files(files=[{'name': 'photo.png', 'mimeType': 'image/png', 'buffer': png(320, 240)}])
            alt = page.get_by_role('textbox', name=re.compile('description|alt', re.I)).locator('visible=true')
            if alt.count():
                alt.first.fill(f'{text} alt')
        if language:
            page.get_by_role('button', name='Change language').click()
            page.get_by_role('textbox', name=re.compile('search', re.I)).locator('visible=true').first.fill(language)
            page.get_by_text(re.compile(f'^{language}', re.I)).locator('visible=true').first.click()
        if poll:
            page.get_by_role('button', name='Create poll').click()
            choices = page.get_by_role('textbox', name=re.compile('choice|option', re.I)).locator('visible=true')
            choices.nth(0).fill('Yes')
            choices.nth(1).fill('No')
        if visibility:
            self._tap(page.get_by_role('button', name='Change content visibility'))
            # its choices are a dropdown's entries, by their names ("Followers only")
            page.get_by_text(re.compile(f'^{visibility}', re.I)).locator('visible=true').first.click()
        page.locator('button.publish-button').locator('visible=true').last.click()

    def home(self):
        self._go('/home')
        expect(self.page.get_by_text(re.compile('Harness microblog')).first).to_be_visible()
        return "its home timeline shows finn's microblog post (alice follows finn)"

    def search(self):
        self._go(f'/search?q={quote(SEED_TITLE[:20])}')
        expect(self.page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'its search finds the seeded post'

    def thread(self):
        self._status(self.world['seed'])
        expect(self.page.get_by_text(loose(DORA_COMMENT)).first).to_be_visible()
        return "the seeded post's thread shows dora's comment"

    def favourite(self):
        self._status(self.world['seed'])
        self._action('Favorite')
        checks.post_vote(self.world['alice_id'], self.world['seed']['id'])
        return 'favourited the seeded post; PieFed counts it as an upvote'

    def boost(self):
        self._status(self.world['seed'])
        self._action('Boost')
        checks.boosted(self.world['alice_id'], self.world['seed']['id'])
        return 'boosted the seeded post; PieFed has the boost'

    def bookmark(self):
        self._status(self.world['seed'])
        self._action('Bookmark')
        checks.saved(self.world['alice_id'], self.world['seed']['id'])
        return 'bookmarked the seeded post; it is in her saved posts'

    def compose_community(self):
        text = marker('elk-web-community')
        self._compose(f'!apps@piefed.test {text}')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['community']['id'], f'PieFed has it in community {found[5]}, not apps'
        return f'posted {text!r} naming !apps; PieFed has it in apps as post {found[0]}'

    def cw(self):
        text, warning = marker('elk-web-cw'), 'Harness warning'
        self._compose(text, warning=warning)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[3] == warning, f'PieFed has the warning {found[3]!r}'
        return f'posted behind the warning {warning!r}; PieFed has it'

    def followers_only(self):
        text = marker('elk-web-followers')
        self._compose(text, visibility='Followers')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[2] == 'followers', f'PieFed has it as {found[2]!r}'
        return 'posted to followers only; PieFed has it as followers-only'

    def profile(self):
        self._go('/@dora@piefed.test')
        expect(self.page.get_by_text(PHOTO_TITLE).first).to_be_visible()
        return "dora's profile shows her microblog photo (a profile shows microblog posts alone by default)"

    def follow(self):
        self._go('/@dora@piefed.test')
        self._tap(self.page.get_by_role('button', name='Follow', exact=True).locator('visible=true').first)
        checks.follows(self.world['alice_id'], self.world['dora_id'])
        return 'followed dora from her profile; PieFed has the follow'

    def unfollow(self):
        page = self.page
        self._go('/@dora@piefed.test')
        self._tap(page.get_by_role('button', name=re.compile('^(Following|Unfollow)')).locator('visible=true').first)
        confirm = page.get_by_role('button', name=re.compile('^(Unfollow|Confirm)')).locator('visible=true')
        try:
            confirm.last.wait_for(timeout=3_000)
            self._tap(confirm.last)
        except PlaywrightTimeout:
            pass
        checks.not_follows(self.world['alice_id'], self.world['dora_id'])
        return 'unfollowed dora; PieFed has no follow'

    def notifications(self):
        self._go('/notifications')
        expect(self.page.get_by_text(loose(DORA_REPLY)).first).to_be_visible()
        return "its notifications show dora's reply"

    def hashtag(self):
        with self.page.expect_response(lambda r: f'/api/v1/timelines/tag/{HASHTAG}' in r.url) as asked:
            self._go(f'/piefed.test/tags/{HASHTAG}')
        assert 'Harness microblog' in asked.value.text(), f'the #{HASHTAG} timeline PieFed gave holds no post of finn\'s'
        expect(self.page.get_by_text(re.compile('Harness microblog')).first).to_be_visible()
        return f'#{HASHTAG} shows finn\'s post'

    def login(self):
        page = self.page
        page.goto(self.base + '/', wait_until='networkidle')
        page.get_by_role('button', name=re.compile('sign in', re.I)).first.click()
        page.get_by_role('textbox').first.fill('piefed.test')
        page.keyboard.press('Enter')
        piefed_consent(page)
        page.wait_for_url(lambda url: url.startswith(self.base))
        holds_account(page, ALICE[0])
        return 'logged in as alice through OAuth'

    def lists(self):
        # Elk's server renders a list page it is sent to directly without the token, and its head reads the list's
        # title unguarded (pages/[[server]]/list/[list]/index.vue): opened from its lists page, it renders in the app
        page = self.page
        self._go('/lists')
        page.get_by_text(self.world['community']['title'], exact=True).first.click()
        expect(page.get_by_text(SEED_TITLE).first).to_be_visible()
        return 'the c/apps list shows the seeded post'

    def reply(self):
        page, text = self.page, marker('elk-web')
        self.lists()
        page.get_by_text(SEED_TITLE).first.click()
        page.get_by_role('button', name='Reply').first.click()
        page.locator('.ProseMirror[contenteditable="true"]').last.fill(text)
        # the composer's own button (components/publish/PublishWidget.vue): a thread's comments have Reply buttons too
        page.locator('button.publish-button').last.click()
        find_comment(self.world['alice'], self.world['seed']['id'], text, timeout=60)
        return f'replied {text!r} to the seeded post; PieFed has it as a comment'

    def media(self):
        text = marker('elk-web-media')
        self._compose(text, media=True)
        found = checks.post_with(text, self.world['alice_id'])
        wait_for(lambda: checks.rows('SELECT 1 FROM post WHERE id = %s AND type = 3', found[0]), timeout=120)
        return f'posted a photo; PieFed has image post {found[0]}'

    def language(self):
        text = marker('elk-web-language')
        self._compose(text, language='Français')
        found = checks.post_with(text, self.world['alice_id'])
        assert found[4] == checks.language_id('fr'), f'PieFed has it in language {found[4]}'
        return 'posted in French; PieFed has it in French'

    def poll(self):
        text = marker('elk-web-poll')
        self._compose(text, poll=True)
        found = checks.post_with(text, self.world['alice_id'])
        if found[1] != 5:   # POST_TYPE_POLL
            raise steps.Unsupported('PieFed takes the status but not its poll: its /api/v1/statuses reads no poll')
        return f'posted a poll; PieFed has it as poll post {found[0]}'

    def compose(self):
        text = marker('elk-web-post')
        self._compose(text)
        found = checks.post_with(text, self.world['alice_id'])
        assert found[5] == self.world['alice'].microblogs_id(), f'PieFed has it in community {found[5]}'
        self.created = found[0]
        return f'posted {text!r}; PieFed has it as her microblog post {found[0]}'

    def _own_status(self):
        post = self.world['alice'].get_post(self.created)['post']
        self._go(f'/piefed.test/@alice/{status_id(post)}')

    def edit(self):
        page, text = self.page, marker('elk-web-edited')
        self._own_status()
        self._action('More')
        self._tap(page.get_by_role('menuitem', name=re.compile('^Edit')).or_(
            page.get_by_role('button', name=re.compile('^Edit'))).locator('visible=true').first)
        # typed, not filled: its editor (TipTap) takes a filled text on screen but sends the old one
        # the edit dialog's own editor: the page's composer (another ProseMirror) stays behind it
        dialog = page.get_by_text('Editing', exact=True).locator('visible=true').first.locator(
            'xpath=ancestor::*[.//*[contains(@class, "ProseMirror")]][1]')
        editor = dialog.locator('.ProseMirror[contenteditable="true"]').first
        editor.click()
        editor.press('Control+a')
        editor.press('Delete')
        editor.press_sequentially(text)
        with page.expect_request(lambda r: r.method == 'PUT' and '/api/v1/statuses/' in r.url) as sent:
            self._tap(page.get_by_role('button', name='Save changes').locator('visible=true').last)
        assert text in (sent.value.post_data or ''), f'Elk sent the edit without the new text: {sent.value.post_data!r:.300}'
        checks.post_body(self.created, text)
        return f'edited its post to {text!r}; PieFed has the new text'

    def delete(self):
        page = self.page
        if checks.rows('SELECT 1 FROM post WHERE id = %s AND deleted = true', self.created):
            return 'its first try deleted the post; PieFed has removed it'
        self._own_status()
        self._action('More')
        self._tap(page.get_by_role('menuitem', name=re.compile('^Delete')).or_(
            page.get_by_role('button', name=re.compile('^Delete$'))).locator('visible=true').first)
        self._tap(page.get_by_role('button', name=re.compile('^(Delete|Confirm)')).locator('visible=true').last)
        checks.post_gone(self.created)
        return 'deleted its post; PieFed has removed it'

    def _account_menu(self, name: str, item: str):
        page = self.page
        self._go(f'/@{name}@piefed.test')
        # the account's own menu, labelled with an untranslated key ("actions.more"), not a status's More
        self._tap(page.get_by_role('button', name=re.compile(r'^actions\.more$')).locator('visible=true').first)
        self._tap(page.get_by_role('menuitem', name=re.compile(item, re.I)).or_(
            page.get_by_role('button', name=re.compile(item, re.I))).locator('visible=true').first)
        confirm = page.get_by_role('button', name=re.compile('^(Mute|Block|Confirm)')).locator('visible=true')
        try:
            confirm.last.wait_for(timeout=3_000)
            self._tap(confirm.last)
        except PlaywrightTimeout:
            pass

    def mute(self):
        self._account_menu('gus', '^Mute')
        checks.mutes_user(self.world['alice_id'], self.world['gus_id'])
        return 'muted gus from his profile; PieFed has the mute'

    def block(self):
        self._account_menu('gus', '^Block')
        checks.blocks_user(self.world['alice_id'], self.world['gus_id'])
        return 'blocked gus from his profile; PieFed has the block'

    def report(self):
        page = self.page
        self._status(self.world['seed'])
        self._action('More')
        self._tap(page.get_by_role('menuitem', name=re.compile('^Report')).or_(
            page.get_by_role('button', name=re.compile('^Report'))).locator('visible=true').first)

        def send():
            page.get_by_text("It's spam").locator('visible=true').first.wait_for(timeout=60_000)
            self._tap(page.get_by_text("It's spam").locator('visible=true').first)
            for _ in range(4):
                submit = page.get_by_role('button', name='Submit Report').locator('visible=true')
                if submit.count():
                    self._tap(submit.first)
                    return
                self._tap(page.get_by_role('button', name='Next').locator('visible=true').first)
                page.wait_for_timeout(1_000)
            raise AssertionError('its report wizard never offered Submit Report')
        return self.reported(send)

    def direct(self):
        text = marker('elk-web-direct')
        with self.page.expect_response(lambda r: r.url.endswith('/api/v1/statuses') and r.request.method == 'POST') as sent:
            self._compose(f'@dora@piefed.test {text}', visibility='Private mention')
        if sent.value.status == 422:
            raise steps.Unsupported('PieFed refuses a direct status (422: "direct messages are not statuses here"): its '
                                    'private messages are its chat, which Mastodon apps do not speak')
        checks.message_to(self.world['alice_id'], self.world['dora_id'], f'{text}')
        return 'wrote a direct post to dora; PieFed has it as a message to her'

    def quote(self):
        """dora's post that quotes the seeded post: the quoted post shows in it, or PieFed sends none to show."""
        page = self.page
        post = self.world['quote']
        self._go(f'/piefed.test/@dora/{status_id(post)}')
        expect(page.get_by_text(re.compile('Harness quote')).first).to_be_visible()
        if not page.get_by_text(SEED_TITLE).locator('visible=true').count():
            raise steps.Unsupported("PieFed's Mastodon statuses carry no quote: the quoted post does not show")
        return 'the quote post shows the post it quotes'

DRIVERS = {'voyager-web': Voyager, 'blorp-web': Blorp, 'photon-web': Photon, 'phanpy-web': Phanpy, 'elk-web': Elk}


@pytest.mark.parametrize('name', sorted(DRIVERS), ids=sorted(DRIVERS))
def test_web_app(world, browser, baseline, name):
    app = MATRIX[name]
    pages = [new_page(browser)]
    driver = DRIVERS[name](pages[0], app['web'], world, browser=browser, pages=pages)
    try:
        steps.run(name, app, driver, version=app['image'], on_failure=lambda label: _screenshot(driver.page, name)(label))
    finally:
        for page in pages:
            page.context.close()


# --- exploration (APPS_EXPLORE=1): accessibility snapshots and screenshots of the screens a driver is written against,
# into results/explore, with each menu the screen offers opened. A tool for writing drivers: it checks nothing.
explore = pytest.mark.skipif(not os.environ.get('APPS_EXPLORE'), reason='exploration runs with APPS_EXPLORE=1')
EXPLORE = {
    'voyager-web': ['/posts/piefed.test/home', '/inbox/comment-replies', '/inbox/messages/dora@piefed.test', '/posts/piefed.test/u/gus',
                    '/search/posts/Interop', '/search/communities/apps', '/settings/blocks', '/profile',
                    '/posts/piefed.test/c/apps_join', '/posts/piefed.test/c/apps_mod'],
    'photon-web': ['/', '/inbox', '/inbox/messages', '/u/dora@piefed.test', '/search?q=Interop', '/explore/feeds',
                   '/explore/topics', '/saved', '/create/post', '/c/apps_join@piefed.test', '/c/apps_mod@piefed.test',
                   '/profile/user', '/profile/settings', '/profile/blocks/users'],
    'blorp-web': ['/home', '/inbox', '/create_post', '/communities', '/home/u/dora@piefed.test', '/home/c/apps_join@piefed.test',
                  '/home/c/apps_mod@piefed.test', '/home/s'],
}


EXPLORE['phanpy-web'] = ['/#/', '/#/notifications', '/#/piefed.test/s/{seed_sid}', '/#/search?q=dora', '/#/l',
                         '/#/piefed.test/t/interopapps', '/#/b', '/#/fh', '/#/mentions', '/#/settings']
EXPLORE['elk-web'] = ['/home', '/notifications', '/piefed.test/@dora/{seed_sid}', '/@dora@piefed.test', '/lists',
                      '/piefed.test/tags/interopapps', '/bookmarks', '/settings/profile', '/conversations',
                      '/search?q=dora']
MORE_URL = {'voyager-web': '/posts/piefed.test/c/apps_more', 'photon-web': '/c/apps_more@piefed.test',
            'blorp-web': '/home/c/apps_more@piefed.test'}


@explore
@pytest.mark.parametrize('name', sorted(EXPLORE), ids=sorted(EXPLORE))
def test_explore(world, browser, baseline, name):
    import time as _time
    from interop.apps.conftest import EVENT_TITLE, FLAIR_TITLE, GALLERY_TITLE, NSFW_TITLE, POLL_TITLE
    out = RESULTS / 'explore'
    out.mkdir(parents=True, exist_ok=True)
    app = MATRIX[name]
    page = new_page(browser)
    driver = DRIVERS[name](page, app['web'], world, browser=browser)
    driver.login()

    def snap(label):
        _time.sleep(3)
        try:
            text = page.locator('body').aria_snapshot()
        except Exception as error:
            text = f'snapshot failed: {error}'
        (out / f'{name}--{label}.yml').write_text(f'url: {page.url}\n' + text + '\n--- trouble\n' + '\n'.join(page.trouble[-40:]))
        page.screenshot(path=str(out / f'{name}--{label}.png'))
        page.trouble.clear()

    for key, title in () if name not in MORE_URL else (
            ('seed', SEED_TITLE), ('poll', POLL_TITLE), ('gallery', GALLERY_TITLE), ('event', EVENT_TITLE),
            ('nsfw', NSFW_TITLE), ('flair', FLAIR_TITLE)):
        try:
            if key == 'seed':
                driver.view()
                snap('community')
            else:
                page.goto(app['web'] + MORE_URL[name], wait_until='networkidle')
            page.get_by_text(title).first.click(timeout=15_000)
            snap(f'post-{key}')
            if key == 'seed':
                buttons = page.get_by_role('button').all()
                names = [b.get_attribute('aria-label') or b.inner_text()[:40] for b in buttons]
                (out / f'{name}--post-seed-buttons.txt').write_text('\n'.join(map(str, names)))
                for index, label in enumerate(names):
                    if label and re.search(r'more|action|menu|option|ellipsis|share', str(label), re.I):
                        try:
                            buttons[index].click(timeout=5000)
                            snap(f'menu-{index}')
                            page.keyboard.press('Escape')
                        except Exception:
                            pass
        except Exception as error:
            (out / f'{name}--post-{key}.err').write_text(str(error))
    for index, path in enumerate(EXPLORE[name]):
        path = path.format(seed_sid=status_id(world['seed']))
        try:
            page.goto(app['web'] + path, wait_until='domcontentloaded', timeout=30_000)
        except Exception as error:
            (out / f'{name}--url-{index}.err').write_text(f'{path}: {error}')
        snap(f'url-{index}')
        for label in ('More options', 'More actions', 'More', 'Compose', 'Open account/app settings menu'):
            more = page.get_by_role('button', name=label, exact=True).locator('visible=true')
            if more.count():
                try:
                    more.last.click(timeout=5000)
                    snap(f'url-{index}-{label.split()[0].lower()}')
                    page.keyboard.press('Escape')
                except Exception:
                    pass
    if name == 'phanpy-web':
        try:
            page.goto(app['web'] + '/#/search?q=dora', wait_until='domcontentloaded')
            page.get_by_role('link', name=re.compile('^dora @dora')).first.click(timeout=15_000)
            snap('profile')
            page.get_by_role('button', name='More', exact=True).locator('visible=true').last.click(timeout=5000)
            snap('profile-more')
        except Exception as error:
            (out / f'{name}--profile.err').write_text(str(error))
    page.context.close()
