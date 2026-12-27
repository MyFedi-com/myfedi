"""Writing a status from a Mastodon app.

Where a status goes: with `in_reply_to_id`, it is a comment on that post, or under that comment. Otherwise, one
mentioning a community (`@name@host` or `!name@host`, the first one it names) is a post there, and any other a post in
the person's microblogs, both titled as an inbound Mastodon note is (`microblog_content_to_title`).

Each runs through the shared create, edit and delete functions, as the token's person. `spoiler_text` is the content
warning, `sensitive` NSFW, `private` visibility followers-only (microblogs alone take it); `direct` is a chat message
(app.mastodon.chats). `media_ids` make an image post (one) or a gallery (two to four), and go in a comment's body as
pictures. A `poll` makes a poll post (app.mastodon.polls), and `scheduled_at` a scheduled one
(app.mastodon.scheduled)."""
import re

from flask import g, jsonify, request
from sqlalchemy import func

from app.extensions import cache, db
from app.activitypub.util import find_microblogging_community
from app.constants import CONTENT_WARNING_MAX, POST_STATUS_SCHEDULED, POST_TYPE_ARTICLE, POST_TYPE_GALLERY, POST_TYPE_LINK, POST_TYPE_POLL, SRC_API, \
    VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.local_names import local_named
from app.local_only import hidden_here
from app.mastodon import bp
from app.mastodon import ids
from app.mastodon.chats import DirectRefused, chat_status, delete_chat, find_chat, write_direct
from app.mastodon.errors import failure
from app.mastodon.ids import find_status
from app.mastodon.instance import MAX_CHARACTERS, MAX_MEDIA_ATTACHMENTS
from app.mastodon.media import description_text, own_uploads
from app.mastodon.polls import PollRefused, poll_input
from app.mastodon.scheduled import TooSoon, scheduled_at, scheduled_entity
from app.mastodon.statuses import Page
from app.mastodon.timelines import readable
from app.models import ChatMessage, Community, Language, Post, PostReply
from app.oauth_server.protect import require_oauth
from app.shared import post as shared_post
from app.shared import reply as shared_reply
from app.storefront import domain_for_host
from app.utils import Authorised, html_to_text, is_local_microblogs, markdown_to_html, microblog_content_to_title, \
    site_language_id

TITLE_MAX = 255
IDEMPOTENCY_SECONDS = 3600
COMMUNITY_MENTION = re.compile(r'(?<![\w@!])[@!]([A-Za-z0-9_]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b')
_VISIBILITY = {'public': VISIBILITY_PUBLIC, 'unlisted': VISIBILITY_PUBLIC, 'private': VISIBILITY_FOLLOWERS}


class _Refused(Exception):
    """A write refused: the words and the status `guarded` answers with. Raised anywhere under a write here."""
    def __init__(self, message: str, status: int = 422):
        """`message` is shown to the person; `status` is 422 unless given."""
        super().__init__(message)
        self.status = status


def _fields() -> dict:
    """The request's fields, from JSON (Tusky's) or a form; `media_ids[]` as a list either way."""
    if request.is_json:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise _Refused('Validation failed: the body is not an object')
        return body
    fields = request.form.to_dict()
    fields['media_ids'] = request.form.getlist('media_ids[]') or request.form.getlist('media_ids')
    return fields


def _text(fields: dict, name: str) -> str:
    """A text field, '' when it is missing; refused when it is not text."""
    value = fields.get(name) or ''
    if not isinstance(value, str):
        raise _Refused(f'Validation failed: {name} is not text')
    return value


def _warning(fields: dict) -> str | None:
    """The status's `spoiler_text`, a blank one none; as the website's form, at most CONTENT_WARNING_MAX characters."""
    warning = _text(fields, 'spoiler_text').strip() or None
    if warning is not None and len(warning) > CONTENT_WARNING_MAX:
        raise _Refused(f'Validation failed: Content warning is longer than {CONTENT_WARNING_MAX} characters')
    return warning


def _truthy(value) -> bool:
    """Whether a field's value means yes, as Mastodon's forms write it."""
    return value is True or str(value).lower() in ('1', 'true')


def _language_id(code) -> int | None:
    """The language a code names, else the site's own."""
    if isinstance(code, str) and code:
        language = Language.query.filter(func.lower(Language.code) == code.lower()).first()
        if language is not None:
            return language.id
    return site_language_id()


def _visibility(fields: dict) -> str:
    """PieFed's visibility for Mastodon's; `unlisted` is public, as PieFed has no such thing. `direct` never reaches
    this."""
    wanted = fields.get('visibility') or 'public'
    if wanted not in _VISIBILITY:
        raise _Refused(f'Validation failed: {wanted!r} is not a visibility')
    return _VISIBILITY[wanted]


def _mentioned_community(text: str) -> Community | None:
    """The first community the status names, here or on a peer this instance knows; None for none."""
    for match in COMMUNITY_MENTION.finditer(text):
        name, host = match.group(1).lower(), match.group(2).lower()
        hosted = domain_for_host(host)
        if hosted is not None:
            community = Community.query.filter(local_named(Community, name, hosted)).first()
        else:
            community = Community.query.filter(func.lower(Community.name) == name,
                                               func.lower(Community.ap_domain) == host).first()
        if community is not None and not community.banned and not hidden_here(community, True):
            return community
    return None


def _title(text: str) -> str:
    """As an inbound Mastodon note is titled: its first sentence, else its text. It can be empty (text that renders to
    nothing), as an image-only note's is."""
    title = microblog_content_to_title(markdown_to_html(text))[0] or html_to_text(markdown_to_html(text))
    return ' '.join(title.split())[:TITLE_MAX]


def _respond(row, status: int = 200):
    """The entity the app expects for what was written: a chat message, a scheduled post (a ScheduledStatus) or a
    status."""
    db.session.expire(row)
    if isinstance(row, ChatMessage):
        return jsonify(chat_status(row, g.oauth_user.id)), status
    if isinstance(row, Post) and row.status == POST_STATUS_SCHEDULED:
        return jsonify(scheduled_entity(row)), status
    entity = Page(g.oauth_user, [row]).statuses([row])[0]
    return jsonify(entity), status


def guarded(write):
    """Runs `write`, answering a refusal as Mastodon does (app.mastodon.errors)."""
    try:
        return write()
    except _Refused as refused:
        db.session.rollback()
        return jsonify({'error': str(refused)}), refused.status
    except Exception as error:
        return failure(error)


def _media(fields: dict) -> list:
    """The viewer's own uploads `media_ids` names, at most MAX_MEDIA_ATTACHMENTS; an id of anyone else's, or of
    nothing, refused."""
    raw = fields.get('media_ids') or []
    if not isinstance(raw, list):
        raise _Refused('Validation failed: media_ids is not a list')
    if len(raw) > MAX_MEDIA_ATTACHMENTS:
        raise _Refused(f'Validation failed: at most {MAX_MEDIA_ATTACHMENTS} attachments')
    files = own_uploads(g.oauth_user.id, raw)
    if len(files) != len(raw):
        raise _Refused('Validation failed: an attachment is not yours or not there')
    return files


def album_of(files: list) -> list[dict]:
    """The uploads as the pictures of a gallery post, for shared_post.make_post."""
    return [{'url': file.source_url, 'alt_text': file.alt_text, 'file_name': file.file_name} for file in files]


def with_pictures(text: str, files: list) -> str:
    """A comment holds no attachments: its pictures go in its body, as Markdown images, which PieFed renders."""
    pictures = ['![{}]({})'.format((file.alt_text or '').replace(']', ''), file.source_url) for file in files]
    return '\n\n'.join([part for part in (text.strip(), *pictures) if part])


def write_status(fields: dict):
    """A status as POST /api/v1/statuses makes it (where it goes is in the file's header): the post, comment or chat
    message made. Refusals are _Refused, so call it through `guarded`."""
    text = _text(fields, 'status')
    files = _media(fields)
    if not text.strip() and not files:
        raise _Refused("Validation failed: Text can't be blank")
    if len(text) > MAX_CHARACTERS:
        raise _Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
    try:
        when = scheduled_at(fields.get('scheduled_at'))
    except TooSoon as refusal:
        raise _Refused(str(refusal)) from None
    if when is not None and (fields.get('in_reply_to_id') or fields.get('visibility') == 'direct'):
        raise _Refused('Validation failed: PieFed schedules posts, not comments or direct messages')
    if fields.get('visibility') == 'direct':
        if fields.get('poll') is not None:
            raise _Refused('Validation failed: a direct message has no poll')
        try:
            return write_direct(text, files, fields.get('in_reply_to_id'))
        except DirectRefused as refusal:
            raise _Refused(str(refusal), refusal.status) from None
    warning = _warning(fields)
    language_id = _language_id(fields.get('language'))
    visibility = _visibility(fields)
    try:
        poll = poll_input(fields)
    except PollRefused as refusal:
        raise _Refused(str(refusal)) from None
    if poll and (files or fields.get('in_reply_to_id')):
        raise _Refused('Validation failed: a poll has no attachments, and a comment no poll')
    auth = Authorised(g.oauth_user)
    if reply_to := fields.get('in_reply_to_id'):
        parent = find_status(str(reply_to))
        if not readable(parent, g.oauth_user.id):
            raise _Refused('Record not found', 404)
        post = parent if isinstance(parent, Post) else parent.post
        _uid, reply = shared_reply.make_reply(
            {'body': with_pictures(text, files), 'notify_author': True, 'language_id': language_id,
             'content_warning': warning},
            post, parent.id if isinstance(parent, PostReply) else None, SRC_API, auth)
        return reply
    community = _mentioned_community(text) or find_microblogging_community(g.oauth_user.home_domain())
    fields_in = {'title': _title(text), 'body': text, 'url': None, 'nsfw': _truthy(fields.get('sensitive')),
                 'language_id': language_id, 'notify_author': True, 'ai_generated': False, 'visibility': visibility,
                 'content_warning': warning}
    if when is not None:
        fields_in.update(scheduled_for=when, timezone='UTC')
    if fields.get('local_only') is not None:  # glitch-soc's field; left out, the author's own setting decides
        fields_in['local_only'] = _truthy(fields['local_only'])
    kind, album = POST_TYPE_ARTICLE, None
    if poll:
        kind = POST_TYPE_POLL
        fields_in['poll'] = poll
    if len(files) == 1:  # edit_post makes a link to one picture an image post
        kind = POST_TYPE_LINK
        fields_in.update(url=files[0].source_url, image_alt_text=files[0].alt_text or '')
    elif files:
        kind, album = POST_TYPE_GALLERY, album_of(files)
    _uid, post = shared_post.make_post(fields_in, community, kind, SRC_API, auth, album=album)
    return post


@bp.route('/api/v1/statuses', methods=['POST'])
@require_oauth('write:statuses')
def create_status():
    """A new status. A repeat with the same `Idempotency-Key` within an hour answers the status the first one made, as
    an app sends one again after a lost answer."""
    key = request.headers.get('Idempotency-Key', '').strip()
    cache_key = f'mastodon:idempotency:{g.oauth_user.id}:{key}'[:250] if key else None
    if cache_key and (made := cache.get(cache_key)):
        row = find_status(made) or find_chat(made)
        if row is not None and not row.deleted:
            return _respond(row)

    def write():
        row = write_status(_fields())
        if cache_key:
            made = str(row.id) if isinstance(row, ChatMessage) else ids.status_id(row)
            cache.set(cache_key, made, timeout=IDEMPOTENCY_SECONDS)
        return _respond(row)
    return guarded(write)


def _own(status: str):
    """The viewer's own post or comment `status` names, or a refusal: another's is not theirs to change."""
    row = find_status(status)
    if not readable(row, g.oauth_user.id):
        raise _Refused('Record not found', 404)
    if row.user_id != g.oauth_user.id:
        raise _Refused('This action is not allowed', 403)
    return row


@bp.route('/api/v1/statuses/<status_id>', methods=['DELETE'])
@require_oauth('write:statuses')
def delete_status(status_id):
    """Deletes the person's own status or chat message. Answers it with its source text, so an app can offer to write it
    again."""
    def write():
        if (message := find_chat(status_id)) is not None:
            if message.deleted:
                raise _Refused('Record not found', 404)
            try:
                return jsonify(delete_chat(message, g.oauth_user.id))
            except DirectRefused as refusal:
                raise _Refused(str(refusal), refusal.status) from None
        row = _own(status_id)
        entity = Page(g.oauth_user, [row]).statuses([row])[0]
        entity['text'] = row.body or ''
        auth = Authorised(g.oauth_user)
        if isinstance(row, Post):
            shared_post.delete_post(row.id, True, SRC_API, auth)
        else:
            shared_reply.delete_reply(row.id, SRC_API, auth)
        return jsonify(entity)
    return guarded(write)


@bp.route('/api/v1/statuses/<status_id>/source')
@require_oauth('read:statuses')
def status_source(status_id):
    """The text of the person's own status as they wrote it, for an app's edit form."""
    def read():
        row = _own(status_id)
        return jsonify({'id': ids.status_id(row), 'text': row.body or '', 'spoiler_text': row.content_warning or ''})
    return guarded(read)


def _media_attributes(fields: dict) -> list[dict]:
    """Mastodon 4.1's media_attributes[] of an edit: a JSON list of {id, description}, or a form's
    media_attributes[][id] and media_attributes[][description], paired in order."""
    if request.is_json:
        items = fields.get('media_attributes')
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    return [{'id': raw, 'description': text} for raw, text in zip(request.form.getlist('media_attributes[][id]'),
                                                                  request.form.getlist('media_attributes[][description]'))]


def _describe_media(fields: dict) -> None:
    """Each named upload of the person's own takes its new description, as PUT /api/v1/media/:id gives it; anyone
    else's, or an id naming none, is passed over."""
    for item in _media_attributes(fields):
        if 'description' in item:
            for file in own_uploads(g.oauth_user.id, [item.get('id')]):
                file.alt_text = description_text(item['description'])
    db.session.commit()


@bp.route('/api/v1/statuses/<status_id>', methods=['PUT'])
@require_oauth('write:statuses')
def edit_status(status_id):
    """Edits the person's own post or comment, and the descriptions of its pictures."""
    def write():
        row = _own(status_id)
        fields = _fields()
        text = _text(fields, 'status')
        if not text.strip():
            raise _Refused("Validation failed: Text can't be blank")
        if len(text) > MAX_CHARACTERS:
            raise _Refused(f'Validation failed: Text is longer than {MAX_CHARACTERS} characters')
        changes = {'body': text, 'notify_author': row.notify_author,
                   'language_id': _language_id(fields.get('language')) if fields.get('language') else row.language_id,
                   'content_warning': _warning(fields)}
        auth = Authorised(g.oauth_user)
        if isinstance(row, PostReply):
            shared_reply.edit_reply({**changes, 'distinguished': row.distinguished}, row, row.post, SRC_API, auth)
        else:
            title = _title(text) if is_local_microblogs(row.community) else row.title
            shared_post.edit_post({**changes, 'title': title, 'url': row.url, 'nsfw': _truthy(fields.get('sensitive')),
                                   'ai_generated': row.ai_generated}, row, row.type, SRC_API, auth=auth)
        _describe_media(fields)
        return _respond(row)
    return guarded(write)
