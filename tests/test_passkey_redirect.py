"""Where a passkey login sends the visitor, and what the login and registration endpoints answer to a malformed body.

The login page copies its `?next=` into the posted `redirect`, and `app/static/js/scripts.js` assigns the answer's
`redirectTo` to `location.href`. An unchecked value would send the visitor to another site, or run `javascript:` in this
site's origin just after they logged in.

`is_safe_redirect_target` is the one check for such targets, so the route's answers are also compared with it.
"""
import pytest
from flask import current_app
from unittest.mock import patch

from app.utils import is_safe_redirect_target
from tests.test_passkeys import _passkey, _seed, authenticated

pytestmark = pytest.mark.usefixtures('site')


def verified(app, next_value, body=None):
    """Log alice in with a passkey, sending `next_value` as `redirect` (or `body` as the whole request), and return
    the response.

    The check of the assertion is patched because a real one needs an authenticator.
    """
    instance, alice = _seed()
    _passkey(alice)
    client = app.test_client()
    payload = {'username': 'alice', 'response': {}}
    if next_value is not None:
        payload['redirect'] = next_value
    if body is not None:
        payload = body
    with patch('app.auth.passkeys.parse_authentication_credential_json',
               return_value='CRED'):
        with patch('app.auth.passkeys.verify_authentication_response',
                   return_value=authenticated()):
            response = client.post('/auth/passkeys/login_verification',
                                   json=payload)
    return response


HOSTILE = [
    'https://evil.test/',
    '//evil.test/x',
    '////evil.test',
    '\\\\evil.test/x',
    '/\\evil.test',
    'https:/\\evil.test',
    'http:evil.test',
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'https://test.piefed.local.evil.test/',
    'https://test.piefed.local@evil.test/',
    'https://evil.test/?x=test.piefed.local',
]


class TestWhatWasServedAndIsNot:
    @pytest.mark.parametrize('next_value', HOSTILE)
    def test_the_visitor_goes_to_the_front_page_instead(self, app, db_session,
                                                        next_value):
        assert verified(app, next_value).get_json() == {'verified': True,
                                                        'redirectTo': '/'}

    @pytest.mark.parametrize('next_value', HOSTILE)
    def test_the_value_is_not_echoed_anywhere_in_the_answer(self, app, db_session,
                                                           next_value):
        """What matters is that the string never reaches `location.href`."""
        response = verified(app, next_value)

        assert b'evil.test' not in response.data
        assert b'javascript:' not in response.data
        assert b'data:' not in response.data

    def test_the_login_still_succeeds(self, app, db_session):
        """The passkey was valid. Refusing the login as well would look like a broken credential."""
        response = verified(app, 'https://evil.test/')

        assert response.get_json()['verified'] is True


class TestWhatMustStillWork:
    @pytest.mark.parametrize('next_value', ['/', '/feed', '/c/news?page=2',
                                            '/post/1', '/search?q=%23tag',
                                            '/u/alice'])
    def test_a_relative_path_is_kept(self, app, db_session, next_value):
        assert verified(app, next_value).get_json()['redirectTo'] == next_value

    def test_this_servers_own_absolute_url_is_kept(self, app, db_session):
        host = current_app.config['SERVER_NAME']

        answer = verified(app, f'https://{host}/c/news').get_json()

        assert answer['redirectTo'] == f'https://{host}/c/news'

    @pytest.mark.parametrize('next_value', ['', None])
    def test_no_target_lands_on_the_front_page(self, app, db_session, next_value):
        """Most logins have no target, and `?next=` with no value gives an empty string."""
        assert verified(app, next_value).get_json()['redirectTo'] == '/'


class TestTheRouteAgreesWithTheCanonicalCheck:
    """A second implementation of the check in the route would show up here as a different answer."""

    VALUES = HOSTILE + ['/', '/feed', '#frag', '?x=1', 'relative/path',
                        'https://test.piefed.local/x',
                        'http://test.piefed.local/x',
                        'ftp://evil.test/', 'http://[', 'http://[zzz]',
                        'https://test.piefed.local:8443/x',
                        'https://test.piefed.local\t/x']

    @pytest.mark.parametrize('next_value', VALUES)
    def test_the_two_answers_match(self, app, db_session, next_value):
        answer = verified(app, next_value).get_json()['redirectTo']

        with current_app.test_request_context():
            canonical = next_value if is_safe_redirect_target(next_value) else '/'

        assert answer == canonical, next_value


class TestTheBodyThisEndpointIsPosted:
    """The endpoint needs no login, so anyone can post any body to it. None may cause a 500."""

    @pytest.mark.parametrize('body', [
        {},
        {'username': 'alice'},
        {'username': 'alice', 'redirect': '/'},
        {'redirect': '/', 'response': {}},
        {'username': 'alice', 'response': {}},
    ])
    def test_a_body_missing_keys_is_answered_not_crashed(self, app, db_session,
                                                         body):
        """What the answer says depends on the body: a missing `redirect` is an ordinary login. So this only asserts
        that there is an answer and that it is the JSON the client expects.
        """
        response = verified(app, None, body=body)

        assert response.status_code == 200
        assert 'verified' in response.get_json()

    def test_a_body_with_no_username_finds_nobody(self, app, db_session):
        """With no username the query must match nobody, not an account whose name is NULL."""
        response = verified(app, None, body={'redirect': '/', 'response': {}})

        assert response.get_json()['verified'] is False

    @pytest.mark.parametrize('body', [[], 'alice', 5, True])
    def test_a_body_that_is_not_an_object_is_refused(self, app, db_session, body):
        """`get_json(force=True)` returns whatever parses, and a list has no `.get`."""
        response = verified(app, None, body=body)

        assert response.status_code == 400

    def test_an_unknown_user_is_answered_as_a_user_with_no_valid_passkeys(
            self, app, db_session):
        """The message must not tell "no such account" from "that account's passkeys all failed"."""
        unknown = verified(app, '/', body={'username': 'nobody',
                                           'redirect': '/', 'response': {}})

        assert unknown.get_json() == {
            'verified': False,
            'message': 'No valid passkeys found for nobody'}


class TestTheRegistrationTwin:
    """The registration endpoint reads `response` and `device` from the body, and stores `device` in a String(50)
    column.
    """

    def _register(self, app, body):
        instance, alice = _seed()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(alice.id)
            sess['_fresh'] = True
        with patch('app.user.passkeys.parse_registration_credential_json',
                   return_value='CRED'), \
                patch('app.user.passkeys.verify_registration_response') as verify:
            verify.return_value.credential_id = b'cred-id'
            verify.return_value.credential_public_key = b'rawkey'
            verify.return_value.sign_count = 0
            response = client.post('/user/passkeys/registration/verification',
                                   json=body)
        return alice, response

    def test_a_body_missing_keys_does_not_crash(self, app, db_session):
        alice, response = self._register(app, {})

        assert response.status_code == 200

    @pytest.mark.parametrize('body', [[], 'phone', 5])
    def test_a_body_that_is_not_an_object_is_refused(self, app, db_session, body):
        alice, response = self._register(app, body)

        assert response.status_code == 400

    def test_a_device_name_wider_than_the_column_is_cut(self, app, db_session):
        """Without the cut the commit fails, and the passkey the user just registered is lost."""
        from app.models import Passkey

        alice, response = self._register(app, {'response': {},
                                               'device': 'd' * 300})

        stored = Passkey.query.filter_by(user_id=alice.id).one()
        assert stored.device == 'd' * 50

    def test_an_ordinary_device_name_is_stored_whole(self, app, db_session):
        from app.models import Passkey

        alice, response = self._register(app, {'response': {},
                                               'device': 'Pixel 9'})

        assert Passkey.query.filter_by(user_id=alice.id).one().device == 'Pixel 9'


class TestTheOptionsEndpointsBody:
    """`login_options`, the endpoint the login calls first. It needs no login either."""

    def _options(self, app, body):
        instance, alice = _seed()
        _passkey(alice)
        return app.test_client().post('/auth/passkeys/login_options', json=body)

    @pytest.mark.parametrize('body', [[], 'alice', 5, True])
    def test_a_body_that_is_not_an_object_is_refused(self, app, db_session, body):
        assert self._options(app, body).status_code == 400

    def test_a_body_with_no_username_is_answered(self, app, db_session):
        """It is answered like an unknown name: options that offer one decoy credential, not an error."""
        response = self._options(app, {})

        assert response.status_code == 200
        assert len(response.get_json()['allowCredentials']) == 1

    def test_a_known_user_still_gets_a_challenge(self, app, db_session):
        """The body the site's own JavaScript sends must still work."""
        response = self._options(app, {'username': 'alice'})

        assert response.status_code == 200
        assert 'challenge' in response.get_json()
