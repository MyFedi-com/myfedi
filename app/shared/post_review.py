"""Approving a post held for review: who may, and what publishing it does.

The website's approve button and the C2S outbox's `Accept` of a held post act through these functions.
"""
from app.connections.dispatch import post_published
from app.constants import POST_STATUS_PUBLISHED, POST_STATUS_REVIEWING
from app.extensions import db
from app.models import Post, User, utcnow
from app.permissions import user_access
from app.shared.post_notices import notify_about_post
from app.shared.tasks import task_selector


def may_approve(post: Post, user: User) -> bool:
    """Whether `user` may approve posts like `post`: a holder of 'moderate all communities' over it. A community's
    moderators may not: posts are held by the site's review, not by the community."""
    return user_access('moderate all communities', user.id, on=post)


def is_held(post: Post) -> bool:
    """Whether `post` waits for approval: held for review and not deleted. Only such a post is published by
    `approve_post`; one already published, or deleted, would be federated again."""
    return not post.deleted and post.status == POST_STATUS_REVIEWING


def approve_post(post: Post) -> None:
    """Publishes held `post` (the caller has asked `may_approve` and `is_held`): published now, its author's posting
    hold lifted, federated, its notifications sent and the connected accounts told."""
    post.status = POST_STATUS_PUBLISHED
    post.posted_at = utcnow()
    post.author.ban_posts = False
    db.session.commit()
    task_selector('make_post', post_id=post.id)
    notify_about_post(post)
    post_published(post)
