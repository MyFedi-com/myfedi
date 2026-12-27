"""The small reads Mastodon apps make at startup and from their menus: lists (a community the person joined), custom
emojis, preferences, followed tags, read markers, suggestions, the announcement, the instance's rules and the
notifications policy. An app shows a 404 as an error or an empty screen, so what PieFed lacks is answered empty."""
from urllib.parse import urlencode

from flask import g, jsonify, request

from app.extensions import db
from app.local_only import hidden_here
from app.mastodon import bp
from app.mastodon.entities import absolute
from app.models import Community, CommunityMember, Emoji, FeaturedTag, FollowedTag, Tag
from app.oauth_server.protect import require_oauth
from app.shared import featured
from app.storefront import PRIMARY_INSTANCE_ID, current_storefront, domain_base_url
from app.utils import get_setting

_PG_INT_MAX = 2 ** 31 - 1


def _list(community: Community) -> dict:
    """Mastodon's List of a community the person joined."""
    return {'id': str(community.id), 'title': community.title or community.name, 'replies_policy': 'list',
            'exclusive': False}


def _joined():
    """The communities the person joined and is not banned from."""
    return db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id).filter(
        CommunityMember.user_id == g.oauth_user.id, CommunityMember.is_banned == False)


@bp.route('/api/v1/lists')
@require_oauth('read:lists')
def lists():
    """The communities the person joined, as lists."""
    joined = _joined().order_by(Community.title, Community.name)
    return jsonify([_list(community) for community in joined if not hidden_here(community, True)])


@bp.route('/api/v1/lists/<int:list_id>')
@require_oauth('read:lists')
def one_list(list_id):
    """One of them."""
    community = _joined().filter(Community.id == list_id).first() if list_id <= _PG_INT_MAX else None
    if community is None or hidden_here(community, True):
        return jsonify({'error': 'Record not found'}), 404
    return jsonify(_list(community))


@bp.route('/api/v1/custom_emojis')
@require_oauth(user_required=False, optional=True)
def custom_emojis():
    """This instance's own emojis (another instance's come with the statuses that use them)."""
    emojis = Emoji.query.filter(Emoji.instance_id == PRIMARY_INSTANCE_ID).order_by(Emoji.token)
    answer = []
    for emoji in emojis:
        shortcode = (emoji.token or '').strip(':')
        if shortcode and emoji.url:
            url = absolute(emoji.url)
            answer.append({'shortcode': shortcode, 'url': url, 'static_url': url, 'visible_in_picker': True,
                           'category': emoji.category or None})
    return jsonify(answer)


@bp.route('/api/v1/preferences')
@require_oauth('read:accounts')
def preferences():
    """Mastodon's defaults: PieFed keeps no such preferences."""
    return jsonify({'posting:default:visibility': 'public', 'posting:default:sensitive': False,
                    'posting:default:language': None, 'reading:expand:media': 'default',
                    'reading:expand:spoilers': False})


FOLLOWED_TAGS_LIMIT, FOLLOWED_TAGS_MOST = 100, 200


@bp.route('/api/v1/followed_tags')
@require_oauth('read:follows')
def followed_tags():
    """The hashtags the person follows, newest tag id first; `max_id` is a position in that order (a tag id), with
    Mastodon's Link to the next page."""
    raw = request.args.get('limit', '')
    limit = min(max(int(raw), 1), FOLLOWED_TAGS_MOST) if raw.isdigit() and len(raw) < 10 else FOLLOWED_TAGS_LIMIT
    tags = Tag.query.filter(Tag.id.in_(featured.followed_tag_ids(g.oauth_user.id)))
    max_id = request.args.get('max_id', '')
    if max_id.isdigit() and len(max_id) < 10:
        tags = tags.filter(Tag.id < int(max_id))
    found = tags.order_by(Tag.id.desc()).limit(limit).all()
    response = jsonify([tag_entity(tag) for tag in found])
    if len(found) == limit:
        response.headers['Link'] = f'<{request.base_url}?{urlencode({"max_id": found[-1].id, "limit": limit})}>; ' \
                                   'rel="next"'
    return response


@bp.route('/api/v1/markers')
@require_oauth('read:statuses')
def markers():
    """No read positions are kept: an empty object, which every app takes as no marker."""
    return jsonify({})


@bp.route('/api/v1/markers', methods=['POST'])
@require_oauth('write:statuses')
def save_markers():
    """An app saves where its reader got to (Mastodon Android does on leaving a timeline): kept nowhere, so the answer
    holds no markers, as reading them back would."""
    return jsonify({})


@bp.route('/api/v2/suggestions')
@require_oauth(user_required=False, optional=True)
def suggestions_v2():
    """Nobody is suggested: an empty list."""
    return jsonify([])


ANNOUNCEMENT_ID = '1'


@bp.route('/api/v1/announcements')
@require_oauth('read', optional=True)
def announcements():
    """The site's announcement, the banner its admin sets (as the alpha API's site document carries it), or none."""
    content = get_setting('announcement_html')
    if not content:
        return jsonify([])
    return jsonify([{'id': ANNOUNCEMENT_ID, 'content': content, 'starts_at': None, 'ends_at': None, 'all_day': False,
                     'published_at': '1970-01-01T00:00:00.000Z', 'updated_at': '1970-01-01T00:00:00.000Z',
                     'read': False, 'mentions': [], 'statuses': [], 'tags': [], 'emojis': [], 'reactions': []}])


@bp.route('/api/v1/announcements/<announcement_id>/dismiss', methods=['POST'])
@require_oauth('write:accounts')
def dismiss_announcement(announcement_id):
    """Dismissed in the app: the banner itself is the site's, as on the web."""
    return jsonify({})


_SUMMARY = {'pending_requests_count': 0, 'pending_notifications_count': 0}


@bp.route('/api/v2/notifications/policy')
@require_oauth('read:notifications')
def notification_policy():
    """The one policy there is (POLICY)."""
    return jsonify(POLICY)


POLICY = {'for_not_following': 'accept', 'for_not_followers': 'accept', 'for_new_accounts': 'accept',
          'for_private_mentions': 'accept', 'for_limited_accounts': 'accept', 'summary': _SUMMARY}


@bp.route('/api/v1/notifications/policy')
@require_oauth('read:notifications')
def notification_policy_v1():
    """The same policy in the shape of its v1 route."""
    return jsonify({'filter_not_following': False, 'filter_not_followers': False, 'filter_new_accounts': False,
                    'filter_private_mentions': False, 'summary': _SUMMARY})


@bp.route('/api/v1/tags/<name>')
@require_oauth('read', optional=True)
def hashtag(name):
    """One hashtag."""
    tag = find_tag(name)
    if tag is None:
        return jsonify({'error': 'Record not found'}), 404
    return jsonify(tag_entity(tag))


def find_tag(name: str) -> Tag | None:
    """The hashtag `name` names, unless banned."""
    return Tag.query.filter(Tag.name == name.lower(), Tag.banned == False).first()


def tag_entity(tag: Tag) -> dict:
    """Mastodon's Tag, with whether the person asking follows and features it (neither when nobody is signed in)."""
    base = domain_base_url(current_storefront())
    viewer = g.get('oauth_user')
    following = featuring = False
    if viewer is not None:
        following = db.session.get(FollowedTag, (viewer.id, tag.id)) is not None
        featuring = FeaturedTag.query.filter_by(user_id=viewer.id, tag_id=tag.id).first() is not None
    return {'id': str(tag.id), 'name': tag.display_as or tag.name, 'url': f'{base}/tag/{tag.name}', 'history': [],
            'following': following, 'featuring': featuring}


@bp.route('/api/v1/instance/rules')
@require_oauth('read', optional=True)
def instance_rules():
    """The site keeps no rules list of its own (the instance's rules are [] too): its terms are its pages."""
    return jsonify([])
