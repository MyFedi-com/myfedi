"""The site in Lemmy 1.0's API: GET /api/v4/site is v3's site document (app.activitypub.util.lemmy_site_data, the one
other servers read) in Lemmy 1.0's shape. Unlike v3's it never carries the person's own data (GET /api/v4/account does),
so it is cached per domain for everyone. Creating the site answers already_exists; editing it, its icon and its banner
is refused (not_supported), as that is the admin's site page."""
from flask import current_app, jsonify, request

from app.extensions import cache
from app.activitypub.util import lemmy_site_data
from app.api.alpha.routes import enable_api
from app.federation_urls import federating_storefront
from app.image_cap import advertised_image_cap
from app.lemmy.v4 import bp
from app.lemmy.v4.errors import refusal
from app.lemmy.v4.shapes import clean
from app.storefront import storefront_cache_key
from app.utils import authorise_api_user

REGISTRATION_MODES = {'Closed': 'closed', 'RequireApplication': 'require_application', 'Open': 'open'}
OPEN_WITHOUT_ALPHA = frozenset({'lemmy_v4.site'})  # read by other servers too, as v3's


@bp.before_request
def alpha_enabled():
    """The adapter is alpha under other names, so it is served where alpha is; the site document everywhere."""
    if request.endpoint not in OPEN_WITHOUT_ALPHA and not enable_api():
        return refusal('api_disabled')
    return None


def _admin(lemmy: dict) -> dict:
    """PersonView of an admin in v3's site document."""
    person = lemmy['person']
    return {'person': {'id': person['id'], 'name': person['name'], 'display_name': person['display_name'],
                       'avatar': person['avatar'], 'published_at': person['published'], 'ap_id': person['actor_id'],
                       'local': True, 'last_refreshed_at': person['published'], 'deleted': bool(person['deleted']),
                       'matrix_user_id': person['matrix_user_id'] or None, 'bot_account': bool(person['bot_account']),
                       'instance_id': person['instance_id'], 'post_count': 0, 'comment_count': 0},
            'is_admin': True, 'banned': bool(person['banned'])}


def site_response(data: dict, domain) -> dict:
    """GetSiteResponse, from v3's site document `data` for the storefront `domain`. Figures PieFed does not compute (a
    linked instances count, retention) are 0."""
    view = data['site_view']
    site, local, limits, counts = view['site'], view['local_site'], view['local_site_rate_limit'], view['counts']
    downvotes = 'all' if local['enable_downvotes'] else 'disable'
    return clean({
        'site_view': {
            'site': {'id': site['id'], 'name': site['name'], 'sidebar': site['sidebar'] or None,
                     'published_at': site['published'], 'updated_at': site['updated'], 'icon': site['icon'],
                     'banner': site['banner'] or None, 'summary': site['description'] or None,
                     'ap_id': site['actor_id'], 'last_refreshed_at': site['last_refreshed_at'],
                     'inbox_url': site['inbox_url'], 'instance_id': site['instance_id']},
            'local_site': {
                'id': local['id'], 'site_id': local['site_id'], 'site_setup': True,
                'community_creation_admin_only': bool(local['community_creation_admin_only']),
                'email_verification_required': True, 'application_question': local['application_question'] or None,
                'private_instance': False, 'default_theme': 'browser', 'default_post_listing_type': 'all',
                'application_email_admins': True, 'federation_enabled': True, 'published_at': local['published'],
                'updated_at': local['updated'],
                'registration_mode': REGISTRATION_MODES.get(local['registration_mode'], 'closed'),
                'reports_email_admins': bool(local['reports_email_admins']), 'federation_signed_fetch': True,
                'default_post_listing_mode': 'list', 'default_post_sort_type': 'hot',
                'default_comment_sort_type': 'hot', 'oauth_registration': False, 'default_post_upvotes': 'all',
                'default_post_downvotes': downvotes, 'default_comment_upvotes': 'all',
                'default_comment_downvotes': downvotes, 'nsfw_content_disallowed': not local['enable_nsfw'],
                'local_users': counts['users'], 'local_posts': counts['posts'], 'local_comments': counts['comments'],
                'local_communities': counts['communities'], 'users_active_day': counts['users_active_day'],
                'users_active_week': counts['users_active_week'], 'users_active_month': counts['users_active_month'],
                'users_active_half_year': counts['users_active_half_year'], 'email_notifications_disabled': False,
                'default_items_per_page': 20, 'image_mode': 'store_link_previews',
                'image_upload_timeout_seconds': 30, 'image_max_thumbnail_size': 512, 'image_max_avatar_size': 512,
                'image_max_banner_size': 1024, 'image_max_upload_size': advertised_image_cap(),
                'image_allow_video_uploads': False, 'image_upload_disabled': False, 'linked_instances': 0,
                'total_posts': 0, 'total_comments': 0, 'total_users': 0, 'total_communities': 0,
                'user_retention_month_percent': 0, 'user_retention_half_year_percent': 0, 'banned_users_percent': 0,
                'max_invites_per_user_allowed': 0},
            'local_site_rate_limit': {
                'local_site_id': limits['local_site_id'], 'published_at': limits['published'],
                **{f'{kind}_max_requests': limits[kind] for kind in
                   ('message', 'post', 'register', 'image', 'comment', 'search', 'import_user_settings')},
                **{f'{kind}_interval_seconds': limits[f'{kind}_per_second'] for kind in
                   ('message', 'post', 'register', 'image', 'comment', 'search', 'import_user_settings')}},
            'instance': {'id': site['instance_id'], 'domain': domain.domain, 'published_at': site['published']}},
        'admins': [_admin(admin) for admin in data['admins']],
        'version': data['version'],
        'all_languages': [{**language, 'usage_in_local_posts_percent': 0, 'usage_in_local_comments_percent': 0}
                          for language in data['all_languages']],
        'discussion_languages': data['discussion_languages'], 'oauth_providers': [], 'admin_oauth_providers': [],
        'blocked_urls': [], 'active_plugins': [], 'captcha_enabled': bool(local['captcha_enabled'])})


@bp.route('/site')
@cache.cached(timeout=600, key_prefix=storefront_cache_key)
def site():
    """The site document, cached per domain."""
    domain = federating_storefront()
    return jsonify(site_response(lemmy_site_data(domain), domain))


@bp.route('/site', methods=['POST'])
def create_site():
    """Always already_exists: an instance has one site."""
    authorise_api_user(request.headers.get('Authorization'))
    raise Exception('already_exists')


@bp.route('/site', methods=['PUT'])
@bp.route('/site/icon', methods=['POST', 'DELETE'])
@bp.route('/site/banner', methods=['POST', 'DELETE'])
def edit_site():
    """Not supported: the site's profile, icon and banner are each domain's, edited on the admin site page."""
    authorise_api_user(request.headers.get('Authorization'))
    raise Exception('not_supported')
