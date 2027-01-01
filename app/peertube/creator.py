"""What PeerTube's app shows a person about their own account and videos, and about the instance: the avatar (the
profile page's upload and removal), the comments on their own videos, a video's statistics (all empty: PieFed keeps a
view count and nothing more), the file token the app asks before casting an Internal video (none needed here), a
download, and the instance's counts."""
from datetime import timedelta
from urllib.parse import urlsplit

from flask import g, jsonify, redirect, request
from sqlalchemy import desc, func, select
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from app.extensions import cache, db
from app.activitypub.util import active_day, active_month, active_week, users_total
from app.constants import POST_TYPE_VIDEO
from app.local_only import without_hidden_here
from app.models import Community, Post, PostReply
from app.peertube import bp, entities
from app.peertube.auth import signed_in
from app.peertube.entities import find_video, not_found, problem
from app.shared import watched_words
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions
from app.storefront import current_storefront, hosted_instance_ids, is_local_host, storefront_cache_key
from app.user.profile_images import remove_avatar_of, replace_avatar
from app.utils import has_unsafe_url_scheme, utcnow

TOKEN_LIFETIME = timedelta(hours=1)
METRICS = ('viewers', 'aggregateWatchTime')   # PeerTube's timeseries


@bp.route('/api/v1/users/me/avatar/pick', methods=['POST'])
@signed_in('write')
def pick_avatar():
    """Replace the person's avatar, as the profile page does."""
    upload = request.files.get('avatarfile')
    if upload is None or not upload.filename:
        return problem(400, 'invalid_request', 'avatarfile is required')
    try:
        replace_avatar(g.oauth_user, upload)
    except BadRequest:
        return problem(400, 'invalid_request', 'The image could not be read')
    except RequestEntityTooLarge:
        return problem(413, 'max_file_size_reached', 'The image is too large')
    return jsonify({'avatars': entities.account(g.oauth_user)['avatars']})


@bp.route('/api/v1/users/me/avatar', methods=['DELETE'])
@signed_in('write')
def delete_avatar():
    """Remove the person's avatar."""
    remove_avatar_of(g.oauth_user)
    return '', 204


def owner_comment(reply: PostReply) -> dict:
    """A comment as PeerTube's creator and moderator screens show it. The caller fills in `automaticTags`."""
    post = reply.post
    return {'id': reply.id, 'url': reply.public_url(), 'text': reply.body_html or '', 'heldForReview': False,
            'threadId': reply.root_id or reply.id, 'inReplyToCommentId': reply.parent_id,
            'createdAt': entities.timestamp(reply.posted_at),
            'updatedAt': entities.timestamp(reply.edited_at or reply.posted_at), 'account': entities.account(reply.author),
            'video': {'id': post.id, 'uuid': entities.video_uuid(post), 'shortUUID': entities.video_uuid(post),
                      'name': post.title}, 'automaticTags': []}


@bp.route('/api/v1/users/me/videos/comments')
@signed_in()
def my_video_comments():
    """The comments on the person's own video posts, newest first (PeerTube's creator screen); `videoId` narrows them
    to one, `search` to those whose text has it. None waits for approval here, so `isHeldForReview=true` lists none."""
    query = PostReply.query.join(Post, Post.id == PostReply.post_id).filter(
        Post.user_id == g.oauth_user.id, Post.type == POST_TYPE_VIDEO, Post.deleted == False,
        PostReply.deleted == False)
    query = without_hidden_here(query, PostReply, True)
    if (wanted := request.args.get('videoId', '')) != '':
        post_id = entities.post_id_of(wanted)
        query = query.filter(PostReply.post_id == (post_id or 0))
    if text := request.args.get('search', '').strip()[:256]:
        query = query.filter(PostReply.body.ilike('%' + text.replace('\\', '\\\\').replace('%', '\\%')
                                                  .replace('_', '\\_') + '%'))
    if request.args.get('isHeldForReview', '').lower() == 'true':
        query = query.filter(PostReply.id == None)  # noqa: E711 (nothing is held for review here)
    order = PostReply.posted_at if request.args.get('sort') == 'createdAt' else desc(PostReply.posted_at)
    tags = watched_words.tagger()
    return entities.paged(query.order_by(order, desc(PostReply.id)),
                          lambda reply: {**owner_comment(reply), 'automaticTags': tags(reply.body, reply.body_html)})


def _stats_of(video_id: str):
    """A video's statistics are its owner's alone, as PeerTube's: anyone else is answered as for no such video."""
    post = find_video(video_id)
    if post is None:
        return None, not_found()
    if post.user_id != g.oauth_user.id:
        return None, problem(403, 'forbidden', 'Only the owner of a video can see its statistics')
    return post, None


@bp.route('/api/v1/videos/<video_id>/stats/overall')
@signed_in()
def video_stats_overall(video_id):
    """No watch time or viewers are recorded, so every figure is 0."""
    _post, refusal = _stats_of(video_id)
    return refusal or jsonify({'averageWatchTime': 0, 'totalWatchTime': 0, 'totalViewers': 0, 'viewersPeak': 0,
                               'viewersPeakDate': None, 'countries': [], 'subdivisions': []})


@bp.route('/api/v1/videos/<video_id>/stats/retention')
@signed_in()
def video_stats_retention(video_id):
    """Always empty: not recorded."""
    _post, refusal = _stats_of(video_id)
    return refusal or jsonify({'data': []})


@bp.route('/api/v1/videos/<video_id>/stats/user-agent')
@signed_in()
def video_stats_user_agent(video_id):
    """Always empty: not recorded."""
    _post, refusal = _stats_of(video_id)
    return refusal or jsonify({'clients': [], 'devices': [], 'operatingSystems': []})


@bp.route('/api/v1/videos/<video_id>/stats/timeseries/<metric>')
@signed_in()
def video_stats_timeseries(video_id, metric):
    """Always empty for the metrics PeerTube names; 400 for any other."""
    _post, refusal = _stats_of(video_id)
    if refusal is not None:
        return refusal
    if metric not in METRICS:
        return problem(400, 'invalid_request', 'metric is viewers or aggregateWatchTime')
    return jsonify({'groupInterval': '1 day', 'data': []})


@bp.route('/api/v1/videos/<video_id>/token', methods=['POST'])
@signed_in()
def video_token(video_id):
    """Files here are fetched with no token, so the token is empty; it is asked of a video the person may play."""
    if find_video(video_id) is None:
        return not_found()
    return jsonify({'files': {'token': '', 'expires': entities.timestamp(utcnow() + TOKEN_LIFETIME)}})


def stored_here(url) -> bool:
    """Whether `url` is an http(s) URL on one of this site's own hosts: the only place a download may send anyone."""
    if not isinstance(url, str) or has_unsafe_url_scheme(url):
        return False
    parts = urlsplit(url)
    return parts.scheme in ('http', 'https') and is_local_host(parts.hostname)


@bp.route('/download/videos/generate/<video_id>')
@signed_in(optional=True)
def download_video(video_id):
    """PeerTube makes downloads of its own files alone; PieFed's are whole already, so this goes to the largest stored
    here. A remote file's video is 404, as is any file not on this site (a peer's, a `javascript:` URL): this is never a
    redirect off the site."""
    post = find_video(video_id)
    found = entities.files(post) if post is not None else []
    target = found[0]['fileDownloadUrl'] if found else None
    if not stored_here(target):
        return not_found()
    return redirect(target, 302)


def _video_posts(local: bool):
    """The videos a signed-out reader is listed here; `local`, those of accounts on this site."""
    posts = post_listing(None, Restrictions(None), Listing(sort='', ignore_sticky=True), KEYSET_PAGES).posts.filter(
        entities.playable_clause())
    return posts.filter(Post.instance_id.in_(hosted_instance_ids())) if local else posts


def _video_comments(local: bool) -> int:
    """Comments on the videos a signed-out reader is listed; `local`, those written here."""
    listed = _video_posts(False).order_by(None).with_entities(Post.id).subquery()
    query = PostReply.query.filter(PostReply.post_id.in_(select(listed.c.id)), PostReply.deleted == False)
    return query.filter(PostReply.instance_id.in_(hosted_instance_ids())).count() if local else query.count()


@bp.route('/api/v1/server/stats')
@signed_in(optional=True)
@cache.cached(timeout=3600, key_prefix=storefront_cache_key)
def server_stats():
    """The domain's own accounts as nodeinfo counts them, its videos and their comments as a signed-out reader is
    listed them, their views here (app.shared.views), and channels as the communities made here. Downloads, file
    sizes, playlists and PeerTube's instance follows are not counted here: 0."""
    instance_id = current_storefront().instance_id
    channels = Community.query.filter(Community.instance_id.in_(hosted_instance_ids()), Community.banned == False) \
        .count()
    return jsonify({
        'totalUsers': users_total(federated=True, instance_id=instance_id),
        'totalDailyActiveUsers': active_day(federated=True, instance_id=instance_id),
        'totalWeeklyActiveUsers': active_week(federated=True, instance_id=instance_id),
        'totalMonthlyActiveUsers': active_month(federated=True, instance_id=instance_id),
        'totalModerators': None, 'totalAdmins': None,
        'totalLocalVideos': _video_posts(True).order_by(None).count(),
        'totalLocalVideoViews': _video_posts(True).order_by(None).with_entities(
            func.coalesce(func.sum(Post.view_count), 0)).scalar(),
        'totalLocalVideoDownloads': 0, 'totalLocalVideoComments': _video_comments(True),
        'totalLocalVideoFilesSize': 0, 'totalVideos': _video_posts(False).order_by(None).count(),
        'totalVideoComments': _video_comments(False), 'totalLocalVideoChannels': channels,
        'totalLocalDailyActiveVideoChannels': 0, 'totalLocalWeeklyActiveVideoChannels': 0,
        'totalLocalMonthlyActiveVideoChannels': 0, 'totalLocalPlaylists': 0, 'totalInstanceFollowers': 0,
        'totalInstanceFollowing': 0, 'videosRedundancy': [], 'totalActivityPubMessagesProcessed': 0,
        'totalActivityPubMessagesSuccesses': 0, 'totalActivityPubMessagesErrors': 0,
        'activityPubMessagesProcessedPerSecond': 0, 'totalActivityPubMessagesWaiting': 0})
