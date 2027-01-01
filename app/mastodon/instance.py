"""Mastodon's instance documents, v1 and v2, for the domain asked. An app reads one before anyone signs in, to size its
composer and uploads. Built from what the caller counted (nodeinfo's usage), so this module needs no route."""
from flask import current_app, g

from app.profiles import PINS_MAX
from app import webpush
from app.extensions import db
from app.branding import own_value
from app.federation_urls import domain_site_name
from app.image_cap import advertised_image_cap
from app.shared.featured import MAX_FEATURED_TAGS
from app.mastodon.entities import absolute
from app.models import Language
from app.project_links import project_links
from app.storefront import domain_authority, open_registrations, registration_mode_on

# The Mastodon release whose API PieFed answers. Apps choose their features by it, so it never claims an endpoint that
# is not here: 4.3.0 and API level 2 (grouped notifications). 4.4's level 6 would offer quote-policy settings PieFed
# cannot keep, and 4.5's level 7 quote posting
MASTODON_COMPAT = '4.3.0'
MASTODON_API_VERSION = 2
MAX_CHARACTERS = 5000
MAX_MEDIA_ATTACHMENTS = 4
IMAGE_TYPES = ('image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif', 'image/heic', 'image/heif')
VIDEO_TYPES = ('video/mp4', 'video/webm')
LOGO = '/static/images/piefed_logo_icon_t_512.png'


def version() -> str:
    """The version apps read: the compatible Mastodon release first, as they parse it, then PieFed's own."""
    return f"{MASTODON_COMPAT} (compatible; PieFed {current_app.config['VERSION']})"


def streaming_urls(domain, name: str) -> dict:
    """`{name: url}` naming where apps stream from on `domain`: STREAMING_URL with `{domain}` replaced by the domain's
    own name; nothing while it is empty, or on an onion domain, which is not streamed to."""
    url = current_app.config['STREAMING_URL']
    if not url or domain.is_onion:
        return {}
    return {name: url.replace('{domain}', domain_authority(domain))}


def _languages() -> list[str]:
    """The site's language as a list of codes; English when none is set."""
    language = db.session.get(Language, g.site.language_id) if g.site.language_id else None
    return [language.code] if language is not None and language.code else ['en']


def _configuration() -> dict:
    """The limits apps size their composer and uploads by, the same in both documents."""
    size = current_app.config['MAX_CONTENT_LENGTH']
    return {
        'accounts': {'max_featured_tags': MAX_FEATURED_TAGS, 'max_pinned_statuses': PINS_MAX},
        'statuses': {'max_characters': MAX_CHARACTERS, 'max_media_attachments': MAX_MEDIA_ATTACHMENTS,
                     'characters_reserved_per_url': 23},
        'media_attachments': {'supported_mime_types': list(IMAGE_TYPES + VIDEO_TYPES), 'image_size_limit': advertised_image_cap(),
                              'image_matrix_limit': 16777216, 'video_size_limit': size, 'video_frame_rate_limit': 60,
                              'video_matrix_limit': 2304000},
        'polls': {'max_options': 10, 'max_characters_per_option': 50, 'min_expiration': 300,
                  'max_expiration': 2629746},
        'translation': {'enabled': bool(current_app.config['TRANSLATE_ENDPOINT'])},
    }


def _contact(domain) -> str:
    """`domain`'s own contact email: the default domain's for the primary domain, a sister's where it set one."""
    return own_value(domain, 'contact_email')


def _registration(domain) -> tuple[bool, bool]:
    """(whether sign-up is open on the domain, whether an admin approves each)."""
    return open_registrations(domain), registration_mode_on(domain) == 'RequireApplication'


def instance_v1(domain, usage: dict) -> dict:
    """The document of GET /api/v1/instance."""
    enabled, approval = _registration(domain)
    return {
        'uri': domain_authority(domain), 'title': domain_site_name(domain, g.site),
        'short_description': own_value(domain, 'description'), 'description': own_value(domain, 'about_html'),
        'email': _contact(domain), 'version': version(), 'urls': streaming_urls(domain, 'streaming_api'),
        'stats': {'user_count': usage['users']['total'],
                  'status_count': usage['localPosts'] + usage['localComments'], 'domain_count': 1},
        'thumbnail': absolute(own_value(domain, 'logo'), LOGO), 'languages': _languages(), 'registrations': enabled,
        'approval_required': approval, 'invites_enabled': False, 'configuration': _configuration(),
        'contact_account': None, 'rules': [],
    }


def _vapid(domain) -> dict:
    """The key an app subscribes to Web Push with: on a clearnet domain only (push is clearnet-only, app.mastodon.push)."""
    return {} if domain.is_onion else {'vapid': {'public_key': webpush.server_key()}}


def instance_v2(domain, usage: dict) -> dict:
    """The document of GET /api/v2/instance; Tusky needs its `domain` and `version`."""
    enabled, approval = _registration(domain)
    return {
        'domain': domain_authority(domain), 'title': domain_site_name(domain, g.site), 'version': version(),
        'api_versions': {'mastodon': MASTODON_API_VERSION},
        'source_url': project_links().source_url, 'description': own_value(domain, 'description'),
        'usage': {'users': {'active_month': usage['users']['activeMonth']}},
        'thumbnail': {'url': absolute(own_value(domain, 'logo'), LOGO)}, 'languages': _languages(),
        'configuration': {'urls': streaming_urls(domain, 'streaming'), **_configuration(), **_vapid(domain)},
        'registrations': {'enabled': enabled, 'approval_required': approval, 'message': None},
        'contact': {'email': _contact(domain), 'account': None}, 'rules': [],
    }
