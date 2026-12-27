"""Thin API clients for the harness's servers, and the bounded waits the interop tests use. Most calls raise on an error
answer, so a test needs no status checks for them."""
import json
import os
import re
import ssl
import time
from html.parser import HTMLParser

import httpx

CA = '/tmp/harness-ca.crt'


def wait_for(fn, timeout=30.0, interval=0.5):
    """Call `fn` until its answer is true, and return that answer; AssertionError after `timeout` seconds. Use it for
    anything that crosses federation or a task queue, never a bare sleep."""
    deadline = time.monotonic() + timeout
    while True:
        result = fn()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f'wait_for: {getattr(fn, "__name__", fn)} never became true in {timeout}s')
        time.sleep(interval)


def goto(page, url: str, tries: int = 3):
    """page.goto, again after a moment when the harness's network changed under the browser (a container coming up
    or going: Chromium's net::ERR_NETWORK_CHANGED). Any other failure is raised at once."""
    for attempt in range(tries):
        try:
            return page.goto(url)
        except Exception as failure:
            if 'ERR_NETWORK_CHANGED' not in str(failure) or attempt == tries - 1:
                raise
            time.sleep(2)


def tokens() -> dict:
    """The API tokens and URLs `interop/run.sh up` wrote to interop/.tokens.json."""
    with open(os.path.join(os.path.dirname(__file__), '.tokens.json')) as f:
        return json.load(f)


class Mastodon:
    """Mastodon's client API on mastodon.test, as the member whose token it is given."""
    def __init__(self, token):
        self.http = httpx.Client(base_url='https://mastodon.test', verify=ssl.create_default_context(cafile=CA), timeout=10,
                                 headers={'Authorization': f'Bearer {token}'})

    def resolve_account(self, acct):
        """The account of a handle, fetched by Mastodon if it does not know it yet; None when that fails."""
        r = self.http.get('/api/v2/search', params={'q': acct, 'resolve': 'true', 'type': 'accounts'})
        r.raise_for_status()
        accounts = r.json()['accounts']
        return accounts[0] if accounts else None

    def follow(self, account_id):
        """Follow by Mastodon's own account id (resolve_account). A remote follow is only requested until its server
        accepts."""
        return self.http.post(f'/api/v1/accounts/{account_id}/follow').raise_for_status().json()

    def unfollow(self, account_id):
        """Undo follow."""
        return self.http.post(f'/api/v1/accounts/{account_id}/unfollow').raise_for_status().json()

    def remove_follower(self, account_id):
        """Make an account stop following this one."""
        return self.http.post(f'/api/v1/accounts/{account_id}/remove_from_followers').raise_for_status().json()

    def relationship(self, account_id):
        """What this member and an account are to each other; its `following` turns true once a follow is accepted."""
        return self.http.get('/api/v1/accounts/relationships', params={'id[]': account_id}).raise_for_status().json()[0]

    def home(self):
        """The newest 40 statuses of the home timeline."""
        return self.http.get('/api/v1/timelines/home', params={'limit': 40}).raise_for_status().json()

    def search_status(self, url):
        """The status at a remote URL, fetched by Mastodon if needed; None when it cannot be."""
        r = self.http.get('/api/v2/search', params={'q': url, 'resolve': 'true', 'type': 'statuses'})
        r.raise_for_status()
        statuses = r.json()['statuses']
        return statuses[0] if statuses else None

    def status(self, status_id):
        """A status by Mastodon's own id, None once it is deleted."""
        r = self.http.get(f'/api/v1/statuses/{status_id}')
        return None if r.status_code == 404 else r.raise_for_status().json()

    def reply(self, status_id, text):
        """Reply to a status by Mastodon's own id."""
        return self.http.post('/api/v1/statuses', data={'status': text, 'in_reply_to_id': status_id}).raise_for_status().json()

    def favourite(self, status_id):
        """Favourite a status, which federates as a Like."""
        self.http.post(f'/api/v1/statuses/{status_id}/favourite').raise_for_status()

    def reblog(self, status_id):
        """Boost a status, which federates as an Announce."""
        self.http.post(f'/api/v1/statuses/{status_id}/reblog').raise_for_status()


class RetryAfterTransport(httpx.BaseTransport):
    """Waits and tries again when the server answers 429, once its Retry-After has passed (at least 1s; 5s when it
    sends none or an HTTP date), for at most `patience` seconds. Some PieFed routes are rate limited (POST /comment: 3
    a minute); the limit stays, the caller waits."""

    def __init__(self, inner, patience=90, sleep=time.sleep):
        self.inner, self.patience, self.sleep = inner, patience, sleep

    @staticmethod
    def retry_after(response):
        """Seconds the server asked for; 5 when it sent none or sent an HTTP date, which is not worth parsing here."""
        try:
            return float(response.headers.get('Retry-After', 5))
        except ValueError:
            return 5.0

    def handle_request(self, request):
        """Send the request; the last 429 is returned when waiting longer would pass `patience`."""
        waited = 0.0
        while True:
            response = self.inner.handle_request(request)
            if response.status_code != 429:
                return response
            response.read()
            delay = max(1.0, self.retry_after(response))
            if waited + delay > self.patience:
                return response
            self.sleep(delay)
            waited += delay


class PieFed:
    """PieFed's alpha API, signed in as a local member. Routes and payload names are those of app/api/alpha/routes.py
    and schema.py."""

    def __init__(self, user, password, host='piefed.test'):
        transport = RetryAfterTransport(httpx.HTTPTransport(verify=ssl.create_default_context(cafile=CA)))
        self.http = httpx.Client(base_url=f'https://{host}/api/alpha', transport=transport, timeout=10)
        jwt = self.http.post('/user/login', json={'username': user, 'password': password}).raise_for_status().json()['jwt']
        self.http.headers['Authorization'] = f'Bearer {jwt}'

    def microblogs_id(self):
        """The id of the local microblogs community."""
        return self.http.get('/community', params={'name': 'microblogs'}).raise_for_status().json()['community_view']['community']['id']

    def post(self, title, body, community_id, **extra):
        """Create a post; `extra` takes the API's other fields, such as a url. Returns its post_view."""
        payload = {'title': title, 'body': body, 'community_id': community_id, **extra}
        return self.http.post('/post', json=payload).raise_for_status().json()['post_view']

    def edit(self, post_id, **fields):
        """Change the given fields of a post."""
        return self.http.put('/post', json={'post_id': post_id, **fields}).raise_for_status().json()['post_view']

    def delete(self, post_id):
        """Delete a post, which restore undoes."""
        self.http.post('/post/delete', json={'post_id': post_id, 'deleted': True}).raise_for_status()

    def restore(self, post_id):
        """Undo delete."""
        self.http.post('/post/delete', json={'post_id': post_id, 'deleted': False}).raise_for_status()

    def get_post(self, post_id):
        """The post_view of a post, with its counts."""
        return self.http.get('/post', params={'id': post_id}).raise_for_status().json()['post_view']

    def replies(self, post_id):
        """The comment views under a post."""
        return self.http.get('/comment/list', params={'post_id': post_id}).raise_for_status().json()['comments']

    def resolve(self, q):
        """Fetch a remote object by URL or handle ('@bob@mastodon.test'); the response holds person, post or comment."""
        return self.http.get('/resolve_object', params={'q': q}).raise_for_status().json()

    def follow_user(self, user_id):
        """Follow a user by PieFed's own id (resolve gives a remote one's)."""
        self.http.post('/user/follow', json={'user_id': user_id}).raise_for_status()

    def unfollow_user(self, user_id):
        """Undo follow_user."""
        self.http.post('/user/unfollow', json={'user_id': user_id}).raise_for_status()

    def like_post(self, post_id, score):
        """Vote on a post: 1 up, 0 takes the vote back."""
        self.http.post('/post/like', json={'post_id': post_id, 'score': score}).raise_for_status()

    def like_comment(self, comment_id, score):
        """Vote on a comment: 1 up, 0 takes the vote back."""
        self.http.post('/comment/like', json={'comment_id': comment_id, 'score': score}).raise_for_status()

    def reply(self, post_id, body, parent_id=None):
        """Comment on a post, or under the comment `parent_id`. Rate limited: the client waits out a 429."""
        payload = {'post_id': post_id, 'body': body, **({'parent_id': parent_id} if parent_id else {})}
        return self.http.post('/comment', json=payload).raise_for_status().json()['comment_view']


_FIELD_ERROR = re.compile(r'class="invalid-feedback[^"]*"[^>]*>\s*([^<]+?)\s*<')


def form_errors(page):
    """The field errors a re-rendered PieFed form shows (bootstrap-flask's invalid-feedback), for assertion messages."""
    return _FIELD_ERROR.findall(page)


class _FormDefaults(HTMLParser):
    """What a browser would submit for a page's form untouched: input values, checked boxes, textareas (always sent,
    if empty), and each select's selected (else first) option. Files are left to the caller."""

    def __init__(self):
        super().__init__()
        self.values, self._select, self._first, self._textarea = {}, None, None, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = a.get('name')
        if tag == 'input' and name and a.get('type') not in ('file', 'submit'):
            if a.get('type') in ('checkbox', 'radio'):
                if 'checked' in a:
                    self.values[name] = a.get('value', 'y')
            else:
                self.values[name] = a.get('value') or ''
        elif tag == 'textarea' and name:
            self._textarea = name
            self.values[name] = ''
        elif tag == 'select' and name:
            self._select, self._first = name, None
        elif tag == 'option' and self._select:
            if self._first is None:
                self._first = a.get('value', '')
            if 'selected' in a:
                self.values[self._select] = a.get('value', '')

    def handle_data(self, data):
        if self._textarea:
            self.values[self._textarea] += data

    def handle_endtag(self, tag):
        if tag == 'textarea':
            self._textarea = None
        elif tag == 'select' and self._select:
            self.values.setdefault(self._select, self._first or '')
            self._select = None


class PieFedWeb:
    """A logged-in browser session on PieFed's web forms, for what the alpha API does not offer, such as media
    uploads (app/community/routes.py add_post). Each POST sends what the form page itself holds, CSRF token included."""

    def __init__(self, user, password, host='piefed.test'):
        self.http = httpx.Client(base_url=f'https://{host}', verify=ssl.create_default_context(cafile=CA), timeout=30)
        r = self.http.post('/auth/login', data={**self._defaults('/auth/login'), 'user_name': user, 'password': password})
        if r.status_code != 302:
            raise AssertionError(f'PieFedWeb: login as {user} answered {r.status_code}, not a redirect')

    def _defaults(self, path):
        """What the form at `path` would submit untouched, its CSRF token included; AssertionError on a page without
        one."""
        parser = _FormDefaults()
        parser.feed(self.http.get(path).raise_for_status().text)
        if not parser.values.get('csrf_token'):
            raise AssertionError(f'PieFedWeb: no csrf_token on {path}')
        return parser.values

    def app_password(self, name):
        """A new app password named `name`, for gpodder sync, made as a person makes one in settings."""
        r = self.http.post('/user/settings/apps/passwords', data={**self._defaults('/user/settings/apps'), 'name': name})
        found = re.search(r'<code class="user-select-all">([\w-]+)</code>', r.raise_for_status().text)
        if not found:
            raise AssertionError('PieFedWeb: the settings page showed no new app password')
        return found[1]

    def submit_media(self, community, kind, title, path, mime):
        """POST `path` as a `kind` ('video' or 'audio') upload to `community`; the raw response, redirects unfollowed."""
        form = f'/community/{community}/submit/{kind}'
        data = {**self._defaults(form), 'title': title}
        with open(path, 'rb') as f:
            return self.http.post(form, data=data, files={'image_file': (os.path.basename(path), f, mime)})


class Pixelfed(Mastodon):
    """Pixelfed v0.15's Mastodon-compatible API (ApiV1Controller), on pixelfed.test. JSON must be asked for: without it
    some routes answer HTML. A status's media are uploaded first (/api/v1/media), each with its alt text."""

    def __init__(self, token):
        super().__init__(token)
        self.http.base_url = 'https://pixelfed.test'
        self.http.headers['Accept'] = 'application/json'

    def upload(self, payload, filename, description=''):
        """Upload one image with its alt text; post takes the id it returns."""
        r = self.http.post('/api/v1/media', files={'file': (filename, payload, 'image/jpeg')},
                           data={'description': description})
        return r.raise_for_status().json()['id']

    def post(self, text, media_ids, sensitive=False, spoiler_text=''):
        """Post an album of uploaded media, behind `spoiler_text` when it is sensitive."""
        data = {'status': text, 'media_ids[]': media_ids, 'visibility': 'public'}
        if sensitive:
            data.update(sensitive='true', spoiler_text=spoiler_text)
        return self.http.post('/api/v1/statuses', data=data).raise_for_status().json()

    def edit(self, status_id, text):
        """Replace a status's text."""
        self.http.put(f'/api/v1/statuses/{status_id}', data={'status': text}).raise_for_status()

    def delete(self, status_id):
        """Delete a status."""
        self.http.delete(f'/api/v1/statuses/{status_id}').raise_for_status()

    def context(self, status_id):
        """The statuses above and below one in its thread."""
        return self.http.get(f'/api/v1/statuses/{status_id}/context').raise_for_status().json()


class Loops:
    """Loops v1.0.0-beta.15's own JSON API (routes/api.php), on loops.test. JSON must be asked for. An upload answers
    nothing about the video it made: it is found in the uploader's own feed once Loops has transcoded it."""

    def __init__(self, token):
        self.http = httpx.Client(base_url='https://loops.test', verify=ssl.create_default_context(cafile=CA), timeout=30,
                                 headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'})

    def me(self):
        """The signed-in member's own profile."""
        return self.http.get('/api/v1/account/info/self').raise_for_status().json()['data']

    def my_videos(self):
        """The member's own videos, which list an upload once it is transcoded."""
        return self.http.get('/api/v1/feed/account/self').raise_for_status().json()['data']

    def following_feed(self):
        """Videos of the accounts the member follows."""
        return self.http.get('/api/v1/feed/following').raise_for_status().json()['data']

    def upload(self, path, description, alt_text=''):
        """The id of the video `path` became, once Loops lists it (transcoding takes a few seconds)."""
        with open(path, 'rb') as f:
            self.http.post('/api/v1/studio/upload', files={'video': ('clip.mp4', f, 'video/mp4')},
                           data={'description': description, 'alt_text': alt_text}).raise_for_status()
        return wait_for(lambda: next((v['id'] for v in self.my_videos() if v.get('caption') == description), None),
                        timeout=120, interval=2)

    def resolve(self, handle):
        """The Loops profile of a remote account, fetched by Loops if it does not know it yet."""
        users = self.http.post('/api/v1/search/remote', json={'q': handle}).raise_for_status().json()['data']['users']
        return users[0] if users else None

    def follow(self, profile_id):
        """Follow a profile by Loops' own id (resolve gives it)."""
        return self.http.post(f'/api/v1/account/follow/{profile_id}').raise_for_status().json()

    def comment(self, video_id, text, parent_id=None):
        """Comment on a video, or under the comment `parent_id`; returns the new comment's id."""
        data = {'comment': text, **({'parent_id': parent_id} if parent_id else {})}
        return self.http.post(f'/api/v1/video/comments/{video_id}', data=data).raise_for_status().json()['data'][0]['id']

    def comments(self, video_id):
        """The comments on a video."""
        return self.http.get(f'/api/v1/video/comments/{video_id}').raise_for_status().json()['data']

    def like(self, video_id):
        """Like a video."""
        self.http.post(f'/api/v1/video/like/{video_id}').raise_for_status()

    def video(self, video_id):
        """A video by Loops' own id."""
        return self.http.get(f'/api/v1/video/{video_id}').raise_for_status().json()['data']

    def delete(self, video_id):
        """Delete one of the member's own videos."""
        self.http.post(f'/api/v1/video/delete/{video_id}').raise_for_status()


class PeerTube:
    """PeerTube's REST API v1 (https://docs.joinpeertube.org/api-rest-reference.html) on peertube.test."""

    def __init__(self, token):
        self.http = httpx.Client(base_url='https://peertube.test/api/v1', verify=ssl.create_default_context(cafile=CA),
                                 timeout=10, headers={'Authorization': f'Bearer {token}'})

    def me(self):
        """The signed-in user, with their channels."""
        return self.http.get('/users/me').raise_for_status().json()

    def subscribe(self, handle):
        """Subscribe to a channel by handle (`name@host`); PeerTube resolves it by webfinger and sends Follow."""
        self.http.post('/users/me/subscriptions', json={'uri': handle}).raise_for_status()

    def unsubscribe(self, handle):
        """Drop a subscription; none to drop is not an error."""
        r = self.http.delete(f'/users/me/subscriptions/{handle}')
        if r.status_code != 404:
            r.raise_for_status()

    def subscription(self, handle):
        """The subscription to a channel, None when there is none."""
        r = self.http.get(f'/users/me/subscriptions/{handle}')
        return None if r.status_code == 404 else r.raise_for_status().json()

    def channel_videos(self, handle):
        """The videos PeerTube lists under a channel, a remote one included."""
        return self.http.get(f'/video-channels/{handle}/videos').raise_for_status().json()['data']

    def video(self, video_id):
        """A video by its id, None once it is gone."""
        r = self.http.get(f'/videos/{video_id}')
        return None if r.status_code == 404 else r.raise_for_status().json()

    video_or_none = video

    def rate(self, video_id, rating):
        """Rate a video: 'like', 'dislike' or 'none'."""
        self.http.put(f'/videos/{video_id}/rate', json={'rating': rating}).raise_for_status()
