"""Mastodon's trends (`/api/v1/trends/*`), and the admin dashboard's, from app.reads.trends: the week's best-scored
posts, and the hashtags and links the most people posted, among what the person asking may read. Paged by `offset` and
`limit`, both clamped (Mastodon's: 20 statuses a page, at most 40; 10 tags or links, at most 20)."""
from flask import g, jsonify, request

from app.mastodon import bp
from app.mastodon.extras import tag_entity
from app.mastodon.readable import readable
from app.mastodon.statuses import Page, _card as post_card
from app.oauth_server.protect import require_oauth
from app.reads import trends

TREND_LIMITS = {'statuses': (20, 40), 'tags': (10, 20), 'links': (10, 20)}
MAX_OFFSET = 1000


def _paging(kind: str) -> tuple[int, int]:
    """The offset and limit asked for, clamped for this kind."""
    default, most = TREND_LIMITS[kind]
    limit, offset = request.args.get('limit', ''), request.args.get('offset', '')
    return (min(int(offset), MAX_OFFSET) if offset.isdigit() else 0,
            min(max(int(limit), 1), most) if limit.isdigit() else default)


def trend_tags(viewer) -> list[dict]:
    """The trending hashtags, each with its week's history."""
    offset, limit = _paging('tags')
    return [{**tag_entity(tag), 'history': history} for tag, history in trends.tags(viewer, offset, limit)]


def trend_statuses(viewer) -> list[dict]:
    """The trending posts."""
    offset, limit = _paging('statuses')
    rows = [post for post in trends.statuses(viewer, offset, limit) if readable(post, viewer.id if viewer else None)]
    return Page(viewer, rows).statuses(rows)


def trend_links(viewer) -> list[dict]:
    """The trending links."""
    offset, limit = _paging('links')
    return [trend_link(url, post, history) for url, post, history in trends.links(viewer, offset, limit)]


def trend_link(url: str, post, history: list[dict]) -> dict:
    """Mastodon's TrendsLink: the newest post's card for `url`, with the link's history."""
    card = post_card(post) or {'title': post.title or url, 'description': '', 'type': 'link', 'author_name': '',
                                'author_url': '', 'provider_name': '', 'provider_url': '', 'html': '', 'width': 0,
                                'height': 0, 'image': None, 'embed_url': '', 'blurhash': None}
    return {**card, 'url': url, 'history': history}


@bp.route('/api/v1/trends')
@bp.route('/api/v1/trends/<any(tags, statuses, links):kind>')
@require_oauth(user_required=False, optional=True)
def public_trends(kind='tags'):
    """One kind of trend, hashtags unless another is named."""
    viewer = g.get('oauth_user')
    return jsonify({'tags': trend_tags, 'statuses': trend_statuses, 'links': trend_links}[kind](viewer))
