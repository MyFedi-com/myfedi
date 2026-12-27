"""A person's settings and a link's metadata in Lemmy's API, over alpha's handlers. Lemmy's settings that PieFed has no
such thing for (a theme, keyboard navigation, the listing mode) are not kept: Lemmy's site document says what PieFed
does instead."""
from flask import jsonify, request
from marshmallow import EXCLUDE

from app.extensions import db, limiter
from app.api.alpha.routes import METADATA_LIMIT, METADATA_SCOPE
from app.trusted_request import is_trusted_request
from app.api.alpha.schema import GetSiteMetadataRequest, UserSaveSettingsRequest
from app.api.alpha.utils.site import get_site_metadata
from app.api.alpha.utils.user import put_user_save_user_settings
from app.lemmy import arguments, bp
from app.utils import authorise_api_user

SAME = {'show_nsfw': 'show_nsfw', 'show_read_posts': 'show_read_posts', 'display_name': 'display_name',
        'bio': 'bio', 'matrix_user_id': 'matrix_user_id', 'avatar': 'avatar', 'banner': 'cover',
        'bot_account': 'bot', 'send_notifications_to_email': 'email_unread'}
LISTINGS = {'All': 'all', 'Local': 'local', 'Subscribed': 'subscribed', 'ModeratorView': 'moderating'}


def _sort(lemmy: str) -> str:
    """A Lemmy post sort as the default alpha keeps: Top of any span is Top, the comment sorts Active."""
    if lemmy.startswith('Top'):
        return 'Top'
    return {'MostComments': 'Active', 'NewComments': 'Active', 'Controversial': 'Hot'}.get(lemmy, lemmy)


def settings_saved(given: dict, comment_sort: str | None = None) -> None:
    """Lemmy's settings `given` under 0.19's names, nulls left out (v4 names its own as these), saved by alpha's
    handler. `comment_sort` is Lemmy 1.0's default comment sort, under alpha's name. The default listing, which alpha's
    handler does not keep, is set on the account here."""
    raw = {alpha: given[lemmy] for lemmy, alpha in SAME.items() if lemmy in given}
    if isinstance(given.get('default_sort_type'), str):
        raw['default_sort_type'] = _sort(given['default_sort_type'])
    if comment_sort is not None:
        raw['default_comment_sort_type'] = comment_sort
    if isinstance(given.get('show_bot_accounts'), bool):
        raw['bot_visibility'] = 'Show' if given['show_bot_accounts'] else 'Hide'
    if given.get('blur_nsfw') is True and given.get('show_nsfw') is not False:
        raw['nsfw_visibility'] = 'Blur'
    data = UserSaveSettingsRequest().load(raw, unknown=EXCLUDE)
    listing = LISTINGS.get(given.get('default_listing_type'))
    put_user_save_user_settings(arguments.auth(), data)
    if listing is not None:
        user = authorise_api_user(arguments.auth(), return_type='model')
        user.default_filter = listing
        db.session.commit()


@bp.route('/api/v3/user/save_user_settings', methods=['PUT'])
def save_user_settings():
    """Lemmy's save of the person's settings."""
    settings_saved(arguments.fields())
    return jsonify(success=True)


def link_metadata() -> dict:
    """LinkMetadata of the query's `url`, read by alpha's handler in alpha's bucket."""
    data = GetSiteMetadataRequest().load({'url': request.args.get('url', '')}, unknown=EXCLUDE)
    with limiter.shared_limit(METADATA_LIMIT, scope=METADATA_SCOPE, exempt_when=is_trusted_request):
        alpha = get_site_metadata(arguments.auth(), data)['metadata']
    return {'title': alpha.get('title') or None, 'description': alpha.get('description') or None,
            'image': alpha.get('image') or None, 'embed_video_url': alpha.get('embed_video_url') or None}


@bp.route('/api/v3/post/site_metadata')
def site_metadata():
    """The title, description and image of a link, for the post form."""
    return jsonify(metadata=link_metadata())
