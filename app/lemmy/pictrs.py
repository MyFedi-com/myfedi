"""Uploading an image as Lemmy does: Jerboa posts `images[]` to /pictrs/image with its token as the `jwt` cookie, then
names each upload /pictrs/image/<file>."""
from flask import current_app, jsonify, redirect, request
from itsdangerous import BadSignature, URLSafeSerializer

from app.extensions import limiter
from app.api.alpha.routes import UPLOAD_LIMIT, UPLOAD_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.utils.upload import post_upload_image
from app.lemmy import bp
from app.lemmy.errors import refusal

PREFIX = '/pictrs/image/'
MAX_IMAGES = 10


def _signer() -> URLSafeSerializer:
    """Signs upload names with the site's key, under a salt of their own so no other signed value passes for one."""
    return URLSafeSerializer(current_app.config['SECRET_KEY'], salt='lemmy-pictrs')


def signed(url: str) -> str:
    """The name /pictrs/image/<file> serves the stored image `url` by."""
    return _signer().dumps(url)


def unsigned(token: str) -> str | None:
    """The stored image's URL `token` names, or None for a token this server did not sign."""
    try:
        return _signer().loads(token)
    except BadSignature:
        return None


def stored_url(url: str | None) -> str | None:
    """`url` itself, unless it names one of this server's /pictrs/image uploads: then the stored image's own URL."""
    if not url or PREFIX not in url:
        return url
    return unsigned(url.split(PREFIX, 1)[1]) or url


def uploaded(auth: str, image) -> str:
    """One image stored by alpha's upload, in alpha's bucket (v3's and v4's uploads both): its URL."""
    with limiter.shared_limit(UPLOAD_LIMIT, scope=UPLOAD_SCOPE, exempt_when=is_trusted_request):
        return post_upload_image(auth, image)['url']


@bp.route('/pictrs/image', methods=['POST'])
def upload_image():
    """Stores the images sent, by the token in the Authorization header or the `jwt` cookie. Answers Lemmy's file names,
    which are signed."""
    jwt = request.cookies.get('jwt')
    auth = request.headers.get('Authorization') or (f'Bearer {jwt}' if jwt else None)
    if auth is None:
        return refusal('incorrect_login', 401)
    images = request.files.getlist('images[]')
    if not images or len(images) > MAX_IMAGES:
        return refusal('invalid_request')
    files = []
    for image in images:
        token = signed(uploaded(auth, image))
        files.append({'file': token, 'delete_token': token})
    return jsonify(msg='ok', files=files)


upload_image.has_own_login_gate = True  # its token comes as a cookie, which the login gate never reads


@bp.route('/pictrs/image/<token>')
def image(token):
    """Redirects a signed upload name to the stored image; any other name is not found."""
    url = unsigned(token)
    return redirect(url) if url is not None else refusal('not_found', 404)


image.has_own_login_gate = True  # open to all, as the stored image is
