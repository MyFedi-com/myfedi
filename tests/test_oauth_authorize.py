"""GET and POST /oauth/authorize: the person signs in here, sees what the app asks for, and allows or denies it."""
from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from authlib.oauth2.rfc6749 import InvalidScopeError

from app.models import OAuthCode
from app.oauth_server import routes, tokens
from tests.factories import make_user
from tests.test_admin_routes_entry import csrf, login

CALLBACK = 'https://app.example/cb'
OOB = 'urn:ietf:wg:oauth:2.0:oob'
VERIFIER = 'a' * 50
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).rstrip(b'=').decode()


@pytest.fixture
def world(app, api_baseline):
    """An app with two redirects (its own and out-of-band), a local person and a client."""
    registered, _secret = tokens.register_app('Phanpy', [CALLBACK, OOB], 'read write follow push',
                                              'https://phanpy.social')
    user = make_user(None, 'oauthconsent', local=True)
    client = app.test_client()
    return {'app': registered, 'user': user, 'client': client, 'flask': app}


def _query(world, **overrides):
    """The request's query; `overrides` replaces parameters, and None leaves one out."""
    query = {'response_type': 'code', 'client_id': world['app'].client_id, 'redirect_uri': CALLBACK,
             'scope': 'read write', 'state': 'xyz'}
    query.update(overrides)
    return {name: value for name, value in query.items() if value is not None}


def _signed_in(world):
    """The client, signed in as the person."""
    login(world['client'], world['user'])
    return world['client']


def _approve(world, approve=True, **overrides):
    """Answer the consent page: allow, or deny when `approve` is false."""
    client = _signed_in(world)
    token = csrf(world['flask'], client)
    field = 'approve' if approve else 'deny'
    return client.post('/oauth/authorize', query_string=_query(world, **overrides),
                       data={'csrf_token': token, field: 'y'})


def _location_query(response):
    """The query of the address the response redirects to."""
    return parse_qs(urlsplit(response.headers['Location']).query)


def test_a_person_not_signed_in_is_sent_to_log_in_and_back(world):
    response = world['client'].get('/oauth/authorize', query_string=_query(world))
    assert response.status_code == 302
    location = urlsplit(response.headers['Location'])
    assert location.path == '/auth/login'
    back = parse_qs(location.query)['next'][0]
    assert back.startswith('/oauth/authorize') or '/oauth/authorize?' in back
    assert world['app'].client_id in back


def test_the_consent_page_names_the_app_and_what_it_asks_for(world):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(world))
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'Phanpy' in page and 'https://phanpy.social' in page and 'oauthconsent' in page
    assert 'name="csrf_token"' in page
    assert 'read' in page and 'write' in page
    assert response.headers['X-Frame-Options'] == 'DENY'
    assert "frame-ancestors 'none'" in response.headers['Content-Security-Policy']


def test_each_scope_is_named_once_with_its_label_when_it_has_one(world):
    query = _query(world, scope='read:statuses write:statuses read:lists')
    page = _signed_in(world).get('/oauth/authorize', query_string=query).get_data(as_text=True)
    assert 'Read the posts and comments your account can see, and your private messages ' \
           '<code>read:statuses</code>' in page
    assert 'Write, edit and delete your posts, comments and private messages, and boost posts <code>write:statuses</code>' in page
    # unlabelled: its code alone, never the code twice
    assert '<li><code>read:lists</code>' in page
    assert all(page.count(name) == 1 for name in ('read:statuses', 'write:statuses', 'read:lists'))


@pytest.mark.parametrize('scope', ['read', 'write', 'read:statuses', 'write:statuses'])
def test_a_scope_that_reaches_private_messages_says_so(world, scope):
    """`read:statuses` lists the person's conversations and `write:statuses` sends in them; `read` and `write` include
    those, so all four tell the person before they allow the app."""
    page = _signed_in(world).get('/oauth/authorize', query_string=_query(world, scope=scope)).get_data(as_text=True)
    line = next(line for line in page.splitlines() if f'<code>{scope}</code>' in line)
    assert 'private messages' in line


def test_the_vote_and_follow_scopes_are_labelled(world):
    query = _query(world, scope='read:favourites write:favourites read:follows write:follows')
    page = _signed_in(world).get('/oauth/authorize', query_string=query).get_data(as_text=True)
    assert 'See the posts and comments you have upvoted <code>read:favourites</code>' in page
    assert 'Upvote and downvote posts and comments, and undo your votes <code>write:favourites</code>' in page
    # with the follow requests, and the relationships of the Mastodon API: blocks, mutes and the private note
    assert 'See the people, communities and hashtags you follow, your follow requests, and your blocks, mutes and ' \
           'private notes on people <code>read:follows</code>' in page
    assert 'Follow and unfollow people and communities <code>write:follows</code>' in page


def test_the_block_and_report_scopes_are_labelled(world):
    query = _query(world, scope='read:blocks write:blocks write:reports')
    page = _signed_in(world).get('/oauth/authorize', query_string=query).get_data(as_text=True)
    assert 'See the people, communities, servers and websites you have blocked <code>read:blocks</code>' in page
    assert 'Block and unblock people, communities, servers and websites <code>write:blocks</code>' in page
    assert 'Report posts, comments, conversations, people and communities <code>write:reports</code>' in page


def test_every_scope_a_client_to_server_app_needs_has_a_label():
    """A C2S app asks for exactly the scopes its activities and reads need; none is shown by its code alone."""
    from app.activitypub.c2s import SCOPES
    from app.oauth_server.routes import SCOPE_LABELS
    needed = set(SCOPES.values()) | {'read:statuses', 'read:favourites', 'read:follows', 'read:notifications',
                                    'read:blocks', 'read:mutes', 'write:mutes', 'read:filters', 'write:filters'}
    assert needed - set(SCOPE_LABELS) == set()


def test_the_mute_and_filter_scopes_are_labelled(world):
    query = _query(world, scope='read:mutes write:mutes read:filters write:filters')
    page = _signed_in(world).get('/oauth/authorize', query_string=query).get_data(as_text=True)
    assert 'See the people you have muted <code>read:mutes</code>' in page
    assert 'Mute and unmute people <code>write:mutes</code>' in page
    assert 'See your keyword filters <code>read:filters</code>' in page
    assert 'Make, change and delete your keyword filters <code>write:filters</code>' in page


@pytest.mark.parametrize('overrides', [{'client_id': 'nobody'}, {'client_id': None},
                                       {'redirect_uri': 'https://evil.example/cb'},
                                       {'redirect_uri': CALLBACK + '/more'}, {'redirect_uri': None}],
                         ids=['unknown-app', 'no-app', 'other-redirect', 'longer-redirect', 'no-redirect-of-two'])
def test_an_app_or_redirect_that_does_not_check_out_is_never_redirected_to(world, overrides):
    """No open redirect: until the app and its redirect are known good, the error is shown here."""
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(world, **overrides))
    assert response.status_code == 400
    assert 'Location' not in response.headers


@pytest.mark.parametrize('overrides, error', [
    ({'scope': 'read admin:read'}, 'invalid_scope'),
    ({'scope': 'read:statuses write:media'}, None),
    ({'response_type': 'token'}, 'unsupported_response_type'),
    ({'code_challenge': CHALLENGE, 'code_challenge_method': 'plain'}, 'invalid_request'),
    # RFC 7636 §4.2/§4.4.1: an S256 challenge is 43 base64url characters; anything else is invalid_request
    ({'code_challenge': CHALLENGE[:42], 'code_challenge_method': 'S256'}, 'invalid_request'),
    ({'code_challenge': 'a' * 129, 'code_challenge_method': 'S256'}, 'invalid_request'),
    ({'code_challenge': CHALLENGE[:42] + '!', 'code_challenge_method': 'S256'}, 'invalid_request'),
    ({'code_challenge': CHALLENGE[:42] + '=', 'code_challenge_method': 'S256'}, 'invalid_request'),
], ids=['unknown-scope', 'narrower-scopes', 'implicit-flow', 'plain-pkce', 'short-challenge', 'long-challenge',
        'bang-challenge', 'padded-challenge'])
def test_a_bad_request_from_a_known_app_goes_back_to_it_with_the_error(world, overrides, error):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(world, **overrides))
    if error is None:
        assert response.status_code == 200
        return
    assert response.status_code == 302
    assert response.headers['Location'].startswith(CALLBACK + '?')
    query = _location_query(response)
    assert query['error'] == [error] and query['state'] == ['xyz']


def test_a_scope_the_app_did_not_register_is_refused(world):
    narrow, _secret = tokens.register_app('Reader', [CALLBACK], 'read', None)
    response = _signed_in(world).get('/oauth/authorize',
                                     query_string=_query(world, client_id=narrow.client_id, scope='read write'))
    assert _location_query(response)['error'] == ['invalid_scope']


def test_an_app_with_one_redirect_may_leave_it_out(world):
    single, _secret = tokens.register_app('Single', [CALLBACK], 'read', None)
    response = _signed_in(world).get('/oauth/authorize',
                                     query_string=_query(world, client_id=single.client_id, redirect_uri=None,
                                                         scope='read'))
    assert response.status_code == 200


def test_allowing_sends_the_app_a_code_for_this_person(world):
    response = _approve(world)
    assert response.status_code == 302
    assert response.headers['Location'].startswith(CALLBACK + '?')
    query = _location_query(response)
    assert query['state'] == ['xyz']
    code = OAuthCode.query.one()
    assert code.code_hash == tokens.digest(query['code'][0])
    assert code.user_id == world['user'].id and code.app_id == world['app'].id
    assert code.scope == 'read write' and code.redirect_uri == CALLBACK
    assert code.code_challenge is None


def test_a_pkce_challenge_is_kept_with_the_code(world):
    _approve(world, code_challenge=CHALLENGE, code_challenge_method='S256')
    code = OAuthCode.query.one()
    assert code.code_challenge == CHALLENGE and code.code_challenge_method == 'S256'


def test_no_scope_asked_for_means_read(world):
    _approve(world, scope=None)
    assert OAuthCode.query.one().scope == 'read'


def test_denying_tells_the_app_and_makes_no_code(world):
    response = _approve(world, approve=False)
    assert response.status_code == 302
    query = _location_query(response)
    assert query['error'] == ['access_denied'] and query['state'] == ['xyz']
    assert OAuthCode.query.count() == 0


def test_a_post_without_the_csrf_token_makes_no_code(world):
    client = _signed_in(world)
    response = client.post('/oauth/authorize', query_string=_query(world), data={'approve': 'y'})
    assert response.status_code == 400
    assert OAuthCode.query.count() == 0


def test_an_oob_app_is_shown_the_code_to_copy(world):
    response = _approve(world, redirect_uri=OOB)
    assert response.status_code == 200
    assert 'Location' not in response.headers
    code = OAuthCode.query.one()
    page = response.get_data(as_text=True)
    shown = [word for word in page.replace('<', ' ').replace('>', ' ').split() if tokens.digest(word) == code.code_hash]
    assert shown, 'the code is on the page'
    assert response.headers['X-Frame-Options'] == 'DENY'


def test_an_oob_app_that_is_denied_is_told_here(world):
    response = _approve(world, approve=False, redirect_uri=OOB)
    assert response.status_code == 200
    assert OAuthCode.query.count() == 0
    assert 'denied' in response.get_data(as_text=True).lower()


@pytest.mark.parametrize('overrides', [{'response_type': 'token', 'redirect_uri': 'https://evil.example/cb'},
                                       {'scope': 'admin:read', 'redirect_uri': 'https://evil.example/cb'}],
                         ids=['implicit-flow', 'bad-scope'])
def test_an_error_never_goes_to_a_redirect_the_app_did_not_register(world, overrides):
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(world, **overrides))
    assert response.status_code == 400
    assert 'Location' not in response.headers


def test_an_error_is_shown_here_if_the_redirect_it_names_is_not_the_apps(world, monkeypatch):
    """Our own check of the redirect, whatever Authlib attaches to an error."""
    def refuse(**_kwargs):
        raise InvalidScopeError(redirect_uri='https://evil.example/cb')

    monkeypatch.setattr(routes.server, 'get_consent_grant', refuse)
    response = _signed_in(world).get('/oauth/authorize', query_string=_query(world))
    assert response.status_code == 400
    assert 'Location' not in response.headers


def test_a_redirect_that_has_a_query_keeps_it(world):
    """RFC 6749 §3.1.2: a registered redirect URI may have a query, which MUST be retained when the code and state
    are added to it."""
    with_query = 'https://app.example/cb?app=1&lang=en'
    registered, _secret = tokens.register_app('Queried', [with_query], 'read', None)
    response = _approve(world, client_id=registered.client_id, redirect_uri=with_query, scope='read')
    assert response.status_code == 302
    location = urlsplit(response.headers['Location'])
    assert (location.scheme, location.netloc, location.path) == ('https', 'app.example', '/cb')
    query = parse_qs(location.query)
    assert query['app'] == ['1'] and query['lang'] == ['en'] and query['state'] == ['xyz'] and len(query['code']) == 1
    assert OAuthCode.query.one().redirect_uri == with_query


def test_an_error_for_a_redirect_that_has_a_query_keeps_it_too(world):
    with_query = 'https://app.example/cb?app=1'
    registered, _secret = tokens.register_app('Queried', [with_query], 'read', None)
    response = _approve(world, approve=False, client_id=registered.client_id, redirect_uri=with_query, scope='read')
    query = parse_qs(urlsplit(response.headers['Location']).query)
    assert query['app'] == ['1'] and query['error'] == ['access_denied'] and query['state'] == ['xyz']


def test_every_answer_sent_to_an_app_names_this_server(world):
    """RFC 9207: `iss` is the metadata's issuer, on a code, a refusal and an error alike, so an app sent here by
    another server's sign-in page can tell whose code it holds."""
    client = _signed_in(world)
    data = {'csrf_token': csrf(world['flask'], client)}
    allowed = client.post('/oauth/authorize', query_string=_query(world), data={**data, 'approve': 'y'})
    denied = client.post('/oauth/authorize', query_string=_query(world), data={**data, 'deny': 'y'})
    error = client.get('/oauth/authorize', query_string=_query(world, response_type='token'))
    issuer = client.get('/.well-known/oauth-authorization-server').get_json()['issuer']
    for field, response in [('code', allowed), ('error', denied), ('error', error)]:
        query = _location_query(response)
        assert field in query and query['iss'] == [issuer] and query['state'] == ['xyz']


def test_the_answer_names_the_domain_asked(world, monkeypatch):
    """Each hosted domain is an issuer of its own, as its metadata says."""
    monkeypatch.setattr(routes, 'domain_base_url', lambda _domain: 'https://sister.example')
    named = _location_query(_approve(world))['iss']
    issuer = world['client'].get('/.well-known/oauth-authorization-server').get_json()['issuer']
    assert issuer == 'https://sister.example/' and named == [issuer]


def test_an_app_with_its_own_scheme_is_told_the_server_too(world):
    own_scheme = 'com.example.app:/oauth/callback'
    registered, _secret = tokens.register_app('Phone', [own_scheme], 'read', None)
    response = _approve(world, client_id=registered.client_id, redirect_uri=own_scheme, scope='read')
    assert response.headers['Location'].startswith(own_scheme + '?')
    assert _location_query(response)['iss'] == [world['flask'].config['SERVER_URL'] + '/']
