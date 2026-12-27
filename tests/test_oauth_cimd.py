"""Client ID Metadata Documents (draft-ietf-oauth-client-id-metadata-document) and the signed-in actor: a client named
by an https URL, whose document there is its registration; and the actor id in a person's token answer.
"""
from base64 import urlsafe_b64encode
from datetime import timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import OAuthApp, OAuthCode, SiteDomain
from app.oauth_server import cimd, tokens
from app.storefront import clear_domain_cache
from app.utils import utcnow
from app.capped_fetch import RequestNotSendable, ResponseTooLarge
from tests.factories import make_user
from tests.test_admin_routes_entry import csrf, login

CLIENT_ID = 'https://client.example/app.json'
CALLBACK = 'com.example.app:/oauth'
VERIFIER = 'm' * 60
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).rstrip(b'=').decode()


def _document(**overrides):
    """A valid client document; `overrides` replaces keys, and None drops one."""
    document = {'client_id': CLIENT_ID, 'client_name': 'Example App', 'client_uri': 'https://client.example/',
                'redirect_uris': [CALLBACK], 'grant_types': ['authorization_code'], 'response_types': ['code'],
                'token_endpoint_auth_methods_supported': ['none'], 'scope': 'read write'}
    document.update(overrides)
    return {name: value for name, value in document.items() if value is not None}


class _Server:
    """Stands in for `get_request`: what client.example answers (set `answer`), and every URL asked of it."""

    def __init__(self):
        self.answer = lambda uri: httpx.Response(200, json=_document())
        self.asked = []

    def __call__(self, uri, params=None, headers=None, *, max_bytes, **kwargs):
        self.asked.append((uri, headers, max_bytes))
        return self.answer(uri)


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """The fake document server, a local person and a client. The SSRF check is off, so no test looks a name up."""
    served = _Server()
    monkeypatch.setattr(cimd, 'get_request', served)
    monkeypatch.setattr(cimd, 'is_invalid_get_request_uri', lambda uri: False)
    user = make_user(None, 'cimduser', local=True)
    return {'served': served, 'user': user, 'client': app.test_client(), 'flask': app, 'monkeypatch': monkeypatch}


def _query(**overrides):
    """The authorization request; `overrides` replaces parameters, and None leaves one out."""
    query = {'response_type': 'code', 'client_id': CLIENT_ID, 'redirect_uri': CALLBACK, 'scope': 'read',
             'state': 's', 'code_challenge': CHALLENGE, 'code_challenge_method': 'S256'}
    query.update(overrides)
    return {name: value for name, value in query.items() if value is not None}


def _signed_in(world):
    """The client, signed in as the person."""
    login(world['client'], world['user'])
    return world['client']


def _approved_code(world):
    """The code the person's approval sends to the app."""
    client = _signed_in(world)
    response = client.post('/oauth/authorize', query_string=_query(),
                           data={'csrf_token': csrf(world['flask'], client), 'approve': 'y'})
    assert response.status_code == 302, response.get_data(as_text=True)
    assert response.headers['Location'].startswith(CALLBACK + '?')
    return parse_qs(urlsplit(response.headers['Location']).query)['code'][0]


def _exchange(world, code, **fields):
    """Trade the code at the token endpoint; `fields` replaces parameters, and None leaves one out."""
    data = {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': CALLBACK, 'client_id': CLIENT_ID,
            'code_verifier': VERIFIER}
    data.update(fields)
    return world['client'].post('/oauth/token', data={name: value for name, value in data.items() if value is not None})


def test_the_metadata_says_documents_are_supported(world):
    body = world['client'].get('/.well-known/oauth-authorization-server').get_json()
    assert body['client_id_metadata_document_supported'] is True
    assert 'app_registration_endpoint' in body   # Mastodon's own registration stays


def test_a_client_named_by_its_document_signs_a_person_in(world):
    code = _approved_code(world)
    response = _exchange(world, code)
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert body['activitypub_actor_id'] == world['user'].public_url()
    assert 'refresh_token' not in body   # refreshing needs a secret here
    stored = tokens.token_for(body['access_token'])
    row = OAuthApp.query.filter_by(client_id=CLIENT_ID).one()
    assert stored.app_id == row.id and stored.user_id == world['user'].id and stored.scope == 'read'
    assert (row.name, row.website, row.redirect_uri_list(), row.scope, row.client_secret_hash) == \
        ('Example App', 'https://client.example/', [CALLBACK], 'read write', '')
    assert OAuthCode.query.count() == 0
    uri, headers, max_bytes = world['served'].asked[0]
    assert (uri, headers['Accept'], max_bytes) == (CLIENT_ID, 'application/json', 5 * 1024)
    assert len(world['served'].asked) == 1   # the token request used the copy kept by the authorization


def test_the_consent_page_names_the_app_and_its_host(world):
    page = _signed_in(world).get('/oauth/authorize', query_string=_query()).get_data(as_text=True)
    assert 'Example App' in page and 'This app identifies itself as client.example.' in page


def test_a_registered_app_is_not_said_to_identify_itself_by_a_host(world):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read', None)
    page = _signed_in(world).get('/oauth/authorize', query_string=_query(
        client_id=registered.client_id, redirect_uri='https://app.example/cb')).get_data(as_text=True)
    assert 'identifies itself as' not in page


def test_a_registered_apps_token_names_the_actor_too(world):
    registered, secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read', None)
    code = tokens.issue_code(registered, world['user'], 'https://app.example/cb', 'read', None, None)
    body = world['client'].post('/oauth/token', data={
        'grant_type': 'authorization_code', 'code': code, 'redirect_uri': 'https://app.example/cb',
        'client_id': registered.client_id, 'client_secret': secret}).get_json()
    assert body['activitypub_actor_id'] == world['user'].public_url() and 'refresh_token' in body


def test_an_apps_own_token_names_no_actor(world):
    registered, secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read', None)
    body = world['client'].post('/oauth/token', data={
        'grant_type': 'client_credentials', 'client_id': registered.client_id, 'client_secret': secret}).get_json()
    assert 'access_token' in body and 'activitypub_actor_id' not in body


def test_one_that_sends_a_secret_is_refused(world):
    response = _exchange(world, _approved_code(world), client_secret='anything')  # noqa: S106 -- a made-up secret
    assert response.status_code in (400, 401) and response.get_json()['error'] == 'invalid_client'


@pytest.mark.parametrize('grant', ['client_credentials', 'refresh_token'])
def test_it_has_no_other_grant(world, grant):
    _signed_in(world).get('/oauth/authorize', query_string=_query())   # fetched and kept
    response = world['client'].post('/oauth/token', data={'grant_type': grant, 'client_id': CLIENT_ID,
                                                          'refresh_token': 'x'})
    assert response.status_code in (400, 401)
    assert response.get_json()['error'] in ('unauthorized_client', 'invalid_client')


@pytest.mark.parametrize('verifier', [None, VERIFIER], ids=['no-verifier', 'verifier-without-challenge'])
def test_a_code_asked_without_pkce_is_never_a_token(world, verifier):
    """Authlib requires PKCE of a public client at the token endpoint, as for every public client here."""
    client = _signed_in(world)
    response = client.post('/oauth/authorize', query_string=_query(code_challenge=None, code_challenge_method=None),
                           data={'csrf_token': csrf(world['flask'], client), 'approve': 'y'})
    code = parse_qs(urlsplit(response.headers['Location']).query)['code'][0]
    token = _exchange(world, code, code_verifier=verifier)
    assert token.status_code == 400 and token.get_json()['error'] == 'invalid_request'


def test_a_redirect_its_document_does_not_list_is_never_redirected_to(world):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(redirect_uri='https://evil.example/'))
    assert response.status_code == 400 and 'Location' not in response.headers


def test_a_scope_its_document_does_not_list_is_refused(world):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(scope='read follow'))
    assert response.status_code == 302 and 'error=invalid_scope' in response.headers['Location']


@pytest.mark.parametrize('client_id', [
    'https://client.example', 'https://client.example/', 'https://user@client.example/app.json',
    'https://client.example/a/../app.json', 'https://client.example/./app.json', 'https://client.example/app.json#x',
    'https://client.example/app json', 'https://client.example/app\x7f', 'https://[::1/app.json',
    'https://client.example/' + 'a' * 2000, 'https:///app.json', 'https://cliеnt.example/app.json',
    'https://client.example/äpp.json'],
    ids=['no-path', 'root-path', 'userinfo', 'dot-dot', 'dot', 'fragment', 'space', 'control', 'bad-host', 'too-long',
         'no-host', 'non-ascii-host', 'non-ascii-path'])
def test_a_url_the_draft_forbids_is_unknown_and_never_fetched(world, client_id):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(client_id=client_id))
    assert response.status_code == 400 and 'Location' not in response.headers
    assert world['served'].asked == []


def test_a_url_on_any_hosted_domain_is_refused_and_never_fetched(world):
    db.session.add(SiteDomain(domain='sister.example', scheme='https'))
    db.session.commit()
    clear_domain_cache()
    with world['flask'].test_request_context('/'):
        issuer = world['client'].get('/.well-known/oauth-authorization-server').get_json()['issuer']
        for client_id in (issuer, issuer + 'app.json', 'https://sister.example/app.json',
                          'https://SISTER.example/app.json'):
            assert cimd.valid_url(client_id) is False, client_id
            assert cimd.client(client_id) is None
        assert cimd.valid_url('https://client.example/app.json') is True
    assert world['served'].asked == []


def test_a_query_is_allowed_and_compared_as_given(world):
    world['served'].answer = lambda uri: httpx.Response(200, json=_document(client_id=uri))
    with world['flask'].test_request_context('/'):
        assert cimd.client(CLIENT_ID + '?v=1').client_id == CLIENT_ID + '?v=1'


@pytest.mark.parametrize('header, kept', [
    (None, timedelta(minutes=5)), ('max-age=60', timedelta(minutes=5)), ('public, max-age=3600', timedelta(hours=1)),
    ('max-age="7200"', timedelta(hours=2)), ('max-age=999999', timedelta(hours=24)),
    ('no-cache, max-age=3600', timedelta(minutes=5)), ('max-age=3600, no-store', timedelta(minutes=5)),
    ('s-maxage=3600', timedelta(minutes=5)), ('no-cache="set-cookie", max-age=600', timedelta(minutes=5))])
def test_a_document_is_kept_for_its_max_age_within_five_minutes_and_a_day(header, kept):
    assert cimd.keep_for(header) == kept


def test_a_kept_copy_is_used_until_due_then_fetched_again(world):
    with world['flask'].test_request_context('/'):
        world['served'].answer = lambda uri: httpx.Response(200, json=_document(),
                                                            headers={'Cache-Control': 'max-age=3600'})
        first = cimd.client(CLIENT_ID)
        assert timedelta(minutes=59) < first.metadata_until - utcnow() <= timedelta(hours=1)
        assert cimd.client(CLIENT_ID) is first and len(world['served'].asked) == 1
        first.metadata_until = utcnow() - timedelta(seconds=1)
        db.session.commit()
        world['served'].answer = lambda uri: httpx.Response(200, json=_document(client_name='Renamed'))
        again = cimd.client(CLIENT_ID)
        assert again.id == first.id and again.name == 'Renamed' and len(world['served'].asked) == 2
        assert OAuthApp.query.filter_by(client_id=CLIENT_ID).count() == 1


def test_a_client_without_a_name_is_named_by_its_host(world):
    world['served'].answer = lambda uri: httpx.Response(200, json=_document(client_name=None, client_uri=None,
                                                                            scope=None))
    with world['flask'].test_request_context('/'):
        row = cimd.client(CLIENT_ID)
    assert (row.name, row.website, row.scope) == ('client.example', None, 'read')


@pytest.mark.parametrize('methods', [{'token_endpoint_auth_method': 'none',
                                      'token_endpoint_auth_methods_supported': None},
                                     {'token_endpoint_auth_methods_supported': None},
                                     {'token_endpoint_auth_methods_supported': ['private_key_jwt', 'none'],
                                      'token_endpoint_auth_method': 'none'},
                                     {'grant_types': None, 'response_types': None},
                                     {'grant_types': ['authorization_code', 'refresh_token']}],
                         ids=['singular', 'neither-means-none', 'both', 'defaults', 'more-grants'])
def test_documents_the_draft_allows_are_accepted(world, methods):
    world['served'].answer = lambda uri: httpx.Response(200, json=_document(**methods))
    with world['flask'].test_request_context('/'):
        assert cimd.client(CLIENT_ID) is not None


@pytest.mark.parametrize('answer', [
    lambda uri: httpx.Response(200, json=_document(client_id='https://other.example/app.json')),
    lambda uri: httpx.Response(200, json=_document(client_secret='s')),  # noqa: S106 -- a made-up secret
    lambda uri: httpx.Response(200, json=_document(client_secret_expires_at=0)),
    lambda uri: httpx.Response(200, json=_document(jwks={'keys': []}, jwks_uri='https://client.example/jwks')),
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_methods_supported=['none',
                                                                                          'client_secret_basic'])),
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_methods_supported=None,
                                                   token_endpoint_auth_method='client_secret_post')),  # noqa: S106 -- an authentication method name, not a secret
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_methods_supported=['private_key_jwt'])),
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_method='private_key_jwt')),  # noqa: S106 -- an authentication method name, not a secret
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_methods_supported=None,
                                                   token_endpoint_auth_method=['none'])),
    lambda uri: httpx.Response(200, json=_document(token_endpoint_auth_methods_supported='none')),  # noqa: S106 -- an authentication method name, not a secret
    lambda uri: httpx.Response(200, json=_document(grant_types=['client_credentials'])),
    lambda uri: httpx.Response(200, json=_document(grant_types=[1])),
    lambda uri: httpx.Response(200, json=_document(response_types=['token'])),
    lambda uri: httpx.Response(200, json=_document(redirect_uris=None)),
    lambda uri: httpx.Response(200, json=_document(redirect_uris=CALLBACK)),
    lambda uri: httpx.Response(200, json=_document(redirect_uris=[])),
    lambda uri: httpx.Response(200, json=_document(redirect_uris=['javascript:alert(1)'])),
    lambda uri: httpx.Response(200, json=_document(client_name='n' * 256)),
    lambda uri: httpx.Response(200, json=_document(client_uri='ftp://client.example/')),
    lambda uri: httpx.Response(200, json=_document(scope='read https://swicg.github.io/activitypub-api/scopes#identity')),
    lambda uri: httpx.Response(200, json=_document(scope=['read'])),
    lambda uri: httpx.Response(200, json=['not', 'an', 'object']),
    lambda uri: httpx.Response(200, content=b'<html>not json</html>'),
    lambda uri: httpx.Response(404),
    lambda uri: httpx.Response(301, headers={'Location': 'https://client.example/elsewhere.json'}),
], ids=['other-client-id', 'secret', 'secret-expiry', 'jwks-and-uri', 'secret-method-listed', 'secret-method-single',
        'no-none', 'single-not-listed', 'single-not-string', 'list-not-list', 'no-code-grant', 'grant-not-string',
        'no-code-response', 'no-redirects', 'redirects-not-list', 'empty-redirects', 'bad-redirect', 'long-name',
        'bad-client-uri', 'unknown-scope', 'scope-not-string', 'not-object', 'not-json', 'not-found', 'redirect'])
def test_an_invalid_document_leaves_the_client_unknown(world, answer):
    world['served'].answer = answer
    page = _signed_in(world).get('/oauth/authorize', query_string=_query())
    assert page.status_code == 400 and 'Location' not in page.headers
    token = world['client'].post('/oauth/token', data={'grant_type': 'authorization_code', 'code': 'c',
                                                       'redirect_uri': CALLBACK, 'client_id': CLIENT_ID})
    assert token.status_code in (400, 401) and token.get_json()['error'] == 'invalid_client'
    assert OAuthApp.query.filter_by(client_id=CLIENT_ID).count() == 0   # an invalid document is never kept
    assert len(world['served'].asked) == 2   # nor an error: asked again


def _raises(error):
    """An answer for `_Server` that raises this error."""
    def answer(uri):
        raise error
    return answer


@pytest.mark.parametrize('answer', [_raises(ResponseTooLarge('https://client.example/app.json sent a body over the cap '
                                                             'of 5120 bytes')),
                                    _raises(RequestNotSendable('HTTPError: bad'))], ids=['too-large', 'not-sendable'])
def test_a_document_over_five_kilobytes_or_unsendable_is_final(world, answer):
    world['served'].answer = answer
    with world['flask'].test_request_context('/'):
        assert cimd.client(CLIENT_ID) is None


def test_an_address_the_ssrf_guard_refuses_is_never_fetched(world):
    world['monkeypatch'].setattr(cimd, 'is_invalid_get_request_uri', lambda uri: True)
    with world['flask'].test_request_context('/'):
        assert cimd.client(CLIENT_ID) is None
    assert world['served'].asked == []


TRANSIENT = [_raises(httpx.ConnectError('down')), _raises(httpx.ReadTimeout('')),
             _raises(ResponseTooLarge('https://client.example/app.json took longer than 10 seconds')),
             lambda uri: httpx.Response(503), lambda uri: httpx.Response(429)]
TRANSIENT_IDS = ['connect', 'timeout', 'deadline', '503', '429']


@pytest.mark.parametrize('answer', TRANSIENT, ids=TRANSIENT_IDS)
def test_without_a_kept_copy_a_transient_failure_is_503(world, answer):
    world['served'].answer = answer
    page = _signed_in(world).get('/oauth/authorize', query_string=_query())
    assert page.status_code == 503 and 'Location' not in page.headers
    assert 'could not be fetched just now' in page.get_data(as_text=True).replace('&#39;', "'")
    token = world['client'].post('/oauth/token', data={'grant_type': 'authorization_code', 'code': 'c',
                                                       'redirect_uri': CALLBACK, 'client_id': CLIENT_ID})
    assert token.status_code == 503 and token.get_json()['error'] == 'temporarily_unavailable'


@pytest.mark.parametrize('answer', TRANSIENT, ids=TRANSIENT_IDS)
def test_with_a_kept_copy_a_transient_failure_uses_it_even_when_due(world, answer):
    with world['flask'].test_request_context('/'):
        kept = cimd.client(CLIENT_ID)
        kept.metadata_until = utcnow() - timedelta(hours=1)
        db.session.commit()
        world['served'].answer = answer
        assert cimd.client(CLIENT_ID) is kept and len(world['served'].asked) == 2


def test_a_due_copy_whose_document_turned_invalid_is_refused(world):
    with world['flask'].test_request_context('/'):
        kept = cimd.client(CLIENT_ID)
        kept.metadata_until = utcnow() - timedelta(seconds=1)
        db.session.commit()
        world['served'].answer = lambda uri: httpx.Response(200, json=_document(client_id='https://x.example/a'))
        assert cimd.client(CLIENT_ID) is None


def test_two_first_fetches_at_once_make_one_row(world):
    with world['flask'].test_request_context('/'):
        real_commit = db.session.commit

        def racing_commit():
            # another request stored the same client first
            db.session.rollback()
            db.session.add(OAuthApp(client_id=CLIENT_ID, client_secret_hash='', name='First', redirect_uris=CALLBACK,
                                    scope='read', metadata_until=utcnow() + timedelta(minutes=5)))
            real_commit()
            raise IntegrityError('INSERT', {}, Exception('duplicate key'))

        world['monkeypatch'].setattr(db.session, 'commit', racing_commit)
        row = cimd.client(CLIENT_ID)
        world['monkeypatch'].setattr(db.session, 'commit', real_commit)
        assert row.name == 'First' and OAuthApp.query.filter_by(client_id=CLIENT_ID).count() == 1
