"""Which parts of a local user's profile other people see.

- Microblog posts (in the local microblogs community) are always shown.
- Community posts (`profile_community_posts`) and comments (`profile_comments`, every comment and reply) only when the
  person opts in.
- Followers (`profile_followers`): `list` (the default), `count` or `none`.

The person themselves and their staff (`view user details` or `administer all users` on them) see everything; so does
everyone of a remote person, who has no such settings. Every other viewer is bound, signed in or not. These narrow what
a profile lists: the visibility, local-only and private-community rules still apply first.

On a domain that requires login to browse, a signed-out reader sees a profile only when its owner lists it in search
(app.profile_search). Its other members never chose to be public, so that reader is shown nothing that names or quotes
them: no comments (each shows the post it answers) and at most a count of followers (`members_only_outsider`; the
profile page also leaves out who the person follows, endorses, moderates and has joined).
"""
from flask import g, has_request_context
from sqlalchemy import or_

from app.microblog_feed import microblog_community_ids
from app.models import Post, PostReply, User
from app.permissions import user_access
from app.utils import login_required_here

FOLLOWERS_LIST = 'list'
FOLLOWERS_COUNT = 'count'
FOLLOWERS_NONE = 'none'
FOLLOWERS = (FOLLOWERS_LIST, FOLLOWERS_COUNT, FOLLOWERS_NONE)


def exempt(person: User, viewer_id: int | None) -> bool:
    """Whether `person`'s settings do not bind the viewer `viewer_id` (None: nobody signed in)."""
    if not person.is_local():
        return True
    if not viewer_id:
        return False
    return viewer_id == person.id or user_access('view user details', viewer_id, on=person) or \
        user_access('administer all users', viewer_id, on=person)


def shows_community_posts(person: User, viewer_id: int | None) -> bool:
    """Whether the viewer is shown `person`'s posts outside the microblogs community."""
    return bool(person.profile_community_posts) or exempt(person, viewer_id)


def members_only_outsider(viewer_id: int | None) -> bool:
    """Whether the viewer is signed out on a domain that requires login to browse: one shown a listed profile."""
    return not viewer_id and has_request_context() and g.get('site') is not None and login_required_here()


def shows_comments(person: User, viewer_id: int | None) -> bool:
    """Whether the viewer is shown `person`'s comments. Never to a signed-out reader of a login-only domain, as each
    comment shows somebody else's post.
    """
    if members_only_outsider(viewer_id):
        return False
    return bool(person.profile_comments) or exempt(person, viewer_id)


def followers_of(person: User) -> str:
    """The person's followers setting; an unknown value reads as the default."""
    return person.profile_followers if person.profile_followers in FOLLOWERS else FOLLOWERS_LIST


def followers_shown(person: User, viewer_id: int | None) -> str:
    """How the viewer is shown `person`'s followers: FOLLOWERS_LIST, FOLLOWERS_COUNT or FOLLOWERS_NONE."""
    if exempt(person, viewer_id):
        return FOLLOWERS_LIST
    shown = followers_of(person)
    if shown == FOLLOWERS_LIST and members_only_outsider(viewer_id):
        return FOLLOWERS_COUNT   # who they are is for members only
    return shown


def follower_count_shown(person: User, viewer_id: int | None, count: int) -> int:
    """`count`, or 0 where an API must answer a number and the person discloses none."""
    return 0 if followers_shown(person, viewer_id) == FOLLOWERS_NONE else count


def hidden_posts_clause(person: User, viewer_id: int | None):
    """A filter leaving out the posts of `person` the viewer is not shown on their profile, or None when that is none.
    Written to hold for any listing: other authors' posts pass it."""
    if shows_community_posts(person, viewer_id):
        return None
    return or_(Post.user_id != person.id, Post.community_id.in_(microblog_community_ids()))


def hidden_replies_clause(person: User, viewer_id: int | None):
    """As hidden_posts_clause, for comments."""
    if shows_comments(person, viewer_id):
        return None
    return PostReply.user_id != person.id
