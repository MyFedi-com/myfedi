"""The writing half of the ActivityPub client-to-server API (docs/superpowers/specs/2026-12-18-c2s-api-design.md and the
later C2S specs): the activities a person's client posts to their outbox with an OAuth token from app.oauth_server. The
reading half is app.activitypub.c2s_reading; `reader_state`, which marks what the owner has done with an item they read,
is here with the actions it reports.

Posts, comments, votes, follows, blocks and reports go through the shared actions the web and the other APIs use, as the
token's person. The object, community or person an activity names is never fetched: it must already be known here.
"""
import json
import re
from typing import NamedTuple

from bs4 import BeautifulSoup
from flask import g, jsonify, request
from sqlalchemy import func

from app.extensions import db
from app.activitypub import actor_lookup as activitypub_actor
from app.activitypub import c2s_communities, c2s_feeds, c2s_flair_events, c2s_media, c2s_moderation, c2s_mutes, c2s_polls, c2s_reactions, \
    c2s_settings
from app.activitypub.c2s_refusal import Refused
from app.activitypub.person import bookmarks_url, conversations_url, feed_posts_url, notification_url
from app.activitypub.signature import default_context
from app.activitypub.util import create_activity_of, find_liked_object, find_microblogging_community
from app.constants import CONTENT_WARNING_MAX, POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_GALLERY, POST_TYPE_LINK, POST_TYPE_POLL, \
    SRC_API, VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.local_only import hidden_here
from app.mastodon.compose import album_of, with_pictures
from app.mastodon.chats import DirectRefused, conversation_messages, member_conversation, unread_messages, \
    visible_person, write_direct_to
from app.mastodon.direct import mark_read, may_message
from app.chat import membership
from app.chat.util import report_conversation, update_message
from app.mastodon.errors import failure
from app.mastodon.instance import MAX_CHARACTERS
from app.mastodon.readable import readable
from app.models import ActivityPubLog, ChatMessage, Community, CommunityMember, Conversation, Feed, File, Language, \
    Notification, Post, PostBookmark, PostBoost, PostReply, PostReplyBookmark, PostReplyVote, PostVote, User, \
    UserFollower
from app.oauth_scopes import covers
from app.clock import utcnow
from app.federation_urls import object_base
from app.rfc3339 import utc_z
from app.oauth_server.protect import insufficient_scope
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
from app.utils import Authorised, can_downvote, gibberish, html_to_text, is_local_microblogs, markdown_to_html, \
    microblog_content_to_title, site_language_id
from app.activitypub.c2s_reading import NOTIFICATION_KINDS, _PG_INT_MAX, _banned_from, _blocked_people, known_actor, \
    person_item, seen_community

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
_PUBLIC_NAMES = frozenset((PUBLIC, 'as:Public', 'Public'))
MEDIA_TYPES = frozenset(('application/activity+json', 'application/ld+json'))
OBJECT_TYPES = frozenset(('Note', 'Article', 'Page'))
_ADDRESS_FIELDS = ('to', 'cc', 'bto', 'bcc', 'audience')
_SERVED_ADDRESS_FIELDS = ('to', 'cc', 'audience')
TITLE_MAX = 255
PERSON_TYPES = frozenset(('Person', 'Service'))
PROFILE_NAME_MAX = 255
PROFILE_ABOUT_MAX = 1000
_BLOCKS = ('p', 'div', 'li', 'blockquote', 'pre', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol')

# The Mastodon scope that covers each activity; an Undo takes the scope of what it undoes
SCOPES = {'Create': 'write:statuses', 'Delete': 'write:statuses', 'Like': 'write:favourites',
          'Dislike': 'write:favourites', 'Follow': 'write:follows', 'Read': 'write:statuses',
          'Update': 'write:statuses', 'Accept': 'write:statuses', 'Ignore': 'write:statuses',
          'Block': 'write:blocks', 'Flag': 'write:reports',
          'Announce': 'write:statuses', 'Add': 'write:bookmarks', 'Remove': 'write:bookmarks',
          'Lock': 'write:statuses', 'Reject': 'write:reports'}
UNDOABLE = frozenset(('Like', 'Dislike', 'Follow', 'Block', 'Announce', 'Ignore', 'Delete', 'Lock'))
_DIRECTIONS = {'Like': 'upvote', 'Dislike': 'downvote'}


def _unknown():
    """The refusal for an object named but not found here, or that the owner may not see: one answer for both, so that a
    client cannot probe for what is hidden."""
    return Refused('unknown object')


def _url(value) -> str | None:
    """The URL a property names: the string itself, or a linked object's `id`."""
    if isinstance(value, dict):
        value = value.get('id')
    return value.strip() if isinstance(value, str) and value.strip() else None


def _urls(value) -> list[str]:
    """Every URL a property names, one value or a list of them, skipping what names none."""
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
    """The addresses the owner goes by, in lower case, for comparing with what a client sent."""
    return {url.lower() for url in (owner.public_url(), owner.ap_profile_id) if url}


def _refuse_other_actor(document: dict, field: str, owner: User) -> None:
    """403 when `document` names, in `field`, an actor other than the outbox's owner."""
    if field in document:
        named = _url(document[field])
        if named is None or named.lower() not in _owner_urls(owner):
            raise Refused('the activity names another actor', 403)


def as_activity(body: dict, owner: User) -> dict:
    """The activity the body is: a bare object wrapped in a Create, with its addressing; any `id` or `published` the
    client sent left out, and `actor` the owner."""
    _refuse_other_actor(body, 'actor', owner)
    if body.get('type') in OBJECT_TYPES or \
            body.get('type') in ('Question', 'Feed', c2s_flair_events.EVENT_TYPE, c2s_communities.GROUP_TYPE):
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
    `contentMap` entry) as text."""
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


def _named_language_id(obj: dict) -> int | None:
    """The language a single `contentMap` entry names, if known here."""
    content_map = obj.get('contentMap')
    if not isinstance(content_map, dict) or len(content_map) != 1:
        return None
    code = next(iter(content_map))   # a JSON key: always a string
    language = Language.query.filter(func.lower(Language.code) == code.lower()).first()
    return language.id if language is not None else None


def _language_id(obj: dict) -> int | None:
    """The language of a new post or comment: the one its object names, else the site's."""
    named = _named_language_id(obj)
    return named if named is not None else site_language_id()


def _link(obj: dict) -> str | None:
    """The link a post shares: the `href` of the first `Link` in `attachment`, as Lemmy and this server federate a link
    post, else `url`, a string or a `Link`."""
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


def _feed_named(url, owner: User) -> Feed | None:
    """The feed `url` names, if known here and the owner may read it; never fetched."""
    if not isinstance(url, str) or not activitypub_actor.validate_remote_actor(url):
        return None
    found = activitypub_actor.find_actor_by_url(url, feed_only=True)
    return c2s_feeds.seen_feed(owner, found.id) if isinstance(found, Feed) else None


def _feed_communities(obj: dict, owner: User) -> list[Community] | None:
    """A `Feed` object's `communities`: each one the owner may see, by id or as an object with one; None when the object
    names none."""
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
    """The feed a write made or changed, as its logged activity names it."""
    return {'type': 'Feed', 'id': feed.public_url(), 'name': feed.title, 'preferredUsername': feed.name,
            'url': feed.local_url(), 'posts': feed_posts_url(owner, feed)}


def _seen_object(url, viewer: User):
    """The post or comment `url` names, if known here and the viewer may open it."""
    row = find_liked_object(url) if isinstance(url, str) else None
    if not readable(row, viewer.id):
        raise _unknown()
    return row


def _open_community(actor) -> Community | None:
    """`actor` when it is a community the owner may post in or follow here: not banned, nor hidden on this storefront.
    """
    if isinstance(actor, Community) and not actor.banned and not hidden_here(actor, True):
        return actor
    return None


class _Draft(NamedTuple):
    """What a Create's object says, before where it goes is known (`_draft`)."""
    text: str
    link: str | None
    files: list[File]
    warning: str | None
    language_id: int | None


def _draft(obj: dict, owner: User) -> _Draft:
    """Checks and reads a Create's object before anything is made. Refuses one with a link and pictures, one with no
    content, and one that is too long. A reply's link is ignored."""
    text = _text(obj)
    link = None if 'inReplyTo' in obj else _link(obj)
    files = c2s_media.pictures(obj, owner)
    if link is not None and files:
        raise Refused('Validation failed: a post has a link or pictures, not both', 400)
    if not text.strip() and link is None and not files:
        raise Refused("Validation failed: Text can't be blank")
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    return _Draft(text, link, files, _warning(obj, None), _language_id(obj))


def _create(activity: dict, owner: User, auth: Authorised) -> dict:
    """A filter, feed, community, flair, poll, event or vote made, by the object's shape; else a reply, a post
    (addressed to a community, Public or the owner's followers) or a direct message. A community and a flair are
    logged with no addressing, so served to no one."""
    obj = activity.get('object')
    if isinstance(obj, dict) and obj.get('type') == c2s_communities.GROUP_TYPE:
        return _logged({'type': 'Create', 'actor': activity['actor'], 'object': c2s_communities.create(obj, owner)})
    if c2s_communities.is_flair(obj):
        return _logged({'type': 'Create', 'actor': activity['actor'],
                        'object': c2s_communities.create_flair(activity, obj, owner)})
    if c2s_mutes.is_filter(obj):
        return _logged({'type': 'Create', 'actor': activity['actor'], 'object': c2s_mutes.create_filter(obj, owner)})
    if isinstance(obj, dict) and obj.get('type') == 'Feed':
        feed = c2s_feeds.make(obj, owner, _feed_communities(obj, owner), auth)
        return _logged({'type': 'Create', 'actor': activity['actor'], 'object': _feed_result(feed, owner)})
    if isinstance(obj, dict) and obj.get('type') == 'Question':
        return _create_poll(activity, obj, owner, auth)
    if c2s_flair_events.is_event(obj):
        return _create_event(activity, obj, owner, auth)
    if c2s_polls.looks_like_vote(obj):
        parent = _seen_object(_url(obj.get('inReplyTo')), owner)
        if c2s_polls.is_poll(parent):
            return _poll_vote(activity, obj, parent, owner, auth)
    if not isinstance(obj, dict) or obj.get('type') not in OBJECT_TYPES:
        raise Refused('a Create needs a Note, Article or Page')
    draft = _draft(obj, owner)
    if 'inReplyTo' in obj:
        return _create_reply(obj, draft, owner, auth)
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
        return _create_post(obj, draft, community, visibility, auth)
    return _create_direct(draft, actors, owner)


def _create_reply(obj: dict, draft: _Draft, owner: User, auth: Authorised) -> dict:
    """A comment on the post or comment `inReplyTo` names. Its pictures go in its body, as a comment has no album."""
    parent = _seen_object(_url(obj.get('inReplyTo')), owner)
    post = parent if isinstance(parent, Post) else parent.post
    _uid, row = shared_reply.make_reply(
        {'body': with_pictures(draft.text, draft.files), 'notify_author': True, 'language_id': draft.language_id,
         'content_warning': draft.warning},
        post, None if isinstance(parent, Post) else parent.id, SRC_API, auth)
    return _created(row)


def _create_post(obj: dict, draft: _Draft, community: Community, visibility: str, auth: Authorised) -> dict:
    """A post in `community`, with the community's flairs its `tag` names: one picture makes an image post, as the
    Mastodon API's statuses do, and more a gallery. Refused when it has nothing to take a title from."""
    named = isinstance(obj.get('name'), str) and obj['name'].strip() != ''
    if not named and not draft.text.strip() and not draft.files:
        raise Refused("Validation failed: Title can't be blank")
    fields = {'title': _title(obj, draft.text), 'body': draft.text, 'url': draft.link,
              'nsfw': obj.get('sensitive') is True, 'language_id': draft.language_id, 'notify_author': True,
              'ai_generated': False, 'visibility': visibility, 'content_warning': draft.warning}
    fields['flair_id'] = [flair.id for flair in c2s_flair_events.named_flairs(obj, community) or []]
    kind, album = POST_TYPE_LINK if draft.link else POST_TYPE_ARTICLE, None
    if len(draft.files) == 1:
        kind = POST_TYPE_LINK
        fields.update(url=draft.files[0].source_url, image_alt_text=draft.files[0].alt_text or '')
    elif draft.files:
        kind, album = POST_TYPE_GALLERY, album_of(draft.files)
    _uid, row = shared_post.make_post(fields, community, kind, SRC_API, auth, album=album)
    return _created(row)


def _create_direct(draft: _Draft, actors: list, owner: User) -> dict:
    """A direct message to the one person `actors` holds: whom each address names, None where it is unknown here."""
    if draft.files:   # A direct message holds text alone
        raise Refused('Validation failed: a direct message has no pictures', 400)
    people = [actor for actor in actors if isinstance(actor, User) and actor.id != owner.id]
    if len(people) != 1 or len(actors) != 1:
        raise Refused('a direct message is to one person known here') if people else _unknown()
    person = visible_person(people[0])
    if person is None:
        raise _unknown()
    if not draft.text.strip():   # its link is ignored, so it needs text
        raise Refused("Validation failed: Text can't be blank")
    try:
        message = write_direct_to(person, draft.text, [])
    except DirectRefused as refusal:
        raise Refused(str(refusal), refusal.status) from None
    note = {'type': 'Note', 'id': message.ap_id, 'attributedTo': owner.public_url(), 'content': message.body_html,
            'to': [person.public_url()]}
    return _logged({'type': 'Create', 'actor': owner.public_url(), 'object': note, 'to': [person.public_url()]})


def _created(row) -> dict:
    """The Create a new post or comment is, its id the one the outbox derives for it, kept on the row so that the id
    resolves for as long as the row is readable."""
    db.session.expire(row)
    activity = create_activity_of(row)
    row.ap_create_id = activity['id']
    db.session.commit()
    return activity


def _vote_effect(row, owner: User) -> int:
    """The owner's vote on a post or comment as 1, -1, or 0 for none."""
    if isinstance(row, Post):
        vote = PostVote.query.filter_by(user_id=owner.id, post_id=row.id).first()
    else:
        vote = PostReplyVote.query.filter_by(user_id=owner.id, post_reply_id=row.id).first()
    return 0 if vote is None or not vote.effect else (1 if vote.effect > 0 else -1)


def _cast(row, direction: str, auth: Authorised, emoji: str | None = None) -> None:
    """Casts or reverses a vote, with a reaction's emoji when it is one, through the shared action for the row's
    kind."""
    if isinstance(row, Post):
        shared_post.vote_for_post(row.id, direction, True, emoji, SRC_API, auth)
    else:
        shared_reply.vote_for_reply(row.id, direction, True, emoji, SRC_API, auth)


def _react(activity: dict, row, owner: User, auth: Authorised) -> dict:
    """A Like with `content`, a reaction (stage 33, E2): the owner's upvote carrying the emoji. Over a plain upvote it
    sets the emoji, over another emoji it replaces it, over a downvote it becomes the upvote; the same reaction again
    changes nothing."""
    emoji = c2s_reactions.chosen_emoji(activity['content'], owner)
    if _vote_effect(row, owner) != 1 or c2s_reactions.own_emoji(row, owner) != emoji:
        _cast(row, 'upvote', auth, emoji)
        if _vote_effect(row, owner) != 1 or c2s_reactions.own_emoji(row, owner) != emoji:
            raise Refused('This vote is not allowed here', 403)
    return _logged(_served(activity, row.ap_id))


def _vote(activity: dict, owner: User, auth: Authorised) -> dict:
    """A Like or Dislike. A repeated one changes nothing, as the shared vote would toggle it off. A Like with `content`
    is a reaction; a reaction is an upvote, so a Dislike with one is refused."""
    row = _seen_object(_url(activity.get('object')), owner)
    if 'content' in activity:
        if activity['type'] == 'Dislike':
            raise Refused('A reaction is an upvote', 400)
        return _react(activity, row, owner, auth)
    wanted = 1 if activity['type'] == 'Like' else -1
    if _vote_effect(row, owner) != wanted:
        _cast(row, _DIRECTIONS[activity['type']], auth)
        if _vote_effect(row, owner) != wanted:   # declined without raising: the community allows no such vote
            raise Refused('This vote is not allowed here', 403)
    return _logged(_served(activity, row.ap_id))


def _membership(owner: User, target) -> bool:
    """Whether the owner already belongs to the community, or follows the person (an unaccepted request counts)."""
    if isinstance(target, Community):
        return db.session.query(CommunityMember.user_id).filter_by(user_id=owner.id, community_id=target.id).first() \
            is not None
    return db.session.query(UserFollower.id).filter_by(local_user_id=owner.id, remote_user_id=target.id,
                                                       is_inward=False).first() is not None


def _follow_target(url, owner: User):
    """The community or person a Follow, or its Undo, names; refused when unknown here, hidden from the owner, or the
    owner."""
    target = known_actor(url) if isinstance(url, str) else None
    if isinstance(target, Community):
        target = _open_community(target)
    elif isinstance(target, User):
        target = None if target.id == owner.id else visible_person(target)
    if target is None:
        raise _unknown()
    return target


def _follow(activity: dict, owner: User, auth: Authorised) -> dict:
    """Subscribes to a feed, joins a community or follows a person; one already followed changes nothing."""
    if (feed := _feed_named(_url(activity.get('object')), owner)) is not None:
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
    """The activity an Undo takes back: embedded, or the id of one this outbox returned earlier."""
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
    """`undone` (from `_undone`) taken back: a moderator's removal, lock and ban among them. Logged with the Undo's
    addressing, but for a mute's or a block's, which has none."""
    if undone['type'] == 'Ignore':   # only a mute is undone, of someone muted or whom a mute may name
        return _undone_unaddressed(undone, c2s_mutes.unmute(undone.get('object'), owner), owner)
    if undone['type'] == 'Block' and c2s_moderation.names_community(undone):
        served = _served(activity, None)
        served['object'] = {'type': 'Block', 'actor': owner.public_url(), **c2s_moderation.unban(undone, owner)}
        return _logged(served)
    if undone['type'] == 'Block':
        return _undone_unaddressed(undone, _unblock(undone.get('object'), owner, auth), owner)
    if undone['type'] == 'Delete':
        named = c2s_moderation.restore(undone, owner, auth)
    elif undone['type'] == 'Lock':
        named = c2s_moderation.lock(_url(undone.get('object')), False, owner, auth)
    elif undone['type'] == 'Follow':
        named = _unfollow(_url(undone.get('object')), owner, auth)
    elif undone['type'] == 'Announce':
        post = _boosted_post(_url(undone.get('object')), owner)
        shared_post.unboost_post(post.id, SRC_API, auth)
        named = post.ap_id
    else:
        named = _unvote(undone, owner, auth)
    served = _served(activity, None)
    served['object'] = {'type': undone['type'], 'actor': owner.public_url(), 'object': named}
    return _logged(served)


def _undone_unaddressed(undone: dict, named, owner: User) -> dict:
    """Logs an Undo with no addressing, so that its id is served to no one: mutes and blocks are private."""
    return _logged({'type': 'Undo', 'actor': owner.public_url(),
                    'object': {'type': undone['type'], 'actor': owner.public_url(), 'object': named}})


def _unfollow(url: str | None, owner: User, auth: Authorised) -> str:
    """Undoes a Follow of a feed, community or person, and returns the address named; one not followed changes nothing.
    """
    if (feed := _feed_named(url, owner)) is not None:
        c2s_feeds.unsubscribe(feed, auth)
        return feed.public_url()
    target = _follow_target(url, owner)
    if _membership(owner, target):
        if isinstance(target, Community):
            shared_community.leave_community(target.id, SRC_API, auth)
        else:
            shared_user.unfollow_user(target.id, SRC_API, auth)
    return target.public_url()


def _unblock(value, owner: User, auth: Authorised) -> dict | str:
    """Lifts a block of a person, or of a community, server or website, and returns what the Undo names."""
    if c2s_mutes.unblocks_other(value, owner):
        return c2s_mutes.unblock(value, owner)
    person = _blocked_person(_url(value), owner)
    shared_user.unblock_another_user(person.id, SRC_API, auth)
    return person.public_url()


def _unvote(undone: dict, owner: User, auth: Authorised) -> str:
    """Takes back the vote an Undo names, only when the owner's vote is still that one; returns the object's id."""
    row = _seen_object(_url(undone.get('object')), owner)
    if _vote_effect(row, owner) == (1 if undone['type'] == 'Like' else -1):
        _cast(row, 'reversal', auth)
    return row.ap_id


def _delete(activity: dict, owner: User, auth: Authorised) -> dict:
    """Deletes the owner's own filter, feed, direct message, post or comment, whichever the object names, a community or
    a community's flair they may delete (`c2s_communities.delete`), or removes someone else's post or comment as a
    moderator, with the reason in `summary` (`c2s_moderation.remove`). A direct message's Delete is addressed to its
    recipient alone."""
    if (row := c2s_mutes.own_filter(owner, activity.get('object'))) is not None:
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': c2s_mutes.delete_filter(row, owner)})
    if (feed := _feed_named(_url(activity.get('object')), owner)) is not None:
        named = feed.public_url()
        c2s_feeds.delete(feed, owner, auth)
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': named})
    if (named := c2s_communities.delete(_url(activity.get('object')), owner)) is not None:
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': named})
    message = _own_message(_url(activity.get('object')), owner)
    if message is not None:
        message.deleted = True
        db.session.commit()
        task_selector('delete_pm', message_id=message.id)
        recipient = db.session.get(User, message.recipient_id) if message.recipient_id else None
        return _logged({'type': 'Delete', 'actor': activity['actor'], 'object': message.ap_id,
                        'to': [recipient.public_url()] if recipient is not None else []})
    removed = c2s_moderation.remove(_url(activity.get('object')), activity.get('summary'), owner, auth)
    if removed is not None:
        return _logged({**_served(activity, removed), 'summary': c2s_moderation.plain(activity.get('summary'))})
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
    """`activity` with a new id on this domain, kept in the activity log, which `/activities/<type>/<id>` serves under
    its addressing."""
    activity = {'@context': default_context(), 'id': f"{domain_base_url(current_storefront())}/activities/"
                f"{activity['type'].lower()}/{gibberish(15)}", **activity}
    db.session.add(ActivityPubLog(direction='out', activity_id=activity['id'], activity_type=activity['type'],
                                  activity_json=json.dumps(activity), result='success'))
    db.session.commit()
    return activity


def _read(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner has read their notifications up to the one the object names, of the kinds the collection lists, or a
    conversation up to a direct message's read position. Logged without addressing, so served to no one, and never
    delivered."""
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
    """The conversation of the owner's that `url` names by its `id`, hidden by them or not."""
    prefix = f'{conversations_url(owner)}/'
    conversation = member_conversation(url[len(prefix):]) if url is not None and url.startswith(prefix) else None
    if conversation is None:
        raise _unknown()
    return conversation


def _read_messages(activity: dict, named: str, owner: User) -> dict:
    """Marks a conversation read up to the message whose id follows the `#` in `named`."""
    address, _, marker = named.partition('#')
    conversation = _named_conversation(address, owner)
    if re.fullmatch(r'[0-9]{1,10}', marker) is None or int(marker) > _PG_INT_MAX or \
            conversation_messages(conversation.id).filter(ChatMessage.id == int(marker)).first() is None:
        raise _unknown()
    mark_read(owner, unread_messages(conversation, owner.id).filter(ChatMessage.id <= int(marker)))
    return _logged({'type': 'Read', 'actor': activity['actor'], 'object': named})


def _accept(activity: dict, owner: User, auth: Authorised) -> dict:
    """One of a community's reports resolved (`c2s_moderation.resolve`), a held post approved
    (`c2s_moderation.approve`), else a message request accepted."""
    named = _url(activity.get('object'))
    if c2s_moderation.names_report(named, owner):
        return _logged({'type': 'Accept', 'actor': activity['actor'],
                        'object': c2s_moderation.resolve({**activity, 'object': named}, owner)})
    if (held := c2s_moderation.held_post(named, owner)) is not None:
        return _logged(_served(activity, c2s_moderation.approve(held)))
    return _member_state(activity, owner, state=membership.ACTIVE)


def _reject(activity: dict, owner: User, auth: Authorised) -> dict:
    """One of a community's reports ignored (`c2s_moderation.ignore`); a Reject of anything else is not taken."""
    named = _url(activity.get('object'))
    if not c2s_moderation.names_report(named, owner):
        raise Refused('unsupported activity')
    return _logged({'type': 'Reject', 'actor': activity['actor'],
                    'object': c2s_moderation.ignore({**activity, 'object': named}, owner)})


def _lock(activity: dict, owner: User, auth: Authorised) -> dict:
    """A post's thread, or one comment's answers, locked by a moderator (`c2s_moderation.lock`)."""
    return _logged(_served(activity, c2s_moderation.lock(_url(activity.get('object')), True, owner, auth)))


def _ignore(activity: dict, owner: User, auth: Authorised) -> dict:
    """A person muted, else a conversation hidden until its next message."""
    if c2s_mutes.names_person(activity.get('object'), owner):
        return _logged({'type': 'Ignore', 'actor': activity['actor'],
                        'object': c2s_mutes.mute(activity.get('object'), owner)})
    return _member_state(activity, owner, hidden=True)


def _member_state(activity: dict, owner: User, **values) -> dict:
    """Sets the owner's own membership values (accepted, hidden) on the conversation the activity names. Logged with no
    addressing, so the others in it are not told."""
    named = _url(activity.get('object'))
    membership.update_member(_named_conversation(named, owner).id, owner.id, **values)
    return _logged({'type': activity['type'], 'actor': activity['actor'], 'object': named})


_REASONS_MAX = _NOTE_MAX = 255
_NOT_BLOCKED = {'cannot_block_admin_or_staff': 'You cannot block admin or staff'}


def _named_person(url: str | None, owner: User) -> User:
    """The other person `url` names, for a block; refused when unknown here, hidden from the owner, or the owner."""
    person = known_actor(url) if url is not None else None
    person = visible_person(person) if isinstance(person, User) and person.id != owner.id else None
    if person is None:
        raise _unknown()
    return person


def _block(activity: dict, owner: User, auth: Authorised) -> dict:
    """The person the object names, blocked, or the community, server or website. Nobody is told of it, as ActivityPub
    §6.9 asks. With a community as `target` it is a moderator's ban from it instead (`c2s_moderation.ban`), logged with
    its addressing."""
    if c2s_moderation.names_community(activity):
        return _logged({**_served(activity, None), **c2s_moderation.ban(activity, owner)})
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
    """The person `url` names among those the owner blocks, found by the address the list gives them: one banned since
    is still theirs to unblock."""
    found = next((person for person in _blocked_people(owner) if url in (person.public_url(), person.ap_profile_id)),
                 None) if url is not None else None
    if found is None:
        raise _unknown()
    return found


def _flag(activity: dict, owner: User, auth: Authorised) -> dict:
    """A report: of a post, a comment, a person, a community, or a conversation of the owner's, with the reasons in
    `summary` and a note in `content`. A Flag of one of a community's reports escalates it (`c2s_moderation.escalate`).
    """
    if c2s_moderation.names_report(named := _url(activity.get('object')), owner):
        return _logged({'type': 'Flag', 'actor': activity['actor'],
                        'object': c2s_moderation.escalate({**activity, 'object': named}, owner)})
    reasons, note = (' '.join(html_to_text(value).split()) if isinstance(value, str) else ''
                     for value in (activity.get('summary'), activity.get('content')))
    if not reasons:
        raise Refused('Say why in summary')
    if len(note) > _NOTE_MAX:
        raise Refused(f'The note is over {_NOTE_MAX} characters')
    _report(named, reasons[:_REASONS_MAX], note, activity, owner, auth)
    return _logged({'type': 'Flag', 'actor': activity['actor'], 'object': named})


def _report(named: str | None, reasons: str, note: str, activity: dict, owner: User, auth: Authorised) -> None:
    """Hands a report to the shared action for what `named` is: a conversation, a post or comment, a community or a
    person."""
    told = addressees(activity)

    def forward(person: User | None) -> bool:   # their server is told only when the report is addressed to them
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


def _names_text(obj: dict) -> bool:
    """Whether the object carries text at all: what `_text` reads, present."""
    source = obj.get('source')
    content_map = obj.get('contentMap')
    return (isinstance(source, dict) and source.get('mediaType') in ('text/markdown', 'text/plain')
            and isinstance(source.get('content'), str)) or isinstance(obj.get('content'), str) or \
        (isinstance(content_map, dict) and len(content_map) == 1)


def _edited_language(obj: dict, kept: int | None) -> int | None:
    """The language the object names (`_named_language_id`), else the stored one."""
    named = _named_language_id(obj)
    return named if named is not None else kept


def _edited_link(obj: dict, kept: str | None) -> str | None:
    """The post's link after the edit: `attachment`'s first Link when it is present (none when it holds none), else
    `url` when it is present (none when null or blank), else the stored one."""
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
    """The text after an edit, the stored text when the object names none; refused when blank or too long."""
    text = _text(obj) if _names_text(obj) else kept
    if not text.strip():
        raise Refused("Validation failed: Text can't be blank")
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    return text


def _own_message(url, owner: User) -> ChatMessage | None:
    """The direct message of the owner's own that `url` names, else None."""
    if not isinstance(url, str):
        return None
    return ChatMessage.query.filter_by(ap_id=url, sender_id=owner.id, deleted=False).first()


def _update(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner edits a post, comment or direct message of theirs, their profile, their settings, a feed, a keyword
    filter, a flair of a community they moderate, or a community they may edit (`c2s_communities.update`). For a post or comment, the fields the object names replace the stored ones, through the shared actions,
    which federate the edit."""
    obj = activity.get('object')
    if isinstance(obj, dict) and obj.get('type') in PERSON_TYPES:
        return _updated_person(activity, obj, owner)
    if c2s_settings.is_settings(obj):
        return _updated_settings(activity, obj, owner)
    if isinstance(obj, dict) and obj.get('type') == 'Feed':
        feed = _feed_named(_url(obj.get('id')), owner)
        if feed is None:
            raise _unknown()
        feed = c2s_feeds.edit(obj, feed, owner, _feed_communities(obj, owner), auth)
        return _logged({'type': 'Update', 'actor': activity['actor'], 'object': _feed_result(feed, owner)})
    if c2s_mutes.is_filter(obj):
        return _logged({'type': 'Update', 'actor': activity['actor'], 'object': c2s_mutes.update_filter(obj, owner)})
    if c2s_communities.is_flair(obj):
        return _logged({'type': 'Update', 'actor': activity['actor'], 'object': c2s_communities.update_flair(obj, owner)})
    if c2s_communities.is_group(obj):
        return _logged({'type': 'Update', 'actor': activity['actor'],
                        'object': c2s_communities.update(obj, owner, auth)})
    if not isinstance(obj, dict) or (obj.get('type') not in OBJECT_TYPES and not c2s_flair_events.is_event(obj)):
        raise Refused('an Update needs a Note, Article, Page or Event')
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
        _edit_reply(obj, row, warning, auth)
    else:
        _edit_post(obj, row, warning, auth)
    db.session.expire(row)
    created = create_activity_of(row)
    served = {'type': 'Update', 'actor': activity['actor'],
              'object': {**created['object'], 'updated': utc_z(row.edited_at)},
              **{field: created[field] for field in _SERVED_ADDRESS_FIELDS}}
    return _logged(served)


def _edit_reply(obj: dict, row: PostReply, warning: str | None, auth: Authorised) -> None:
    """Edits a comment through the shared action, keeping what the object does not name."""
    text = _edited_text(obj, row.body or '')
    shared_reply.edit_reply({'body': text, 'notify_author': row.notify_author, 'distinguished': row.distinguished,
                             'language_id': _edited_language(obj, row.language_id), 'content_warning': warning},
                            row, row.post, SRC_API, auth)


def _edit_post(obj: dict, row: Post, warning: str | None, auth: Authorised) -> None:
    """Edits a post through the shared action, keeping what the object does not name: its flair unless `tag` names
    flairs (F4), and always its hashtags, which the shared action would otherwise clear. An article may gain a link and
    so become a link post, but no post may lose its link. An event post takes an `Event` (F5) or a `Page`, which keeps
    its event; any other post refuses an `Event`."""
    flairs = c2s_flair_events.named_flairs(obj, row.community)
    kept = {'flair_id': [flair.id for flair in (row.flair if flairs is None else flairs)],
            'tags': ', '.join(tag.name for tag in row.tags)}
    if c2s_flair_events.is_event(obj):
        _edit_event(obj, row, warning, kept, auth)
        return
    link = _edited_link(obj, row.url)
    if link != row.url and row.type not in (POST_TYPE_ARTICLE, POST_TYPE_LINK):
        raise Refused("Validation failed: This post's link can't be changed")
    # The shared action keeps a link it is not given, so removing one would silently do nothing
    if link is None and row.url:
        raise Refused("Validation failed: This post's link can't be removed")
    text = _text(obj) if _names_text(obj) else (row.body or '')
    if link is None:
        text = _edited_text(obj, row.body or '')
    elif len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    title = _edited_title(obj, row, text)
    kind = POST_TYPE_LINK if row.type == POST_TYPE_ARTICLE and link else row.type
    nsfw = obj['sensitive'] is True if 'sensitive' in obj else row.nsfw
    shared_post.edit_post({'title': title, 'body': text, 'url': link, 'nsfw': nsfw,
                           'ai_generated': row.ai_generated, 'notify_author': row.notify_author,
                           'language_id': _edited_language(obj, row.language_id), 'content_warning': warning, **kept},
                          row, kind, SRC_API, auth=auth)


def _edit_event(obj: dict, row: Post, warning: str | None, kept: dict, auth: Authorised) -> None:
    """Edits an event post with an `Event` object (F5): its fields replace the event's, checked as a new one's; its
    banner and its flair and hashtags (`kept`) stay unless named. Refused for a post that is not an event."""
    if row.type != POST_TYPE_EVENT:
        raise Refused('This post is not an event', 400)
    if c2s_flair_events.other_link(obj):
        raise Refused('An event has no link but its more information link', 400)
    event = c2s_flair_events.event_input(obj, row.community)
    text = _edited_text(obj, row.body or '')
    shared_post.edit_post({'title': _edited_title(obj, row, text), 'body': text, 'url': None,
                           'nsfw': obj['sensitive'] is True if 'sensitive' in obj else row.nsfw,
                           'ai_generated': row.ai_generated, 'notify_author': row.notify_author,
                           'language_id': _edited_language(obj, row.language_id), 'content_warning': warning,
                           'event': event, **kept},
                          row, POST_TYPE_EVENT, SRC_API, auth=auth)


def _edited_title(obj: dict, row: Post, text: str) -> str:
    """The title after an edit: the object's `name`, else for a microblog post the new text's own, else the stored one.
    """
    if 'name' in obj:
        if not isinstance(obj['name'], str) or not obj['name'].strip():
            raise Refused("Validation failed: Title can't be blank")
        return ' '.join(obj['name'].split())[:TITLE_MAX]
    if is_local_microblogs(row.community) and _names_text(obj):
        return _title({}, text)
    return row.title


def _profile_text(obj: dict, key: str, limit: int, what: str) -> str | None:
    """`obj[key]` as text, trimmed, when present; None when absent. A null is refused: a partial update removes no
    property (w3c/activitypub#477)."""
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
    """The owner's upload an `icon` names, else None when there is no `icon`; refused when it names anything else, or is
    null."""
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


def _updated_settings(activity: dict, obj: dict, owner: User) -> dict:
    """The owner's account settings, as the website's settings pages save them (C2S stage 32): the answer's object is
    the settings document after the change. The log keeps only its address, as the settings are the owner's alone."""
    try:
        settings = c2s_settings.update(obj, owner)
    except c2s_settings.SettingsRefused as refused:
        raise Refused(str(refused), 400)
    done = _logged({'type': 'Update', 'actor': activity['actor'],
                    'object': {'type': 'Settings', 'id': settings['id']}})
    return {**done, 'object': settings}


def _updated_person(activity: dict, obj: dict, owner: User) -> dict:
    """The owner's own display name, about text and picture, as `update_credentials` saves and federates them: what the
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
    upload = c2s_media.as_upload(picture) if picture is not None else None
    # Before the text, so that a refused picture leaves that unchanged too
    if upload is not None:
        if not replace_avatar(owner, upload):
            raise Refused('Validation failed: the picture could not be made a profile picture', 422)
        process_file_delete(picture.source_url, owner.id)
    set_profile_text(owner, name, about)
    federate_profile(owner)
    person = person_item(owner, owner)
    # The log serves this publicly, so a silenced person's about text must stay unpublished, as in their actor document
    if owner.ban_posts:
        person.pop('source')
    return _logged({'type': 'Update', 'actor': activity['actor'], 'object': person,
                    'to': [PUBLIC], 'cc': [owner.followers_url()]})


def _edited_message(activity: dict, obj: dict, message: ChatMessage, owner: User) -> dict:
    """A direct message's new text, as the alpha API's put_private_message writes and federates it."""
    text = _edited_text(obj, message.body or '')
    recipient = db.session.get(User, message.recipient_id) if message.recipient_id else None
    refusal = may_message(owner, recipient) if recipient is not None else None
    if refusal:   # a block must stop an edit too, as it reaches the recipient like a message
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


def _boosted_post(url, owner: User) -> Post:
    """The post a boost names, if the owner may open it. A comment is refused: only posts are boosted, as on the
    website."""
    row = _seen_object(url, owner)
    if not isinstance(row, Post):
        raise Refused('Only posts can be boosted')
    return row


def _announce(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner boosts a post, through the website's own boost, which records it once and federates it."""
    post = _boosted_post(_url(activity.get('object')), owner)
    if not shared_post.may_boost(owner, post):
        raise Refused('This post cannot be boosted', 403)
    shared_post.boost_post(post.id, SRC_API, auth)
    return _logged(_served(activity, post.ap_id))


def _saved_row(activity: dict, owner: User):
    """The post or comment a save or unsave names; refused when the target is not the owner's bookmarks collection."""
    if _url(activity.get('target')) != bookmarks_url(owner):
        raise Refused('unsupported target')
    return _seen_object(_url(activity.get('object')), owner)


def _private(activity: dict, named: str, owner: User) -> dict:
    """A save as it is logged: type, actor, object and target, with no addressing, so that its id is served to no one
    (`activities_json` answers 404) and nothing is delivered."""
    return _logged({'type': activity['type'], 'actor': activity['actor'], 'object': named,
                    'target': bookmarks_url(owner)})


def _filled(activity: dict, owner: User) -> dict | None:
    """An Add or Remove whose target is a feed puts the community it names into the feed or takes it out, logged with no
    addressing; None when the target is not a feed."""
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


def _pinned(activity: dict, owner: User, auth: Authorised) -> dict | None:
    """An Add or Remove of a post with its community's featured collection as `target`: pinned or unpinned by a
    moderator (`c2s_moderation.pin`); None for any other target."""
    named = c2s_moderation.pin(_url(activity.get('object')), _url(activity.get('target')), activity['type'] == 'Add',
                               owner, auth)
    if named is None:
        return None
    return _logged({**_served(activity, named), 'target': _url(activity.get('target'))})


def _moderated(activity: dict, owner: User, auth: Authorised) -> dict | None:
    """An Add or Remove of a person with a community's moderators collection, or one of the owner's `owners` addresses,
    as `target`: a moderator or owner added or removed (`c2s_communities.change_moderators`), logged with the
    activity's addressing; None for any other target."""
    changed = c2s_communities.change_moderators(activity, owner, auth)
    if changed is None:
        return None
    named, target = changed
    return _logged({**_served(activity, named), 'target': target})


def _add(activity: dict, owner: User, auth: Authorised) -> dict:
    """The owner saves a post or comment (a second save changes nothing), puts a community into a feed (`_filled`),
    pins a post as a moderator (`_pinned`), or adds a moderator or owner to a community (`_moderated`)."""
    if (pinned := _pinned(activity, owner, auth)) is not None:
        return pinned
    if (moderated := _moderated(activity, owner, auth)) is not None:
        return moderated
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
    """The owner unsaves a post or comment (one not saved changes nothing), takes a community out of a feed
    (`_filled`), unpins a post as a moderator (`_pinned`), or removes a moderator or owner from a community
    (`_moderated`)."""
    if (pinned := _pinned(activity, owner, auth)) is not None:
        return pinned
    if (moderated := _moderated(activity, owner, auth)) is not None:
        return moderated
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
    """Whether the owner has saved this post or comment."""
    if isinstance(row, Post):
        return db.session.query(PostBookmark.id).filter_by(user_id=owner.id, post_id=row.id).first() is not None
    return db.session.query(PostReplyBookmark.id).filter_by(user_id=owner.id, post_reply_id=row.id).first() is not None


def reader_state(obj, owner: User) -> dict:
    """What the owner may do with a post or comment they read, and has done: `downvotable`, `downvoted` and `saved`; for
    a post also `boostable` and `boosted`, and for a poll `voted`, `votable` and `localOnly`; its reactions,
    `reactable` and `reacted` (`c2s_reactions.reaction_state`); and `moderation`, the moderation acts they may take
    on it, when any (`c2s_moderation.acts`)."""
    post = obj if isinstance(obj, Post) else obj.post
    banned = _banned_from(owner)
    state = {'downvotable': can_downvote(owner, post.community, banned), 'downvoted': _vote_effect(obj, owner) == -1,
             'saved': _is_saved(obj, owner)}
    if isinstance(obj, Post):
        state['boostable'] = shared_post.may_boost(owner, obj)
        state['boosted'] = db.session.query(PostBoost.id).filter_by(user_id=owner.id, post_id=obj.id).first() is not None
        state.update(c2s_polls.poll_state(obj, owner))
    state.update(c2s_reactions.reaction_state(obj, owner, banned))
    if moderation := c2s_moderation.acts(obj, owner):
        state['moderation'] = moderation
    return state


def _create_poll(activity: dict, obj: dict, owner: User, auth: Authorised) -> dict:
    """A `Question` to one community makes a poll post through the shared post, as the website's and the Mastodon API's
    do; its choices, duration and localOnly read by c2s_polls.poll_input."""
    if _link(obj) is not None or obj.get('attachment') or obj.get('image'):
        raise Refused('A poll has no link or pictures', 400)
    recipients = addressees(activity, obj)
    followers = owner.followers_url()
    others = [url for url in recipients if url not in _PUBLIC_NAMES and url != followers]
    community = _open_community(known_actor(others[0])) if len(others) == 1 and followers not in recipients else None
    if community is None:
        raise Refused('A poll goes to a community', 400)
    if not isinstance(obj.get('name'), str) or not obj['name'].strip():
        raise Refused("Validation failed: Title can't be blank", 400)
    text = _text(obj)
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    fields = {'title': _title(obj, text), 'body': text, 'url': None, 'nsfw': obj.get('sensitive') is True,
              'language_id': _language_id(obj), 'notify_author': True, 'ai_generated': False,
              'visibility': VISIBILITY_PUBLIC, 'content_warning': _warning(obj, None),
              'poll': c2s_polls.poll_input(obj),
              'flair_id': [flair.id for flair in c2s_flair_events.named_flairs(obj, community) or []]}
    _uid, row = shared_post.make_post(fields, community, POST_TYPE_POLL, SRC_API, auth)
    return _created(row)


def _event_community(activity: dict, obj: dict, owner: User) -> Community:
    """The one community an event or poll is addressed to, else refused: neither goes to followers alone."""
    recipients = addressees(activity, obj)
    followers = owner.followers_url()
    others = [url for url in recipients if url not in _PUBLIC_NAMES and url != followers]
    community = _open_community(known_actor(others[0])) if len(others) == 1 and followers not in recipients else None
    if community is None:
        raise Refused('An event goes to a community', 400)
    return community


def _create_event(activity: dict, obj: dict, owner: User, auth: Authorised) -> dict:
    """An `Event` to one community makes an event post through the shared post, as the website's event form does
    (F5): its fields read by c2s_flair_events.event_input, at most one picture as its banner, no link but its 'More
    info' one, and the community's flairs its `tag` names."""
    community = _event_community(activity, obj, owner)
    if c2s_flair_events.other_link(obj):
        raise Refused('An event has no link but its more information link', 400)
    if not isinstance(obj.get('name'), str) or not obj['name'].strip():
        raise Refused("Validation failed: Title can't be blank", 400)
    text = _text(obj)
    if len(text) > MAX_CHARACTERS:
        raise Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    files = c2s_media.pictures(obj, owner)
    if len(files) > 1:
        raise Refused('An event has one picture, its banner', 400)
    fields = {'title': _title(obj, text), 'body': text, 'url': files[0].source_url if files else None,
              'image_alt_text': files[0].alt_text or '' if files else '', 'nsfw': obj.get('sensitive') is True,
              'language_id': _language_id(obj), 'notify_author': True, 'ai_generated': False,
              'visibility': VISIBILITY_PUBLIC, 'content_warning': _warning(obj, None),
              'event': c2s_flair_events.event_input(obj, community),
              'flair_id': [flair.id for flair in c2s_flair_events.named_flairs(obj, community) or []]}
    _uid, row = shared_post.make_post(fields, community, POST_TYPE_EVENT, SRC_API, auth)
    return _created(row)


def _poll_vote(activity: dict, obj: dict, post: Post, owner: User, auth: Authorised) -> dict:
    """The owner's vote, logged without addressing (served to no one; the shared vote federates it). Its `result` is the
    poll, which post_outbox renders."""
    c2s_polls.vote(post, obj['name'], owner, auth)
    logged = _logged({'type': 'Create', 'actor': activity['actor'],
                      'object': {'type': 'Note', 'attributedTo': owner.public_url(), 'name': obj['name'],
                                 'inReplyTo': post.ap_id}})
    return {**logged, 'result': post}


_HANDLERS = {'Create': _create, 'Like': _vote, 'Dislike': _vote, 'Follow': _follow, 'Delete': _delete, 'Read': _read,
             'Update': _update, 'Accept': _accept, 'Ignore': _ignore, 'Block': _block, 'Flag': _flag,
             'Announce': _announce, 'Add': _add, 'Remove': _remove, 'Lock': _lock, 'Reject': _reject}


def _scope_of(activity: dict, owner: User) -> tuple[str, dict | None]:
    """The OAuth scopes an activity needs, space-separated (each must be granted), with the activity an Undo takes back
    (None otherwise). They depend on the object as well as the type, matching the scope the Mastodon API asks for the
    same act; a ban that also removes the person's posts or comments takes `write:statuses` besides `write:blocks`."""
    kind = activity.get('type')
    if kind == 'Undo':
        undone = _undone(activity, owner)
        if undone['type'] == 'Ignore' and c2s_mutes.undoes_mute(undone.get('object'), owner):
            return 'write:mutes', undone
        return SCOPES[undone['type']], undone
    if kind not in _HANDLERS:
        raise Refused('unsupported activity')
    obj = activity.get('object')
    if kind == 'Ignore' and c2s_mutes.names_person(obj, owner):
        return 'write:mutes', None
    if (kind in ('Create', 'Update') and c2s_mutes.is_filter(obj)) or \
            (kind == 'Delete' and c2s_mutes.own_filter(owner, obj) is not None):
        return 'write:filters', None
    if kind == 'Update' and isinstance(obj, dict) and (obj.get('type') in PERSON_TYPES or c2s_settings.is_settings(obj)):
        return 'write:accounts', None
    if kind in ('Add', 'Remove') and _url(activity.get('target')) != bookmarks_url(owner):
        return 'write:statuses', None
    if kind == 'Accept' and c2s_moderation.names_report(_url(obj), owner):
        return 'write:reports', None
    if kind == 'Block' and c2s_moderation.names_community(activity) and c2s_moderation.removes_content(activity):
        return 'write:blocks write:statuses', None
    return SCOPES[kind], None


def _answer(activity: dict):
    """The 201 a client gets: the activity, with its id in `Location`, never cached."""
    if '@context' not in activity:
        activity = {'@context': default_context(), **activity}
    response = jsonify(activity)
    response.status_code = 201
    response.content_type = 'application/activity+json'
    response.headers['Location'] = activity['id']
    response.headers['Cache-Control'] = 'no-store'
    return response


def post_outbox(owner: User, render):
    """An activity from the owner's client, to the outbox of `owner`: checked, carried out through the shared actions,
    answered 201 with its id in `Location`. require_oauth has checked the token. `render` is routes.readers_create,
    passed in as routes imports this module: it draws a vote's `result`, the poll as the owner reads it after voting."""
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
        scopes, undone = _scope_of(activity, owner)
        if (missing := next((scope for scope in scopes.split() if not covers(g.oauth_token.scope, scope)), None)):
            return insufficient_scope(missing)
        done = _undo(activity, undone, owner, auth) if undone is not None else \
            _HANDLERS[activity['type']](activity, owner, auth)
    except Refused as refused:
        db.session.rollback()
        return jsonify({'error': str(refused)}), refused.status
    except Exception as error:
        return failure(error)
    if isinstance(done.get('result'), Post):
        done['result'] = render(done['result'], owner)['object']
    return _answer(done)
