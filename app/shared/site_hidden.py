"""A post hidden from the whole site without being deleted: PeerTube's video blacklist, in PieFed's terms.

A moderator holding 'remove and restore content' on the post (its community's home domain, RBAC), and allowed to act on
its author (`may_act_on_user`), hides it with a reason, and can show it again. While it is hidden every read leaves it
out, and its comments with it: `app.local_only.hidden_here` and its clauses answer it as hidden on every storefront, to
every reader, its author and staff too, so the web, the alpha, Lemmy, Mastodon (streaming included), PeerTube and
Pixelfed APIs, the feeds and search all leave it out through the gate each already has. It stays in the database, is
not federated as a deletion, and is listed only here, to the moderators who could show it again.

The web's moderation menu, its admin list (app.admin.routes) and PeerTube's blacklist API (app.peertube.admin) all
write through these functions.
"""
from sqlalchemy import desc

from app.extensions import cache, db
from app.models import Community, Post, User, utcnow
from app.permissions import domain_clause, may_act_on_content
from app.utils import add_to_modlog, instance_sticky_post_ids, instance_sticky_posts

PERMISSION = 'remove and restore content'
REASON_LIMIT = 300


def may_hide(actor: User | None, post: Post | None) -> bool:
    """Whether `actor` may hide `post`, or show it again: the permission on the post's community's domain, and, for a
    local author, the hierarchy over that account (a scoped moderator never hides an admin's post)."""
    return may_act_on_content(actor, post, PERMISSION)


def hide(post: Post, actor: User, reason: str = '') -> None:
    """Hide `post` from every read, with `reason` (trimmed). Hiding one already hidden keeps its first stamp and
    replaces the reason."""
    reason = (reason or '').strip()[:REASON_LIMIT]
    if post.site_hidden_at is None:
        post.site_hidden_at = utcnow()
        post.site_hidden_by = actor.id
        add_to_modlog('site_hide_post', actor=actor, community=post.community, post=post, reason=reason,
                      link_text=post.title or '')
    post.site_hidden_reason = reason
    db.session.commit()
    _forget(post)


def _forget(post: Post) -> None:
    """The cached rows an instance-wide sticky post is shown from hold its state as it was: read again."""
    if post.instance_sticky:
        cache.delete_memoized(instance_sticky_posts)
        cache.delete_memoized(instance_sticky_post_ids)


def update_reason(post: Post, reason: str) -> None:
    """Replace the reason of a post already hidden (`hide` sets the first)."""
    post.site_hidden_reason = (reason or '').strip()[:REASON_LIMIT]
    db.session.commit()


def show(post: Post, actor: User) -> None:
    """Show a hidden `post` again; nothing for one that is not hidden."""
    if post.site_hidden_at is None:
        return
    post.site_hidden_at = post.site_hidden_by = post.site_hidden_reason = None
    add_to_modlog('site_show_post', actor=actor, community=post.community, post=post, link_text=post.title or '')
    db.session.commit()
    _forget(post)


def hidden_posts(domains):
    """The hidden posts in the communities of `domains` (`domains_for(PERMISSION, ...)`, or a web page's narrower
    `scope_for`: None for every one), newest hidden first, as a query."""
    return (Post.query.join(Community, Community.id == Post.community_id)
            .filter(Post.site_hidden_at.isnot(None), domain_clause(Community.site_domain_id, domains))
            .order_by(desc(Post.site_hidden_at), desc(Post.id)))


def hidden_post(actor: User, post_id) -> Post | None:
    """The hidden post `post_id` names if `actor` may show it again; None for one that is not hidden, one they may not
    act on, and an id nobody holds alike."""
    try:
        post_id = int(post_id)
    except (TypeError, ValueError):
        return None
    if not 0 < post_id <= 2 ** 31 - 1:
        return None
    post = db.session.get(Post, post_id)
    return post if post is not None and post.site_hidden_at is not None and may_hide(actor, post) else None
