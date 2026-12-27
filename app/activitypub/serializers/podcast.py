"""The audio a local podcast episode carries in its Page: a Document, which Mastodon plays and Lemmy parses. Lemmy
0.19's Attachment has no Audio variant, and one unknown entry rejects the whole Page."""
from app.constants import COMMUNITY_KIND_PODCAST, POST_TYPE_LINK
from app.media_paths import media_of
from app.utils import is_valid_xml_utf8

NAME_MAX = 1500   # Mastodon's MediaAttachment::MAX_DESCRIPTION_LENGTH


def _positive_int(value) -> bool:
    """Whether `value` is a whole number above zero, not a bool or a float, as the feed's length and duration must be.
    """
    return type(value) is int and value > 0


def uses_podcast_episode(post) -> bool:
    """Whether `post` is a ready audio upload in a local podcast community. A remote-audio link has no media record, so
    it is not. The mime and uuid must be valid XML text, as lxml would fail the whole feed on a control character.
    """
    community = post.community
    media = media_of(post)
    return bool(community.kind == COMMUNITY_KIND_PODCAST and community.is_local()
                and post.type == POST_TYPE_LINK
                and media is not None and media.get('status') == 'ready'
                and str(media.get('mime', '')).startswith('audio/') and is_valid_xml_utf8(str(media['mime']))
                and _positive_int(media.get('bytes')) and _positive_int(media.get('duration_s'))
                and isinstance(media.get('uuid'), str) and media['uuid'] != '' and is_valid_xml_utf8(media['uuid']))


def episode_attachment(post) -> dict:
    """The one attachment of an episode's Page, pushed and fetched alike."""
    document = {'type': 'Document', 'mediaType': media_of(post)['mime'], 'url': post.url,
                'name': (post.title or '')[:NAME_MAX]}
    if post.image is not None and post.image.source_url:   # cover art: Mastodon's audio player shows it
        document['icon'] = {'type': 'Image', 'url': post.image.source_url}
    return document
