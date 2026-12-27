"""app/utils.py's authorise_api_user, the gate in front of the API: a refusal it misses is a request served to somebody
who should not have it.

Every refusal of a token is `ApiAuthError('incorrect_login')`, which the API answers with a 401.
`pytest.raises(Exception)` would match almost anything, a PyJWT error that escaped included, so the tests check the
message and, where it matters, the type.

One branch is not covered: a token whose payload is empty. Only this server's own SECRET_KEY can sign one.
"""
import ast
import pathlib
import uuid
from datetime import datetime, timezone
from time import time

import jwt
import pytest
from flask import current_app

from app import app_bcrypt, db
from app.constants import NOTIF_REPLY
from app.models import RevokedToken, User, utcnow
from app.utils import ApiAuthError, authorise_api_user
from tests.factories import (ban_user_from_community, make_community, make_community_member,
                             make_instance, make_notification_subscription, make_post,
                             make_post_reply, make_post_reply_bookmark, make_post_reply_vote,
                             make_user, make_user_block)

# A password change long ago, so that the rotation check passes in tests about something else.
SAFE_PASSWORD_UPDATED_AT = datetime(2000, 1, 1)


def _encode_token_with_iat(user: User, iat: int, exp: int = None) -> str:
    """A token issued at `iat`, where User.encode_jwt_token() always uses now. It carries no `iat_us`, so it is judged
    by whole seconds, like a token from before that claim existed.
    """
    payload = {
        'sub': str(user.id),
        'iss': current_app.config['SERVER_NAME'],
        'iat': iat,
        'exp': exp if exp is not None else iat + 86400,
        'jti': str(uuid.uuid4()),
    }
    return jwt.encode(payload, current_app.config['SECRET_KEY'], algorithm='HS256')


def _eligible_user(name: str, instance) -> User:
    """A user that passes every check on the account: local, verified, not banned or deleted, with an old password
    change.
    """
    user = make_user(instance, name, local=True, with_keys=True)
    user.password_updated_at = SAFE_PASSWORD_UPDATED_AT
    db.session.commit()
    return user


class TestAuthoriseApiUserNoAuth:
    """No Authorization value at all."""

    def test_none_auth_is_refused(self, app, db_session):
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(None)

    def test_empty_string_auth_is_refused(self, app, db_session):
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user('')


class TestAuthoriseApiUserBearerPrefix:
    """Credentials that are not a bearer token."""

    def test_auth_without_bearer_prefix_is_refused(self, app, db_session):
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user('Basic sometoken')

    def test_bearer_without_trailing_space_is_refused(self, app, db_session):
        """The scheme must be followed by a space."""
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user('Bearersometoken')


class TestAuthoriseApiUserDecodeFailure:
    """A token that cannot be decoded. The caller is told nothing beyond 'incorrect_login'; the reason goes only to the
    log.
    """

    def test_an_undecodable_token_is_refused(self, app, db_session):
        with pytest.raises(Exception) as exc_info:
            authorise_api_user('Bearer not-a-real-jwt-token')
        assert type(exc_info.value) is ApiAuthError
        assert str(exc_info.value) == 'incorrect_login'


class TestAuthoriseApiUserRevokedToken:
    """A token whose `jti` has been revoked, and one whose has not."""

    def test_a_revoked_tokens_jti_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('revokeduser', None)
        token = user.encode_jwt_token()
        decoded = jwt.decode(token, current_app.config['SECRET_KEY'], algorithms=['HS256'])
        db.session.add(RevokedToken(jti=decoded['jti']))
        db.session.commit()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_an_unrevoked_tokens_jti_is_accepted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('notrevokeduser', None)
        token = user.encode_jwt_token()
        assert authorise_api_user(f'Bearer {token}') == user.id


class TestAuthoriseApiUserUnknownUser:
    """A well-signed token whose account has no row."""

    def test_a_token_for_a_nonexistent_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        ghost = User(user_name='ghost', email='ghost@example.com', instance_id=1, verified=True)
        ghost.id = 999999  # never persisted
        token = ghost.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')


class TestAuthoriseApiUserCompoundRejection:
    """Four states of the account that each refuse it. One test per state, with everything else eligible, because any
    one of them would hide the loss of another.
    """

    def test_a_remote_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        remote = make_instance('remote.example')
        user = make_user(remote, 'remoteuser')
        user.password_updated_at = SAFE_PASSWORD_UPDATED_AT
        db.session.commit()
        token = user.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_an_unverified_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('unverifieduser', None)
        user.verified = False
        db.session.commit()
        token = user.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_a_banned_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('banneduser', None)
        user.banned = True
        db.session.commit()
        token = user.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_a_deleted_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('deleteduser', None)
        user.deleted = True
        db.session.commit()
        token = user.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_an_eligible_user_is_not_refused_by_the_compound_guard(self, app, db_session):
        """With none of the four, the account is let in."""
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('eligibleuser', None)
        token = user.encode_jwt_token()
        assert authorise_api_user(f'Bearer {token}') == user.id


class TestAuthoriseApiUserPasswordRotation:
    """A token issued before a password change must be refused: that is how changing a password ends existing sessions.
    Only the pair of before and after proves the direction of the comparison, because a reversed one would refuse the
    good tokens and accept the bad.
    """

    def test_a_token_issued_before_the_password_change_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'rotatebefore', local=True, with_keys=True)
        now = int(time())
        # jwt.decode wants `exp` in the future and `iat` not in it, so every time used here is in the past.
        password_changed_at_epoch = now - 1800  # 30 minutes ago
        user.password_updated_at = datetime.fromtimestamp(password_changed_at_epoch, tz=timezone.utc).replace(tzinfo=None)
        db.session.commit()
        iat = password_changed_at_epoch - 3600  # one hour before the change
        token = _encode_token_with_iat(user, iat, exp=now + 90000)
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}')

    def test_a_token_issued_after_the_password_change_is_accepted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'rotateafter', local=True, with_keys=True)
        now = int(time())
        password_changed_at_epoch = now - 1800  # 30 minutes ago
        user.password_updated_at = datetime.fromtimestamp(password_changed_at_epoch, tz=timezone.utc).replace(tzinfo=None)
        db.session.commit()
        iat = password_changed_at_epoch + 900  # 15 minutes after the change,
        # still <= now so jwt.decode's iat-in-the-future check does not fire
        token = _encode_token_with_iat(user, iat, exp=now + 90000)
        assert authorise_api_user(f'Bearer {token}') == user.id

    @pytest.mark.parametrize('issued_offset, refused', [(-0.3, True), (0.3, False)])
    def test_the_same_second_is_no_window(self, app, db_session, monkeypatch, issued_offset, refused):
        """`iat` is whole seconds, so on its own it cannot order a token and a change within one second. The token's
        microseconds decide.
        """
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, f'rotatesame{int(refused)}', local=True, with_keys=True)
        changed = int(time()) - 60 + 0.5   # half way through a second, a minute ago
        user.password_updated_at = datetime.fromtimestamp(changed, tz=timezone.utc).replace(tzinfo=None)
        db.session.commit()
        monkeypatch.setattr('app.models.time', lambda: changed + issued_offset)
        token = user.encode_jwt_token()
        assert jwt.decode(token, options={'verify_signature': False})['iat'] == int(changed)   # the same second
        if refused:
            with pytest.raises(Exception, match='incorrect_login'):
                authorise_api_user(f'Bearer {token}')
        else:
            assert authorise_api_user(f'Bearer {token}') == user.id

    def test_a_user_with_no_password_updated_at_skips_the_check(self, app, db_session):
        """The column is nullable, and without a time there is nothing to compare."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'nopasswordupdate', local=True, with_keys=True)
        user.password_updated_at = None
        db.session.commit()
        now = int(time())
        # Old enough to fail the check if it ran.
        token = _encode_token_with_iat(user, iat=now - 500000, exp=now + 90000)
        assert authorise_api_user(f'Bearer {token}') == user.id


class TestAuthoriseApiUserIdMatch:
    """`id_match` asks for one particular account's token."""

    def test_id_match_equal_to_the_users_id_is_accepted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('idmatchok', None)
        token = user.encode_jwt_token()
        assert authorise_api_user(f'Bearer {token}', id_match=user.id) == user.id

    def test_id_match_different_from_the_users_id_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('idmatchbad', None)
        token = user.encode_jwt_token()
        with pytest.raises(Exception, match='incorrect_login'):
            authorise_api_user(f'Bearer {token}', id_match=user.id + 12345)

    def test_id_match_none_skips_the_check(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('idmatchnone', None)
        token = user.encode_jwt_token()
        assert authorise_api_user(f'Bearer {token}', id_match=None) == user.id


class TestAuthoriseApiUserReturnTypes:
    """What the caller gets back: the id, or the User on request. The dict has a class of its own below."""

    def test_default_return_type_yields_the_user_id(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('returnidcase', None)
        token = user.encode_jwt_token()
        result = authorise_api_user(f'Bearer {token}')
        assert result == user.id
        assert isinstance(result, int)

    def test_model_return_type_yields_the_user_object(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('returnmodelcase', None)
        token = user.encode_jwt_token()
        result = authorise_api_user(f'Bearer {token}', return_type='model')
        assert isinstance(result, User)
        assert result.id == user.id

    def test_an_unrecognized_return_type_falls_through_to_the_user_id(self, app, db_session):
        """Pinned as it stands; nothing says it was intended."""
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('returnbogus', None)
        token = user.encode_jwt_token()
        result = authorise_api_user(f'Bearer {token}', return_type='not_a_real_type')
        assert result == user.id


class TestAuthoriseApiUserDictReturn:
    """The dict holds eight lists, each from a lookup of its own. Every one is seeded, with different communities,
    replies and users, so that a query reading the wrong table or filter gives a wrong value rather than an empty one.
    """

    def test_the_dict_shape_reflects_seeded_data(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('dictuser', None)

        # Banned communities
        banned_community = make_community('dictbannedcommunity')
        ban_user_from_community(user, banned_community)

        # Followed and moderated communities both come from community_member, so a plain member and a moderator row are
        # in separate communities.
        followed_community = make_community('dictfollowedcommunity')
        make_community_member(user, followed_community, is_moderator=False)
        moderated_community = make_community('dictmoderatedcommunity')
        make_community_member(user, moderated_community, is_moderator=True)

        content_community = make_community('dictcontentcommunity')
        author = make_user(None, 'dictreplyauthor', local=True)
        post = make_post(content_community, author, 'https://test.piefed.local/p/dict1')

        bookmarked_reply = make_post_reply(post, author, body='bookmarked')
        make_post_reply_bookmark(user, bookmarked_reply)

        blocked_creator = make_user(None, 'dictblockedcreator', local=True)
        make_user_block(user, blocked_creator)

        upvoted_reply = make_post_reply(post, author, body='upvoted')
        make_post_reply_vote(user, upvoted_reply, effect=1.0)

        downvoted_reply = make_post_reply(post, author, body='downvoted')
        make_post_reply_vote(user, downvoted_reply, effect=-1.0)

        subscribed_reply = make_post_reply(post, author, body='subscribed')
        make_notification_subscription(user, subscribed_reply.id, NOTIF_REPLY)

        token = user.encode_jwt_token()
        result = authorise_api_user(f'Bearer {token}', return_type='dict')

        assert result['id'] == user.id
        assert result['user_ban_community_ids'] == [banned_community.id]
        assert sorted(result['followed_community_ids']) == sorted(
            [followed_community.id, moderated_community.id])
        assert result['bookmarked_reply_ids'] == [bookmarked_reply.id]
        assert result['blocked_creator_ids'] == [blocked_creator.id]
        assert result['upvoted_reply_ids'] == [upvoted_reply.id]
        assert result['downvoted_reply_ids'] == [downvoted_reply.id]
        assert result['subscribed_reply_ids'] == [subscribed_reply.id]
        assert result['moderated_community_ids'] == [moderated_community.id]


class TestAPasswordResetRevokesExistingApiTokens:
    """Every way of changing a password must stamp `password_updated_at`, or the check above never fires. The worst to
    miss is the forgot-password reset, the path a user takes after their account was broken into.

    These drive the real route rather than setting the column, because the wiring is what is under test.
    """

    def _user_with_a_token_minted_an_hour_ago(self, name):
        """An eligible user with an old password change, and a token an hour old. The hour keeps the token clear of the
        reset: its `iat` is whole seconds, and one from the same second would not count as earlier.
        """
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, name, local=True)
        user.password_updated_at = SAFE_PASSWORD_UPDATED_AT
        db.session.commit()
        token = _encode_token_with_iat(user, iat=int(time()) - 3600, exp=int(time()) + 90000)
        # The token works now, or the test could pass because it never did.
        assert authorise_api_user(f'Bearer {token}') == user.id
        return user, token

    def test_the_forgot_password_route_revokes_a_token_minted_before_it(self, app, site):
        """The route calls set_password() and commits, and nothing else, so the revocation has to come from
        set_password() itself.
        """
        user, token = self._user_with_a_token_minted_an_hour_ago('resetviaemail')
        reset_token = user.get_reset_password_token()

        client = app.test_client()
        response = client.post(f'/auth/reset_password/{reset_token}',
                               data={'password': 'a-brand-new-password',
                                     'password2': 'a-brand-new-password',
                                     'submit': 'Set password'})
        assert response.status_code == 302

        # The request ran in its own app context, hence its own session.
        db.session.expire_all()
        reloaded = db.session.get(User, user.id)
        # Proof the route really changed the password, not just redirected.
        assert reloaded.check_password('a-brand-new-password')

        with pytest.raises(Exception) as exc_info:
            authorise_api_user(f'Bearer {token}')
        assert str(exc_info.value) == 'incorrect_login'

    def test_set_password_stamps_password_updated_at(self, app, db_session):
        """Every other caller goes through this method, so stamping here is what makes them all revoke."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'stamped', local=True)
        user.password_updated_at = SAFE_PASSWORD_UPDATED_AT
        db.session.commit()

        before = utcnow()
        user.set_password('something-else')
        after = utcnow()

        assert before <= user.password_updated_at <= after

    def test_the_bcrypt_rehash_on_login_does_not_revoke_anything(self, app, db_session):
        """The one caller that must not revoke: check_password() saves a legacy bcrypt hash again with a stronger
        algorithm. The password has not changed, and logging in is no reason to sign out every API client.
        """
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'legacyhash', local=True)
        user.password_hash = app_bcrypt.generate_password_hash('the-old-password').decode()
        user.password_updated_at = SAFE_PASSWORD_UPDATED_AT
        db.session.commit()
        token = _encode_token_with_iat(user, iat=int(time()) - 3600, exp=int(time()) + 90000)
        assert authorise_api_user(f'Bearer {token}') == user.id

        assert user.check_password('the-old-password') is True
        # The fallback ran: the stored hash is no longer bcrypt's.
        assert not user.password_hash.startswith('$2b$')
        assert user.password_updated_at == SAFE_PASSWORD_UPDATED_AT
        assert authorise_api_user(f'Bearer {token}') == user.id


def test_every_direct_password_hash_write_also_stamps_the_rotation():
    """`lemmy-import` writes `password_hash` itself and needs a live Lemmy database to run, so this reads the source:
    every `<x>.password_hash = ...` in app/ outside set_password() must have `<x>.password_updated_at = ...` in the same
    block. A `User(password_hash=...)` is not collected, because a new row's column default stamps it.
    """
    app_root = pathlib.Path(__file__).resolve().parent.parent / 'app'
    unstamped = []
    for path in sorted(app_root.rglob('*.py')):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'set_password':
                continue
            for body in (getattr(node, field, None) for field in ('body', 'orelse', 'finalbody')):
                if not isinstance(body, list):
                    continue
                targets = {(ast.unparse(t.value), t.attr)
                           for stmt in body if isinstance(stmt, ast.Assign)
                           for t in stmt.targets if isinstance(t, ast.Attribute)}
                for owner, attr in targets:
                    if attr == 'password_hash' and (owner, 'password_updated_at') not in targets:
                        unstamped.append(f'{path.relative_to(app_root.parent)}: {owner}.password_hash')

    assert unstamped == []


class TestAuthoriseApiUserJwtValidationFailures:
    """The other ways PyJWT can refuse a token. ExpiredSignatureError and ImmatureSignatureError are siblings of
    DecodeError under InvalidTokenError, so catching DecodeError alone would let both escape. The check on the type is
    what counts here: `pytest.raises(Exception)` catches PyJWT's errors too.
    """

    def test_an_expired_token_is_refused_as_a_plain_incorrect_login(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('expiredtoken', None)
        now = int(time())
        token = _encode_token_with_iat(user, iat=now - 7200, exp=now - 60)
        with pytest.raises(Exception) as exc_info:
            authorise_api_user(f'Bearer {token}')
        assert type(exc_info.value) is ApiAuthError
        assert str(exc_info.value) == 'incorrect_login'

    def test_a_token_dated_in_the_future_is_refused_as_a_plain_incorrect_login(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('futuretoken', None)
        now = int(time())
        token = _encode_token_with_iat(user, iat=now + 3600, exp=now + 90000)
        with pytest.raises(Exception) as exc_info:
            authorise_api_user(f'Bearer {token}')
        assert type(exc_info.value) is ApiAuthError
        assert str(exc_info.value) == 'incorrect_login'

    def test_a_token_signed_with_the_wrong_secret_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('wrongsecret', None)
        now = int(time())
        payload = {'sub': str(user.id), 'iss': current_app.config['SERVER_NAME'],
                   'iat': now, 'exp': now + 90000, 'jti': str(uuid.uuid4())}
        token = jwt.encode(payload, 'not-the-servers-secret-but-32-bytes-long', algorithm='HS256')
        with pytest.raises(Exception) as exc_info:
            authorise_api_user(f'Bearer {token}')
        assert type(exc_info.value) is ApiAuthError
        assert str(exc_info.value) == 'incorrect_login'


class TestAnExpiredTokenIsNotLoggedAsAnApplicationError:
    """An expired token is the commonest refusal there is, so the API must answer it with a 401 and nothing in the error
    log.
    """

    def test_an_expired_bearer_token_yields_a_clean_401(self, app, site, caplog, monkeypatch):
        monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
        make_instance('test.piefed.local', software='piefed')
        user = _eligible_user('apiexpired', None)
        now = int(time())
        token = _encode_token_with_iat(user, iat=now - 7200, exp=now - 60)

        client = app.test_client()
        with caplog.at_level('ERROR'):
            response = client.get('/api/alpha/user/unread_count',
                                  headers={'Authorization': f'Bearer {token}'})

        assert response.status_code == 401
        assert response.json['message'] == 'incorrect_login'
        assert 'API exception' not in caplog.text
