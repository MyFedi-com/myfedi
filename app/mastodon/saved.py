"""What a person keeps, listed for a Mastodon app: their bookmarks, their favourites (their upvotes), and the accounts
and domains they block. Mastodon's domain block is PieFed's instance block (a link domain's block, DomainBlock, is
another thing), made and lifted through app.shared.site.

Each list is paged by when the thing was kept (app.mastodon.keyed). A status the person may no longer read, or an
account or server hidden on this domain, is left out."""
from flask import g, jsonify, request

from app.extensions import db
from app.constants import SRC_API
from app.local_only import hidden_here
from app.mastodon import bp
from app.mastodon.errors import failure
from app.mastodon.keyed import Kept, page
from app.mastodon.readable import readable
from app.mastodon.statuses import Page
from app.models import Instance, InstanceBlock, Post, PostBookmark, PostReply, PostReplyBookmark, PostReplyVote, \
    PostVote, User, UserBlock
from app.oauth_server.protect import require_oauth
from app.shared.site import block_remote_instance, unblock_remote_instance
from app.storefront import instance_visible_here, normalise_host
from app.utils import Authorised


def _statuses(sources: list[Kept]):
    """A page of the statuses kept that the person may still read."""
    rows, link = page(sources, request.args)
    shown = [row for row in rows if readable(row, g.oauth_user.id)]
    response = jsonify(Page(g.oauth_user, shown).statuses(shown))
    if link is not None:
        response.headers['Link'] = link
    return response


@bp.route('/api/v1/bookmarks')
@require_oauth('read:bookmarks')
def bookmarks():
    """The person's bookmarks."""
    me = g.oauth_user.id
    posts = db.session.query(Post, PostBookmark.created_at, PostBookmark.id).join(
        PostBookmark, PostBookmark.post_id == Post.id).filter(PostBookmark.user_id == me)
    replies = db.session.query(PostReply, PostReplyBookmark.created_at, PostReplyBookmark.id).join(
        PostReplyBookmark, PostReplyBookmark.post_reply_id == PostReply.id).filter(PostReplyBookmark.user_id == me)
    return _statuses([Kept(posts, PostBookmark.created_at, PostBookmark.id, 0),
                      Kept(replies, PostReplyBookmark.created_at, PostReplyBookmark.id, 1)])


@bp.route('/api/v1/favourites')
@require_oauth('read:favourites')
def favourites():
    """The posts and comments the person upvoted."""
    me = g.oauth_user.id
    posts = db.session.query(Post, PostVote.created_at, PostVote.id).join(PostVote, PostVote.post_id == Post.id).filter(
        PostVote.user_id == me, PostVote.effect > 0)
    replies = db.session.query(PostReply, PostReplyVote.created_at, PostReplyVote.id).join(
        PostReplyVote, PostReplyVote.post_reply_id == PostReply.id).filter(PostReplyVote.user_id == me,
                                                                           PostReplyVote.effect > 0)
    return _statuses([Kept(posts, PostVote.created_at, PostVote.id, 0),
                      Kept(replies, PostReplyVote.created_at, PostReplyVote.id, 1)])


@bp.route('/api/v1/blocks')
@require_oauth('read:blocks')
def blocks():
    """The accounts the person blocks."""
    query = db.session.query(User, UserBlock.created_at, UserBlock.id).join(
        UserBlock, UserBlock.blocked_id == User.id).filter(UserBlock.blocker_id == g.oauth_user.id)
    people, link = page([Kept(query, UserBlock.created_at, UserBlock.id)], request.args, 40, 80)
    shown = [person for person in people if not person.deleted and not hidden_here(person, True)]
    listing = Page(g.oauth_user, [])
    listing.authors.update({person.id: person for person in shown})
    response = jsonify([listing.account(person) for person in shown])
    if link is not None:
        response.headers['Link'] = link
    return response


@bp.route('/api/v1/domain_blocks')
@require_oauth('read:blocks')
def domain_blocks():
    """The domains of the servers the person blocks."""
    query = db.session.query(Instance, InstanceBlock.created_at, InstanceBlock.instance_id).join(
        InstanceBlock, InstanceBlock.instance_id == Instance.id).filter(InstanceBlock.user_id == g.oauth_user.id)
    servers, link = page([Kept(query, InstanceBlock.created_at, InstanceBlock.instance_id)], request.args, 100, 200)
    response = jsonify([server.domain for server in servers if instance_visible_here(server.id)])
    if link is not None:
        response.headers['Link'] = link
    return response


def _domain() -> str:
    """The domain the request names, normalised, or ''."""
    body = request.get_json(silent=True) if request.is_json else None
    fields = body if isinstance(body, dict) else {**request.args, **request.form}
    value = fields.get('domain')
    return normalise_host(value.strip()) if isinstance(value, str) and value.strip() else ''


def _server(domain: str) -> Instance | None:
    """The server of that domain, or None for one unknown or hidden here."""
    server = Instance.query.filter(Instance.domain == domain).first() if domain else None
    return server if server is not None and instance_visible_here(server.id) else None


@bp.route('/api/v1/domain_blocks', methods=['POST'])
@require_oauth('write:blocks')
def block_domain():
    """A block of a server this instance knows: one it has never heard of has nothing here to hide."""
    domain = _domain()
    if not domain:
        return jsonify({'error': 'Validation failed: Domain must be given'}), 422
    server = _server(domain)
    if server is None:
        return jsonify({'error': 'Validation failed: no server of that domain is known here'}), 422
    try:
        block_remote_instance(server.id, SRC_API, Authorised(g.oauth_user))  # refuses the person's own instance
    except Exception as error:
        return failure(error)
    return jsonify({})


@bp.route('/api/v1/domain_blocks', methods=['DELETE'])
@require_oauth('write:blocks')
def unblock_domain():
    """Lifted when there is one; a domain not blocked (or not known) is unblocked already, as Mastodon answers."""
    domain = _domain()
    if not domain:
        return jsonify({'error': 'Validation failed: Domain must be given'}), 422
    if (server := _server(domain)) is not None:
        unblock_remote_instance(server.id, SRC_API, Authorised(g.oauth_user))
    return jsonify({})
