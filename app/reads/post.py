"""One post as a viewer may read it, and the gate before a community's list of posts.

The refusals are plain `Exception`s with the alpha API's texts, which clients match on: its error handler answers a
bare `Exception` with a 400 carrying `str(e)`, but an unexpected subclass with a 500 that hides its text. A later API
maps each text to its own status.
"""
from app.extensions import db
from app.activitypub.objects import normalise_actor_string
from app.constants import POST_STATUS_PUBLISHED
from app.local_only import hidden_here, switched_off
from app.models import Community, Post, User
from app.permissions import user_access
from app.reads.viewer import Restrictions
from app.storefront import current_storefront, domain_authority
from app.visibility import can_view


def unpublished_refused(post: Post, viewer_id: int | None) -> bool:
    """Whether a post not yet published (scheduled, a draft, or held for review) is refused the viewer, as its web
    page refuses it (app.post.routes.refuse_unpublished_post): only its author, its community's moderators and
    staff who moderate every community may see it. Every API's read and action of one post asks this."""
    if post.status >= POST_STATUS_PUBLISHED:
        return False
    if viewer_id is None:
        return True
    if viewer_id == post.user_id:
        return False
    community = db.session.get(Community, post.community_id)
    return not (community.is_moderator(db.session.get(User, viewer_id)) or
                user_access('moderate all communities', viewer_id, on=community))


def refuse_unreadable_post(post: Post, user_id: int | None, restrictions: Restrictions,
                           moderating: bool = False) -> None:
    """Refuse the post `post` to the viewer `user_id` (None: nobody signed in) when they may not read it on its own.

    A post they may not see (followers-only, unpublished, local-only to an anonymous reader, or marked
    NSFW or NSFL on a domain that does not show it) is `post not found`, the
    answer for an id nobody holds, so it does not confirm that the post exists. A post of a private community they do
    not belong to is refused by name. A deleted post is not refused (its view blanks it), nor one by a person or
    instance the viewer blocked. With `moderating`, a moderator's view, the domain's NSFW and NSFL switches are not asked.
    """
    if (not moderating and switched_off(post, user_id)) or not can_view(post, user_id) or unpublished_refused(post, user_id):
        raise Exception('post not found')
    if post.community.private and post.community_id not in restrictions.private_community_ids:
        raise Exception('Private community - membership required')


def refuse_private_thread(community: Community | None, user_id: int | None) -> None:
    """Refuse a private community's comments (a thread, a branch of one, or a list of the community's comments) to
    the viewer `user_id` (None: nobody signed in) unless they are a member. Membership is the viewer's own,
    whatever blocks a caller exempts them from. `community` may be None, which refuses nothing."""
    if community is None or not community.private:
        return
    if not user_id:
        raise Exception('Private community - authentication required')
    if community.id not in Restrictions(user_id).private_community_ids:
        raise Exception('Private community - membership required')


def refuse_private_community(community_id, community_name, user_id, user):
    """Refuse a post list of the private community `community_id` or `community_name` names to a caller who is not a
    member. A community nobody holds and one hidden here (`hidden_here`) are not refused and list nothing, so the answer
    tells neither from the other."""
    if community_id:
        community = db.session.get(Community, community_id)
    else:
        if '@' not in community_name:
            community_name_lookup = f"{community_name}@{domain_authority(current_storefront())}"
        else:
            community_name_lookup = community_name
        name, ap_domain = normalise_actor_string(community_name_lookup)
        if not name or not ap_domain:
            raise Exception('invalid_request')
        community = Community.query.filter_by(name=name, ap_domain=ap_domain).first()

    if community is None or not community.private or hidden_here(community, user_id is not None):
        return
    if not user_id:
        raise Exception('Private community - authentication required')
    if not community.is_member(user):
        raise Exception('Private community - membership required')
