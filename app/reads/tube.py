"""Tube mode's lens and kiosks, built on the shared reads (`post_listing`). They mirror the PeerTube API's kiosks
(Trending, Recent and Local in app/peertube/videos.py, Subscriptions in app/peertube/subscriptions.py), but the lens is
wider than its `playable_clause`: a web page can embed a remote PeerTube or YouTube video and play audio, which a
PeerTube app cannot."""
from __future__ import annotations

from sqlalchemy import and_, desc, func, or_

from app.constants import (COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_VIDEO_CHANNEL, POST_TYPE_LINK, POST_TYPE_VIDEO)
from app.discovery import MEDIA_SOFTWARE
from app.models import Post
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions
from app.storefront import local_feed_instance_ids

KIOSKS = ('trending', 'recent', 'subscriptions', 'local')
PAGE = 24
UP_NEXT = 6
AUDIO_SUFFIXES = ('.mp3', '.m4a', '.ogg', '.oga', '.opus', '.wav', '.aac', '.flac')   # the same as _post_media.html's
TUBE_KINDS = (COMMUNITY_KIND_VIDEO_CHANNEL, COMMUNITY_KIND_PODCAST)


def _media_status():
    """The state of a post's uploaded media; NULL for a post with no upload."""
    return Post.extensions['media']['status'].as_string()


def audio_clause():
    """An audio post: a link marked audio, or one whose URL is an audio file."""
    url = func.lower(Post.url)
    return and_(Post.type == POST_TYPE_LINK,
                or_(Post.extensions['media_type'].as_string() == 'audio', *(url.like(f'%{suffix}') for suffix in AUDIO_SUFFIXES)))


def tube_clause():
    """The lens: video and audio posts, an upload only once it is ready (a failed or processing one is not watchable)."""
    return and_(or_(Post.type == POST_TYPE_VIDEO, audio_clause()),
                or_(_media_status().is_(None), _media_status() == 'ready'))


def is_audio(post) -> bool:
    """`audio_clause`, for one post."""
    return post.type == POST_TYPE_LINK and ((post.extensions or {}).get('media_type') == 'audio' or
                                           (post.url or '').lower().endswith(AUDIO_SUFFIXES))


def is_tube_post(post) -> bool:
    """The lens, for one post."""
    status = ((post.extensions or {}).get('media') or {}).get('status')
    return (post.type == POST_TYPE_VIDEO or is_audio(post)) and status in (None, 'ready')


def home_mode_tube(post) -> bool:
    """Whether a post's home mode is Tube: it is in a video channel or a podcast, here or a peer's, or it came from
    PeerTube or Castopod. A video posted to an ordinary Group is listed in Tube but opens in Community."""
    community = post.community
    if community is None:
        return False
    if community.kind in TUBE_KINDS:
        return True
    instance = community.instance if community.instance_id else None
    return bool(instance and (instance.software or '').lower() in MEDIA_SOFTWARE and is_tube_post(post))


def _listing(user, listing: Listing):
    """A post listing for the viewer, cut to the lens."""
    return post_listing(user, Restrictions(user.id if user else None), listing, KEYSET_PAGES).posts.filter(tube_clause())


def kiosk(user, name: str, page: int = 1, per_page: int = PAGE):
    """One kiosk's page of posts (a Flask-SQLAlchemy pagination). Subscriptions needs a member; the caller sends a
    visitor elsewhere. Trending is ranking, as the PeerTube API's `-trending`: no views are counted here."""
    scope = 'Subscribed' if name == 'subscriptions' else 'All'
    posts = _listing(user, Listing(type=scope, sort='', ignore_sticky=True))
    if name == 'local':
        posts = posts.filter(Post.instance_id.in_(local_feed_instance_ids()))
    order = (desc(Post.ranking), desc(Post.posted_at)) if name == 'trending' else (desc(Post.posted_at),)
    return posts.order_by(None).order_by(*order, desc(Post.id)).paginate(page=page, per_page=per_page, error_out=False)


def tube_listing_for_community(user, community_id: int):
    """A channel's or a show's posts in the lens, newest first (its page lists the rest of the community as usual)."""
    return _listing(user, Listing(sort='', community_id=community_id, ignore_sticky=True)) \
        .order_by(None).order_by(desc(Post.posted_at), desc(Post.id))


def up_next(user, post, shown: int = UP_NEXT) -> list:
    """What to show beside a watch page: the newest from the channels and shows the viewer joined, else from this post's
    channel; never the post itself."""
    rows = []
    if user is not None:
        rows = _listing(user, Listing(type='Subscribed', sort='', ignore_sticky=True)).filter(Post.id != post.id) \
            .order_by(None).order_by(desc(Post.posted_at), desc(Post.id)).limit(shown).all()
    if not rows:
        rows = tube_listing_for_community(user, post.community_id).filter(Post.id != post.id).limit(shown).all()
    return rows


def is_tube_community(community) -> bool:
    """A video channel or a podcast, here or a peer's (a PeerTube channel, a Castopod show)."""
    if community.kind in TUBE_KINDS:
        return True
    instance = community.instance if community.instance_id else None
    return bool(instance and (instance.software or '').lower() in MEDIA_SOFTWARE)

