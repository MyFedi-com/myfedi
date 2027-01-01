"""Some of Pixelfed's own routes beside Mastodon's, for its official app, in the shapes of its server's
ApiV1Dot1Controller. Stories are app.mastodon.stories, chats app.mastodon.direct. Collections and popular accounts
are answered as empty lists, and Pixelfed's push relay as a 404 (push is Mastodon's Web Push)."""
from flask import current_app, g, jsonify, request

from app.extensions import db
from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_VIDEO, SRC_API
from app.chat.util import MAX_MESSAGE_PICTURES
from app.image_cap import advertised_image_cap
from app.local_only import found_here
from app.mastodon import bp, ids
from app.mastodon.entities import account
from app.mastodon.instance import IMAGE_TYPES, MAX_CHARACTERS, VIDEO_TYPES
from app.mastodon.pixelfed_config import MAX_ALT_TEXT, MAX_BIO, pixelfed_configuration
from app.mastodon.statuses import Page
from app.mastodon.timelines import readable
from app.models import File, Post, User, UserFollower
from app.shared import signup_code
from app.oauth_server.protect import require_oauth
from app.reads import trends, users as reads_users
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions
from app.storefront import current_storefront, domain_base_url
from app.shared import post as shared_post, reply as shared_reply, user as shared_user
from app.client_identity import PIXELFED_VERSION
from app.utils import Authorised, max_album_images

TRENDING = {'daily': 'TopDay', 'monthly': 'TopMonth', 'yearly': 'TopYear'}
TRENDING_COUNT = 20
_SHOWN = (POST_TYPE_IMAGE, POST_TYPE_GALLERY, POST_TYPE_VIDEO)


def _viewer_id() -> int | None:
    """The signed-in person's id, or None."""
    return g.oauth_user.id if g.oauth_user else None


@bp.route('/api/v2/config')
@require_oauth('read', optional=True)
def pixelfed_config():
    """Pixelfed's server configuration (app.mastodon.pixelfed_config)."""
    return jsonify(pixelfed_configuration())


@bp.route('/api/v2.1/config')
def pixelfed_app_config():
    """What Pixelfed's app (2.0.1) reads before anyone signs in, and refuses a server by: its version must be 0.14.4 or
    later. Pixelfed's own shape (app/Services/AppService.php getConfig), with PieFed's limits."""
    site = g.site
    media_types = list(IMAGE_TYPES + VIDEO_TYPES)
    upload_limit = current_app.config['MAX_CONTENT_LENGTH']
    return jsonify({
        'version': PIXELFED_VERSION, 'oauth': True,
        'signup': {'curated': site.registration_mode == 'RequireApplication',
                   'mobile_registration': signup_code.offered()},
        'features': {'stories': True, 'video': True, 'timelines': {'local': True, 'network': True},
                     'content_credentials': {'enabled': False, 'signing': False, 'ai_labels': False}},
        'limits': {
            'account': {'max_avatar_size': advertised_image_cap() // 1024, 'max_bio_length': MAX_BIO, 'max_name_length': 50,
                        'min_password_length': 8},
            'collections': {'max_collection_length': 0},
            'direct_messages': {'max_characters': MAX_CHARACTERS, 'max_media_attachments': MAX_MESSAGE_PICTURES,
                                'group_chats': {'enabled': False, 'max_participants': 0}},
            'media': {'image_size_limit': advertised_image_cap(), 'max_album_limit': max_album_images(),
                      'max_alt_text_length': MAX_ALT_TEXT, 'supported_mime_types': media_types,
                      'video_size_limit': upload_limit},
            'statuses': {'max_characters': MAX_CHARACTERS}}})


@bp.route('/api/v1.1/compose/settings')
@require_oauth('read')
def compose_settings():
    """What its camera screen limits a post to."""
    return jsonify({'default_license': 1, 'media_descriptions': False, 'max_altext_length': MAX_ALT_TEXT,
                    'max_media_attachments': max_album_images(), 'max_caption_length': MAX_CHARACTERS,
                    'default_scope': 'public', 'default_visibility': 'public'})


def _trending(sort: str):
    """The TRENDING_COUNT photos and videos first in the post list sorted by `sort` that the viewer may read. Twice as
    many are fetched, to make up for the unreadable."""
    viewer_id = _viewer_id()
    posts = post_listing(g.oauth_user, Restrictions(viewer_id), Listing(sort=sort, ignore_sticky=True),
                         KEYSET_PAGES).posts.filter(Post.type.in_(_SHOWN)).limit(TRENDING_COUNT * 2)
    rows = [post for post in posts if readable(post, viewer_id)][:TRENDING_COUNT]
    return jsonify(Page(g.oauth_user, rows).statuses(rows))


@bp.route('/api/v1.1/discover/posts/trending')
@require_oauth('read', optional=True)
def trending_posts():
    """The photos and videos most voted for in the day, month or year (`range`), as the viewer may see them."""
    return _trending(TRENDING.get(request.args.get('range', 'daily'), 'TopDay'))


@bp.route('/api/v1.1/discover/posts/network/trending')
@require_oauth('read', optional=True)
def network_trending_posts():
    """The day's, as trending_posts."""
    return _trending('TopDay')


@bp.route('/api/v1.1/discover/accounts/popular')
@bp.route('/api/v1.2/discover/accounts/popular')  # the app's release (2.0.1) reads this one
@bp.route('/api/v1.1/collections/self')
@require_oauth('read', optional=True)
def nothing_listed():
    """No accounts are ranked by followers here, and PieFed has no collections: an empty list."""
    return jsonify([])


TRENDING_TAGS = 20  # Pixelfed's trending.hashtags.limit


@bp.route('/api/v1.1/discover/posts/hashtags')
@require_oauth('read', optional=True)
def trending_hashtags():
    """DiscoverController::trendingHashtags: the week's hashtags the most authors used, among what the reader may read
    (app.reads.trends, Mastodon's /api/v1/trends/tags), each with its uses that week."""
    found = trends.tags(g.oauth_user, 0, TRENDING_TAGS)
    base = domain_base_url(current_storefront())
    return jsonify([{'id': tag.id, 'total': sum(int(day['uses']) for day in history),
                     'name': '#' + (tag.display_as or tag.name), 'hashtag': tag.display_as or tag.name,
                     'url': f'{base}/tag/{tag.name}'} for tag, history in found])


@bp.route('/api/v1.1/accounts/username/<username>')
@require_oauth('read', optional=True)
def account_by_username(username):
    """The local account `username` names (with or without @ and this host), or Pixelfed's [] for none."""
    name = username.lstrip('@').split('@')[0]
    try:
        person = reads_users.person_named(name, None, None)
        reads_users.refuse_hidden_person(person, g.oauth_user is not None)
    except Exception:  # nobody by that name here, or one hidden here: one answer
        return jsonify([])
    return jsonify(account(person, _viewer_id()))


@bp.route('/api/v1.1/accounts/mutuals/<int:account_id>')
@require_oauth('read')
def mutual_followers(account_id):
    """The accounts the viewer follows that also follow `account_id`."""
    if account_id >= 2 ** 31:
        return jsonify([])
    followed = db.session.query(UserFollower.remote_user_id).filter(
        UserFollower.local_user_id == g.oauth_user.id, UserFollower.is_inward.is_(False),
        UserFollower.is_accepted.is_(True))
    theirs = db.session.query(UserFollower.local_user_id).filter(
        UserFollower.remote_user_id == account_id, UserFollower.is_inward.is_(False),
        UserFollower.is_accepted.is_(True))
    people = User.query.filter(User.id.in_(followed), User.id.in_(theirs), User.deleted.is_(False)).limit(40).all()
    return jsonify([account(person, g.oauth_user.id) for person in people])


# Pixelfed's report types (pixelfed-rn src/lib/reportTypes.ts), as the report's reasons say them
REPORT_TYPES = {'spam': 'Spam', 'sensitive': 'Sensitive content', 'abusive': 'Abusive or harmful',
                'underage': 'Underage account', 'violence': 'Violence', 'copyright': 'Copyright infringement',
                'impersonation': 'Impersonation', 'scam': 'Scam or fraud', 'terrorism': 'Terrorism'}


@bp.route('/api/v1.1/report', methods=['POST'])
@require_oauth('write')
def report():
    """A report of a post (object_type post: its status id, as this API gave it) through PieFed's report of a post or
    comment, or of a profile (object_type user: an account id) through its report of a person."""
    fields = request.get_json(silent=True)
    fields = fields if isinstance(fields, dict) else {}
    kind, raw = fields.get('object_type'), str(fields.get('object_id') or '')
    if kind not in ('post', 'user'):
        return jsonify({'error': 'Report a post or a profile', 'error_code': 'ERROR_INVALID_OBJECT_TYPE'}), 400
    kind_of_report = str(fields.get('report_type') or 'other')
    reason = REPORT_TYPES.get(kind_of_report, kind_of_report)[:255]
    if kind == 'post':
        row = ids.find_status(raw)
        if row is None or not readable(row, g.oauth_user.id):
            return jsonify({'error': 'Record not found'}), 404
        target_id = row.user_id
    else:
        person = found_here(User, int(raw)) if raw.isdigit() and int(raw) < 2 ** 31 else None
        if person is None or person.deleted:
            return jsonify({'error': 'Record not found'}), 404
        target_id = person.id
    if target_id == g.oauth_user.id:
        return jsonify({'error': 'Cannot self report', 'error_code': 'ERROR_NO_SELF_REPORTS'}), 400
    try:
        if kind == 'user':
            shared_user.report_user(person, reason, '', SRC_API, Authorised(g.oauth_user))
        else:
            report_on = shared_post.report_post if isinstance(row, Post) else shared_reply.report_reply
            report_on(row, {'reason': reason, 'description': '', 'report_remote': True}, SRC_API,
                      Authorised(g.oauth_user))
    except Exception as error:  # a duplicate or another refusal of the shared report
        db.session.rollback()
        return jsonify({'error': str(error)}), 400
    return jsonify({'msg': 'Successfully sent report', 'code': 200})


@bp.route('/api/v1.1/nag/state')
@require_oauth('read')
def push_nag_state():
    """Whether the app should ask to turn on Pixelfed's push relay (an Expo gateway): never, as push here is Mastodon's
    Web Push."""
    return jsonify({'active': False})


@bp.route('/api/v1.1/push/state')
@bp.route('/api/v1.1/push/compare', methods=['POST'])
@bp.route('/api/v1.1/push/update', methods=['POST'])
@bp.route('/api/v1.1/push/disable', methods=['POST'])
@require_oauth('push')
def push_not_supported():
    """Pixelfed's own answer when its push relay is off."""
    return jsonify({'error': 'Push notifications are not supported on this server.'}), 404


@bp.route('/api/v1.1/accounts/avatar', methods=['DELETE'])
@require_oauth('write')
def delete_avatar():
    """The avatar removed, as the web's Remove avatar does; Pixelfed answers with the account."""
    user = g.oauth_user
    if user.avatar_id:
        picture = db.session.get(File, user.avatar_id)
        user.avatar_id = None
        picture.delete_from_disk()
        db.session.delete(picture)
        db.session.commit()
    return jsonify(account(user, user.id))
