"""A connected-accounts service for tests: every call is an HTTP request to https://fake.example, which a test's
`http_mock` (respx) answers, so the real code paths run from the Service interface down to the wire.

The `fake_service` fixture (tests/shared_fixtures/connections.py) registers it and turns it on: a key to seal tokens,
which monkeypatch undoes, and the admin switch, a setting that goes with the test's database rows."""
from datetime import datetime

from app.connections import Account, Pending, Sent, Service
from app.connections.http import call

BASE = 'https://fake.example'


class FakeService(Service):
    """A Service whose answers a test shapes: set `fit`, `has_credentials` or `progress_steps` on the registered
    instance. A post of type 99 never fits, and the variant 'nodelete' cannot delete."""
    name = 'fake'
    label = 'Fake'
    can_edit = True

    def __init__(self):
        self.fit = True
        self.has_credentials = True
        self.progress_steps = []   # (key, value) a send stores in its progress before calling

    def configured(self):
        return self.has_credentials

    def fits(self, post):
        return self.fit

    def fits_type(self, post_type):
        return post_type != 99

    def can_delete(self, variant):
        return variant != 'nodelete'

    def variant_label(self, variant):
        return f'Fake ({variant})' if variant else self.label

    def authorize_url(self, variant, state, redirect_uri, pending, hint=''):
        pending['verifier'] = 'v-123'
        pending['hint'] = hint
        call('GET', f'{BASE}/ping')
        return f'{BASE}/authorize?state={state}'

    def finish(self, variant, args, redirect_uri, pending):
        body = call('POST', f'{BASE}/token', data={'code': args.get('code', ''),
                                                   'verifier': pending['verifier']}).json()
        return [Account(remote_id=entry['id'], remote_name=entry['name'], variant=variant,
                        tokens={'access': entry['token'], 'expires_at': entry.get('expires_at')})
                for entry in body['accounts']]

    def refresh(self, tokens):
        body = call('POST', f'{BASE}/refresh', data={'access': tokens['access']}).json()
        return {'access': body['token'], 'expires_at': datetime.now().timestamp() + 3600}

    def send(self, post, tokens, connection, progress=None):
        if progress is not None and self.progress_steps:
            for key, value in self.progress_steps:
                progress.data[key] = value
                progress.save()
        body = call('POST', f'{BASE}/posts', json={'text': post.title},
                    headers={'Authorization': f"Bearer {tokens['access']}"}).json()
        return Pending({'job': body['job']}) if body.get('job') else Sent(remote_id=body['id'], remote_url=body.get('url'))

    def resume(self, post, tokens, connection, progress):
        body = call('GET', f"{BASE}/jobs/{progress.data['job']}").json()
        return Pending({'job': progress.data['job']}) if body.get('working') else Sent(remote_id=body['id'])

    def edit(self, post, tokens, remote_id):
        call('PUT', f'{BASE}/posts/{remote_id}', json={'text': post.title})

    def delete(self, tokens, remote_id):
        call('DELETE', f'{BASE}/posts/{remote_id}')

    def revoke(self, tokens):
        call('POST', f'{BASE}/revoke')
