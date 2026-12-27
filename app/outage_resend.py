"""Outage recovery: send again what local members sent while peers were refusing it.

A delivery that a peer refuses (a 4xx other than 429) is logged and dropped: nothing retries it, where a timeout, a 429
or a 5xx goes to the send queue. After an outage of that kind (a broken actor document, a signing fault) the posts,
comments, votes and follows made in that window never reached those peers. `plan()` finds them and `apply()` queues each
one again through the same task that sent it the first time, so every check that task makes (visibility, bans, blocked
or gone instances, media still processing) applies again. The activity gets a new id; a post or comment in it keeps its
own, by which a peer that already holds it knows it.

What is found, for local members only, made in [since, until):
- posts and comments that are open (public or unlisted) and not local-only, in a community that federates (not private,
  local-only or gone): a remote one, or a local one with at least one following instance;
- votes that were federated (`federated_like` set: a private vote, never sent, is left alone), in their current
  direction;
- follows of remote communities (`CommunityMember.created_at`) and outward follows of remote people that were not
  rejected.

`software` narrows it to the peers that refused: a remote community, followed community or person on an instance running
that software (e.g. 'lemmy'), or a local community such an instance follows. Its other followers get the activity again
too.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from app.extensions import db
from app.constants import SRC_API
from app.models import Community, CommunityMember, Post, PostReply, PostReplyVote, PostVote, User, UserFollower
from app.shared.tasks.follows import follow_user, join_community
from app.shared.tasks.likes import vote_for_post, vote_for_reply
from app.shared.tasks.notes import make_reply
from app.shared.tasks.pages import make_post
from app.visibility import is_open

KINDS = ('post', 'reply', 'vote', 'follow')


@dataclass(frozen=True)
class Resend:
    """One activity to send again: its `kind` (of KINDS), a one-line `label` for the operator, and the Celery `task`
    that sent it the first time, with `args` as its usual caller passes them.
    """
    kind: str
    label: str
    task: Callable
    args: tuple

    def queue(self):
        """Queue the task. It makes its own checks again, so it may still send nothing."""
        self.task.delay(*self.args)


def _software_matches(instance, software: str | None) -> bool:
    """Whether `instance` runs `software` (any, if None). A missing instance matches nothing."""
    if instance is None:
        return False
    return software is None or (instance.software or '').lower() == software.lower()


def _federates(community: Community | None, software: str | None) -> bool:
    """Whether a post, comment or vote in `community` was meant to reach a peer running `software` (any, if None)."""
    if community is None or community.local_only or community.private or community.is_gone():
        return False
    if not community.is_local():
        return _software_matches(community.instance, software)
    return any(_software_matches(instance, software) for instance in community.following_instances())


def _local_members():
    """The ids of the accounts whose activity this instance sends: local, not deleted and not banned."""
    return db.session.query(User.id).filter(User.ap_id.is_(None), User.deleted.is_(False), User.banned.is_(False))


def _in_window(column, since: datetime, until: datetime | None):
    """The clauses that put `column` in [since, until), open-ended when `until` is None."""
    clauses = [column >= since]
    if until is not None:
        clauses.append(column < until)
    return clauses


def _content(model, since, until, software):
    """The `model` rows (posts or comments) made in the window that were meant to leave this instance, oldest first."""
    rows = (db.session.query(model)
            .filter(model.user_id.in_(_local_members()), model.deleted.is_(False),
                    *_in_window(model.posted_at, since, until))
            .order_by(model.posted_at, model.id).all())
    return [row for row in rows
            if is_open(row) and not getattr(row, 'local_only', False) and _federates(row.community, software)]


def _posts(since, until, software):
    """The posts to send again."""
    return [Resend('post', f'post {post.id} by {post.author.user_name} in {post.community.link()}', make_post,
                   (True, post.id))
            for post in _content(Post, since, until, software)]


def _replies(since, until, software):
    """The comments to send again."""
    return [Resend('reply', f'comment {reply.id} by {reply.author.user_name} in {reply.community.link()}',
                   make_reply, (True, reply.id, reply.parent_id))
            for reply in _content(PostReply, since, until, software)]


def _direction(vote) -> str | None:
    """The direction peers were told of, or None when the row does not say: `federated_like` is True after a Like
    and False after a Dislike, so an upvote must read True and a downvote False."""
    if (vote.effect or 0) > 0 and vote.federated_like is True:
        return 'upvote'
    if (vote.effect or 0) < 0 and vote.federated_like is False:
        return 'downvote'
    return None


def _votes(since, until, software):
    """The post votes and comment votes to send again. A private vote is never among them."""
    found = []
    for model, target, target_id, task, noun in ((PostVote, Post, PostVote.post_id, vote_for_post, 'post'),
                                                  (PostReplyVote, PostReply, PostReplyVote.post_reply_id,
                                                   vote_for_reply, 'comment')):
        rows = (db.session.query(model, target).join(target, target_id == target.id)
                .filter(model.user_id.in_(_local_members()), model.federated_like.is_not(None),
                        target.deleted.is_(False), *_in_window(model.created_at, since, until))
                .order_by(model.created_at, model.id).all())
        for vote, voted_on in rows:
            direction = _direction(vote)
            if direction is None or not _federates(voted_on.community, software):
                continue
            voter = db.session.get(User, vote.user_id)
            found.append(Resend('vote', f'{direction} by {voter.user_name} on {noun} {voted_on.id}', task,
                                (True, vote.user_id, voted_on.id, None, direction, True, vote.emoji)))
    return found


def _follows(since, until, software):
    """The community joins and the follows of remote people to send again. A follow that was rejected is not."""
    found = []
    memberships = (db.session.query(CommunityMember, Community)
                   .join(Community, CommunityMember.community_id == Community.id)
                   .filter(CommunityMember.user_id.in_(_local_members()), CommunityMember.is_banned.is_(False),
                           Community.ap_id.is_not(None), *_in_window(CommunityMember.created_at, since, until))
                   .order_by(CommunityMember.created_at).all())
    for member, community in memberships:
        if community.is_local() or not _federates(community, software):
            continue
        user = db.session.get(User, member.user_id)
        found.append(Resend('follow', f'{user.user_name} joins {community.link()}', join_community,
                            (True, member.user_id, community.id, SRC_API)))
    follows = (db.session.query(UserFollower)
               .filter(UserFollower.is_inward.is_(False), UserFollower.is_accepted.is_not(False),
                       UserFollower.local_user_id.in_(_local_members()),
                       *_in_window(UserFollower.created_at, since, until))
               .order_by(UserFollower.created_at).all())
    for follow in follows:
        followed = db.session.get(User, follow.remote_user_id)
        if followed.is_local() or not _software_matches(followed.instance, software):
            continue
        follower = db.session.get(User, follow.local_user_id)
        found.append(Resend('follow', f'{follower.user_name} follows {followed.ap_id}', follow_user,
                            (followed.id, follower.id)))
    return found


_FINDERS = {'post': _posts, 'reply': _replies, 'vote': _votes, 'follow': _follows}


def plan(since: datetime, until: datetime | None = None, software: str | None = None,
         kinds=KINDS) -> list[Resend]:
    """Everything local members sent in [since, until) that is to go out again, posts first, then comments, votes
    and follows, each oldest first. Reads only."""
    if until is not None and until <= since:
        raise ValueError('until must be after since')
    unknown = set(kinds) - set(KINDS)
    if unknown:
        raise ValueError(f'unknown kinds: {", ".join(sorted(unknown))}')
    found = []
    for kind in KINDS:
        if kind in kinds:
            found.extend(_FINDERS[kind](since, until, software))
    return found


def apply(resends: list[Resend]) -> int:
    """Queue every resend; returns how many were queued. This sends to other servers: show the operator the plan first.
    """
    for resend in resends:
        resend.queue()
    return len(resends)
