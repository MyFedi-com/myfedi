"""A status's other reads and actions from a Mastodon app: several statuses at once, who favourited and who boosted one,
its edit history, the statuses quoting it, and its translation; and what PieFed has no form of, answered as Mastodon
answers a refusal.

- favourited_by: favourites are upvotes (M5), and who voted is shown on the web to the community's moderators and to
  staff who moderate every community (its voting activity page), so it is listed to them and refused to anyone else,
  as that page refuses them.
- reblogged_by: a boost is public (an Announce to the booster's followers), so its boosters are listed to anyone who
  may read the post. A comment is never boosted.
- history: PieFed keeps no earlier version of an edited post or comment, so the history is the version there is.
- quotes: the posts and comments quoting it that the viewer may read.
- translate: through the translator the web's translate buttons use (TRANSLATE_ENDPOINT); 503 when none is set up or
  it fails, and 403 for a followers-only or direct status, which Mastodon never translates.
- pin: a person pins their own open posts to their profile, up to five (modern UI P4, MU19); a community's moderators'
  pin still shows as `pinned`, and only they undo it.
- mute and unmute: the status's thread (its post's) muted for the viewer's notifications (ruling R4). Revoking a quote
  and setting a quote policy have no form here."""
from flask import current_app, g, jsonify, request
from markupsafe import escape

from app.models import ProfilePin
from app.profiles import PINS_MAX, lock_person, pinnable, pins_of
from app.shared.tasks.people import federate_profile
from app.extensions import db
from app.constants import VISIBILITY_DIRECT, VISIBILITY_FOLLOWERS
from app.local_only import without_hidden_here, without_local_only_actors
from app.mastodon import bp
from app.mastodon.ids import find_status
from app.mastodon.keyed import Kept, page as kept_page
from app.mastodon.paging import Source, link_header, page, window
from app.mastodon.readable import readable
from app.mastodon.statuses import Page
from app.models import Post, PostBoost, PostReply, PostReplyVote, PostVote, User
from app.oauth_server.protect import require_oauth
from app.post.routes import translated
from app.shared.post import mute_thread
from app.utils import allowlist_html, get_recipient_language, is_local_microblogs, user_access

MAX_IDS = 40


def _not_found():
    return jsonify({'error': 'Record not found'}), 404


def _viewer_id() -> int | None:
    return g.oauth_user.id if g.oauth_user else None


def _status(raw: str):
    row = find_status(raw)
    return row if readable(row, _viewer_id()) else None


def _one(row):
    return jsonify(Page(g.oauth_user, [row]).statuses([row])[0])


@bp.route('/api/v1/statuses')
@require_oauth('read:statuses', optional=True)
def statuses_by_id():
    """The statuses `id[]` names that the viewer may read, in the order asked; the rest are left out, as Mastodon
    leaves out what it cannot find."""
    wanted = request.args.getlist('id[]') or request.args.getlist('id')
    rows = [row for row in (_status(raw) for raw in dict.fromkeys(wanted[:MAX_IDS])) if row is not None]
    return jsonify(Page(g.oauth_user, rows).statuses(rows))


def _accounts(query, model):
    people, link = kept_page([Kept(query, model.created_at, model.id)], request.args, 40, 80)
    listing = Page(g.oauth_user, [])
    listing.authors.update({person.id: person for person in people})
    response = jsonify([listing.account(person) for person in people])
    if link is not None:
        response.headers['Link'] = link
    return response


def _sees_votes(row) -> bool:
    """The voting activity page's check (app.post.routes.post_view_voting_activity)."""
    return user_access('moderate all communities', g.oauth_user.id, on=row) or row.community.is_moderator(g.oauth_user)


@bp.route('/api/v1/statuses/<status_id>/favourited_by')
@require_oauth('read:statuses')
def favourited_by(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    if not _sees_votes(row):
        return jsonify({'error': 'This action is not allowed'}), 403
    if isinstance(row, Post):
        query = db.session.query(User, PostVote.created_at, PostVote.id).join(PostVote, PostVote.user_id == User.id) \
            .filter(PostVote.post_id == row.id, PostVote.effect > 0)
        return _accounts(without_local_only_actors(query, User), PostVote)
    query = db.session.query(User, PostReplyVote.created_at, PostReplyVote.id).join(
        PostReplyVote, PostReplyVote.user_id == User.id).filter(PostReplyVote.post_reply_id == row.id,
                                                                PostReplyVote.effect > 0)
    return _accounts(without_local_only_actors(query, User), PostReplyVote)


@bp.route('/api/v1/statuses/<status_id>/reblogged_by')
@require_oauth('read:statuses', optional=True)
def reblogged_by(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    if isinstance(row, PostReply):
        return jsonify([])
    query = db.session.query(User, PostBoost.created_at, PostBoost.id).join(PostBoost, PostBoost.user_id == User.id) \
        .filter(PostBoost.post_id == row.id, User.deleted.is_(False), User.banned.is_(False))
    return _accounts(without_hidden_here(query, User, g.oauth_user is not None), PostBoost)


@bp.route('/api/v1/statuses/<status_id>/history')
@require_oauth('read:statuses', optional=True)
def history(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    entity = Page(g.oauth_user, [row]).statuses([row])[0]
    return jsonify([{'content': entity['content'], 'spoiler_text': entity['spoiler_text'],
                     'sensitive': entity['sensitive'], 'created_at': entity['edited_at'] or entity['created_at'],
                     'account': entity['account'], 'poll': entity['poll'],
                     'media_attachments': entity['media_attachments'], 'emojis': []}])


@bp.route('/api/v1/statuses/<status_id>/quotes')
@require_oauth('read:statuses', optional=True)
def quotes(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    viewer_id = _viewer_id()
    quoted = row.profile_id()
    sources = [Source(Post.query.filter(Post.quote_ap_id == quoted, Post.deleted.is_(False)), Post),
               Source(PostReply.query.filter(PostReply.quote_ap_id == quoted, PostReply.deleted.is_(False)), PostReply)]
    rows = page(sources, window(request.args, lambda found: readable(found, viewer_id)))
    shown = [found for found in rows if readable(found, viewer_id)]
    response = jsonify(Page(g.oauth_user, shown).statuses(shown))
    if (link := link_header(rows)) is not None:
        response.headers['Link'] = link
    return response


def _refuse(reason: str):
    return jsonify({'error': f'Validation failed: {reason}'}), 422


@bp.route('/api/v1/statuses/<status_id>/pin', methods=['POST'])
@require_oauth('write:accounts')
def pin(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    if isinstance(row, Post) and pinnable(row, g.oauth_user):
        if not g.oauth_user.verified or g.oauth_user.banned or g.oauth_user.ban_posts:
            return _refuse('Your account cannot pin posts yet')   # as the web route's validation (security review)
        lock_person(g.oauth_user)
        pins = pins_of(g.oauth_user)
        if not any(existing.post_id == row.id for existing in pins):
            if len(pins) >= PINS_MAX:
                return _refuse(f'You can pin {PINS_MAX} statuses at most')
            db.session.add(ProfilePin(user_id=g.oauth_user.id, post_id=row.id,
                                      position=max((existing.position for existing in pins), default=-1) + 1))
            db.session.commit()
            federate_profile(g.oauth_user)
        return _one(row)
    if isinstance(row, Post) and row.sticky:
        return _one(row)   # pinned already, by its community's moderators
    return _refuse('Only your own public posts can be pinned to your profile')


@bp.route('/api/v1/statuses/<status_id>/unpin', methods=['POST'])
@require_oauth('write:accounts')
def unpin(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    pinned = ProfilePin.query.filter_by(user_id=g.oauth_user.id, post_id=row.id).first() \
        if isinstance(row, Post) else None
    if pinned is not None:
        db.session.delete(pinned)
        db.session.commit()
        federate_profile(g.oauth_user)
        return _one(row)
    if isinstance(row, Post) and row.sticky:
        return _refuse("a community's moderators pinned this post, and only they unpin it")
    return _one(row)


def _thread_muted(status_id, muted: bool):
    """R4: the thread the status is part of (its post's) muted or unmuted for the viewer (app.shared.post.mute_thread):
    no reply in it, nor a mention in one, notifies them. The status, with `muted`."""
    row = _status(status_id)
    if row is None:
        return _not_found()
    mute_thread(g.oauth_user.id, row if isinstance(row, Post) else row.post, muted)
    return _one(row)


@bp.route('/api/v1/statuses/<status_id>/mute', methods=['POST'])
@require_oauth('write:mutes')
def mute_conversation(status_id):
    return _thread_muted(status_id, True)


@bp.route('/api/v1/statuses/<status_id>/unmute', methods=['POST'])
@require_oauth('write:mutes')
def unmute_conversation(status_id):
    return _thread_muted(status_id, False)


@bp.route('/api/v1/statuses/<status_id>/quotes/<quoting_status_id>/revoke', methods=['POST'])
@require_oauth('write:statuses')
def revoke_quote(status_id, quoting_status_id):
    return _refuse('PieFed cannot revoke a quote') if _status(status_id) is not None else _not_found()


@bp.route('/api/v1/statuses/<status_id>/interaction_policy', methods=['PUT'])
@require_oauth('write:statuses')
def interaction_policy(status_id):
    return _refuse('PieFed keeps no quote policy for a status') if _status(status_id) is not None else _not_found()


def _unavailable(reason: str):
    return jsonify({'error': reason}), 503


@bp.route('/api/v1/statuses/<status_id>/translate', methods=['POST'])
@require_oauth('read:statuses')
def translate(status_id):
    row = _status(status_id)
    if row is None:
        return _not_found()
    if row.visibility in (VISIBILITY_FOLLOWERS, VISIBILITY_DIRECT):
        return jsonify({'error': 'This status cannot be translated'}), 403
    if not current_app.config['TRANSLATE_ENDPOINT']:
        return _unavailable('Translation is not configured on this instance')
    body = request.get_json(silent=True) if request.is_json else request.form
    lang = body.get('lang') if isinstance(body, dict) or body is request.form else None
    target = lang if isinstance(lang, str) and lang.strip() else get_recipient_language(g.oauth_user.id)
    done = translated(row, target.strip())
    if not done['body_html'] and not done['title']:
        return _unavailable('The translation service is unavailable')
    content = allowlist_html(done['body_html']) if done['body_html'] else ''
    if done['title'] and not is_local_microblogs(row.community) and not row.microblog:
        content = f'<p><strong>{escape(done["title"])}</strong></p>' + content
    source = done['source']
    if source == 'auto':
        source = row.language_code() if row.language_id else ''
    return jsonify({'content': content, 'spoiler_text': row.content_warning or '', 'language': target.strip(),
                    'detected_source_language': source, 'provider': 'LibreTranslate', 'media_attachments': [],
                    'poll': None})

