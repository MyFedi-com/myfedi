import base64
import hashlib
import hmac

from flask import request, make_response, abort, jsonify, current_app
from flask_login import login_user
from sqlalchemy import false
from webauthn import generate_authentication_options, options_to_json, verify_authentication_response
from webauthn.helpers import parse_authentication_credential_json
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidJSONStructure
from webauthn.helpers.structs import UserVerificationRequirement, PublicKeyCredentialDescriptor

from app.extensions import db, cache
from app.auth import bp
from app.auth.util import split_handle
from app.models import User, utcnow
from app.local_names import local_named
from app.storefront import current_storefront, storefront_url
from app.utils import safe_redirect_target


# ----------------------------------------------------------------------
def passkey_user(username):
    """The local, unbanned account a typed name or email means: the name on this storefront's domain (or the domain a
    full handle names), the email anywhere on the site. None for anything else, a non-string included."""
    if not isinstance(username, str):
        return None
    name, domain = split_handle(username, current_storefront())
    named = local_named(User, name, domain, exact_case=True) if domain else false()
    return User.query.filter(named | (User.email == username), User.ap_id == None, User.banned == False).first()


# ----------------------------------------------------------------------
# Passkey options
@bp.route('/passkeys/login_options', methods=['POST'])
def passkey_options():
    request_json = request.get_json(force=True)
    if not isinstance(request_json, dict):
        abort(400)
    username = request_json.get('username')
    user = passkey_user(username)
    # D888: a name with no account (or banned, or remote), or no passkey, gets options of the same shape offering a
    # decoy credential, so this endpoint never tells whether an account exists or has a passkey. The login then fails
    # generically.
    credentials = allowed_credentials(user) if user else []
    options = generate_authentication_options(
        rp_id=current_storefront().domain,
        timeout=120000,
        allow_credentials=credentials or [decoy_credential(username)],
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    if user:
        cache.set(f'challenge_{user.id}', options.challenge, timeout=3600)
    json_obj = options_to_json(options)
    response = make_response(json_obj)
    response.content_type = 'application/json'
    return response


# ----------------------------------------------------------------------
def decoy_credential(username) -> PublicKeyCredentialDescriptor:
    """A credential no device holds, the same on every request for the same name (D888)."""
    key = str(current_app.config['SECRET_KEY']).encode()
    return PublicKeyCredentialDescriptor(
        id=hmac.new(key, str(username or '').lower().encode(), hashlib.sha256).digest())


def allowed_credentials(user):
    if user.passkeys.count():
        return [PublicKeyCredentialDescriptor(id=base64.b64decode(pk.passkey_id)) for pk in user.passkeys]
    else:
        return []


# ----------------------------------------------------------------------
# Passkey verification
@bp.route('/passkeys/login_verification', methods=['POST'])
def passkey_verification():
    request_json = request.get_json(force=True)
    if not isinstance(request_json, dict):
        abort(400)
    # `.get`: this endpoint is unauthenticated and takes whatever body it is posted.
    username = request_json.get('username')
    redirect = request_json.get('redirect')
    error_message = ''

    # a body that is no credential is a malformed request, refused before any account is looked at, so the answer
    # names no one (fuzz-routes finding, 2026-11-13)
    try:
        auth_credential = parse_authentication_credential_json(request_json.get('response'))
    except (InvalidJSONStructure, InvalidAuthenticationResponse, ValueError):
        abort(400)
    user = passkey_user(username)
    if user:
        # .count(), not truthiness: User.passkeys is lazy='dynamic', and an AppenderQuery is always true.
        if not user.passkeys.count():
            # D888: the same answer as an unknown name or a failed assertion, so
            # this endpoint cannot be used to test whether an account exists
            error_message = f'No valid passkeys found for {username}'
        else:
            challenge = cache.get(f'challenge_{user.id}')
            success = False
            for passkey in user.passkeys:
                try:
                    credential_public_key = passkey.public_key

                    # D886: the stored counter, so the library refuses a count that did
                    # not advance (a cloned authenticator), unless both are 0 -- an
                    # authenticator with no counter. The reported count is then kept.
                    verification = verify_authentication_response(
                        credential=auth_credential,
                        expected_rp_id=current_storefront().domain,
                        expected_challenge=challenge,
                        expected_origin=storefront_url(),
                        credential_public_key=credential_public_key,
                        credential_current_sign_count=passkey.counter,
                        require_user_verification=False,
                    )
                    # print(f'{passkey} is valid')
                    passkey.counter = verification.new_sign_count
                    passkey.used = utcnow()
                    success = True
                    break
                except InvalidAuthenticationResponse:
                    pass  # try another passkey instead by continuing to loop through all their passkeys
            if not success:
                error_message = f'No valid passkeys found for {username}'
            db.session.commit()
    else:
        # print(f'No user with email {username}')
        error_message = f'No valid passkeys found for {username}'

    if error_message:
        return jsonify({'verified': False, 'message': error_message})
    else:
        login_user(user, remember=True)
        # `redirect` is the login page's `?next=`, which the browser assigns to `location.href`: unchecked, it could
        # leave the site or run `javascript:` just after the login (D1373).
        redirect_to = safe_redirect_target(redirect, '/')
        return jsonify({'verified': True, 'redirectTo': redirect_to})
