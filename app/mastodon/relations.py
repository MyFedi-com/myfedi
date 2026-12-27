"""A person's relations to others from a Mastodon app: follow, unfollow, block and unblock, the Relationship between the
viewer and others, and the requests to follow the viewer. Each runs through the shared function the web and the alpha
API use (app.shared.user).

A mute takes the account out of the viewer's timelines, and with `notifications` out of their notifications, for
`duration` seconds (0: until unmuted). A follow is `requested` until a local account that approves its followers, or a
remote one's server, accepts it."""
from flask import g, jsonify, request

from app.extensions import db
from app.constants import SRC_API
from app.local_only import found_here
from app.mastodon import bp
from app.mastodon.errors import failure
from app.mastodon.statuses import Page
from app.models import InstanceBlock, User, UserBlock, UserFollower, UserMute, UserNote, utcnow
from app.oauth_server.protect import require_oauth
from app.shared import featured
from app.shared import user as shared_user
from app.utils import Authorised

_PG_INT_MAX = 2 ** 31 - 1


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def _person(account_id: int) -> User | None:
    """The account an id names, or None for nobody's, a deleted one's or one hidden here alike."""
    if account_id > _PG_INT_MAX:
        return None
    person = found_here(User, account_id)
    return person if person is not None and not person.deleted else None


def _outward(follower_id: int, followed_id: int):
    """The follow `follower_id` (a local account) made of `followed_id`, or None."""
    return UserFollower.query.filter(UserFollower.local_user_id == follower_id,
                                     UserFollower.remote_user_id == followed_id,
                                     UserFollower.is_inward == False).first()


def _inward(user_id: int, follower_id: int):
    """A remote account's follow of the local `user_id`, as the inbox recorded it, or None."""
    return UserFollower.query.filter(UserFollower.local_user_id == user_id,
                                     UserFollower.remote_user_id == follower_id,
                                     UserFollower.is_inward == True).first()


def _blocks(blocker_id: int, blocked_id: int) -> bool:
    """Whether one person blocks the other."""
    return db.session.query(UserBlock.id).filter_by(blocker_id=blocker_id, blocked_id=blocked_id).first() is not None


def _mute(muter_id: int, muted_id: int):
    """The mute in force, or None (an expired one counts no more)."""
    return UserMute.query.filter(UserMute.muter_id == muter_id, UserMute.muted_id == muted_id).filter(
        (UserMute.expires_at == None) | (UserMute.expires_at > utcnow())).first()


def relationship(me: User, other_id: int) -> dict:
    """Mastodon's Relationship of `me` to another account."""
    mine = _outward(me.id, other_id)
    mute = _mute(me.id, other_id)
    theirs = _outward(other_id, me.id) or _inward(me.id, other_id)  # a local follower's row is their own
    return {'id': str(other_id), 'following': bool(mine and mine.is_accepted is True), 'showing_reblogs': True,
            'notifying': False, 'languages': None,
            'followed_by': bool(theirs and theirs.is_accepted is True),
            'blocking': _blocks(me.id, other_id), 'blocked_by': _blocks(other_id, me.id),
            'muting': mute is not None, 'muting_notifications': bool(mute and mute.notifications),
            'requested': bool(mine and mine.is_accepted is None),
            'requested_by': bool(theirs and theirs.is_accepted is None),
            'domain_blocking': _domain_blocked(me.id, other_id), 'endorsed': featured.endorsed(me.id, other_id),
            'note': _note(me.id, other_id)}


def _domain_blocked(me_id: int, other_id: int) -> bool:
    """Whether the viewer blocks the other's server (an instance block: Mastodon's domain block, app.mastodon.saved)."""
    other = db.session.get(User, other_id)
    return other is not None and other.instance_id is not None and db.session.query(InstanceBlock).filter_by(
        user_id=me_id, instance_id=other.instance_id).first() is not None


def _note(me_id: int, other_id: int) -> str:
    """The viewer's private note on the other (the web's note on a profile)."""
    note = UserNote.query.filter(UserNote.user_id == me_id, UserNote.target_id == other_id).first()
    return note.body or '' if note is not None else ''


def _act(account_id: int, action):
    """Runs one of app.shared.user's functions on the account, and answers the Relationship after it."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    try:
        action(person.id, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    db.session.expire_all()
    return jsonify(relationship(g.oauth_user, person.id))


@bp.route('/api/v1/accounts/<int:account_id>/follow', methods=['POST'])
@require_oauth('write:follows')
def follow(account_id):
    """Follows an account, or asks to."""
    return _act(account_id, shared_user.follow_user)


@bp.route('/api/v1/accounts/<int:account_id>/unfollow', methods=['POST'])
@require_oauth('write:follows')
def unfollow(account_id):
    """Unfollows an account."""
    return _act(account_id, shared_user.unfollow_user)


@bp.route('/api/v1/accounts/<int:account_id>/block', methods=['POST'])
@require_oauth('write:blocks')
def block(account_id):
    """Blocks an account."""
    return _act(account_id, shared_user.block_another_user)


@bp.route('/api/v1/accounts/<int:account_id>/unblock', methods=['POST'])
@require_oauth('write:blocks')
def unblock(account_id):
    """Unblocks an account."""
    return _act(account_id, shared_user.unblock_another_user)


def _fields() -> dict:
    """The request's fields: a JSON object or a form."""
    body = request.get_json(silent=True) if request.is_json else request.form
    return body if isinstance(body, dict) else {}


def _seconds(value) -> int:
    """`duration`: a whole number of seconds, 0 (or nothing usable) for a mute without end."""
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


@bp.route('/api/v1/accounts/<int:account_id>/mute', methods=['POST'])
@require_oauth('write:mutes')
def mute(account_id):
    """Mutes an account, with its notifications unless `notifications` is false."""
    fields = _fields()
    notifications = str(fields.get('notifications', True)).lower() not in ('false', '0')
    return _act(account_id, lambda person_id, src, auth: shared_user.mute_user(
        person_id, notifications, _seconds(fields.get('duration')), src, auth))


@bp.route('/api/v1/accounts/<int:account_id>/unmute', methods=['POST'])
@require_oauth('write:mutes')
def unmute(account_id):
    """Unmutes an account."""
    return _act(account_id, shared_user.unmute_user)


@bp.route('/api/v1/mutes')
@require_oauth('read:mutes')
def mutes():
    """The accounts the person mutes, all on one page."""
    people = User.query.filter(User.id.in_(shared_user.muted_ids(g.oauth_user.id)), User.deleted == False).all()
    page = Page(g.oauth_user, [])
    page.authors.update({person.id: person for person in people})
    return jsonify([page.account(person) for person in people])


@bp.route('/api/v1/accounts/relationships')
@require_oauth('read:follows')
def relationships():
    """The Relationship to each account `id[]` names, without those not found."""
    wanted = request.args.getlist('id[]') or request.args.getlist('id')
    answer = []
    for raw in dict.fromkeys(wanted):
        if raw.isdigit() and (person := _person(int(raw))) is not None:
            answer.append(relationship(g.oauth_user, person.id))
    return jsonify(answer)


@bp.route('/api/v1/accounts/<int:account_id>/remove_from_followers', methods=['POST'])
@require_oauth('write:follows')
def remove_from_followers(account_id):
    """The account no longer follows the viewer (app.shared.user.remove_follower: a remote one's server gets a Reject of
    its Follow). Mastodon answers the Relationship whether or not they followed."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    shared_user.remove_follower(g.oauth_user, person.id)
    db.session.expire_all()
    return jsonify(relationship(g.oauth_user, person.id))


@bp.route('/api/v1/follow_requests')
@require_oauth('read:follows')
def follow_requests():
    """The people asking to follow the person, all on one page."""
    people = shared_user.follow_requests_of(g.oauth_user)
    page = Page(g.oauth_user, [])
    page.authors.update({person.id: person for person in people})
    return jsonify([page.account(person) for person in people])


def _answer(account_id: int, accept: bool):
    """Accepts or rejects a request to follow the person."""
    if account_id > _PG_INT_MAX or not shared_user.answer_follow_request(g.oauth_user, account_id, accept):
        return _not_found()
    db.session.expire_all()
    return jsonify(relationship(g.oauth_user, account_id))


@bp.route('/api/v1/follow_requests/<int:account_id>/authorize', methods=['POST'])
@require_oauth('write:follows')
def authorize_follow_request(account_id):
    """Accepts a follow request."""
    return _answer(account_id, True)


@bp.route('/api/v1/follow_requests/<int:account_id>/reject', methods=['POST'])
@require_oauth('write:follows')
def reject_follow_request(account_id):
    """Rejects a follow request."""
    return _answer(account_id, False)
