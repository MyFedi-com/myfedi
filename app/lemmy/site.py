"""The site and logging in (spec 2026-11-10-lemmy-v3-design §2).

GET /api/v3/site is the Lemmy site document other servers and crawlers have long read (app.activitypub.util
.lemmy_site_data), cached per domain, and none on a local-only one. Jerboa reads it too, before and right after logging in. Sent a token, the
document also carries `my_user`, which Jerboa reads without a null check, and is never cached.

POST /api/v3/user/login is alpha's password login under Lemmy's names, with the second factor the web asks for an
account that has one. The token is alpha's own JWT, good in both APIs.

Creating the site answers site_already_exists (a PieFed site always exists); editing it is the admin's site page,
whose profile is each domain's and is checked for what an onion page may load, so it is not done here (W3b)."""
from flask import jsonify, request
from marshmallow import EXCLUDE

from app.extensions import cache, limiter
from app.activitypub.util import lemmy_site_data
from app.api.alpha.routes import enable_api
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import BlockInstanceRequest, ResolveObjectRequest
from app.api.alpha.utils.misc import get_resolve_object
from app.api.alpha.utils.site import post_site_block
from app.api.alpha.views import user_view
from app.lemmy import arguments, bp, shapes
from app.lemmy.errors import refusal
from app.federation_urls import federating_storefront
from app.shared.auth import joining_refusal, log_in_with_password
from app.storefront import storefront_cache_key
from app.utils import authorise_api_user, orjson_response

LOGIN_LIMIT = '20/hour'   # alpha's (app.api.alpha.routes.post_alpha_user_login), a bucket of its own per address


@bp.before_request
def alpha_enabled():
    """The adapter is alpha under other names, so it is served where alpha is; the site document, which other servers
    read, everywhere."""
    if request.endpoint != 'lemmy.site_document' and not enable_api():
        return refusal('api_disabled')
    return None


def signed_in() -> bool:
    """Whether the site document is asked for with a token: then it is the person's own, and is not cached."""
    return bool(request.headers.get('Authorization'))


def answer(document: dict):
    """The site document, with the person's own `my_user` when a token was sent: a token that is no longer good is
    refused as the login gate refuses one (401 incorrect_login)."""
    if not signed_in():
        return orjson_response(document)
    try:
        user = authorise_api_user(request.headers.get('Authorization'), return_type='model')
    except Exception as refusal_reason:   # the one exception authorise_api_user raises for every way a token is wrong
        return refusal('access_lapsed', 403) if str(refusal_reason) == 'access_lapsed' \
            else refusal('incorrect_login', 401)
    return orjson_response({**document, 'my_user': shapes.my_user(user_view(user=user, variant=6), user)})


@bp.route('/api/v3/site')
@cache.cached(timeout=600, key_prefix=storefront_cache_key, unless=signed_in)
def site_document():
    return answer(lemmy_site_data(federating_storefront()))


def logged_in():
    """The account Lemmy's password login (v3's and v4's, one bucket) logs in, or raises its refusal's code: the
    password, then the second factor the web's login asks of an account with one, then whether the account has
    finished joining (`joining_refusal`)."""
    fields = request.get_json(silent=True)
    fields = fields if isinstance(fields, dict) else {}
    name, password = fields.get('username_or_email'), fields.get('password')
    if not isinstance(name, str) or not isinstance(password, str) or not name.strip() or not password.strip():
        raise Exception('incorrect_login')
    with limiter.shared_limit(LOGIN_LIMIT, scope='lemmy-password-login', exempt_when=is_trusted_request):
        # the second factor is the login's own (missing_totp_token, incorrect_totp_token), as every API's
        user = log_in_with_password(name, password, fields.get('totp_2fa_token'))
    joining = joining_refusal(user)
    if joining is not None:
        raise Exception(joining)
    return user


@bp.route('/api/v3/user/login', methods=['POST'])
def login():
    return jsonify(jwt=logged_in().encode_jwt_token(), registration_created=False, verify_email_sent=False)


@bp.route('/api/v3/user/validate_auth')
def validate_auth():
    """Jerboa asks whether its stored token is still good on every start, and marks the account for a new login if
    not."""
    authorise_api_user(request.headers.get('Authorization'))
    return jsonify(success=True)


@bp.route('/api/v3/site', methods=['POST'])
def create_site():
    authorise_api_user(arguments.auth())
    raise Exception('site_already_exists')


@bp.route('/api/v3/site', methods=['PUT'])
def edit_site():
    authorise_api_user(arguments.auth())
    raise Exception('not_supported')


@bp.route('/api/v3/site/block', methods=['POST'])
def block_instance():
    return jsonify(blocked=post_site_block(arguments.auth(), arguments.body(BlockInstanceRequest))['blocked'])


# alpha's answer for each kind of object, as Lemmy's ResolveObjectResponse names it
RESOLVED = {'comment': ('comment', shapes.comment_view), 'post': ('post', shapes.post_view),
            'community': ('community', shapes.community_view), 'person': ('person', shapes.person_view)}


def resolved_object() -> dict:
    """Alpha's answer for the object the query's `q` names (v3's and v4's): its URL or handle, fetched from its server
    if need be, which needs a login."""
    data = ResolveObjectRequest().load(arguments.query(('q',)), unknown=EXCLUDE)
    return get_resolve_object(arguments.auth(), data)


@bp.route('/api/v3/resolve_object')
def resolve_object():
    """An object by its URL or handle, fetched from its server if need be (alpha's, which needs a login). A feed,
    which Lemmy has no object for, is not found."""
    alpha = resolved_object()
    found = {lemmy: shape(alpha[key]) for lemmy, (key, shape) in RESOLVED.items() if alpha.get(key)}
    if not found:
        raise Exception('couldnt_find_object')
    return jsonify(found)
