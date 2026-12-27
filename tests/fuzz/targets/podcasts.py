"""Property checks for podcast episodes: the attachment an episode's Page carries, and its feed item's fields.

Both read stored JSON, so any value can sit in the media record or the episode fields. For any post that
uses_podcast_episode accepts, nothing may raise, Mastodon's needs must be met, and feedgen must take the item.

No database and no network. The post is never added to a session; the targets need an app for SERVER_URL.
"""

from feedgen.feed import FeedGenerator

from flask import current_app

from app.activitypub.serializers.podcast import NAME_MAX, episode_attachment, uses_podcast_episode
from app.constants import COMMUNITY_KIND_PODCAST, POST_TYPE_LINK
from app.models import Community, File, Post, User, utcnow
from app.rss_extras import PodcastIndexExtension, RSSFeed, episode_item_fields
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.signatures import _fields, _json_or_text, _text


def _record(fuzzed) -> dict:
    """A ready audio record with the fuzzed keys merged over it; a fuzz that is not a dict leaves it whole."""
    record = {'status': 'ready', 'uuid': '2f3c8f0e-6f8d-4b5e-9c1a-0d6a5e1b7f42', 'mime': 'audio/mpeg', 'bytes': 12741,
              'duration_s': 10, 'codec': 'mp3'}
    if isinstance(fuzzed, dict):
        record.update(fuzzed)
    return record


def _episode_post(record, podcast, title: str, image_url: str, flags: int) -> Post:
    """An unsaved podcast post. Flag bits: 1 NSFW, 2 NSFL, 4 a cover image."""
    server = current_app.config['SERVER_URL']
    community = Community(name='show', kind=COMMUNITY_KIND_PODCAST, ap_followers_url=f'{server}/c/show/followers')
    post = Post(id=1, title=title, type=POST_TYPE_LINK, url=f'{server}/static/media/posts/ab/cd/e.mp3',
                posted_at=utcnow(), nsfw=bool(flags & 1), nsfl=bool(flags & 2),
                extensions={'media': record, 'podcast': podcast})
    post.community, post.author = community, User(user_name='alice')
    if flags & 4:
        post.image = File(source_url=image_url, width=640, height=640)
    return post


def check_podcast_episode_attachment(data: bytes) -> None:
    """An episode's attachment is an audio Document at the post's URL, its name within Mastodon's description limit.

    Fields: the media record, the title, the cover art URL.
    """
    record_bytes, title_bytes, image_bytes = _fields(data, 3)
    post = _episode_post(_record(_json_or_text(record_bytes)), {}, _text(title_bytes), _text(image_bytes),
                         len(record_bytes))
    if not uses_podcast_episode(post):
        return
    document = episode_attachment(post)
    assert isinstance(document, dict) and document['type'] == 'Document', f'attachment {document!r}'
    assert str(document['mediaType']).startswith('audio/'), f'mediaType {document["mediaType"]!r}'
    assert document['url'] == post.url
    assert len(document['name']) <= NAME_MAX, f'name of {len(document["name"])} characters'


def check_podcast_feed_item(data: bytes) -> None:
    """The item goes through RSSFeed._add_episode, the writer the feed uses, so a value feedgen refuses is found.

    Fields: the media record, the episode fields, the title, the cover art URL.
    """
    record_bytes, podcast_bytes, title_bytes, image_bytes = _fields(data, 4)
    post = _episode_post(_record(_json_or_text(record_bytes)), _json_or_text(podcast_bytes), _text(title_bytes),
                         _text(image_bytes), len(record_bytes) + len(podcast_bytes))
    if not uses_podcast_episode(post):
        return
    fields = episode_item_fields(post)
    assert fields['enclosure'][1].isdecimal() and fields['enclosure'][1].isascii(), f'length {fields["enclosure"][1]!r}'
    assert fields['explicit'] in ('yes', 'no'), f'explicit {fields["explicit"]!r}'
    for key in ('episode_number', 'season'):
        assert key not in fields or (type(fields[key]) is int and fields[key] >= 1), f'{key} {fields.get(key)!r}'
    feed = FeedGenerator()
    feed.load_extension('podcast', rss=True)
    feed.register_extension('podcastindex', PodcastIndexExtension)
    feed.title('show')
    feed.link(href='https://fuzz.example/', rel='alternate')
    feed.description('show')
    entry = feed.add_entry()
    entry.title('episode')
    RSSFeed._add_episode(entry, fields)
    feed.rss_str()


# None is budgeted: both are linear in the input.
TARGETS = [
    Target(name='podcast_episode_attachment', check=check_podcast_episode_attachment, surface='podcasts',
           budget_ms=None, needs_app=True),
    Target(name='podcast_feed_item', check=check_podcast_feed_item, surface='podcasts', budget_ms=None,
           needs_app=True),
]
