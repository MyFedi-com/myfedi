"""The PeerTube Video that a public video upload in a local video_channel community is pushed and fetched as. Every
field PeerTube v8.3.1 requires is always present; an optional field is sent only in a form PeerTube accepts, since one
bad field rejects the whole object.
"""

from app.constants import COMMUNITY_KIND_VIDEO_CHANNEL, POST_TYPE_VIDEO
from app.federation_urls import object_base
from app.media_paths import media_of, rendition_name, renditions_of
from app.utils import ap_datetime, guess_mime_type
from app.visibility import is_open

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
NAME_MIN, NAME_MAX = 3, 120
CONTENT_MIN, CONTENT_MAX = 3, 10000   # PeerTube v8.3.1's bounds: a longer content rejects the whole Video
TAG_MIN, TAG_MAX = 2, 30
COMMENTS_ENABLED, COMMENTS_DISABLED = 1, 2
# The keys peertube_video indexes: a record without one is a Page, not a KeyError on a fetch. The thumbnail size is
# here and not on the File because make_image_sizes rewrites File.width/height to a size the source_url is not.
REQUIRED_KEYS = ('uuid', 'duration_s', 'height', 'bytes', 'thumbnail_width', 'thumbnail_height')
POSITIVE_INT_KEYS = ('duration_s', 'height', 'bytes', 'thumbnail_width', 'thumbnail_height')
# PeerTube keeps a remote file Link only for mp4, webm and ogg; a MOV holds the same streams an mp4 does
LINK_MIME = {'video/quicktime': 'video/mp4'}


def _positive_int(value) -> bool:
    """Whether `value` is a whole number above zero: a bool or a float would make a duration or size PeerTube refuses.
    """
    return type(value) is int and value > 0


def uses_peertube_video(post) -> bool:
    """A public, ready video upload in a local video_channel community whose record holds every field the Video needs.
    Anything else in that community is a Page."""
    community = post.community
    media = media_of(post)
    image = post.image
    return bool(community.kind == COMMUNITY_KIND_VIDEO_CHANNEL and community.is_local()
                and post.type == POST_TYPE_VIDEO and is_open(post)
                and media is not None and media.get('status') == 'ready'
                and str(media.get('mime', '')).startswith('video/')
                and image is not None and all(media.get(key) for key in REQUIRED_KEYS)
                and all(_positive_int(media[key]) for key in POSITIVE_INT_KEYS))


def video_name(title) -> str:
    """The title made to fit PeerTube's name length: cut, or padded with dots."""
    name = (title or '').strip()[:NAME_MAX]
    return name.ljust(NAME_MIN, '.')


def _file_link(post, media) -> dict:
    """The Link of the video file itself, with the size and dimensions known; `width` and `fps` only when usable."""
    link = {'type': 'Link', 'mediaType': LINK_MIME.get(media['mime'], media['mime']), 'href': post.url,
            'height': media['height'], 'size': media['bytes']}
    if _positive_int(media.get('width')):
        link['width'] = media['width']
    if _positive_int(media.get('fps')):
        link['fps'] = media['fps']
    return link


def _rendition_links(post, media) -> list:
    """One Link per rendition, as PeerTube lists each resolution of a file."""
    links = []
    for copy in renditions_of(post):
        link = {'type': 'Link', 'mediaType': 'video/mp4', 'href': rendition_name(post.url, copy['side']),
                'height': copy['height'], 'width': copy['width'], 'size': copy['bytes']}
        if _positive_int(media.get('fps')):
            link['fps'] = media['fps']
        links.append(link)
    return links


def _hashtags(post) -> list:
    """The post's hashtags, less those whose length PeerTube refuses."""
    return [tag for tag in post.tags_for_activitypub()
            if tag.get('type') == 'Hashtag' and TAG_MIN <= len(tag['name'].lstrip('#')) <= TAG_MAX]


def peertube_video(post) -> dict:
    """The Video, without @context."""
    media = media_of(post)
    community = post.community
    base = f"{object_base(post)}/post/{post.id}"
    video = {
        'id': post.public_url(),
        'type': 'Video',
        'uuid': media['uuid'],
        'name': video_name(post.title),
        'duration': f"PT{media['duration_s']}S",
        'published': ap_datetime(post.posted_at),
        'updated': ap_datetime(post.edited_at or post.posted_at),
        'views': 0,
        'likes': f'{base}/likes',
        'dislikes': f'{base}/dislikes',
        'url': [_file_link(post, media), *_rendition_links(post, media),
                {'type': 'Link', 'mediaType': 'text/html', 'href': post.public_url()}],
        'icon': [{'type': 'Image', 'url': post.image.source_url, 'mediaType': guess_mime_type(post.image.source_url),
                  'width': media['thumbnail_width'], 'height': media['thumbnail_height']}],
        'attributedTo': [{'type': 'Person', 'id': post.author.public_url()},
                         {'type': 'Group', 'id': community.public_url()}],
        'to': [PUBLIC],
        'cc': [community.ap_followers_url],
        'commentsPolicy': COMMENTS_ENABLED if post.comments_enabled else COMMENTS_DISABLED,
        'sensitive': bool(post.nsfw or post.nsfl or post.content_warning),
        'state': 1,
        'waitTranscoding': False,
        'isLiveBroadcast': False,
        'downloadEnabled': True,
        'tag': _hashtags(post),
    }
    content = (post.body or '')[:CONTENT_MAX].strip()
    if len(content) >= CONTENT_MIN:
        video['content'] = content
        video['mediaType'] = 'text/markdown'
    if post.language_id:
        video['language'] = {'identifier': post.language_code(), 'name': post.language_name()}
    return video
