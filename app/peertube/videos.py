"""PeerTube's videos with their comments, captions and chapters, the video and channel searches and the instance config;
playlists and the servers followed are always empty. The lists of posts are the read layer's (app.reads) for this
request's reader, narrowed to the videos; a video or a thread asked by id is found only if that same reader may read it.
"""
from flask import g, jsonify, request
from sqlalchemy import desc, false, func, or_

from app.media_captions import MAX_VTT_BYTES, chapters_of
from app.models import Community, MediaCaption, Post, Tag
from app.peertube import bp
from app.peertube import entities
from app.peertube.auth import signed_in
from app.peertube.entities import BadRequest, error, find_video, not_found, paged
from app.peertube.signup import signup_config
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.replies import WHOLE_THREAD, reply_tree, thread_replies
from app.reads.viewer import Restrictions
from app.branding import own_value
from app.federation_urls import domain_site_name
from app.local_only import hidden_here, switched_off
from app.mastodon.entities import timestamp
from app.storefront import current_storefront, local_feed_instance_ids, storefront_url
from app.visibility import can_view

SORTS = {
    '-trending': (desc(Post.ranking), desc(Post.posted_at)),
    '-hot': (desc(Post.ranking), desc(Post.posted_at)),
    '-likes': (desc(Post.score), desc(Post.posted_at)),
    '-publishedAt': (desc(Post.posted_at),),
    '-createdAt': (desc(Post.posted_at),),
    'publishedAt': (Post.posted_at,),
    '-views': (desc(Post.view_count), desc(Post.posted_at)),
}


@bp.errorhandler(BadRequest)
def _bad_request(_error):
    """A malformed argument anywhere on the blueprint is a 400."""
    return error(400, 'Bad request')


def videos(listing: Listing, sort: str | None = None):
    """The videos `listing` names, as the request's sort orders them and its window pages them. `isLive=true` lists
    none, as PieFed has no live streams."""
    posts = post_listing(entities.viewer(), Restrictions(entities.viewer_id()), listing, KEYSET_PAGES).posts.filter(
        entities.playable_clause())
    if request.args.get('isLocal', '').lower() == 'true':
        posts = posts.filter(Post.instance_id.in_(local_feed_instance_ids()))
    order = SORTS.get(sort or request.args.get('sort', '-publishedAt'), SORTS['-publishedAt'])
    if request.args.get('isLive', '').lower() == 'true':
        posts = posts.filter(false())
    return paged(posts.order_by(*order, desc(Post.id)), entities.video)


IMAGE_EXTENSIONS = ['.png', '.jpg', '.jpeg', '.gif', '.webp']
IMAGE_MAX_BYTES = 4 * 1024 * 1024
UNLIMITED = -1   # PeerTube's quota for no limit


@bp.route('/api/v1/config')
def config():
    """The instance as PeerTube's apps read it. Every field the official app requires is here, each feature PieFed has
    not got (live, imports, plugins) answered as switched off."""
    domain = current_storefront()
    image = {'size': {'max': IMAGE_MAX_BYTES}, 'extensions': IMAGE_EXTENSIONS}
    return jsonify({
        'instance': {'name': domain_site_name(domain, g.site) or domain.domain, 'shortDescription': '', 'isNSFW': False,
                     'defaultNSFWPolicy': 'do_not_list', 'defaultClientRoute': '/videos/trending',
                     'customizations': {'javascript': '', 'css': ''}},
        'serverVersion': entities.API_LEVEL, 'serverCommit': None,
        'client': {'videos': {'miniature': {'preferAuthorDisplayName': False},
                              'resumableUpload': {'maxChunkSize': 10 * 1024 * 1024}},
                   'menu': {'login': {'redirectOnSingleExternalAuth': False}}},
        'signup': signup_config(),
        'search': {'remoteUri': {'users': False, 'anonymous': False},
                   'searchIndex': {'enabled': False, 'url': '', 'disableLocalSearch': False,
                                   'isDefaultSearch': False}},
        'avatar': {'file': image}, 'banner': {'file': image},
        'video': {'image': image, 'file': {'extensions': list(entities.FILE_SUFFIXES)}},
        'videoCaption': {'file': {'size': {'max': MAX_VTT_BYTES}, 'extensions': ['.vtt']}},
        'user': {'videoQuota': UNLIMITED, 'videoQuotaDaily': UNLIMITED},
        'import': {'videos': {'http': {'enabled': False}, 'torrent': {'enabled': False}},
                   'videoChannelSynchronization': {'enabled': False}, 'users': {'enabled': False}},
        'live': {'enabled': False, 'allowReplay': False, 'latencySetting': {'enabled': False}, 'maxDuration': 0,
                 'maxInstanceLives': 0, 'maxUserLives': 0,
                 'transcoding': {'enabled': False, 'remoteRunners': {'enabled': False}, 'enabledResolutions': [],
                                 'profile': 'default', 'availableProfiles': ['default']},
                 'rtmp': {'port': 1935}},
        'defaults': {'publish': {'downloadEnabled': True, 'commentsPolicy': 1, 'privacy': 1},
                     'p2p': {'webapp': {'enabled': False}, 'embed': {'enabled': False}},
                     'player': {'autoPlay': True}},
        'storyboards': {'enabled': False},
        'views': {'videos': {'watchingInterval': {'users': 5000, 'anonymous': 5000}}},
        'plugin': {'registered': [], 'registeredExternalAuths': [], 'registeredIdAndPassAuths': []},
        'theme': {'registered': [], 'default': 'default', 'builtIn': [{'name': 'default'}]},
    })


@bp.route('/api/v1/config/about')
def config_about():
    """The instance's page, which PeerTube's app reads to open a platform (it calls one unreachable without it): every
    field its PlatformAPI requires, PieFed's description and legal information in theirs, the rest empty."""
    domain = current_storefront()
    empty = ('codeOfConduct', 'hardwareInformation', 'creationReason', 'moderationInformation', 'administrator',
             'maintenanceLifetime', 'businessModel')
    return jsonify({'instance': {
        'name': domain_site_name(domain, g.site) or domain.domain, 'shortDescription': own_value(domain, 'description'),
        'description': own_value(domain, 'about'), 'terms': own_value(domain, 'legal_information'),
        **{name: '' for name in empty}, 'languages': [], 'categories': [], 'banners': [], 'avatars': []}})


@bp.route('/api/v1/videos')
@signed_in(optional=True)
def list_videos():
    """Every video this reader is listed here."""
    return videos(Listing(sort='', ignore_sticky=True))


@bp.route('/api/v1/videos/<video_id>')
@signed_in(optional=True)
def get_video(video_id):
    """One video whole, its files included."""
    post = find_video(video_id)
    return jsonify(entities.video(post, whole=True)) if post is not None else not_found()


@bp.route('/api/v1/videos/<video_id>/description')
@signed_in(optional=True)
def video_description(video_id):
    """A video's whole description, which lists cut short."""
    post = find_video(video_id)
    return jsonify({'description': post.body or ''}) if post is not None else not_found()


@bp.route('/api/v1/videos/<video_id>/captions')
@signed_in(optional=True)
def video_captions(video_id):
    """The video's caption tracks, each a cleaned WebVTT file at the web's own address."""
    post = find_video(video_id)
    if post is None:
        return not_found()
    captions = MediaCaption.query.filter_by(post_id=post.id).order_by(MediaCaption.label, MediaCaption.id).all()
    data = [{'language': {'id': caption.language, 'label': caption.label}, 'automaticallyGenerated': caption.source == 'generated',
             'captionPath': f'/post/{post.id}/captions/{caption.id}.vtt',
             'fileUrl': f"{storefront_url()}/post/{post.id}/captions/{caption.id}.vtt",
             'updatedAt': timestamp(caption.created_at)} for caption in captions]
    return jsonify({'total': len(data), 'data': data})


@bp.route('/api/v1/videos/<video_id>/chapters')
@signed_in(optional=True)
def video_chapters(video_id):
    """A video's chapters."""
    post = find_video(video_id)
    if post is None:
        return not_found()
    return jsonify({'chapters': [{'timecode': chapter['start_s'], 'title': chapter['title']} for chapter in chapters_of(post)]})


@bp.route('/api/v1/videos/<video_id>/storyboards')
@signed_in(optional=True)
def video_storyboards(video_id):
    """Always empty: no storyboard is made."""
    return jsonify({'storyboards': []}) if find_video(video_id) is not None else not_found()


def _thread(post: Post) -> list[dict]:
    """The post's readable replies as a tree: deleted ones, and any whose parent is not shown, left out."""
    reader = entities.viewer_id()
    rows = [reply for reply in thread_replies(post, entities.viewer(), Restrictions(reader), 'old', WHOLE_THREAD)
            if not reply.deleted and can_view(reply, reader) and not hidden_here(reply, reader is not None)
            and not switched_off(reply, reader)]
    return reply_tree(rows)


def _descendants(entry: dict):
    """Every reply below a tree entry."""
    for child in entry['replies']:
        yield child['comment']
        yield from _descendants(child)


def comment_entity(entry: dict, post: Post, thread_id: int) -> dict:
    """A reply_tree entry as PeerTube's comment, its replies counted and not carried."""
    reply = entry['comment']
    below = list(_descendants(entry))
    return {'id': reply.id, 'threadId': thread_id, 'inReplyToCommentId': reply.parent_id, 'videoId': post.id,
            'url': reply.public_url(), 'text': reply.body_html or '', 'createdAt': timestamp(reply.posted_at),
            'updatedAt': timestamp(reply.edited_at or reply.posted_at), 'deletedAt': None, 'isDeleted': False,
            'totalReplies': len(below),
            'totalRepliesFromVideoAuthor': sum(1 for row in below if row.user_id == post.user_id),
            'account': entities.account(reply.author)}


def _branch(entry: dict, post: Post, thread_id: int) -> dict:
    """A tree entry with every reply below it, as PeerTube's thread."""
    return {'comment': comment_entity(entry, post, thread_id),
            'children': [_branch(child, post, thread_id) for child in entry['replies']]}


def _sorted_threads(threads: list[dict], sort: str) -> list[dict]:
    """PeerTube's orders: newest first (its default, so a new comment shows at the top), oldest first, or the most
    answered first. Each thread's replies stay oldest first, as a conversation reads."""
    if sort == 'createdAt':
        return threads
    if sort == '-totalReplies':
        return sorted(threads, key=lambda entry: -len(list(_descendants(entry))))
    return threads[::-1]


@bp.route('/api/v1/videos/<video_id>/comment-threads')
@bp.route('/api/v1/videos/<video_id>/comment-threads/')   # PeerTube's app asks with the slash
@signed_in(optional=True)
def comment_threads(video_id):
    """The top-level comments of a video."""
    post = find_video(video_id)
    if post is None:
        return not_found()
    start, count = entities.window()
    threads = _sorted_threads(_thread(post), request.args.get('sort', '-createdAt'))
    return jsonify({'total': len(threads), 'totalNotDeletedComments': len(threads),
                    'data': [comment_entity(entry, post, entry['comment'].id)
                             for entry in threads[start:start + count]]})


@bp.route('/api/v1/videos/<video_id>/comment-threads/<int:thread_id>')
@signed_in(optional=True)
def comment_thread(video_id, thread_id):
    """One top-level comment and all its replies."""
    post = find_video(video_id)
    if post is None:
        return not_found()
    entry = next((entry for entry in _thread(post) if entry['comment'].id == thread_id), None)
    return jsonify(_branch(entry, post, thread_id)) if entry is not None else not_found()


def _found(entries: list[dict], comment_id: int):
    """The entry for `comment_id` anywhere in the tree `entries`, or None."""
    for entry in entries:
        if entry['comment'].id == comment_id:
            return entry
        if (below := _found(entry['replies'], comment_id)) is not None:
            return below
    return None


@bp.route('/api/v1/videos/<video_id>/comments/<int:comment_id>/replies')
@signed_in(optional=True)
def comment_replies(video_id, comment_id):
    """A comment's direct replies (PeerTube 8.3), each a tree of its own as the thread read gives it, so a reply the
    thread hides is hidden here too. Oldest first, as a conversation reads; `-createdAt` newest first."""
    post = find_video(video_id)
    entry = _found(_thread(post), comment_id) if post is not None else None
    if entry is None:
        return not_found()
    start, count = entities.window()
    children = entry['replies'][::-1] if request.args.get('sort') == '-createdAt' else entry['replies']
    thread_id = entry['comment'].root_id or entry['comment'].id
    return jsonify({'total': len(children),
                    'data': [_branch(child, post, thread_id) for child in children[start:start + count]]})


def _tags() -> list[str]:
    """The tags asked for, repeated, bracketed or joined by commas; at most five."""
    named = request.args.getlist('tagsOneOf') + request.args.getlist('tagsOneOf[]')
    return [tag.strip().lower().lstrip('#') for value in named for tag in value.split(',') if tag.strip()][:5]


@bp.route('/api/v1/search/videos')
@signed_in(optional=True)
def search_videos():
    """The videos whose post matches the search, and which carry one of the tags when any are asked."""
    query = request.args.get('search', '').strip()[:256]
    listing = Listing(sort='', ignore_sticky=True, query=query)
    posts = post_listing(entities.viewer(), Restrictions(entities.viewer_id()), listing, KEYSET_PAGES).posts.filter(
        entities.playable_clause())
    if tags := _tags():
        posts = posts.filter(Post.tags.any(Tag.name.in_(tags) & (Tag.banned == False)))
    order = SORTS.get(request.args.get('sort', '-publishedAt'), SORTS['-publishedAt'])
    if request.args.get('isLive', '').lower() == 'true':
        posts = posts.filter(false())
    return paged(posts.order_by(*order, desc(Post.id)), entities.video)


def listable_communities(query):
    """The communities this request's reader may open here (a private one is no channel)."""
    return [community for community in query if not community.banned and not community.private
            and not hidden_here(community, entities.viewer() is not None) and not switched_off(community)]


@bp.route('/api/v1/search/video-channels')
@signed_in(optional=True)
def search_channels():
    """The channels whose name or title contains the text, most followed first; none for no text."""
    start, count = entities.window()
    text = request.args.get('search', '').strip()[:256].lower()
    if not text:
        return jsonify({'total': 0, 'data': []})
    pattern = '%' + text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    found = listable_communities(Community.query.filter(
        Community.banned == False, or_(Community.name.ilike(pattern), func.lower(Community.title).like(pattern)))
        .order_by(desc(Community.total_subscriptions_count), Community.id).limit(1000))
    return jsonify({'total': len(found), 'data': [entities.channel(c) for c in found[start:start + count]]})


@bp.route('/api/v1/search/video-playlists')
@signed_in(optional=True)
def search_playlists():
    """Always empty: no playlist is kept."""
    return entities.empty()


@bp.route('/api/v1/server/following')
@signed_in(optional=True)
def server_following():
    """The servers this one follows, which PeerTube's app lists: none, as PieFed follows no servers."""
    return entities.empty()


@bp.route('/api/v1/video-playlists')
@signed_in(optional=True)
def list_playlists():
    """Always empty: no playlist is kept."""
    return entities.empty()


@bp.route('/api/v1/video-playlists/<int:playlist_id>')
@signed_in(optional=True)
def get_playlist(playlist_id):
    """Always 404: no playlist is kept."""
    return not_found()
