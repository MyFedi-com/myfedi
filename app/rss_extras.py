import uuid
from dataclasses import dataclass
from datetime import timezone
from urllib.parse import urlsplit

from feedgen.feed import FeedGenerator
# not needed ATM from app.constants import POST_TYPE_GALLERY
from app.media_paths import media_of
from app.shared.media import episode_of
from app.utils import has_unsafe_url_scheme, feed_entry_body, mimetype_from_url, is_valid_xml_utf8 as _is_valid_xml_utf8
from app.storefront import storefront_link
# could be used later for instance checks: from app.models import User, Community, Post, PostReply

####################################################################################################
# this is intended to be upstreamed
from feedgen.ext.base import BaseExtension
from feedgen.util import xml_elem

SLASH_NS = 'http://purl.org/rss/1.0/modules/slash/'


def _set_value(entry, name, value):
    if value:
        newelem = xml_elem('{%s}' % SLASH_NS + name, entry)
        newelem.text = value


class SlashExtension(BaseExtension):
    def extend_ns(self):
        return {'slash': SLASH_NS}


class SlashEntryExtension(BaseExtension):
    def __init__(self):
        self._comments = None

    def extend_atom(self, entry):  # TODO
        return self.extend_rss(entry)

    def extend_rss(self, entry):
        if self._comments:
            _set_value(entry, 'comments', self._comments)
        return entry

    def comments(self, value):
        if type(value) is not int or value < 0:
            raise ValueError('Slash Extension: Invalid comment count')
        self._comments = str(value)

PODCAST_NS = 'https://podcastindex.org/namespace/1.0'
# the namespace of <podcast:guid>'s UUIDv5 values, fixed by Podcast Namespace 1.0
PODCAST_GUID_NAMESPACE = uuid.UUID('ead4c236-bf58-58c6-a2c6-a6b28d128cb6')


def podcast_guid(feed_url: str) -> str:
    """A show's <podcast:guid>, as the Podcast Namespace makes it: a UUIDv5 of its feed URL with the protocol scheme
    and trailing slashes stripped off."""
    return str(uuid.uuid5(PODCAST_GUID_NAMESPACE, feed_url.split('://', 1)[-1].rstrip('/')))


class PodcastIndexExtension(BaseExtension):
    """The Podcasting 2.0 tags feedgen has no extension for: the channel's <podcast:locked> and <podcast:guid>. The
    namespace allows <podcast:guid> only on the channel (parent <channel>, count single): an episode is told apart by
    its RSS <guid>."""
    def __init__(self):
        self._locked = None
        self._guid = None

    def extend_ns(self):
        """Called by feedgen while it renders: the namespace these tags are in."""
        return {'podcast': PODCAST_NS}

    def extend_rss(self, rss_feed):
        """Called by feedgen while it renders: adds the tags that were set to the channel."""
        if self._locked is not None:
            xml_elem('{%s}locked' % PODCAST_NS, rss_feed[0]).text = self._locked
        if self._guid:
            xml_elem('{%s}guid' % PODCAST_NS, rss_feed[0]).text = self._guid
        return rss_feed

    def locked(self, value: bool):
        """Whether other podcast hosts are asked not to import this show."""
        self._locked = 'yes' if value else 'no'

    def guid(self, value: str):
        """Sets the show's <podcast:guid>, as podcast_guid makes it."""
        self._guid = value
####################################################################################################


def itunes_image_ok(url) -> bool:
    """feedgen's itunes:image takes only a URL ending exactly in .jpg or .png (a channel's silently drops any other, an
    item's raises), so those are the only images this feed offers it. A control character is refused too: lxml raises on
    one when the feed is rendered, which would fail the whole feed for one image."""
    return (isinstance(url, str) and not has_unsafe_url_scheme(url) and url.endswith(('.jpg', '.png'))
            and _is_valid_xml_utf8(url))


@dataclass
class PodcastChannel:
    """A podcast community's show fields for its feed."""
    category: str | None
    image: str
    author: str
    explicit: bool


def episode_item_fields(post) -> dict:
    """What an episode's feed item adds, from its media record and episode fields."""
    media = media_of(post)
    episode = episode_of(post)
    fields = {'enclosure': (post.url, str(media['bytes']), media['mime']), 'duration': media['duration_s'],
              'explicit': 'yes' if episode.get('explicit') or post.nsfw or post.nsfl else 'no'}
    for key in ('episode_number', 'season'):
        if type(episode.get(key)) is int and episode[key] >= 1:  # a stored value is trusted only in this shape
            fields[key] = episode[key]
    if post.image is not None and itunes_image_ok(post.image.source_url):
        fields['image'] = post.image.source_url
    return fields


class RSSFeed:
    """ A mixin of proxying FeedGenerator and dealing with the Post class/data model.
    Feed channel data goes into __init__, DB model and related stuff into method arguments.
    Can be easily adapted to handle comments (PostReply class) should those be syndicated some day.
    """

    def __init__(self, *,  title: str, link: str, description: str, logo: str|None = None, \
                   self_link: str|None = None, language: str|None = None, podcast: PodcastChannel|None = None):
        fg = FeedGenerator()
        fg.load_extension('media', rss=True)
        fg.register_extension('slash', SlashExtension, SlashEntryExtension)
        fg.load_extension('dc')

        # A string the community's owner chose can hold a character XML forbids; lxml would fail the whole feed.
        fg.title(title if _is_valid_xml_utf8(title) else link)
        fg.subtitle(description if _is_valid_xml_utf8(description) else ' ')
        if logo:
            fg.logo(logo)
        if self_link:
            fg.link(href=self_link, rel='self')
        # feedgen takes the value of the last call of link as channel link for RSS,
        # regardless of value of rel, so this must be the very last call of *link*
        fg.link(href=link, rel='alternate')
        if language:
            fg.language(language)
        if podcast:
            fg.load_extension('podcast', rss=True)
            fg.register_extension('podcastindex', PodcastIndexExtension)
            if podcast.category and _is_valid_xml_utf8(podcast.category):
                fg.podcast.itunes_category({'cat': podcast.category})
            fg.podcast.itunes_image(podcast.image)
            fg.podcast.itunes_author(podcast.author)
            fg.podcast.itunes_explicit('yes' if podcast.explicit else 'no')
            fg.podcastindex.locked(False)
            if self_link:
                fg.podcastindex.guid(podcast_guid(self_link))

        self._fg = fg
        self._podcast = podcast

    def create_feed(self, posts, server_url):
        # the reversed below is so that newer entries will be first in the feed wrt document order,
        # which depending on the RSS client can be quite useful.
        # However, this also depends on ordering done by the caller,
        # and ultimately on FeedGenerator itself, so it's a heuristic only.
        # list() because callers may pass a Query or other iterable which reversed() can't handle
        for post in reversed(list(posts)):
           self._add_post(post, self._fg, server_url, podcast=self._podcast is not None)

        return self._fg.rss_str()

    @classmethod
    def _add_post(cls, post, feed, server_url, podcast=False):
         # Validate title and body - skip this post if invalid
        # TODO can also be fixed with RegExes, feedgen could take care of it?
        # @see https://www.w3.org/TR/REC-xml/#charsets
        if not _is_valid_xml_utf8(post.title.strip()):
            return
        body = feed_entry_body(post)
        content = body.strip() if body else None
        if content and not _is_valid_xml_utf8(content):
            return

        fe = feed.add_entry()
        fe.title(post.title.strip())
        link = f"{server_url}{post.slug}" if post.slug else f"{server_url}/post/{post.id}"
        fe.link(href=link)
        fe.guid(post.profile_id(), permalink=False)

        fe.content(content, type='CDATA')  # feedgen takes care if this is empty
        if not post.content_warning:  # a warning hides the image too
            cls._add_media_content(post, fe)

        if post.author:
            fe.author(email=cls._email_from_public_url(post.author.public_url()))

        fe.pubDate(post.created_at.replace(tzinfo=timezone.utc))

        # Add post language using both Dublin Core and standard RSS elements
        if post.language and post.language.code:
            fe.dc.dc_language(post.language.code)

        # reply_count_cross_posted is nullable and can drift negative, so fall back and clamp
        comment_count = post.reply_count_cross_posted
        if comment_count is None:
            comment_count = post.reply_count
        fe.slash.comments(max(0, comment_count or 0))

        if post.community and _is_valid_xml_utf8(post.community.name):
            fe.category(term=post.community.name)
            fe.category(term=post.community.lemmy_link(), scheme='lemmy-link')
        for flair in set([flair.flair for flair in post.flair]):
            if flair and _is_valid_xml_utf8(flair):
                fe.category(term=flair, scheme='flair')
        for tag in set([tag.display_as for tag in post.tags]):
            if tag and _is_valid_xml_utf8(tag):
                fe.category(term=tag, scheme='tag')

        if podcast:
            fields = episode_item_fields(post)
            url, length, mime = fields['enclosure']
            fields['enclosure'] = (storefront_link(url), length, mime)
            if 'image' in fields:
                fields['image'] = storefront_link(fields['image'])
            cls._add_episode(fe, fields)

    @staticmethod
    def _add_episode(entry, fields):
        """What an episode's fields add to one feed entry. The feed and its fuzz target both write them here."""
        entry.enclosure(*fields['enclosure'])
        entry.podcast.itunes_duration(fields['duration'])
        entry.podcast.itunes_explicit(fields['explicit'])
        if 'episode_number' in fields:
            entry.podcast.itunes_episode(fields['episode_number'])
        if 'season' in fields:
            entry.podcast.itunes_season(fields['season'])
        if 'image' in fields:
            entry.podcast.itunes_image(fields['image'])

    @staticmethod
    def _email_from_public_url(url):
        comps = urlsplit(url)
        user = comps.path.replace('/u/', '', 1)
        return f"{user}@{comps.netloc}"

    @staticmethod
    def _add_media_content(post, fe):
        """ Add links from post as media:content to fe.

        For better user experience, we attach post.url even when its type is unknown.
        Since MIME type determination is tricky (*mimetype_from_url* uses the path suffix only,
        *mime_type_using_head* depends on the server and calling it on every feed generation
        introduces overhead),
        we use media:content instead of RSS'es enclosure since it mandates only a URL.

        We make best effort guesses to fill in other fields.

        @see https://www.rssboard.org/media-rss

        :post    Post
        :fe      FeedEntry object
        """
        gallery = post.gallery_pictures()  # not the rows remembering a blocked image
        for file in gallery:
            url = file.source_url
            medium = {'url': storefront_link(url)}
            type = mimetype_from_url(url)
            if type:
                medium['type'] = type
            size = file.filesize(False)
            if size > 0:
                medium['fileSize'] = str(size)

            fe.media.content(medium, group=url)  # without group parameter, all media:content would go into the same media:group

        url = post.url
        if not url:  # image is only used when post.url is not None, so the thumbnail for galleries will not be used unless it's given as URL.
            return
        medium = {'url': storefront_link(url)}
        type = mimetype_from_url(url)
        if type:
            medium['type'] = type

        image = post.image
        if image and url == image.source_url:
            if not type:  # may be None, e.g. for lemmy's image_proxy URLs
                medium['medium'] = 'image'
            size = image.filesize(False)
            if size > 0:
                medium['fileSize'] = str(size)

        fe.media.content(medium, group=url)  # see above
