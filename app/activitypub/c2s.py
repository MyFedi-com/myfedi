"""The ActivityPub client-to-server API, stage 1 (spec docs/superpowers/specs/2026-12-18-c2s-api-design.md).

A person's client posts activities to their outbox with an OAuth token from app.oauth_server (C1), and reads their
own outbox widened for them (§3). Every write runs through the shared action the web and the other APIs use, as the
token's person (C2); nothing named in an activity is ever fetched (C3): an object, community or person must already
be known here."""
import json
import re
from datetime import datetime, timedelta

from bs4 import BeautifulSoup
from flask import g, jsonify, request
from sqlalchemy import desc, func

from app.extensions import db
from app.activitypub import actor_lookup as activitypub_actor
from app.activitypub.entitlement import bearer_read_refused
from app.activitypub import c2s_feeds, c2s_media, c2s_mutes, c2s_polls, reader_media
from app.activitypub.c2s_media import Refused as MediaRefused
from app.activitypub.person import bookmarks_url, conversation_url, conversations_url, feed_posts_url, image_object, \
    notification_url, \
    person_comments_url, person_posts_url
from app.activitypub.signature import default_context
from app.activitypub.util import create_activity_of, find_liked_object, find_microblogging_community
from app.constants import CONTENT_WARNING_MAX, NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST, \
    POST_TYPE_ARTICLE, POST_TYPE_GALLERY, POST_TYPE_LINK, POST_TYPE_POLL, SRC_API, VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.local_only import hidden_here, without_hidden_here, without_local_only_actors
from app.mastodon.compose import album_of, with_pictures
from app.mastodon.chats import DirectRefused, conversation_messages, conversations_after, member_conversation, \
    listed_conversations, unread_messages, visible_person, write_direct_to
from app.mastodon.direct import mark_read, may_message
from app.chat import membership
from app.chat.util import message_attachments, report_conversation, update_message
from app.mastodon.kinds import KINDS as NOTIFICATION_KIND_NAMES
from app.mastodon.notifications import shown
from app.mastodon.errors import failure
from app.mastodon.instance import MAX_CHARACTERS
from app.mastodon import timelines
from app.mastodon.ids import bound, kind_of, posted
from app.mastodon.paging import Source, Window, page
from app.mastodon.readable import readable
from app.bearer import bearer_credentials
from app.models import ActivityPubLog, ChatMessage, Community, CommunityMember, Conversation, Feed, File, Language, \
    Notification, Post, PostBookmark, PostBoost, PostReply, PostReplyBookmark, PostReplyVote, PostVote, User, \
    UserBlock, UserFollower
from app.media_paths import media_of
from app.oauth_scopes import covers
from app.clock import utcnow
from app.federation_urls import object_base, owner_domain
from app.rfc3339 import utc_z
from app.reads import timeline, tube
from app.reads.posts import KEYSET_PAGES, OFFSET_PAGES, Listing, post_listing
from app.reads.replies import WHOLE_THREAD, CommentListing, comment_listing, reply_tree, thread_replies
from app.reads.users import directory_people
from app.reads.viewer import Restrictions
from app.visibility import can_view
from app.oauth_server.protect import bearer_token, insufficient_scope, record_use
from app.shared import community as shared_community
from app.shared import post as shared_post
from app.shared import reply as shared_reply
from app.shared import user as shared_user
from app.shared.tasks import task_selector
from app.shared.tasks.people import federate_profile
from app.user.profile_images import replace_avatar
from app.user.profile_text import set_profile_text
from app.shared.upload import process_file_delete
from app.storefront import current_storefront, domain_base_url
from app.storefront_links import canonicalise_text
from app.utils import Authorised, blocked_communities, blocked_or_banned_instances, can_downvote, communities_banned_from, \
    ap_datetime, gibberish, html_to_text, is_local_microblogs, markdown_to_html, microblog_content_to_title, site_language_id

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
_PUBLIC_NAMES = frozenset((PUBLIC, 'as:Public', 'Public'))
MEDIA_TYPES = frozenset(('application/activity+json', 'application/ld+json'))
OBJECT_TYPES = frozenset(('Note', 'Article', 'Page'))
_ADDRESS_FIELDS = ('to', 'cc', 'bto', 'bcc', 'audience')
_SERVED_ADDRESS_FIELDS = ('to', 'cc', 'audience')
TITLE_MAX = 255
PERSON_TYPES = frozenset(('Person', 'Service'))
PROFILE_NAME_MAX = 255   # the website's and the Mastodon API's limit (spec 2026-12-23-c2s-profiles-design §4)
PROFILE_ABOUT_MAX = 1000   # the website's profile form (the Owner, 2026-12-23)
_BLOCKS = ('p', 'div', 'li', 'blockquote', 'pre', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol')

# The Mastodon scope that covers each activity (spec §4); an Undo takes the scope of what it undoes. A Read takes the
# scope Mastodon's markers ask for (spec 2026-12-20-c2s-notifications-read-state-design §4)
SCOPES = {'Create': 'write:statuses', 'Delete': 'write:statuses', 'Like': 'write:favourites',
          'Dislike': 'write:favourites', 'Follow': 'write:follows', 'Read': 'write:statuses',
          'Update': 'write:statuses', 'Accept': 'write:statuses', 'Ignore': 'write:statuses',
          'Block': 'write:blocks', 'Flag': 'write:reports',
          # stage 22 (spec 2026-12-24-c2s-votes-boosts-saves-design): a boost as the Mastodon API's reblog, a save as its
          # bookmark
          'Announce': 'write:statuses', 'Add': 'write:bookmarks', 'Remove': 'write:bookmarks'}
UNDOABLE = frozenset(('Like', 'Dislike', 'Follow', 'Block', 'Announce', 'Ignore'))   # Ignore: a mute's (F5)
_DIRECTIONS = {'Like': 'upvote', 'Dislike': 'downvote'}


class Refused(Exception):
    """A request the server will not carry out, answered with `status` and the reason."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def _unknown():
    return Refused('unknown object')   # refused and absent are one answer (spec §2.4)


# ---------------------------------------------------------------------------------------------- reading the body


def _url(value) -> str | None:
    """The URL a property names: the string itself, or a linked object's `id`."""
    if isinstance(value, dict):
        value = value.get('id')
    return value.strip() if isinstance(value, str) and value.strip() else None


def _urls(value) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [url for url in (_url(item) for item in values) if url is not None]


def addressees(*documents) -> list[str]:
    """Every recipient the documents name in to, cc, bto, bcc and audience, in order and without repeats."""
    seen = []
    for document in documents:
        for field in _ADDRESS_FIELDS:
            for url in _urls(document.get(field)):
                if url not in seen:
                    seen.append(url)
    return seen


def _owner_urls(owner: User) -> set[str]:
    return {url.lower() for url in (owner.public_url(), owner.ap_profile_id) if url}


def _refuse_other_actor(document: dict, field: str, owner: User) -> None:
    """403 when `document` names, in `field`, an actor other than the outbox's owner (spec §2.1)."""
    if field in document:
        named = _url(document[field])
        if named is None or named.lower() not in _owner_urls(owner):
            raise Refused('the activity names another actor', 403)


def as_activity(body: dict, owner: User) -> dict:
    """The activity the body is: a bare object wrapped in a Create (§6.2.1), with its addressing; any `id` or
    `published` the client sent left out, and `actor` the owner (spec §2.2)."""
    _refuse_other_actor(body, 'actor', owner)
    if body.get('type') in OBJECT_TYPES or body.get('type') in ('Question', 'Feed'):   # a bare poll (Q4) or feed (G8)
        _refuse_other_actor(body, 'attributedTo', owner)
        activity = {'type': 'Create', 'object': body}
        for field in _ADDRESS_FIELDS:
            if field in body:
                activity[field] = body[field]
    else:
        activity = dict(body)
    activity.pop('id', None)
    activity.pop('published', None)
    activity['actor'] = owner.public_url()
    if activity.get('type') == 'Create' and isinstance(activity.get('object'), dict):
        _refuse_other_actor(activity['object'], 'attributedTo', owner)
    return activity


def _text(obj: dict) -> str:
    """The object's text as Markdown: `source` when it is Markdown or plain text, else its HTML `content` (or its one
    `contentMap` entry) as text (spec §2.3)."""
    source = obj.get('source')
    if isinstance(source, dict) and source.get('mediaType') in ('text/markdown', 'text/plain') and \
            isinstance(source.get('content'), str):
        return source['content']
    content = obj.get('content')
    if not isinstance(content, str):
        content_map = obj.get('contentMap')
        values = list(content_map.values()) if isinstance(content_map, dict) else []
        content = values[0] if len(values) == 1 else None
    return html_text(content) if isinstance(content, str) else ''


def html_text(html: str) -> str:
    """HTML as plain text: its words, with a blank line after each block and a line break for each <br>. No markup
    survives, so nothing in it needs allowing."""
    soup = BeautifulSoup(html, 'html.parser')
    for line_break in soup.find_all('br'):
        line_break.replace_with('\n')
    for block in soup.find_all(_BLOCKS):
        block.insert_after('\n\n')
    return re.sub(r'\n{3,}', '\n\n', soup.get_text()).strip()


def _language_id(obj: dict) -> int | None:
    content_map = obj.get('contentMap')
    if isinstance(content_map, dict) and len(content_map) == 1:
        code = next(iter(content_map))   # a JSON key: always a string
        language = Language.query.filter(func.lower(Language.code) == code.lower()).first()
        if language is not None:
            return language.id
    return site_language_id()


def _link(obj: dict) -> str | None:
    """The link a post shares (spec 2026-12-20-c2s-link-posts-design P1): the `href` of the first `Link` in
    `attachment`, as Lemmy and this server federate a link post, else `url`, a string or a `Link`."""
    attachments = obj.get('attachment')
    for attachment in attachments if isinstance(attachments, list) else [attachments]:
        if isinstance(attachment, dict) and attachment.get('type') == 'Link':
            href = attachment.get('href')
            if isinstance(href, str) and href.strip():
                return href.strip()
    url = obj.get('url')
    if isinstance(url, dict) and url.get('type') == 'Link':
        url = url.get('href')
    return url.strip() if isinstance(url, str) and url.strip() else None


def _title(obj: dict, text: str) -> str:
    """The object's `name`, else, as the Mastodon API titles a status, its first sentence or its text."""
    name = obj.get('name')
    if isinstance(name, str) and name.strip():
        return ' '.join(name.split())[:TITLE_MAX]
    title = microblog_content_to_title(markdown_to_html(text))[0] or html_to_text(markdown_to_html(text))
    return ' '.join(title.split())[:TITLE_MAX]


# --------------------------------------------------------------------------------------- finding what is named


def known_actor(url: str):
    """The person or community `url` names, if known here and not banned or deleted; never fetched (C3)."""
    if not activitypub_actor.validate_remote_actor(url):
        return None
    found = activitypub_actor.find_actor_by_url(url)
    return found if isinstance(found, (User, Community)) else None


def _feed_named(url, owner: User) -> Feed | None:
    """The feed `url` names, if known here and the owner may read it (spec 2026-12-26-c2s-feeds-topics-design G7-G11);
    never fetched."""
    if not isinstance(url, str) or not activitypub_actor.validate_remote_actor(url):
        return None
    found = activitypub_actor.find_actor_by_url(url, feed_only=True)
    return c2s_feeds.seen_feed(owner, found.id) if isinstance(found, Feed) else None


def _feed_communities(obj: dict, owner: User) -> list[Community] | None:
    """A `Feed` object's `communities` (G8, G9): each one the owner may see, by id or as an object with one; None when
    the object names none."""
    named = obj.get('communities')
    if named is None:
        return None
    if not isinstance(named, list):
        raise Refused('communities must be a list', 400)
    found = []
    for item in named:
        community = known_actor(_url(item)) if isinstance(_url(item), str) else None
        community = seen_community(owner, community.id) if isinstance(community, Community) else None
        if community is None:
            raise _unknown()
        found.append(community)
    return found


def _feed_result(feed: Feed, owner: User) -> dict:
    """The feed a write made or changed, as its logged activity names it (G8, G9)."""
    return {'type': 'Feed', 'id': feed.public_url(), 'name': feed.title, 'preferredUsername': feed.name,
            'url': feed.local_url(), 'posts': feed_posts_url(owner, feed)}


def _seen_object(url, viewer: User):
    """The post or comment `url` names, if known here and the viewer may open it."""
    row = find_liked_object(url) if isinstance(url, str) else None
    if not readable(row, viewer.id):
        raise _unknown()
    return row


def _open_community(actor) -> Community | None:
    if isinstance(actor, Community) and not actor.banned and not hidden_here(actor, True):
        return actor
    return None


# ------------------------------------------------------------------------------------------------- activities


def _create(activity: dict, owner: User, auth: Authorised) -> dict:
    obj = activity.get('object')
    if c2s_mutes.is_filter(obj):   # F7: a keyword filter
        return _logged({'type': 'Create', 'actor': activity['actor'], 'object': c2s_mutes.create_filter(obj, owner)})
    if isinstance(obj, dict) and obj.get('type') == 'Feed':   # G8 of the feeds spec
        feed = c2s_feeds.make(obj, owner, _feed_communities(obj, owner), auth)
        return _logged({'type': 'Create', 'actor': activity['actor'], 'object': _feed_result(feed, owner)})
    if isinstance(obj, dict) and obj.get('type') == 'Question':   # Q4 of the polls spec
        return _create_poll(activity, obj, owner, auth)
    if c2s_polls.looks_like_vote(obj):   # Q2: a vote, if it answers a poll; else a comment, as before
        parent = _seen_object(_url(obj.get('inReplyTo')), owner)
        if c2s_polls.is_poll(parent):
            return _poll_vote(activity, obj, parent, owner, auth)
    if not isinstance(obj, dict) or obj.get('type') not in OBJECT_TYPES:
        raise Refused('a Create needs a Note, Article or Page')
    text = _text(obj)
    link = None if 'inReplyTo' in obj else _link(obj)   # P3: a reply shares no link
    files = c2s_media.pictures(obj, owner)   # U5, U6: the owner's uploads, refused before anything is made
    if link is not None and files:
        raise Refused('Validation failed: a post has a link or pictures, not both', 400)
    if not text.strip() and link is None and not files:
        raise Refused("Validation failed: Text can't be blank")
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    warning = _warning(obj, None)
    language_id = _language_id(obj)
    if 'inReplyTo' in obj:
        parent = _seen_object(_url(obj.get('inReplyTo')), owner)
        post = parent if isinstance(parent, Post) else parent.post
        _uid, row = shared_reply.make_reply(   # U6: a comment's pictures go in its body
            {'body': with_pictures(text, files), 'notify_author': True, 'language_id': language_id,
             'content_warning': warning},
            post, None if isinstance(parent, Post) else parent.id, SRC_API, auth)
        return _created(row)
    recipients = addressees(activity, obj)
    followers = owner.followers_url()
    public = any(url in _PUBLIC_NAMES for url in recipients)
    others = [url for url in recipients if url not in _PUBLIC_NAMES and url != followers]
    actors = [known_actor(url) for url in others]
    communities = [community for community in (_open_community(actor) for actor in actors) if community is not None]
    if len(communities) > 1:
        raise Refused('a post goes to one community')
    if communities or public or followers in recipients:
        community = communities[0] if communities else find_microblogging_community(owner.home_domain())
        visibility = VISIBILITY_PUBLIC if public or communities else VISIBILITY_FOLLOWERS
        named = isinstance(obj.get('name'), str) and obj['name'].strip() != ''
        if not named and not text.strip() and not files:   # P2: a link post with neither a name nor text
            raise Refused("Validation failed: Title can't be blank")
        fields = {'title': _title(obj, text), 'body': text, 'url': link, 'nsfw': obj.get('sensitive') is True,
                  'language_id': language_id, 'notify_author': True, 'ai_generated': False,
                  'visibility': visibility, 'content_warning': warning}
        kind, album = POST_TYPE_LINK if link else POST_TYPE_ARTICLE, None
        if len(files) == 1:   # U5: one picture, an image post, as the Mastodon API's statuses make one
            kind = POST_TYPE_LINK
            fields.update(url=files[0].source_url, image_alt_text=files[0].alt_text or '')
        elif files:           # two or more: a gallery post
            kind, album = POST_TYPE_GALLERY, album_of(files)
        _uid, row = shared_post.make_post(fields, community, kind, SRC_API, auth, album=album)
        return _created(row)
    if files:   # U7: a direct message stays text (the Owner, 2026-12-23)
        raise Refused('Validation failed: a direct message has no pictures', 400)
    people = [actor for actor in actors if isinstance(actor, User) and actor.id != owner.id]
    if len(people) != 1 or len(others) != 1:
        raise Refused('a direct message is to one person known here') if people else _unknown()
    person = visible_person(people[0])
    if person is None:
        raise _unknown()
    if not text.strip():   # P3: a direct message's link is ignored, so it needs text
        raise Refused("Validation failed: Text can't be blank")
    try:
        message = write_direct_to(person, text, [])
    except DirectRefused as refusal:
        raise Refused(str(refusal), refusal.status) from None
    note = {'type': 'Note', 'id': message.ap_id, 'attributedTo': owner.public_url(), 'content': message.body_html,
            'to': [person.public_url()]}
    return _logged({'type': 'Create', 'actor': owner.public_url(), 'object': note, 'to': [person.public_url()]})


def _created(row) -> dict:
    """The Create a new post or comment is, its id the one the outbox derives for it, kept on the row so that the
    id resolves for as long as the row is readable (spec §2.5)."""
    db.session.expire(row)
    activity = create_activity_of(row)
    row.ap_create_id = activity['id']
    db.session.commit()
    return activity


def _vote_effect(row, owner: User) -> int:
    if isinstance(row, Post):
        vote = PostVote.query.filter_by(user_id=owner.id, post_id=row.id).first()
    else:
        vote = PostReplyVote.query.filter_by(user_id=owner.id, post_reply_id=row.id).first()
    return 0 if vote is None or not vote.effect else (1 if vote.effect > 0 else -1)


def _cast(row, direction: str, auth: Authorised) -> None:
    if isinstance(row, Post):
        shared_post.vote_for_post(row.id, direction, True, None, SRC_API, auth)
    else:
        shared_reply.vote_for_reply(row.id, direction, True, None, SRC_API, auth)


def _vote(activity: dict, owner: User, auth: Authorised) -> dict:
    row = _seen_object(_url(activity.get('object')), owner)
    wanted = 1 if activity['type'] == 'Like' else -1
    if _vote_effect(row, owner) != wanted:
        _cast(row, _DIRECTIONS[activity['type']], auth)
        if _vote_effect(row, owner) != wanted:   # declined without raising: the community allows no such vote
            raise Refused('This vote is not allowed here', 403)
    return _logged(_served(activity, row.ap_id))


def _membership(owner: User, target) -> bool:
    if isinstance(target, Community):
        return db.session.query(CommunityMember.user_id).filter_by(user_id=owner.id, community_id=target.id).first() \
            is not None
    return db.session.query(UserFollower.id).filter_by(local_user_id=owner.id, remote_user_id=target.id,
                                                       is_inward=False).first() is not None


def _follow_target(url, owner: User):
    target = known_actor(url) if isinstance(url, str) else None
    if isinstance(target, Community):
        target = _open_community(target)
    elif isinstance(target, User):
        target = None if target.id == owner.id else visible_person(target)
    if target is None:
        raise _unknown()
    return target


def _follow(activity: dict, owner: User, auth: Authorised) -> dict:
    if (feed := _feed_named(_url(activity.get('object')), owner)) is not None:   # G7 of the feeds spec
        c2s_feeds.subscribe(feed, owner)
        return _logged(_served(activity, feed.public_url()))
    target = _follow_target(_url(activity.get('object')), owner)
    if not _membership(owner, target):
        if isinstance(target, Community):
            shared_community.join_community(target.id, SRC_API, auth)
        else:
            shared_user.follow_user(target.id, SRC_API, auth)
    return _logged(_served(activity, target.public_url()))


def _undone(activity: dict, owner: User) -> dict:
    """The activity an Undo takes back: embedded, or the id of one this outbox returned earlier (spec §2.3)."""
    undone = activity.get('object')
    if isinstance(undone, str):
        logged = ActivityPubLog.query.filter_by(activity_id=undone, direction='out').first()
        undone = json.loads(logged.activity_json) if logged is not None and logged.activity_json else None
        if not isinstance(undone, dict) or _url(undone.get('actor')) != owner.public_url():
            raise _unknown()
    if not isinstance(undone, dict) or undone.get('type') not in UNDOABLE:
        raise Refused('unsupported activity')
    _refuse_other_actor(undone, 'actor', owner)
    return undone


def _undo(activity: dict, undone: dict, owner: User, auth: Authorised) -> dict:
    if undone['type'] == 'Follow' and (feed := _feed_named(_url(undone.get('object')), owner)) is not None:   # G7
        c2s_feeds.unsubscribe(feed, auth)
        named = feed.public_url()
    elif undone['type'] == 'Follow':
        target = _follow_target(_url(undone.get('object')), owner)
        if _membership(owner, target):
            if isinstance(target, Community):
                shared_community.leave_community(target.id, SRC_API, auth)
            else:
                shared_user.unfollow_user(target.id, SRC_API, auth)
        named = target.public_url()
    elif undone['type'] == 'Ignore':   # F5: only a mute is undone, of someone muted or whom a mute may name
        return _logged({'type': 'Undo', 'actor': owner.public_url(),
                        'object': {'type': 'Ignore', 'actor': owner.public_url(),
                                   'object': c2s_mutes.unmute(undone.get('object'), owner)}})
    elif undone['type'] == 'Block' and c2s_mutes.unblocks_other(undone.get('object'), owner):   # F4
        return _logged({'type': 'Undo', 'actor': owner.public_url(),
                        'object': {'type': 'Block', 'actor': owner.public_url(),
                                   'object': c2s_mutes.unblock(undone.get('object'), owner)}})
    elif undone['type'] == 'Block':
        person = _blocked_person(_url(undone.get('object')), owner)
        shared_user.unblock_another_user(person.id, SRC_API, auth)
        return _logged({'type': 'Undo', 'actor': owner.public_url(),
                        'object': {'type': 'Block', 'actor': owner.public_url(), 'object': person.public_url()}})
    elif undone['type'] == 'Announce':   # B2
        post = _boosted_post(_url(undone.get('object')), owner)
        shared_post.unboost_post(post.id, SRC_API, auth)
        named = post.ap_id
    else:
        row = _seen_object(_url(undone.get('object')), owner)
        if _vote_effect(row, owner) == (1 if undone['type'] == 'Like' else -1):
            _cast(row, 'reversal', auth)
        named = row.ap_id
    served = _served(activity, None)
    served['object'] = {'type': undone['type'], 'actor': owner.public_url(), 'object': named}
    return _logged(served)


def _delete(activity: dict, owner: User, auth: Authorised) -> dict:
    if (row := c2s_mutes.own_filter(owner, activity.get('object'))) is not None:   # F7
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': c2s_mutes.delete_filter(row, owner)})
    if (feed := _feed_named(_url(activity.get('object')), owner)) is not None:   # G10 of the feeds spec
        named = feed.public_url()
        c2s_feeds.delete(feed, owner, auth)
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': named})
    message = _own_message(_url(activity.get('object')), owner)
    if message is not None:   # M10, as the web and the Mastodon API delete one
        message.deleted = True
        db.session.commit()
        task_selector('delete_pm', message_id=message.id)
        recipient = db.session.get(User, message.recipient_id) if message.recipient_id else None
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': message.ap_id,
                        'to': [recipient.public_url()] if recipient is not None else []})
    row = _seen_object(_url(activity.get('object')), owner)
    if row.user_id != owner.id:
        raise Refused('This action is not allowed', 403)
    named = row.ap_id
    if isinstance(row, Post):
        shared_post.delete_post(row.id, True, SRC_API, auth)
    else:
        shared_reply.delete_reply(row.id, SRC_API, auth)
    return _logged(_served(activity, named))


def _served(activity: dict, named: str | None) -> dict:
    """The activity as it is stored and served: its type, actor and object, and its addressing less bto and bcc."""
    served = {'type': activity['type'], 'actor': activity['actor'], 'object': named}
    for field in _SERVED_ADDRESS_FIELDS:
        if field in activity:
            served[field] = _urls(activity[field])
    return served


def _logged(activity: dict) -> dict:
    """`activity` with a new id on this domain, kept in the activity log, which `/activities/<type>/<id>` serves
    under its addressing (spec §2.5)."""
    activity = {'@context': default_context(), 'id': f"{domain_base_url(current_storefront())}/activities/"
                f"{activity['type'].lower()}/{gibberish(15)}", **activity}
    db.session.add(ActivityPubLog(direction='out', activity_id=activity['id'], activity_type=activity['type'],
                                  activity_json=json.dumps(activity), result='success'))
    db.session.commit()
    return activity


def _read(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner has read their notifications up to the one the object names (spec
    2026-12-20-c2s-notifications-read-state-design R2-R4): every one of the kinds the collection lists, up to that
    row, marked read, and the unread count set from what is left. A direct message's read position marks its
    conversation read up to it instead (spec 2026-12-20-c2s-messages-design M8). Logged without addressing, so served
    to no one, and never delivered."""
    named = _url(activity.get('object'))
    if named is not None and named.startswith(f'{conversations_url(owner)}/'):
        return _read_messages(activity, named, owner)
    prefix = notification_url(owner, '')
    marker = named[len(prefix):] if named is not None and named.startswith(prefix) else ''
    if re.fullmatch(r'[0-9]{1,10}', marker) is None or not 0 < int(marker) <= _PG_INT_MAX:
        raise _unknown()
    mine = (Notification.user_id == owner.id, Notification.notif_type.in_(NOTIFICATION_KINDS))
    if Notification.query.filter(Notification.id == int(marker), *mine).first() is None:
        raise _unknown()
    Notification.query.filter(Notification.id <= int(marker), Notification.read.isnot(True), *mine) \
        .update({'read': True}, synchronize_session=False)
    owner.unread_notifications = Notification.query.filter(Notification.user_id == owner.id,
                                                           Notification.read.isnot(True)).count()
    return _logged({'type': 'Read', 'actor': activity['actor'], 'object': named})


def _named_conversation(url: str | None, owner: User) -> Conversation:
    """The conversation of the owner's that `url` names (M3's `id`), hidden by them or not."""
    prefix = f'{conversations_url(owner)}/'
    conversation = member_conversation(url[len(prefix):]) if url is not None and url.startswith(prefix) else None
    if conversation is None:
        raise _unknown()
    return conversation


def _read_messages(activity: dict, named: str, owner: User) -> dict:
    address, _, marker = named.partition('#')
    conversation = _named_conversation(address, owner)
    if re.fullmatch(r'[0-9]{1,10}', marker) is None or int(marker) > _PG_INT_MAX or \
            conversation_messages(conversation.id).filter(ChatMessage.id == int(marker)).first() is None:
        raise _unknown()
    mark_read(owner, unread_messages(conversation, owner.id).filter(ChatMessage.id <= int(marker)))
    return _logged({'type': 'Read', 'actor': activity['actor'], 'object': named})


def _accept(activity: dict, owner: User, auth: Authorised) -> dict:
    """A message request accepted (M9)."""
    return _member_state(activity, owner, state=membership.ACTIVE)


def _ignore(activity: dict, owner: User, auth: Authorised) -> dict:
    """A person muted (spec 2026-12-26-c2s-mutes-filters-design F5), else a conversation hidden until its next message
    (M9)."""
    if c2s_mutes.names_person(activity.get('object'), owner):
        return _logged({'type': 'Ignore', 'actor': activity['actor'],
                        'object': c2s_mutes.mute(activity.get('object'), owner)})
    return _member_state(activity, owner, hidden=True)


def _member_state(activity: dict, owner: User, **values) -> dict:
    named = _url(activity.get('object'))
    membership.update_member(_named_conversation(named, owner).id, owner.id, **values)
    return _logged({'type': activity['type'], 'actor': activity['actor'], 'object': named})


# ----------------------------------------------------------------------------------------- blocking and reporting
# (spec 2026-12-20-c2s-block-report-design). Neither is logged with addressing, so no one is served one.

_REASONS_MAX = _NOTE_MAX = 255
_NOT_BLOCKED = {'cannot_block_admin_or_staff': 'You cannot block admin or staff'}


def _named_person(url: str | None, owner: User) -> User:
    person = known_actor(url) if url is not None else None
    person = visible_person(person) if isinstance(person, User) and person.id != owner.id else None
    if person is None:
        raise _unknown()
    return person


def _block(activity: dict, owner: User, auth: Authorised) -> dict:
    """The person the object names, blocked (B3), or the community, server or website (F3). Nobody is told of it, as
    ActivityPub §6.9 asks."""
    if c2s_mutes.blocks_other(activity.get('object')):
        return _logged({'type': 'Block', 'actor': activity['actor'],
                        'object': c2s_mutes.block(activity.get('object'), owner)})
    person = _named_person(_url(activity.get('object')), owner)
    try:
        shared_user.block_another_user(person.id, SRC_API, auth)
    except Exception as error:
        if str(error) not in _NOT_BLOCKED:
            raise
        raise Refused(_NOT_BLOCKED[str(error)], 403) from error
    return _logged({'type': 'Block', 'actor': activity['actor'], 'object': person.public_url()})


def _blocked_person(url: str | None, owner: User) -> User:
    """The person `url` names among those the owner blocks (B4), found by the address the list gives them: one banned
    since is still theirs to unblock."""
    found = next((person for person in _blocked_people(owner) if url in (person.public_url(), person.ap_profile_id)),
                 None) if url is not None else None
    if found is None:
        raise _unknown()
    return found


def _blocked_people(user: User):
    return User.query.join(UserBlock, UserBlock.blocked_id == User.id).filter(UserBlock.blocker_id == user.id,
                                                                              User.deleted.is_(False))


def _flag(activity: dict, owner: User, auth: Authorised) -> dict:
    """A report (B5-B7): of a post, a comment, a person, a community, or a conversation of the owner's, with the
    reasons in `summary` and a note in `content`."""
    reasons, note = (' '.join(html_to_text(value).split()) if isinstance(value, str) else ''
                     for value in (activity.get('summary'), activity.get('content')))
    if not reasons:
        raise Refused('Say why in summary')
    if len(note) > _NOTE_MAX:
        raise Refused(f'The note is over {_NOTE_MAX} characters')
    named = _url(activity.get('object'))
    _report(named, reasons[:_REASONS_MAX], note, activity, owner, auth)
    return _logged({'type': 'Flag', 'actor': activity['actor'], 'object': named})


def _report(named: str | None, reasons: str, note: str, activity: dict, owner: User, auth: Authorised) -> None:
    told = addressees(activity)

    def forward(person: User | None) -> bool:   # B7: their server is told only when the report is addressed to them
        return person is not None and any(url in told for url in (person.public_url(), person.ap_profile_id) if url)

    if named is not None and named.startswith(f'{conversations_url(owner)}/'):
        conversation = _named_conversation(named, owner)
        report_conversation(conversation, owner, reasons, note,
                            any(forward(person) for person in conversation.members if person.id != owner.id))
        return
    row = find_liked_object(named)
    if row is not None:
        row = _seen_object(named, owner)
        report = shared_post.report_post if isinstance(row, Post) else shared_reply.report_reply
        report(row, {'reason': reasons, 'description': note, 'report_remote': forward(row.author)}, SRC_API, auth)
        return
    target = _follow_target(named, owner)
    if isinstance(target, Community):
        shared_community.report_community(target, owner, reasons, note)
    else:
        _report_person(target, reasons, note, forward(target), auth)


def _report_person(person: User, reasons: str, note: str, forward: bool, auth: Authorised) -> None:
    """A person the moderators already assessed is answered as reported, as the website answers it, and no report is
    made."""
    if person.reports != -1:
        shared_user.report_user(person, reasons, note, SRC_API, auth, forward)


# ------------------------------------------------------------------------------------------------- editing


def _names_text(obj: dict) -> bool:
    """Whether the object carries text at all: what `_text` reads, present (spec 2026-12-20-c2s-edit-design E2)."""
    source = obj.get('source')
    content_map = obj.get('contentMap')
    return (isinstance(source, dict) and source.get('mediaType') in ('text/markdown', 'text/plain')
            and isinstance(source.get('content'), str)) or isinstance(obj.get('content'), str) or \
        (isinstance(content_map, dict) and len(content_map) == 1)


def _edited_language(obj: dict, kept: int | None) -> int | None:
    """The language a single `contentMap` entry names, if known here; else the stored one (E2)."""
    content_map = obj.get('contentMap')
    if isinstance(content_map, dict) and len(content_map) == 1:
        language = Language.query.filter(func.lower(Language.code) == next(iter(content_map)).lower()).first()
        if language is not None:
            return language.id
    return kept


def _edited_link(obj: dict, kept: str | None) -> str | None:
    """The post's link after the edit (E2): `attachment`'s first Link when it is present (none when it holds none),
    else `url` when it is present (none when null or blank), else the stored one."""
    if 'attachment' in obj:
        return _link({'attachment': obj['attachment']})
    if 'url' in obj:
        return _link({'url': obj['url']})
    return kept


def _warning(obj: dict, kept: str | None) -> str | None:
    """The content warning `summary` names, a blank one none; `kept` when it names none. As the website's form, at most
    CONTENT_WARNING_MAX characters."""
    if 'summary' not in obj:
        return kept
    warning = (obj['summary'] if isinstance(obj['summary'], str) else '').strip() or None
    if warning is not None and len(warning) > CONTENT_WARNING_MAX:
        raise Refused(f'Validation failed: Content warning is longer than {CONTENT_WARNING_MAX} characters')
    return warning


def _edited_text(obj: dict, kept: str) -> str:
    text = _text(obj) if _names_text(obj) else kept
    if not text.strip():
        raise Refused("Validation failed: Text can't be blank")
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    return text


def _own_message(url, owner: User) -> ChatMessage | None:
    if not isinstance(url, str):
        return None
    return ChatMessage.query.filter_by(ap_id=url, sender_id=owner.id, deleted=False).first()


def _update(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner edits a post, comment or direct message of theirs (spec 2026-12-20-c2s-edit-design E1-E5): the
    fields the object names replace the stored ones, through the shared actions, which federate the edit."""
    obj = activity.get('object')
    if isinstance(obj, dict) and obj.get('type') in PERSON_TYPES:
        return _updated_person(activity, obj, owner)
    if isinstance(obj, dict) and obj.get('type') == 'Feed':   # G9 of the feeds spec
        feed = _feed_named(_url(obj.get('id')), owner)
        if feed is None:
            raise _unknown()
        feed = c2s_feeds.edit(obj, feed, owner, _feed_communities(obj, owner), auth)
        return _logged({'type': 'Update', 'actor': activity['actor'], 'object': _feed_result(feed, owner)})
    if c2s_mutes.is_filter(obj):   # F7
        return _logged({'type': 'Update', 'actor': activity['actor'], 'object': c2s_mutes.update_filter(obj, owner)})
    if not isinstance(obj, dict) or obj.get('type') not in OBJECT_TYPES:
        raise Refused('an Update needs a Note, Article or Page')
    _refuse_other_actor(obj, 'attributedTo', owner)
    named = _url(obj.get('id'))
    message = _own_message(named, owner)
    if message is not None:
        return _edited_message(activity, obj, message, owner)
    row = _seen_object(named, owner)
    if row.user_id != owner.id:
        raise Refused('This action is not allowed', 403)
    warning = _warning(obj, row.content_warning)
    if isinstance(row, PostReply):
        text = _edited_text(obj, row.body or '')
        shared_reply.edit_reply({'body': text, 'notify_author': row.notify_author, 'distinguished': row.distinguished,
                                 'language_id': _edited_language(obj, row.language_id), 'content_warning': warning},
                                row, row.post, SRC_API, auth)
    else:
        link = _edited_link(obj, row.url)
        if link != row.url and row.type not in (POST_TYPE_ARTICLE, POST_TYPE_LINK):
            raise Refused("Validation failed: This post's link can't be changed")
        if link is None and row.url:   # the shared action keeps a link it is not given, as the website's edit does
            raise Refused("Validation failed: This post's link can't be removed")
        text = _text(obj) if _names_text(obj) else (row.body or '')
        if link is None:
            text = _edited_text(obj, row.body or '')
        elif len(text) > MAX_CHARACTERS:
            raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
        if 'name' in obj:
            if not isinstance(obj['name'], str) or not obj['name'].strip():
                raise Refused("Validation failed: Title can't be blank")
            title = ' '.join(obj['name'].split())[:TITLE_MAX]
        elif is_local_microblogs(row.community) and _names_text(obj):   # a microblog post's title is its text's
            title = _title({}, text)
        else:
            title = row.title
        kind = POST_TYPE_LINK if row.type == POST_TYPE_ARTICLE and link else row.type
        nsfw = obj['sensitive'] is True if 'sensitive' in obj else row.nsfw
        shared_post.edit_post({'title': title, 'body': text, 'url': link, 'nsfw': nsfw,
                               'ai_generated': row.ai_generated, 'notify_author': row.notify_author,
                               'language_id': _edited_language(obj, row.language_id), 'content_warning': warning},
                              row, kind, SRC_API, auth=auth)
    db.session.expire(row)
    created = create_activity_of(row)   # addressed as the object is, so served only to its readers (E5)
    served = {'type': 'Update', 'actor': activity['actor'],
              'object': {**created['object'], 'updated': utc_z(row.edited_at)},
              **{field: created[field] for field in _SERVED_ADDRESS_FIELDS}}   # create_activity_of sets all three
    return _logged(served)


def _profile_text(obj: dict, key: str, limit: int, what: str) -> str | None:
    """`obj[key]` as text, trimmed, when present; None when absent. A null is refused: a partial update removes no
    property (spec 2026-12-23-c2s-profiles-design P6, w3c/activitypub#477)."""
    if key not in obj:
        return None
    value = obj[key]
    if not isinstance(value, str):
        raise Refused(f"Validation failed: {what} must be text", 400)
    value = value.strip()
    if len(value) > limit:
        raise Refused(f"Validation failed: {what} is longer than {limit} characters", 400)
    return value


def _profile_picture(obj: dict, owner: User) -> File | None:
    """The owner's upload an `icon` names (U9), else None when there is no `icon`; refused when it names anything
    else, or is null (P6)."""
    if 'icon' not in obj:
        return None
    icon = obj['icon']
    if icon is None:
        raise Refused('Validation failed: icon must be a picture', 400)
    if isinstance(icon, dict) and icon.get('type') != 'Image':
        raise Refused('Validation failed: icon must be an Image', 400)
    file = c2s_media.own_upload(owner, icon)
    if file is None:
        raise Refused('Validation failed: a picture is not yours or not there', 400)
    return file


def _updated_person(activity: dict, obj: dict, owner: User) -> dict:
    """The owner's own display name, about text (P6) and picture (U9), as `update_credentials` saves and federates them: what the
    object names replaces the stored, the rest stays."""
    if _url(obj.get('id')) != owner.public_url():
        raise Refused('This action is not allowed', 403)
    name = _profile_text(obj, 'name', PROFILE_NAME_MAX, 'Display name')
    source = obj.get('source')
    if 'source' in obj and not isinstance(source, dict):
        raise Refused('Validation failed: source must be an object', 400)
    if isinstance(source, dict) and source.get('mediaType') == 'text/markdown':
        about = _profile_text(source, 'content', PROFILE_ABOUT_MAX, 'About text')
    elif 'summary' in obj:
        if not isinstance(obj['summary'], str):
            raise Refused('Validation failed: About text must be text', 400)
        about = _profile_text({'summary': html_text(obj['summary'])}, 'summary', PROFILE_ABOUT_MAX, 'About text')
    else:
        about = None
    picture = _profile_picture(obj, owner)
    upload = c2s_media.as_upload(picture) if picture is not None else None   # read before anything changes
    if upload is not None:   # U9: as the website's avatar upload makes one, the upload then gone; first, so that a
        if not replace_avatar(owner, upload):   # picture refused here leaves the text unchanged too
            raise Refused('Validation failed: the picture could not be made a profile picture', 422)
        process_file_delete(picture.source_url, owner.id)
    set_profile_text(owner, name, about)
    federate_profile(owner)   # out to their followers' servers, as the website's and the Mastodon API's edits
    person = person_item(owner, owner)
    if owner.ban_posts:   # the log serves it publicly: a silenced person's about text stays unpublished, as their actor's
        person.pop('source')
    return _logged({'type': 'Update', 'actor': activity['actor'], 'object': person,
                    'to': [PUBLIC], 'cc': [owner.followers_url()]})


def _edited_message(activity: dict, obj: dict, message: ChatMessage, owner: User) -> dict:
    """A direct message's new text, as the alpha API's put_private_message writes and federates it (E2, E4)."""
    text = _edited_text(obj, message.body or '')
    recipient = db.session.get(User, message.recipient_id) if message.recipient_id else None
    refusal = may_message(owner, recipient) if recipient is not None else None
    if refusal:   # an edit reaches the recipient as a message does (E3): a block stops it
        raise Refused(refusal[0].get_json()['error'], refusal[1])
    base = object_base(message)
    message.body = text = canonicalise_text(text, base)
    message.body_html = markdown_to_html(text, link_base=base)
    message.edited_at = utcnow()
    db.session.commit()
    update_message(message)
    to = [recipient.public_url()] if recipient is not None else []   # its recipient alone, whatever the client says
    note = {'type': 'Note', 'id': message.ap_id, 'attributedTo': owner.public_url(), 'content': message.body_html,
            'to': to, 'updated': utc_z(message.edited_at)}
    return _logged({'type': 'Update', 'actor': activity['actor'], 'object': note, 'to': to})


# ------------------------------------------------------------------------ boosts and saves (C2S stage 22, B1, S1)


def _boosted_post(url, owner: User) -> Post:
    """The post a boost names, if the owner may open it; a comment is refused (B1: posts only, as the website)."""
    row = _seen_object(url, owner)
    if not isinstance(row, Post):
        raise Refused('Only posts can be boosted')
    return row


def _announce(activity: dict, owner: User, auth: Authorised) -> dict:
    """B1: the owner boosts a post, through the website's own boost, which records it once and federates it."""
    post = _boosted_post(_url(activity.get('object')), owner)
    if not shared_post.may_boost(owner, post):
        raise Refused('This post cannot be boosted', 403)
    shared_post.boost_post(post.id, SRC_API, auth)
    return _logged(_served(activity, post.ap_id))


def _saved_row(activity: dict, owner: User):
    if _url(activity.get('target')) != bookmarks_url(owner):
        raise Refused('unsupported target')
    return _seen_object(_url(activity.get('object')), owner)


def _private(activity: dict, named: str, owner: User) -> dict:
    """A save as it is logged: type, actor, object and target, with no addressing, so that its id is served to no one
    (`activities_json` answers 404) and nothing is delivered (S1)."""
    return _logged({'type': activity['type'], 'actor': activity['actor'], 'object': named,
                    'target': bookmarks_url(owner)})


def _filled(activity: dict, owner: User) -> dict | None:
    """G11 of the feeds spec: an Add or Remove whose target is a feed puts the community it names into the feed or
    takes it out, logged with no addressing; None when the target is not a feed."""
    if _url(activity.get('target')) == bookmarks_url(owner):
        return None
    feed = _feed_named(_url(activity.get('target')), owner)
    if feed is None:
        return None
    community = known_actor(_url(activity.get('object'))) if isinstance(_url(activity.get('object')), str) else None
    community = seen_community(owner, community.id) if isinstance(community, Community) else None
    if community is None:
        raise _unknown()
    c2s_feeds.fill(feed, community, owner, activity['type'] == 'Add')
    return _logged({'type': activity['type'], 'actor': activity['actor'], 'object': community.public_url(),
                    'target': feed.public_url()})


def _add(activity: dict, owner: User, auth: Authorised) -> dict:
    """S1: the owner saves a post or comment; a second save changes nothing."""
    if (filled := _filled(activity, owner)) is not None:
        return filled
    row = _saved_row(activity, owner)
    if not _is_saved(row, owner):
        if isinstance(row, Post):
            shared_post.bookmark_post(row.id, SRC_API, auth)
        else:
            shared_reply.bookmark_reply(row.id, SRC_API, auth)
    return _private(activity, row.ap_id, owner)


def _remove(activity: dict, owner: User, auth: Authorised) -> dict:
    """S1: the owner unsaves a post or comment; one not saved changes nothing."""
    if (filled := _filled(activity, owner)) is not None:
        return filled
    row = _saved_row(activity, owner)
    if _is_saved(row, owner):
        if isinstance(row, Post):
            shared_post.remove_bookmark_post(row.id, SRC_API, auth)
        else:
            shared_reply.remove_bookmark_reply(row.id, SRC_API, auth)
    return _private(activity, row.ap_id, owner)


def _is_saved(row, owner: User) -> bool:
    if isinstance(row, Post):
        return db.session.query(PostBookmark.id).filter_by(user_id=owner.id, post_id=row.id).first() is not None
    return db.session.query(PostReplyBookmark.id).filter_by(user_id=owner.id, post_reply_id=row.id).first() is not None


def reader_state(obj, owner: User) -> dict:
    """What the owner may do with a post or comment they read, and has done (V1, B3, S1): `downvotable`,
    `downvoted` and `saved`; for a post also `boostable` and `boosted`, and for a poll `voted`, `votable` and
    `localOnly` (Q1 of the polls spec)."""
    post = obj if isinstance(obj, Post) else obj.post
    banned = _banned_from(owner)
    state = {'downvotable': can_downvote(owner, post.community, banned), 'downvoted': _vote_effect(obj, owner) == -1,
             'saved': _is_saved(obj, owner)}
    if isinstance(obj, Post):
        state['boostable'] = shared_post.may_boost(owner, obj)
        state['boosted'] = db.session.query(PostBoost.id).filter_by(user_id=owner.id, post_id=obj.id).first() is not None
        state.update(c2s_polls.poll_state(obj, owner))   # Q1 of the polls spec
    return state


def _create_poll(activity: dict, obj: dict, owner: User, auth: Authorised) -> dict:
    """Q4 of the polls spec: a `Question` to one community makes a poll post through the shared post, as the website's
    and the Mastodon API's do; its choices, duration and localOnly read by c2s_polls.poll_input."""
    if _link(obj) is not None or obj.get('attachment') or obj.get('image'):
        raise c2s_polls.Refused('A poll has no link or pictures', 400)
    recipients = addressees(activity, obj)
    followers = owner.followers_url()
    others = [url for url in recipients if url not in _PUBLIC_NAMES and url != followers]
    community = _open_community(known_actor(others[0])) if len(others) == 1 and followers not in recipients else None
    if community is None:
        raise c2s_polls.Refused('A poll goes to a community', 400)
    if not isinstance(obj.get('name'), str) or not obj['name'].strip():
        raise c2s_polls.Refused("Validation failed: Title can't be blank", 400)
    text = _text(obj)
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    fields = {'title': _title(obj, text), 'body': text, 'url': None, 'nsfw': obj.get('sensitive') is True,
              'language_id': _language_id(obj), 'notify_author': True, 'ai_generated': False,
              'visibility': VISIBILITY_PUBLIC, 'content_warning': _warning(obj, None),
              'poll': c2s_polls.poll_input(obj)}
    _uid, row = shared_post.make_post(fields, community, POST_TYPE_POLL, SRC_API, auth)
    return _created(row)


def _poll_vote(activity: dict, obj: dict, post: Post, owner: User, auth: Authorised) -> dict:
    """Q2 of the polls spec: the owner's vote, logged without addressing (served to no one; the shared vote federates
    it); its `result` the poll, which post_outbox renders as the owner now reads it."""
    c2s_polls.vote(post, obj['name'], owner, auth)
    logged = _logged({'type': 'Create', 'actor': activity['actor'],
                      'object': {'type': 'Note', 'attributedTo': owner.public_url(), 'name': obj['name'],
                                 'inReplyTo': post.ap_id}})
    return {**logged, 'result': post}


def _banned_from(owner: User) -> list[int]:
    """The communities the owner is banned from, read once a request (a page of 50 items asks for each)."""
    memo = g.setdefault('c2s_banned_from', {})
    if owner.id not in memo:
        memo[owner.id] = communities_banned_from(owner.id)
    return memo[owner.id]


_HANDLERS = {'Create': _create, 'Like': _vote, 'Dislike': _vote, 'Follow': _follow, 'Delete': _delete, 'Read': _read,
             'Update': _update, 'Accept': _accept, 'Ignore': _ignore, 'Block': _block, 'Flag': _flag,
             'Announce': _announce, 'Add': _add, 'Remove': _remove}


def _scope_of(activity: dict, owner: User) -> tuple[str, dict | None]:
    kind = activity.get('type')
    if kind == 'Undo':
        undone = _undone(activity, owner)
        if undone['type'] == 'Ignore' and c2s_mutes.undoes_mute(undone.get('object'), owner):
            return 'write:mutes', undone   # F5
        return SCOPES[undone['type']], undone
    if kind not in _HANDLERS:
        raise Refused('unsupported activity')
    obj = activity.get('object')
    if kind == 'Ignore' and c2s_mutes.names_person(obj, owner):
        return 'write:mutes', None   # F5, as the Mastodon API's mute
    if (kind in ('Create', 'Update') and c2s_mutes.is_filter(obj)) or \
            (kind == 'Delete' and c2s_mutes.own_filter(owner, obj) is not None):
        return 'write:filters', None   # F7, as the Mastodon API's filters
    if kind == 'Update' and isinstance(activity.get('object'), dict) and activity['object'].get('type') in PERSON_TYPES:
        return 'write:accounts', None   # the owner's profile (P6), as update_credentials
    if kind in ('Add', 'Remove') and _url(activity.get('target')) != bookmarks_url(owner):
        return 'write:statuses', None   # G11: filling a feed, as the owner's other writes of their own things
    return SCOPES[kind], None


def _answer(activity: dict):
    if '@context' not in activity:
        activity = {'@context': default_context(), **activity}
    response = jsonify(activity)
    response.status_code = 201
    response.content_type = 'application/activity+json'
    response.headers['Location'] = activity['id']
    response.headers['Cache-Control'] = 'no-store'
    return response


def post_outbox(owner: User, render):
    """An activity from the owner's client (spec §2), to the outbox of `owner` (routes.post_outbox finds them, and
    require_oauth has checked the token): checked, carried out through the shared actions, answered 201 with its id
    in `Location`. `render` is routes.readers_create, which draws a vote's `result`, the poll as the owner now reads
    it (Q2 of the polls spec); passed down, as routes imports this module."""
    if owner.id != g.oauth_user.id:
        return jsonify({'error': 'This outbox is not yours'}), 403
    if request.mimetype not in MEDIA_TYPES:
        return jsonify({'error': 'Send application/activity+json'}), 415
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'The body is not a JSON object'}), 400
    auth = Authorised(owner)
    try:
        activity = as_activity(body, owner)
        scope, undone = _scope_of(activity, owner)
        if not covers(g.oauth_token.scope, scope):
            return insufficient_scope(scope)
        done = _undo(activity, undone, owner, auth) if undone is not None else \
            _HANDLERS[activity['type']](activity, owner, auth)
    except (Refused, MediaRefused, c2s_mutes.Refused, c2s_polls.Refused, c2s_feeds.Refused) as refused:
        db.session.rollback()
        return jsonify({'error': str(refused)}), refused.status
    except Exception as error:   # a shared action's abort or refusal (app.mastodon.errors)
        return failure(error)
    if isinstance(done.get('result'), Post):
        done['result'] = render(done['result'], owner)['object']
    return _answer(done)


# ------------------------------------------------------------------------------------------- reading the outbox


def reads_own_outbox(user: User):
    """Whether this GET of `user`'s outbox is its owner's, with a Bearer token covering `read:statuses` (spec §3):
    True for the owner's, False for anyone else's or none (another scheme is a peer's business, as before), or the
    refusal of a token that does not check out (401) or of the owner's without the scope (403)."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return False
    token = bearer_token()
    if token is None:
        return _invalid_token()
    if token.user_id != user.id:
        return False
    if not covers(token.scope, 'read:statuses'):
        return insufficient_scope('read:statuses')
    record_use(token)
    return True


def invalid_token():
    return _invalid_token()


def _invalid_token():
    response = jsonify({'error': 'The access token is invalid'})
    response.headers['WWW-Authenticate'] = 'Bearer error="invalid_token"'
    return response, 401


# -------------------------------------------------------------------------------------------- reading the inbox


def inbox_reader_refused(user: User):
    """None when this GET of `user`'s inbox is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-19-c2s-inbox-read-design I5), else the refusal: 401 for no token or one that does not check out, secure
    mode's own refusal or 403 for anyone else's token, 403 for the owner's without the scope."""
    if bearer_credentials(request.headers.get('Authorization')) is None or (token := bearer_token()) is None:
        return _invalid_token()
    if token.user_id != user.id:
        return bearer_read_refused() or (jsonify({'error': "This token cannot read another person's inbox"}), 403)
    if not covers(token.scope, 'read:statuses'):
        return insufficient_scope('read:statuses')
    record_use(token)
    g.oauth_user = user   # the feed sources read the viewer from here, as on the Mastodon API's routes
    return None


def inbox_page(user: User, size: int) -> tuple[list, str | None, bool]:
    """One page of the owner's inbox (I2, I3): its rows newest first, at most `size`, each once; the `max_id` it
    continues from (None for the first page); and whether older rows remain. Each source gives its own top `size + 1`
    past the cursor, which together hold the top of their union, since no source repeats a row."""
    cursor = bound(request.args.get('max_id', ''), lambda row: readable(row, user.id))
    window = Window(max_id=cursor, since_id=None, min_id=None, limit=size + 1)
    rows = sorted((row for source in timelines.inbox_sources() for row in page([source], window)),
                  key=lambda row: (posted(row), kind_of(row), row.id), reverse=True)
    seen, unique = set(), []
    for row in rows:
        if (kind_of(row), row.id) not in seen:
            seen.add((kind_of(row), row.id))
            unique.append(row)
    return unique[:size], request.args['max_id'] if cursor is not None else None, len(unique) > size


# -------------------------------------------------------------------------------------------- reading what one liked


def liked_reader_refused(user: User):
    """For a GET of `user`'s liked collection with a Bearer token (spec 2026-12-19-c2s-liked-read-design L5): None when
    the token is the owner's and covers `read:favourites`, else the refusal: 401 for one that does not check out,
    secure mode's own refusal or 403 for anyone else's, 403 for the owner's without the scope. Without a Bearer the
    route keeps its public count and never calls this."""
    return _owner_reader_refused(user, 'read:favourites', 'likes')


def owner_reader_refused(user: User, scope: str, what: str):
    """None when this read is `user`'s own with `scope`, else the refusal (the owner reads' one check)."""
    return _owner_reader_refused(user, scope, what)


def _owner_reader_refused(user: User, scope: str, what: str):
    if (token := bearer_token()) is None:
        return _invalid_token()
    if token.user_id != user.id:
        return bearer_read_refused() or (jsonify({'error': f"This token cannot read another person's {what}"}), 403)
    if not covers(token.scope, scope):
        return insufficient_scope(scope)
    record_use(token)
    return None


_LIKED_CURSOR = re.compile(r'^(\d{1,20})-([pc])(\d{1,12})$')
_EPOCH = datetime(1970, 1, 1)
_LIKED_KINDS = ((PostVote, PostVote.post_id, Post, 'p'), (PostReplyVote, PostReplyVote.post_reply_id, PostReply, 'c'))


def liked_cursor(when: datetime, kind: str, vote_id: int) -> str:
    """The `max_id` after a liked item (L2): the vote's time in microseconds, its kind and its row."""
    return f"{(when - _EPOCH) // timedelta(microseconds=1)}-{kind}{vote_id}"


def liked_page(user: User, size: int) -> tuple[list[tuple[datetime, str, int, str]], str | None, bool]:
    """One page of the owner's likes (L2, L3): (time, kind, vote id, object id) newest first, at most `size`; the
    cursor it continues from (None for the first page); and whether older likes remain. Deleted objects, and comments
    on deleted posts, are left out. Order is (time, kind, row), a post before a comment at the same time; a vote with
    no recorded time counts as the earliest."""
    rows, cursor, more = _dated_page(_LIKED_KINDS, user, size, lambda row: row.effect > 0)
    return [(when, kind, row_id, target.ap_id) for when, kind, row_id, target in rows], cursor, more


_SAVED_KINDS = ((PostBookmark, PostBookmark.post_id, Post, 'p'), (PostReplyBookmark, PostReplyBookmark.post_reply_id,
                                                                    PostReply, 'c'))


def saved_page(user: User, size: int) -> tuple[list, str | None, str | None]:
    """One page of the owner's saves (S2), as `liked_page` pages likes: the posts and comments saved, newest first;
    the cursor it continues from; and the next page's cursor, if older saves remain. A save the owner may no longer
    open (its post unpublished, hidden here, or in a private community they left) is left out, as the reads leave it
    out; the next cursor is the last save's on the page, shown or not, so paging still moves on."""
    rows, cursor, more = _dated_page(_SAVED_KINDS, user, size, None)
    following = liked_cursor(*rows[-1][:3]) if more else None
    return [saved for *_, saved in rows if readable(saved, user.id)], cursor, following


def _dated_page(kinds, user: User, size: int, condition) -> tuple[list, str | None, bool]:
    """A keyset page of the owner's rows of `kinds` (each (row model, its object's column, the object's model, a
    letter)), newest first, with the cursor of L2: (time, kind, row id, object), the cursor continued from, and whether
    older rows remain. Deleted objects, and comments on deleted posts, are left out; `condition` narrows the rows."""
    found = _LIKED_CURSOR.fullmatch(request.args.get('max_id', ''))
    after = None
    if found is not None:
        after = (_EPOCH + timedelta(microseconds=int(found.group(1))), found.group(2), int(found.group(3)))
    rows = []
    for row_model, object_id, model, kind in kinds:
        when = func.coalesce(row_model.created_at, _EPOCH)
        query = (db.session.query(when, row_model.id, model).join(model, model.id == object_id)
                 .filter(row_model.user_id == user.id, model.deleted.isnot(True)))
        if condition is not None:
            query = query.filter(condition(row_model))
        if model is PostReply:   # nor a comment on a deleted post (L3)
            query = query.join(Post, Post.id == PostReply.post_id).filter(Post.deleted.isnot(True))
        if after is not None:
            at, after_kind, after_id = after
            if kind == after_kind:
                query = query.filter((when < at) | ((when == at) & (row_model.id < after_id)))
            else:   # 'p' sorts above 'c' at one time
                query = query.filter(when < at if kind == 'p' else when <= at)
        rows += [(row[0], kind, row[1], row[2]) for row in query.order_by(when.desc(), row_model.id.desc()).limit(size + 1)]
    rows.sort(key=lambda row: (row[0], row[1] == 'p', row[2]), reverse=True)
    return rows[:size], request.args['max_id'] if after is not None else None, len(rows) > size


def saves_reader_refused(user: User):
    """For a GET of `user`'s saves (S2): as liked_reader_refused, with `read:bookmarks`."""
    return _owner_reader_refused(user, 'read:bookmarks', 'saves')


# ---------------------------------------------------------------------------------------- reading whom one follows


def following_reader_refused(user: User):
    """For a GET of `user`'s following collection with a Bearer token (spec 2026-12-19-c2s-following-read-design F5):
    as liked_reader_refused, with `read:follows`."""
    return _owner_reader_refused(user, 'read:follows', 'follows')


_FOLLOWING_CURSOR = re.compile(r'^([uc])(\d{1,12})$')


def following_page(user: User, size: int) -> tuple[list[tuple[str, int, str]], str | None, bool]:
    """One page of whom the owner follows (F2-F4): (kind, key, actor id), at most `size`, the people first by their
    follow row, newest first, then the communities by community; the cursor it continues from (None for the first
    page); and whether more remain. Accepted follows and memberships only, local-only ones included."""
    found = _FOLLOWING_CURSOR.fullmatch(request.args.get('max_id', ''))
    after_kind, after_key = (found.group(1), int(found.group(2))) if found is not None else (None, None)
    rows = []
    if after_kind != 'c':
        people = (db.session.query(UserFollower.id, User).join(User, User.id == UserFollower.remote_user_id)
                  .filter(UserFollower.local_user_id == user.id, UserFollower.is_inward.is_(False),
                          UserFollower.is_accepted.is_(True), User.banned.isnot(True), User.deleted.isnot(True)))
        if after_kind == 'u':
            people = people.filter(UserFollower.id < after_key)
        rows += [('u', key, person.public_url()) for key, person in
                 people.order_by(UserFollower.id.desc()).limit(size + 1)]
    if len(rows) <= size:
        communities = (db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id)
                       .filter(CommunityMember.user_id == user.id, CommunityMember.is_banned.isnot(True),
                               Community.banned.isnot(True), Community.ap_deleted_at.is_(None)))
        if after_kind == 'c':
            communities = communities.filter(Community.id < after_key)
        rows += [('c', community.id, community.public_url()) for community in
                 communities.order_by(Community.id.desc()).limit(size + 1 - len(rows))]
    return rows[:size], request.args['max_id'] if found is not None else None, len(rows) > size


def following_cursor(kind: str, key: int) -> str:
    """The `max_id` after a following item (F2)."""
    return f"{kind}{key}"


# ------------------------------------------------------------------------------------------- reading communities


_SEARCH_LIMIT = 100


def communities_reader_refused(user: User, scope: str):
    """None when this GET of one of `user`'s community reads is its owner's, with a Bearer token covering `scope`
    (spec 2026-12-20-c2s-communities-read-design K6: `read:follows` for the joined list and the directory,
    `read:statuses` for a community's posts), else the refusal, as the other owner reads'."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, scope, 'communities')
    if refused is None:
        g.oauth_user = user   # the post sources read the viewer from here (K5), as the inbox's do
    return refused


def _int_arg(name: str) -> int | None:
    value = request.args.get(name, '')
    return int(value) if value.isdigit() and 0 < int(value) <= _PG_INT_MAX else None


def joined_communities_page(user: User, size: int) -> tuple[list[Community], int | None, bool]:
    """One page of the communities the owner joined (K3): what F3 holds of communities, by title (case ignored) then
    id, at most `size`; the community id it continues after (None for the first page); and whether more remain."""
    title = func.lower(Community.title)
    query = (db.session.query(Community).join(CommunityMember, CommunityMember.community_id == Community.id)
             .filter(CommunityMember.user_id == user.id, CommunityMember.is_banned.isnot(True),
                     Community.banned.isnot(True), Community.ap_deleted_at.is_(None)))
    after = _int_arg('max_id')
    cursor = query.filter(Community.id == after).first() if after is not None else None
    if cursor is not None:
        at = cursor.title.lower()
        query = query.filter((title > at) | ((title == at) & (Community.id > cursor.id)))
    rows = query.order_by(title, Community.id).limit(size + 1).all()
    return rows[:size], cursor.id if cursor is not None else None, len(rows) > size


def visible_communities(user: User):
    """The communities this server knows that the owner may see (K4), by the alpha API's community-list gates for a
    signed-in person (app.api.alpha.utils.community.get_community_list): not banned; a private one only to a member;
    local-only ones as the owner may see them; not one they are banned from, nor one on an instance or of a community
    they blocked; NSFW, NSFL and AI-generated ones only when their settings show them."""
    member_of = db.session.query(CommunityMember.community_id).filter(CommunityMember.user_id == user.id,
                                                                      CommunityMember.is_banned.isnot(True))
    query = Community.query.filter(Community.banned.isnot(True),
                                   (Community.private.isnot(True)) | Community.id.in_(member_of))
    query = without_local_only_actors(query, Community, visible=True)
    for excluded, column in ((communities_banned_from(user.id), Community.id),
                             (blocked_or_banned_instances(user.id), Community.instance_id),
                             (blocked_communities(user.id), Community.id)):
        if excluded:
            query = query.filter(column.not_in(excluded))
    for setting, column in ((user.hide_nsfw, Community.nsfw), (user.hide_nsfl, Community.nsfl),
                            (user.hide_gen_ai, Community.ai_generated)):
        if setting == 1:
            query = query.filter(column.isnot(True))
    return query


def directory_search() -> str:
    """The directory's `q` (K4), cut to its limit, without surrounding spaces."""
    return request.args.get('q', '')[:_SEARCH_LIMIT].strip()


def directory_page(user: User, size: int) -> tuple[list[Community], int | None, bool]:
    """One page of the directory (K4): the communities the owner may see, matching `q` when given, most members first
    then id, at most `size`; the community id it continues after (None for the first page); whether more remain."""
    members = func.coalesce(Community.total_subscriptions_count, 0)
    query = visible_communities(user)
    if text := directory_search():
        pattern = '%' + text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        query = query.filter(Community.title.ilike(pattern, escape='\\') | Community.name.ilike(pattern, escape='\\')
                             | Community.ap_id.ilike(pattern, escape='\\'))
    after = _int_arg('max_id')
    cursor = query.filter(Community.id == after).first() if after is not None else None
    if cursor is not None:
        count = cursor.total_subscriptions_count or 0
        query = query.filter((members < count) | ((members == count) & (Community.id < cursor.id)))
    rows = query.order_by(members.desc(), Community.id.desc()).limit(size + 1).all()
    return rows[:size], cursor.id if cursor is not None else None, len(rows) > size


def seen_community(user: User, community_id: int) -> Community | None:
    """The community `community_id` when the owner may see it (K5: K4's gates), else None (a 404)."""
    if not 0 < community_id <= _PG_INT_MAX:
        return None
    return visible_communities(user).filter(Community.id == community_id).first()


def is_joined(user: User, community: Community) -> bool:
    """Whether the owner belongs to `community` (K2 `joined`): a membership they are not banned from."""
    return db.session.query(CommunityMember.user_id).filter(CommunityMember.user_id == user.id,
                                                       CommunityMember.community_id == community.id,
                                                       CommunityMember.is_banned.isnot(True)).first() is not None


def community_posts_page(user: User, community: Community, size: int) -> tuple[list, str | None, bool]:
    """One page of a community's posts as the owner is shown them (K5), newest first, at most `size`; the `max_id` it
    continues from (None for the first page); and whether older posts remain. The inbox's paging over the Mastodon
    API's list source for the community."""
    return _posts_page(user, timelines.community_sources(community.id), size)


# ------------------------------------------------------------- reading a person (spec 2026-12-23-c2s-profiles-design)


def media_reader_refused(user: User):
    """None when this GET of `user`'s `uploadMedia` or an upload of theirs is its owner's, with a Bearer token covering
    `write:media` (spec 2026-12-23-c2s-media-upload-design U2, U4, U10), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    return _owner_reader_refused(user, c2s_media.SCOPE, 'uploads')


def person_reader_refused(user: User):
    """None when this GET of one of `user`'s person reads is its owner's, with a Bearer token covering `read:statuses`
    (P5, as stage 6's K6), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'person')
    if refused is None:
        g.oauth_user = user   # the post and comment listings read the viewer from here
    return refused


def search_reader_refused(user: User):
    """None when this GET of `user`'s search is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-24-c2s-sort-search-design R3, as the person reads' P5), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'search')
    if refused is None:
        g.oauth_user = user   # the post listing reads the viewer from here
    return refused


def seen_person(url) -> User | None:
    """The person the `id` argument names (P2), as this server knows them, or None: unknown here, deleted, banned, a
    community, or hidden on this storefront from a signed-in person. Never fetched."""
    found = known_actor(url) if isinstance(url, str) and url else None
    if not isinstance(found, User) or found.deleted or found.banned or hidden_here(found, True):
        return None
    return found


def person_item(owner: User, person: User) -> dict:
    """`person` as the owner reads them (P2): their names, about text, this server's copies of their picture and cover
    (M2), their page on the owner's domain, and the addresses of their posts and comments; for the owner's own person,
    the about text's Markdown too."""
    base = reader_media.reader_base(owner)
    item = {'type': 'Service' if person.bot else 'Person', 'id': person.public_url(),
            'preferredUsername': person.user_name, 'url': f'{base}/u/{person.link()}',
            'posts': person_posts_url(owner, person), 'comments': person_comments_url(owner, person)}
    if person.title:
        item['name'] = person.title
    if person.about_html and not (person.is_local() and person.ban_posts):   # as the actor document (silenced)
        item['summary'] = person.about_html
    for key, file in (('icon', person.avatar if person.avatar_id is not None else None),
                      ('image', person.cover if person.cover_id is not None else None)):
        if (image := reader_media.reader_image(file, base)) is not None:
            item[key] = image
    if person.id == owner.id:
        item['source'] = {'content': person.about or '', 'mediaType': 'text/markdown'}
    return item


def person_posts_page(user: User, person: User, size: int) -> tuple[list, str | None, bool]:
    """One page of `person`'s posts as the owner is shown them (P3), newest first: the shared listing of a person's
    posts, their profile privacy binding the owner, as the website's profile shows them to a member."""
    listing = Listing(sort='', person_id=person.id, ignore_sticky=True, profile_privacy=True)
    return _posts_page(user, [Source(post_listing(user, Restrictions(user.id), listing, KEYSET_PAGES).posts, Post)],
                       size)


def person_comments_page(user: User, person: User, size: int) -> tuple[list, str | None, bool]:
    """One page of `person`'s comments as the owner is shown them (P4), newest first."""
    listing = CommentListing(person_id=person.id, profile_privacy=True)
    replies = comment_listing(user.id, Restrictions(user.id), listing).replies.filter(PostReply.deleted == False)  # noqa: E712
    return _posts_page(user, [Source(replies, PostReply)], size)   # a deleted one is no placeholder here, as the profile


def feeds_reader_refused(user: User, scope: str):
    """None when this GET of one of `user`'s feed or topic reads is its owner's, with a Bearer token covering `scope`
    (spec 2026-12-26-c2s-feeds-topics-design G12: `read:follows` for the lists and the topic tree, `read:statuses` for
    posts), else the refusal, as K6's."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, scope, 'feeds')
    if refused is None:
        g.oauth_user = user   # the post sources read the viewer from here, as communities_reader_refused
    return refused


def feed_posts_page(user: User, feed_id: int, size: int) -> tuple[list, str | None, bool]:
    """One page of a feed's posts as the owner is shown them (G4), as community_posts_page."""
    return _posts_page(user, timelines.feed_sources(feed_id), size)


def topic_posts_page(user: User, topic_id: int, size: int) -> tuple[list, str | None, bool]:
    """One page of a topic's posts as the owner is shown them (G6), as community_posts_page."""
    return _posts_page(user, timelines.topic_sources(topic_id), size)


def page_after() -> int | None:
    """The `max_id` a keyset list continues after (K3, G3), or None."""
    return _int_arg('max_id')


def _posts_page(user: User, sources: list, size: int) -> tuple[list, str | None, bool]:
    cursor = bound(request.args.get('max_id', ''), lambda row: readable(row, user.id))
    window = Window(max_id=cursor, since_id=None, min_id=None, limit=size + 1)
    rows = page(sources, window)
    return rows[:size], request.args['max_id'] if cursor is not None else None, len(rows) > size


# ------------------------------------------------------------------------------------- reading the timelines and Tube


TUBE_LAST_PAGE = 1000   # the website's bound (app.tube_routes.tube_grid)
_TIMELINES = {'following': timeline.following, 'local': timeline.local, 'federated': timeline.federated}


def timelines_reader_refused(user: User):
    """None when this GET of one of `user`'s timelines or Tube lists is its owner's, with a Bearer token covering
    `read:statuses` (spec 2026-12-21-c2s-timelines-read-design T8, as stage 6's K6), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'timelines')
    if refused is None:
        g.oauth_user = user   # as communities_reader_refused
    return refused


def timeline_page(user: User, name: str, size: int) -> tuple[list, str | None, str | None]:
    """One page of Following, Local or Federated (T3, T4): the website's own entries, each folded reply in its own
    place; the `max_id` it continues from (None for the first page); and the next page's (None at the end)."""
    before = timeline.parse_cursor(request.args.get('max_id'))
    shown = _TIMELINES[name](user, before, size)
    return timeline.unfolded(shown.entries), request.args['max_id'] if before is not None else None, shown.older


def joined_posts_page(user: User, size: int) -> tuple[list, str | None, bool]:
    """One page of the posts of the communities on the owner's front page (T5), paged as a community's (K5)."""
    return _posts_page(user, timelines.front_page_sources(), size)


def page_number() -> int:
    """A numbered read's `page` (T6): from 1 to TUBE_LAST_PAGE, anything else page 1."""
    raw = request.args.get('page', '')
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 4 else 1
    return number if 1 <= number <= TUBE_LAST_PAGE else 1


def tube_page(user: User, name: str, size: int) -> tuple[list, int, bool]:
    """One page of a Tube list (T6): the website's kiosk, the page's number, and whether another follows."""
    number = page_number()
    shown = tube.kiosk(user, name, number, size)
    return shown.items, number, shown.has_next and number < TUBE_LAST_PAGE


def watch_details(user: User, post: Post) -> dict:
    """What a Tube item's object also says (T7): its length, when known, and a picture this server stores a copy of. A
    picture only another server holds is left out: loading it would tell that server the reader's address."""
    details = {}
    seconds = (media_of(post) or {}).get('duration_s')
    if type(seconds) is int and seconds > 0:   # as the PeerTube and podcast objects check it: not a bool, whole
        details['duration'] = f'PT{seconds}S'
    if post.image_id is not None and (post.image.thumbnail_path or post.image.file_path):
        details['preview'] = image_object(post.image.medium_url() if post.image.thumbnail_path is None
                                          else post.image.thumbnail_url(), domain_base_url(owner_domain(user)))
    return details


# ------------------------------------------------- sorting and search (spec 2026-12-24-c2s-sort-search-design)


# R1: the website's post sorts and their names in post_listing, in the order R4 lists them
POST_SORTS = {'hot': 'Hot', 'active': 'Active', 'new': 'New', 'old': 'Old', 'top_12h': 'TopTwelveHour',
              'top': 'TopDay', 'top_1w': 'TopWeek', 'top_1m': 'TopMonth', 'top_1y': 'TopYear', 'top_all': 'TopAll'}
COMMENT_SORTS = ('hot', 'top', 'new', 'old')   # R2: thread_replies' orders, the website's comment sorts
SEARCH_TYPES = ('posts', 'people')   # R3


def unknown(what: str):
    """The refusal of a `sort` or `type` a read does not take (R1-R3)."""
    return jsonify({'error': f'unknown {what}'}), 400


def default_comment_sort(user: User) -> str:
    """R4's `defaultSort`: the owner's comment sort setting, `hot` when unset or not one R2 takes."""
    return user.default_comment_sort if user.default_comment_sort in COMMENT_SORTS else 'hot'


def _numbered(query, size: int) -> tuple[list, int, bool]:
    number = page_number()
    rows = query.offset((number - 1) * size).limit(size + 1).all()
    return rows[:size], number, len(rows) > size and number < TUBE_LAST_PAGE


def sorted_posts_page(sort: str, size: int, community: Community | None = None) -> tuple[list, int, bool]:
    """One page of a community's posts, or of the joined communities' posts (R1), in `sort`'s order: its rows, its
    number and whether another follows. The viewer is the owner the read's refusal check named (g.oauth_user)."""
    return _numbered(timelines.sorted_posts(POST_SORTS[sort], community.id if community is not None else None), size)


def search_text() -> str:
    """Search's `q` (R3), as the directory's: cut to its limit, without surrounding spaces."""
    return directory_search()


def search_page(user: User, kind: str, size: int) -> tuple[list, int, bool]:
    """One page of search (R3): the posts or the people this server holds that the website's search finds for the
    owner, in its order; nothing for an empty query, and nothing fetched from another server."""
    text = search_text()
    if not text:
        return [], page_number(), False
    if kind == 'posts':
        listing = Listing(sort='Relevance', query=text)
        query = post_listing(user, Restrictions(user.id), listing, OFFSET_PAGES).posts
        banned = _banned_from(user)
        if banned:   # as the website's search: not the posts of a community the owner is banned from
            query = query.filter(Post.community_id.not_in(banned))
        # the full-text rank often ties (sqlalchemy-searchable ranks with the database's default configuration, which
        # may not stem as the search vector does), and pages by number need one order: the newest first, then by id
        query = query.order_by(desc(Post.posted_at), desc(Post.id))
    else:   # as the website's people search (instance_people), without its fallback to other servers' directories
        query = directory_people(user.id, None, signed_in=True).search(text, sort=True).order_by(
            desc(User.post_count + User.post_reply_count + User.reputation))
    return _numbered(query, size)


def tag_reader_refused(user: User):
    """None when this GET of `user`'s tag read is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-25-c2s-links-design L5, as R3), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'tag')
    if refused is None:
        g.oauth_user = user   # the post listing reads the viewer from here
    return refused


def tag_name() -> str:
    """L5's `name`: without a leading `#` or surrounding spaces, in lower case as tags are kept, cut to its limit."""
    return request.args.get('name', '').strip().removeprefix('#').strip()[:_SEARCH_LIMIT].lower()


def tag_page(user: User, size: int) -> tuple[list, int, bool]:
    """One page of a tag's posts (L5): those the website's tag page shows the owner, newest first, then by id;
    nothing for a tag this server does not have, or no name."""
    name = tag_name()
    if not name:
        return [], page_number(), False
    query = post_listing(user, Restrictions(user.id), Listing(sort='New', tag=name), OFFSET_PAGES).posts
    return _numbered(query.order_by(None).order_by(desc(Post.posted_at), desc(Post.id)), size)


# ------------------------------------------------------------------------------------------ reading a post's comments


def comments_reader_refused(user: User):
    """None when this GET of a post's comments is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-20-c2s-comments-read-design C5, as stage 6's K6), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'comments')
    if refused is None:
        g.oauth_user = user   # as communities_reader_refused
    return refused


def seen_post(user: User, post_id: int) -> Post | None:
    """The post `post_id` when the owner may open it (C4: `readable`), local or remote, else None (a 404)."""
    if not 0 < post_id <= _PG_INT_MAX:
        return None
    post = db.session.get(Post, post_id)
    return post if readable(post, user.id) else None


def post_thread(user: User, post: Post, sort: str = 'old') -> list[PostReply]:
    """`post`'s comments as the owner is shown them (C2, C3), depth first, each level in `sort`'s order (R2: oldest
    first unless asked): the Mastodon API
    context's (app.mastodon.timelines.status_context), the web's thread less deleted comments and those the owner may
    not view; a comment whose parent is left out hangs from nothing, so reply_tree leaves it out with its own."""
    shown = [reply for reply in thread_replies(post, user, Restrictions(user.id), sort, WHOLE_THREAD)
             if not reply.deleted and can_view(reply, user.id)]
    return list(_depth_first(reply_tree(shown)))


def _depth_first(entries: list[dict]):
    for entry in entries:
        yield entry['comment']
        yield from _depth_first(entry['replies'])


# ------------------------------------------------------------------------------------------ reading one's notifications


# The kinds the owner's notifications collection lists: every kind the website's notifications page lists (spec
# 2026-12-24-c2s-notification-kinds-design W1, widening stage 5's five: 2026-12-19-c2s-notifications-read-design N3).
NOTIFICATION_KINDS = tuple(NOTIFICATION_KIND_NAMES)
FOLLOW_KINDS = (NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST)
_PG_INT_MAX = 2 ** 31 - 1


def notifications_reader_refused(user: User):
    """None when this GET of `user`'s notifications is its owner's, with a Bearer token covering `read:notifications`
    (N5), else the refusal: 401 for no token or one that does not check out, secure mode's own refusal or 403 for
    anyone else's token, 403 for the owner's without the scope."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    return _owner_reader_refused(user, 'read:notifications', 'notifications')


def unread_notifications_count(user: User) -> int:
    """How many of the owner's unread notifications their pages list (spec 2026-12-21-c2s-media-design M6): the kinds
    they list, through the same gate."""
    rows = Notification.query.filter(Notification.user_id == user.id, Notification.notif_type.in_(NOTIFICATION_KINDS),
                                     Notification.read.is_(False)).all()
    return len(shown(rows, user.id)) if rows else 0


def notifications_page(user: User, size: int) -> tuple[list[tuple], int | None, int | None, bool]:
    """One page of the owner's notifications (N2-N4): (notification, author, subject) for each one they may be told
    of, newest first, from at most `size` rows read; the cursor it continues from (None for the first page); the id
    of the last row read, which the next page continues after; and whether older rows remain. The rows are cut by
    notification id before the gate (app.mastodon.notifications.shown) leaves any out, as the Mastodon API's are, so
    a page of hidden ones still leads on."""
    value = request.args.get('max_id', '')
    after = int(value) if value.isdigit() and 0 < int(value) <= _PG_INT_MAX else None
    query = Notification.query.filter(Notification.user_id == user.id,
                                      Notification.notif_type.in_(NOTIFICATION_KINDS))
    if after is not None:
        query = query.filter(Notification.id < after)
    rows = query.order_by(Notification.id.desc()).limit(size + 1).all()
    read = rows[:size]
    return shown(read, user.id), after, read[-1].id if read else None, len(rows) > size


# ------------------------------------------------------------------------------------- reading one's direct messages


def messages_reader_refused(user: User):
    """None when this GET of `user`'s conversations is its owner's, with a Bearer token covering `read:statuses` (spec
    2026-12-20-c2s-messages-design M7), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    refused = _owner_reader_refused(user, 'read:statuses', 'conversations')
    if refused is None:
        g.oauth_user = user   # member_conversation reads the viewer from here
    return refused


def unread_conversations_count(user: User) -> int:
    """How many of the conversations the owner's list holds have a message to them still unread (M6), as each item's
    `unread` says."""
    unread = db.session.query(ChatMessage.conversation_id).filter(
        ChatMessage.recipient_id == user.id, ChatMessage.read.is_(False), ChatMessage.deleted.is_(False))
    return listed_conversations(user.id).filter(Conversation.id.in_(unread)).count()


def conversations_page(user: User, size: int) -> tuple[list[Conversation], int | None, bool]:
    """One page of the owner's conversations (M2), at most `size`; the conversation id it continues after (None for the
    first page); and whether more remain."""
    after = _int_arg('max_id')
    rows = conversations_after(user.id, str(after or ''), size + 1)
    return rows[:size], after, len(rows) > size


def conversation_with(user: User, url: str) -> list[Conversation]:
    """The owner's conversation with the person `url` names (M6), hidden by the owner or not: one, or none."""
    person = known_actor(url)
    found = Conversation.find_existing_conversation(recipient=person, sender=user) if isinstance(person, User) else None
    return [found] if found is not None and member_conversation(found.id) is not None else []


def messages_page(conversation: Conversation, size: int) -> tuple[list[ChatMessage], int | None, bool]:
    """One page of a conversation's messages (M4), newest first, as conversations_page."""
    after = _int_arg('max_id')
    query = conversation_messages(conversation.id)
    if after is not None:
        query = query.filter(ChatMessage.id < after)
    rows = query.order_by(ChatMessage.id.desc()).limit(size + 1).all()
    return rows[:size], after, len(rows) > size


def participant(person: User, base: str) -> dict:
    """A person as the owner's lists name them (B2, F2)."""
    return _participant(person, base)


def _participant(person: User, base: str) -> dict:
    item = {'type': 'Service' if person.bot else 'Person', 'id': person.public_url(),
            'preferredUsername': person.user_name, 'name': person.display_name(), 'url': person.public_url()}
    # only this server's copy of the avatar (spec 2026-12-21-c2s-media-design M4)
    if (icon := reader_media.reader_image(person.avatar if person.avatar_id is not None else None, base)) is not None:
        item['icon'] = icon
    return item


def conversation_item(user: User, conversation: Conversation) -> dict:
    """A conversation as the owner's list holds it (M3)."""
    address = conversation_url(user, conversation.id)
    item = {'type': 'OrderedCollection', 'id': address, 'first': f'{address}?page=true',
            'participants': [_participant(person, reader_media.reader_base(user))
                             for person in conversation.members if person.id != user.id]}
    latest = conversation_messages(conversation.id).order_by(ChatMessage.id.desc()).first()
    if latest is not None:
        item['latest'] = message_item(user, latest)
    if unread_messages(conversation, user.id).first() is not None:
        item['unread'] = True
    if membership.member(conversation.id, user.id).state == membership.REQUEST:
        item['request'] = True
    return item


def blocked_reader_refused(user: User):
    """None when this GET of the people `user` blocks is its owner's, with a Bearer token covering `read:blocks` (spec
    2026-12-20-c2s-block-report-design B2), else the refusal."""
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return _invalid_token()
    return _owner_reader_refused(user, 'read:blocks', 'blocks')


def blocked_page(user: User, size: int) -> tuple[list[dict], int | None, int | None, bool]:
    """One page of the people the owner blocks (B2), the latest block first; the block id it continues after (None
    for the first page), the one the next page would, and whether more remain."""
    after = _int_arg('max_id')
    query = without_hidden_here(_blocked_people(user), User, True).add_columns(UserBlock.id)
    if after is not None:
        query = query.filter(UserBlock.id < after)
    rows = query.order_by(UserBlock.id.desc()).limit(size + 1).all()
    shown = rows[:size]
    base = reader_media.reader_base(user)
    return [_participant(person, base) for person, _id in shown], after, shown[-1][1] if shown else None, len(rows) > size


def message_item(user: User, message: ChatMessage) -> dict:
    """A direct message as an activity (M5). The Create has no id, as none was kept for it."""
    sender, to = message.sender.public_url(), [db.session.get(User, message.recipient_id).public_url()]
    published = ap_datetime(message.created_at)
    note = {'type': 'Note', 'id': message.ap_id, 'attributedTo': sender, 'to': to, 'published': published,
            'content': message.body_html or ''}
    if message.sender_id == user.id:
        note['source'] = {'content': message.body or '', 'mediaType': 'text/markdown'}
    files = [file for file in message.files if file.source_url]   # message_attachments' own, in its order
    if attachments := reader_media.reader_attachments(message_attachments(message), files,
                                                      reader_media.reader_base(user)):   # media M2
        note['attachment'] = attachments
    item = {'type': 'Create', 'actor': sender, 'to': to, 'published': published, 'object': note,
            'message': f'{conversation_url(user, message.conversation_id)}#{message.id}'}
    if message.recipient_id == user.id and not message.read:
        item['unread'] = True
    return item


def created_here(activity_id: str) -> dict | None:
    """The Create a C2S client made, by the id kept on its post or comment, while anyone may read that (spec §2.5)."""
    for model in (Post, PostReply):
        row = model.query.filter(model.ap_create_id == activity_id).first()
        if row is not None and row.author.is_local() and readable(row, None):
            return {'@context': default_context(), **create_activity_of(row)}
    return None
