"""Mastodon's Status, built from PieFed's posts and comments.

A titled community post shows as Mastodon shows a Lemmy post: the title in bold, the body, the link, and the community
as a mention, so a reply stays in that community. The title is left out when the body already starts with it, and a
microblog post has no mention. A comment replies to its parent comment or else its post. `favourites_count` is the
upvotes. A field with no value is null rather than left out, as Elk compares them to null; the viewer's own fields
(favourited, bookmarked, muted) come only for a signed-in viewer.

A `Page` holds what one response's statuses share: the viewer's votes, bookmarks and boosts and each author's counts,
each loaded once."""
from functools import cached_property

from flask import has_request_context, request
from flask_login import AnonymousUserMixin
from markupsafe import escape

from app.extensions import db
from app.activitypub.serializers.microblog import link_hashtags, starts_with_title, web_url
from app.constants import POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK, POST_TYPE_VIDEO, \
    VISIBILITY_DIRECT, VISIBILITY_FOLLOWERS, VISIBILITY_UNLISTED
from app.mastodon.entities import absolute, account, custom_emojis, timestamp
from app.mastodon.filters import active_filters, filter_results
from app.mastodon.ids import status_id
from app.mastodon.polls import poll_entity
from app.mastodon.readable import readable
from app.models import Post, PostBoost, PostBookmark, PostReply, PostReplyBookmark, PostReplyVote, PostVote, ProfilePin, \
    ThreadMute, User
from app.quotes import quote_state
from app.reads.users import listable_counts
from app.storefront import current_storefront, domain_base_url
from app.utils import html_to_text, is_local_microblogs
from app.emoji_html import emoji_as_text

VISIBILITY = {VISIBILITY_UNLISTED: 'unlisted', VISIBILITY_FOLLOWERS: 'private', VISIBILITY_DIRECT: 'direct'}


class Page:
    """The statuses of one response, as `viewer` (None: nobody signed in) is shown them. Make one with every row the
    response shows, so that each property is one query for all of them."""

    def __init__(self, viewer: User | None, rows: list):
        self.viewer = viewer
        self.viewer_id = viewer.id if viewer is not None else None
        self.post_ids = [row.id for row in rows if isinstance(row, Post)]
        self.reply_ids = [row.id for row in rows if isinstance(row, PostReply)]
        self.authors = {row.author.id: row.author for row in rows}
        self.thread_ids = list({row.id if isinstance(row, Post) else row.post_id for row in rows})

    def _mine(self, column, user_column, ids, *extra) -> set[int]:
        """The values of `column`, among `ids`, on the viewer's own rows."""
        if self.viewer_id is None or not ids:
            return set()
        return {value for value, in db.session.query(column).filter(user_column == self.viewer_id, column.in_(ids),
                                                                     *extra)}

    @cached_property
    def upvoted_posts(self) -> set[int]:
        """The posts the viewer upvoted: `favourited`."""
        return self._mine(PostVote.post_id, PostVote.user_id, self.post_ids, PostVote.effect > 0)

    @cached_property
    def upvoted_replies(self) -> set[int]:
        """The comments the viewer upvoted."""
        return self._mine(PostReplyVote.post_reply_id, PostReplyVote.user_id, self.reply_ids, PostReplyVote.effect > 0)

    @cached_property
    def bookmarked_posts(self) -> set[int]:
        """The posts the viewer bookmarked."""
        return self._mine(PostBookmark.post_id, PostBookmark.user_id, self.post_ids)

    @cached_property
    def bookmarked_replies(self) -> set[int]:
        """The comments the viewer bookmarked."""
        return self._mine(PostReplyBookmark.post_reply_id, PostReplyBookmark.user_id, self.reply_ids)

    @cached_property
    def muted_threads(self) -> set[int]:
        """The posts whose threads the viewer muted: a status's `muted`."""
        return self._mine(ThreadMute.post_id, ThreadMute.user_id, self.thread_ids)

    @cached_property
    def pinned_posts(self) -> set[int]:
        """The posts the viewer pinned to their own profile: a status's `pinned`, beside a community moderators' pin
        (sticky)."""
        return self._mine(ProfilePin.post_id, ProfilePin.user_id, self.post_ids)

    @cached_property
    def boosted_posts(self) -> set[int]:
        """The posts the viewer boosted: `reblogged`."""
        return self._mine(PostBoost.post_id, PostBoost.user_id, self.post_ids)

    @cached_property
    def counts(self) -> dict[int, tuple]:
        """Each author's counts, as the viewer may see them."""
        return listable_counts(list(self.authors.values()), self.viewer_id)

    @cached_property
    def filters(self) -> list:
        """The viewer's keyword filters in force, for each status's `filtered`."""
        return active_filters(self.viewer_id) if self.viewer_id is not None else []

    def account(self, user: User) -> dict:
        """Mastodon's Account of an author."""
        return account(user, self.viewer_id, counts=self.counts.get(user.id))

    def statuses(self, rows: list) -> list[dict]:
        """Mastodon's Status of each row."""
        return [status(row, self) for row in rows]


def _community_mention(post: Post) -> str:
    """The community as Mastodon marks up a mention of a group, linking its page on this domain."""
    community = post.community
    return (f'<p><span class="h-card"><a class="u-url mention" href="{escape(community.public_url())}">'
            f'@<span>{escape(community.name)}</span></a></span></p>')


def post_content(post: Post) -> str:
    """Bold title, body, link, community mention; a microblog post or one already starting with its title is its
    body."""
    original = post.body_html or ''
    body = link_hashtags(original, domain_base_url(current_storefront()))[0] if original else ''
    title = (post.title or '').strip()
    microblog = is_local_microblogs(post.community) or post.microblog
    parts = []
    if title and not starts_with_title(html_to_text(original).strip(), title):
        parts.append(f'<p><strong>{escape(title)}</strong></p>')
    parts.append(body)
    link = web_url(post)
    if link and post.type in (POST_TYPE_LINK, POST_TYPE_VIDEO):
        parts.append(f'<p><a href="{escape(link)}">{escape(link)}</a></p>')
    if not microblog:
        parts.append(_community_mention(post))
    return ''.join(parts)


def attachment(file) -> dict:
    """Mastodon's MediaAttachment of an uploaded picture."""
    url = absolute(file.view_url())
    entity = {'id': str(file.id), 'type': 'image', 'url': url, 'preview_url': absolute(file.thumbnail_url() or url),
              'remote_url': None, 'preview_remote_url': None, 'text_url': None,
              'description': file.alt_text or None, 'blurhash': None, 'meta': {}}
    if file.width and file.height:
        entity['meta'] = {'original': {'width': file.width, 'height': file.height,
                                       'size': f'{file.width}x{file.height}',
                                       'aspect': file.width / file.height}}
    return entity


def _attachments(post: Post) -> list[dict]:
    """The pictures of an image or gallery post."""
    if post.type not in (POST_TYPE_IMAGE, POST_TYPE_GALLERY):
        return []
    return [attachment(file) for file in post.album_images() if file.view_url()]


def _card(post: Post) -> dict | None:
    """Mastodon's PreviewCard of a post's link, or None."""
    link = web_url(post)
    if not link or post.type not in (POST_TYPE_LINK, POST_TYPE_VIDEO):
        return None
    image = absolute(post.image.view_url(), '') if post.image is not None else ''
    return {'url': link, 'title': post.title or link, 'description': '',
            'type': 'video' if post.type == POST_TYPE_VIDEO else 'link', 'author_name': '', 'author_url': '',
            'provider_name': '', 'provider_url': '', 'html': '', 'width': 0, 'height': 0, 'image': image or None,
            'embed_url': '', 'blurhash': None}


def _tags(row) -> list[dict]:
    """The status's hashtags."""
    base = domain_base_url(current_storefront())
    return [{'name': tag.name, 'url': f'{base}/tag/{tag.name}'} for tag in getattr(row, 'tags', [])]


def _parent(reply: PostReply):
    """What a comment replies to: its parent comment, or else the post."""
    if reply.parent_id is not None:
        parent = db.session.get(PostReply, reply.parent_id)
        if parent is not None:
            return parent
    return reply.post


def _quote(row: Post | PostReply, page: Page, nested: bool) -> dict | None:
    """Mastodon's quote (4.5): what `row` quotes, shown when the web shows it the viewer (app.quotes.quote_state) and
    this API would let them read it (app.mastodon.readable): accepted, with the quoted status (or, within a quoted status,
    its id alone: a ShallowQuote). Otherwise unauthorized, one answer whether the quoted row is hidden from the viewer,
    deleted or not here at all, so a quote tells nobody that a post they may not see exists."""
    if not getattr(row, 'quote_ap_id', None):
        return None
    state = quote_state(row, page.viewer if page.viewer is not None else AnonymousUserMixin())
    quoted = state['target'] if state['kind'] == 'card' else None
    if quoted is None or not readable(quoted, page.viewer_id):
        return {'state': 'unauthorized', 'quoted_status_id': None} if nested else \
            {'state': 'unauthorized', 'quoted_status': None}
    if nested:
        return {'state': 'accepted', 'quoted_status_id': status_id(quoted)}
    return {'state': 'accepted', 'quoted_status': status(quoted, Page(page.viewer, [quoted]), nested=True)}


def status(row: Post | PostReply, page: Page, nested: bool = False) -> dict:
    """Mastodon's Status of a post or comment. `page` must hold the row; `nested` is a quoted status, whose own quote is
    given by id alone."""
    is_reply = isinstance(row, PostReply)
    parent = _parent(row) if is_reply else None
    if is_reply:
        content = row.body_html or ''
        replies = row.child_count or 0
        favourited = row.id in page.upvoted_replies
        bookmarked = row.id in page.bookmarked_replies
        reblogged, reblogs = False, 0
    else:
        content = post_content(row)
        replies = row.reply_count or 0
        favourited = row.id in page.upvoted_posts
        bookmarked = row.id in page.bookmarked_posts
        reblogged, reblogs = row.id in page.boosted_posts, len(row.post_boosts or [])
    content = emoji_as_text(content)  # an app draws the emoji itself, from `emojis`
    entity = {
        'id': status_id(row), 'uri': row.profile_id(), 'url': row.public_url(),
        'created_at': timestamp(row.posted_at or row.created_at),
        'edited_at': timestamp(row.edited_at) if row.edited_at else None,
        'account': page.account(row.author), 'content': content,
        'visibility': VISIBILITY.get(row.visibility, 'public'),
        'sensitive': bool(row.nsfw or getattr(row, 'nsfl', False) or row.content_warning),
        'spoiler_text': row.content_warning or '',
        'media_attachments': [] if is_reply else _attachments(row),
        'application': None, 'mentions': [], 'tags': _tags(row),
        'emojis': custom_emojis([content, row.content_warning], row.author),
        'reblogs_count': reblogs, 'favourites_count': row.up_votes or 0, 'replies_count': replies,
        'in_reply_to_id': status_id(parent) if parent is not None else None,
        'in_reply_to_account_id': str(parent.user_id) if parent is not None else None,
        'reblog': None, 'poll': None if is_reply else poll_entity(row, page.viewer_id),
        'card': None if is_reply else _card(row),
        'language': row.language_code() if row.language_id else None, 'text': None,
        'quote': _quote(row, page, nested),
    }
    if page.viewer_id is not None:
        muted = (row.post_id if is_reply else row.id) in page.muted_threads
        entity.update(favourited=favourited, reblogged=reblogged, muted=muted, bookmarked=bookmarked,
                      pinned=False if is_reply else bool(row.sticky) or row.id in page.pinned_posts,
                      filtered=filter_results(page.filters, _filter_text(row, is_reply)))
    if has_request_context() and request.args.get('_pe') == '1':
        entity.update(pixelfed_fields(row, entity))
    return entity


def _filter_text(row: Post | PostReply, is_reply: bool) -> str:
    """What a keyword filter is matched against: the title, the body and the content warning."""
    parts = ([] if is_reply else [row.title or '']) + [row.body or '', row.content_warning or '']
    return '\n'.join(parts)


def pixelfed_fields(row: Post | PostReply, entity: dict) -> dict:
    """Pixelfed's extended status (`_pe=1`): its app's profile grid shows only statuses whose `pf_type` is a photo, an
    album or a video, and picks its player by it. `liked_by` names nobody: who voted is shown to moderators alone on
    PieFed, and the app takes null."""
    kinds = [attachment['type'] for attachment in entity['media_attachments']]
    if any(kind in ('video', 'gifv') for kind in kinds):
        pf_type = 'video'
    elif len(kinds) > 1:
        pf_type = 'photo:album'
    elif kinds == ['image']:
        pf_type = 'photo'
    else:
        pf_type = 'text'
    return {'pf_type': pf_type, 'reply_count': entity['replies_count'], 'liked_by': None, 'local': row.is_local()}
