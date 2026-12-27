"""People, as a Mastodon app asks for them beyond one account: accounts by id, account search, followers and following,
familiar followers, featured tags and accounts (endorsements).

Followers are shown as the person's profile setting says (app.profile_privacy: a list, a count or nothing), familiar
followers too, and leave out the banned, the deleted and whoever the person blocked. Whom a person follows has no
setting, and PieFed's ActivityPub collection answers others only its count, so it is listed to the person and their
staff alone."""
from urllib.parse import urlencode

from flask import g, jsonify, request
from sqlalchemy import or_
from sqlalchemy.exc import NoResultFound

from app.extensions import db
from app import profile_privacy
from app.mastodon import bp
from app.mastodon.entities import account
from app.mastodon.paging import DEFAULT_LIMIT, MAX_LIMIT
from app.mastodon.search import _accounts
from app.mastodon.statuses import Page
from app.local_only import without_hidden_here
from app.models import User, UserBlock, UserFollower
from app.oauth_server.protect import require_oauth
from app.reads import users as reads_users
from app.mastodon.discover import featured_tag_entity
from app.mastodon.extras import tag_entity
from app.shared import featured

_PG_INT_MAX = 2 ** 31 - 1
MAX_IDS = 40  # Mastodon's own limit


def _viewer_id():
    """The signed-in person's id, or None."""
    return g.oauth_user.id if g.oauth_user else None


def _person(account_id: int) -> User | None:
    """The account an id names, or None for one the reader may not be shown."""
    if account_id > _PG_INT_MAX:
        return None
    try:
        return reads_users.person_by_id(account_id, g.oauth_user is not None, reads_users.BY_NAME)
    except NoResultFound:
        return None


def _ids(name: str) -> list[int]:
    """The account ids of a repeated query field (`name[]` or `name`), at most MAX_IDS."""
    values = request.args.getlist(f'{name}[]') or request.args.getlist(name)
    return [int(value) for value in values[:MAX_IDS] if value.isdigit() and int(value) <= _PG_INT_MAX]


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def _limit() -> int:
    """The page size asked for: Mastodon's 40 unless given, at most 80."""
    value = request.args.get('limit', '')
    return min(max(int(value), 1), MAX_LIMIT * 2) if value.isdigit() else DEFAULT_LIMIT * 2


@bp.route('/api/v1/accounts')
@require_oauth('read:accounts', optional=True)
def accounts_by_id():
    """The accounts the ids name, without those not found."""
    found = []
    for account_id in _ids('id'):
        person = _person(account_id)
        if person is not None:
            found.append(account(person, _viewer_id()))
    return jsonify(found)


@bp.route('/api/v1/accounts/search')
@require_oauth('read:accounts')
def search_accounts():
    """Accounts by name."""
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])
    offset = request.args.get('offset', '')
    return jsonify(_accounts(q, g.oauth_user.id, _limit() // 2, int(offset) if offset.isdigit() else 0,
                             Page(g.oauth_user, [])))


def _people(person: User):
    """The accounts a list may name: not banned, not deleted, not hidden on this domain, and none `person` blocked
    (as user_followers_count counts them)."""
    blocked = db.session.query(UserBlock.blocked_id).filter(UserBlock.blocker_id == person.id)
    query = User.query.filter(User.banned.is_(False), User.deleted.is_(False), User.id.notin_(blocked))
    return without_hidden_here(query, User, g.oauth_user is not None)


def _followers_of(person: User):
    """Accepted followers: a local one's own (outward) follow, a remote one's inward row on the person."""
    outward = db.session.query(UserFollower.local_user_id).filter(
        UserFollower.remote_user_id == person.id, UserFollower.is_inward.is_(False),
        UserFollower.is_accepted.is_(True))
    inward = db.session.query(UserFollower.remote_user_id).filter(
        UserFollower.local_user_id == person.id, UserFollower.is_inward.is_(True), UserFollower.is_accepted.is_(True))
    return _people(person).filter(or_(User.id.in_(outward), User.id.in_(inward)))


def _page(people_query):
    """A page of people, newest id first (`max_id` an account id), with Mastodon's Link to the next page."""
    limit = _limit()
    max_id = request.args.get('max_id', '')
    if max_id.isdigit() and int(max_id) <= _PG_INT_MAX:
        people_query = people_query.filter(User.id < int(max_id))
    people = people_query.order_by(User.id.desc()).limit(limit).all()
    response = jsonify([account(person, _viewer_id()) for person in people])
    if len(people) == limit:
        query = urlencode({'max_id': people[-1].id, 'limit': limit})
        response.headers['Link'] = f'<{request.base_url}?{query}>; rel="next"'
    return response


@bp.route('/api/v1/accounts/<int:account_id>/followers')
@require_oauth('read:accounts', optional=True)
def account_followers(account_id):
    """An account's followers, or none where its profile setting hides the list."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    if profile_privacy.followers_shown(person, _viewer_id()) != profile_privacy.FOLLOWERS_LIST:
        return jsonify([])
    return _page(_followers_of(person))


@bp.route('/api/v1/accounts/<int:account_id>/following')
@require_oauth('read:accounts', optional=True)
def account_following(account_id):
    """Whom a local account follows, listed only to that person and their staff."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    if not person.is_local() or not profile_privacy.exempt(person, _viewer_id()):
        return jsonify([])
    followed = db.session.query(UserFollower.remote_user_id).filter(
        UserFollower.local_user_id == person.id, UserFollower.is_inward.is_(False),
        UserFollower.is_accepted.is_(True))
    return _page(_people(person).filter(User.id.in_(followed)))


@bp.route('/api/v1/accounts/familiar_followers')
@require_oauth('read:follows')
def familiar_followers():
    """For each account asked for, the people the viewer follows who follow it, where its followers are shown."""
    mine = db.session.query(UserFollower.remote_user_id).filter(
        UserFollower.local_user_id == g.oauth_user.id, UserFollower.is_inward.is_(False),
        UserFollower.is_accepted.is_(True))
    answer = []
    for account_id in _ids('id'):
        person = _person(account_id)
        if person is None:
            continue
        people = []
        if profile_privacy.followers_shown(person, g.oauth_user.id) == profile_privacy.FOLLOWERS_LIST:
            people = _followers_of(person).filter(User.id.in_(mine)).order_by(User.id).limit(MAX_LIMIT).all()
        answer.append({'id': str(person.id), 'accounts': [account(friend, g.oauth_user.id) for friend in people]})
    return jsonify(answer)


@bp.route('/api/v1/featured_tags')
@require_oauth('read:accounts')
def featured_tags():
    """The person's own featured hashtags."""
    return jsonify([featured_tag_entity(row, g.oauth_user) for row in featured.featured_tags_of(g.oauth_user.id)])


@bp.route('/api/v1/featured_tags/suggestions')
@require_oauth('read:accounts')
def featured_tag_suggestions():
    """The hashtags the person has used most and not featured, as Tags."""
    return jsonify([tag_entity(tag) for tag in featured.suggested_tags(g.oauth_user.id)])


@bp.route('/api/v1/accounts/<int:account_id>/featured_tags')
@require_oauth('read:accounts', optional=True)
def account_featured_tags(account_id):
    """An account's featured hashtags: a remote one's are those its actor's featuredTags named when its profile was last
    refreshed (app.activitypub.featured_collections)."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    return jsonify([featured_tag_entity(row, person) for row in featured.featured_tags_of(person.id)])


@bp.route('/api/v1/accounts/<int:account_id>/identity_proofs')
@require_oauth('read:accounts', optional=True)
def accounts_empty(account_id):
    """None kept: identity proofs (Keybase's, which Mastodon itself retired)."""
    return jsonify([]) if _person(account_id) is not None else _not_found()


@bp.route('/api/v1/endorsements')
@require_oauth('read:accounts')
def endorsements():
    """The accounts the person features and still follows, a page as followers are paged."""
    return _page(_people(g.oauth_user).filter(User.id.in_(featured.endorsed_ids(g.oauth_user.id))))


@bp.route('/api/v1/accounts/<int:account_id>/endorsements')
@require_oauth('read:accounts', optional=True)
def account_endorsements(account_id):
    """The accounts a person features on their profile: public, as they chose to show them."""
    person = _person(account_id)
    if person is None:
        return _not_found()
    return _page(_people(person).filter(User.id.in_(featured.endorsed_ids(person.id))))
