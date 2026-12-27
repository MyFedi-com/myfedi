"""A person's own records from PeerTube's app: one subscription, their sessions (the OAuth tokens they hold on this
domain, revoked as the web's settings page revokes an app), their votes on videos, and a person's followers as the
Mastodon API lists them, with that person's privacy setting."""
from flask import g, jsonify, request
from sqlalchemy import desc

from app.extensions import db
from app.mastodon.people import _followers_of
from app.models import OAuthApp, OAuthToken, Post, PostVote, User
from app.oauth_server import tokens
from app.peertube import bp, entities
from app.peertube.actors import find_person
from app.peertube.auth import signed_in
from app.peertube.entities import not_found, problem
from app.peertube.subscriptions import _is_member, _named
from app.reads.posts import KEYSET_PAGES, Listing, post_listing
from app.reads.viewer import Restrictions
from app.profile_privacy import FOLLOWERS_LIST, followers_shown
from app.storefront import current_storefront


@bp.route('/api/v1/users/me/subscriptions/<path:handle>')
@signed_in()
def get_subscription(handle):
    """One channel the person is subscribed to, or 404."""
    community = _named(handle)
    if community is None or not _is_member(g.oauth_user, community):
        return not_found()
    return jsonify(entities.channel(community))


def _mine(user_id: int):
    """The refusal for asking about anyone else's sessions, or None."""
    if user_id != g.oauth_user.id:
        return problem(403, 'forbidden', "Only one's own sessions are listed and revoked")
    return None


def _live_tokens():
    """The person's unrevoked tokens on this domain."""
    return OAuthToken.query.filter(OAuthToken.user_id == g.oauth_user.id, OAuthToken.revoked_at.is_(None),
                                   OAuthToken.domain == current_storefront().domain)


def _session(token: OAuthToken) -> dict:
    """A token as PeerTube's session. PieFed keeps no IP address of one."""
    device = (db.session.get(OAuthApp, token.app_id).name or '')[:100]
    return {'id': token.id, 'currentSession': token.id == g.oauth_token.id, 'loginDevice': device, 'loginIP': None,
            'loginDate': entities.timestamp(token.created_at), 'lastActivityDevice': device, 'lastActivityIP': None,
            'lastActivityDate': entities.timestamp(token.last_used_at or token.created_at),
            'createdAt': entities.timestamp(token.created_at)}


@bp.route('/api/v1/users/<int:user_id>/token-sessions')
@signed_in()
def token_sessions(user_id):
    """The person's sessions, newest first."""
    return _mine(user_id) or entities.paged(_live_tokens().order_by(desc(OAuthToken.created_at), desc(OAuthToken.id)),
                                            _session)


@bp.route('/api/v1/users/<int:user_id>/token-sessions/<int:session_id>/revoke')
@signed_in('write')
def revoke_token_session(user_id, session_id):
    """PeerTube's own GET. A token is read from the Authorization header alone, never a cookie, so a link cannot
    revoke anyone's session for them."""
    refusal = _mine(user_id)
    if refusal is not None:
        return refusal
    token = _live_tokens().filter(OAuthToken.id == session_id).first()
    if token is None:
        return not_found()
    tokens.revoke(token)
    return '', 200


RATINGS = {'like': PostVote.effect > 0, 'dislike': PostVote.effect < 0}


def _rating(row) -> dict:
    """A (PostVote, Post) row as PeerTube's rating."""
    vote, post = row
    return {'video': entities.video(post), 'rating': 'like' if vote.effect > 0 else 'dislike'}


@bp.route('/api/v1/accounts/<handle>/ratings')
@signed_in()
def account_ratings(handle):
    """The person's own votes on the videos they may play here, newest first; anyone else's are refused, as PeerTube
    refuses them."""
    person = find_person(handle)
    if person is None:
        return not_found()
    if person.id != g.oauth_user.id:
        return problem(403, 'forbidden', "Only one's own ratings are listed")
    videos = post_listing(person, Restrictions(person.id), Listing(sort='', ignore_sticky=True), KEYSET_PAGES).posts \
        .filter(entities.playable_clause()).order_by(None).with_entities(Post.id)
    query = db.session.query(PostVote, Post).join(Post, Post.id == PostVote.post_id).filter(
        PostVote.user_id == person.id, PostVote.effect != 0, PostVote.post_id.in_(videos))
    if (wanted := request.args.get('rating')) in RATINGS:
        query = query.filter(RATINGS[wanted])
    return entities.paged(query.order_by(desc(PostVote.created_at), desc(PostVote.id)), _rating)


def _follower(person: User):
    """The function that shows a follower of `person` as PeerTube's follow."""
    def entity(follower: User) -> dict:
        when = entities.timestamp(follower.created or entities.EPOCH)
        return {'id': follower.id, 'follower': entities.account(follower), 'following': entities.account(person),
                'score': 1000, 'state': 'accepted', 'createdAt': when, 'updatedAt': when}
    return entity


@bp.route('/api/v1/accounts/<handle>/followers')
@signed_in(optional=True)
def account_followers(handle):
    """A person's followers, where they show their list to this reader: else none."""
    person = find_person(handle)
    if person is None:
        return not_found()
    if followers_shown(person, entities.viewer_id()) != FOLLOWERS_LIST:
        return entities.empty()
    return entities.paged(_followers_of(person).order_by(desc(User.id)), _follower(person))
