"""Polls through the C2S API (spec docs/superpowers/specs/2026-12-26-c2s-polls-design.md): the owner's state on a poll
they read (Q1), a vote, FEP-9967's `Create` of a `Note` with `name` and `inReplyTo` (Q2), and the poll a `Question`
makes (Q4). Votes go through the shared vote (app.shared.post.vote_for_poll), polls through the shared post.

c2s imports this module and catches its Refused, as c2s_mutes's; it imports nothing of c2s."""
from __future__ import annotations

from app.constants import POST_TYPE_POLL, SRC_API
from app.extensions import db
from app.models import Poll, PollChoice, Post, User
from app.clock import utcnow
from app.shared import post as shared_post
from app.shared.post_fields import end_poll_date
from app.utils import Authorised, can_create_post_reply

# Q4: the website's seven durations (CreatePollForm.finish_choices), as AS2's xsd:duration, to end_poll_date's keys
DURATIONS = {'PT30M': '30m', 'PT1H': '1h', 'PT6H': '6h', 'PT12H': '12h', 'P1D': '1d', 'P3D': '3d', 'P7D': '7d'}
# Q4: the website's limits: CreatePollForm's fifteen choice fields, PollChoice.choice_text's 200 characters
MIN_CHOICES, MAX_CHOICES, MAX_CHOICE = 2, 15, 200


class Refused(Exception):
    """A vote or poll the server will not take, answered with `status` and the reason."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def _poll(post) -> Poll | None:
    """The poll of a post rendered as a `Question` (post_to_page renders one only with an end), else None."""
    if not isinstance(post, Post) or post.type != POST_TYPE_POLL:
        return None
    poll = db.session.get(Poll, post.id)
    return poll if poll is not None and poll.end_poll is not None else None


def _choices(post: Post) -> list[PollChoice]:
    return PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order, PollChoice.id).all()


def _ended(poll: Poll) -> bool:
    return poll.end_poll <= utcnow()


def poll_state(post, owner: User) -> dict:
    """Q1: `voted`, `votable` and `localOnly` for a poll post, as `owner` reads it; nothing for any other post."""
    poll = _poll(post)
    if poll is None:
        return {}
    mine = {vote.choice_id for vote in poll.user_votes(owner.id)}
    return {'voted': [choice.choice_text for choice in _choices(post) if choice.id in mine],
            'votable': not mine and not _ended(poll) and can_create_post_reply(owner, post.community),
            'localOnly': bool(poll.local_only)}


def looks_like_vote(obj) -> bool:
    """Q2: FEP-9967's vote: a `Note` with a `name` and an `inReplyTo`, and no `content`. A `Note` with content is a
    comment, whatever else it names."""
    return isinstance(obj, dict) and obj.get('type') == 'Note' and isinstance(obj.get('name'), str) and \
        'inReplyTo' in obj and 'content' not in obj


def is_poll(row) -> bool:
    return _poll(row) is not None


def vote(post: Post, name: str, owner: User, auth: Authorised) -> None:
    """Q2: the owner's vote for the choice `name` names (the first in the poll's order, should two share it), through
    the shared vote, which records and federates it. A choice already voted for in a poll of several answers changes
    nothing there."""
    poll = _poll(post)
    if _ended(poll):
        raise Refused('The poll has ended')
    choice = next((choice for choice in _choices(post) if choice.choice_text == name), None)
    if choice is None:
        raise Refused('That is not a choice in this poll')
    if not can_create_post_reply(owner, post.community):
        raise Refused('You are not allowed to vote in this poll', 403)
    if poll.mode == 'single' and poll.has_voted(owner.id):
        raise Refused('You have already voted')
    shared_post.vote_for_poll(post.id, [choice.id], SRC_API, auth)


def poll_input(obj: dict) -> dict:
    """Q4: the shared post's `poll` from a `Question`: `oneOf` or `anyOf`, 2 to 15 `Note`s of different names of 1 to
    200 characters (trimmed), `duration` one of the website's seven, and `localOnly` true or false."""
    if ('oneOf' in obj) == ('anyOf' in obj):
        raise Refused('A poll has oneOf or anyOf', 400)
    options = obj['oneOf'] if 'oneOf' in obj else obj['anyOf']
    if not isinstance(options, list) or not MIN_CHOICES <= len(options) <= MAX_CHOICES:
        raise Refused(f'A poll has {MIN_CHOICES} to {MAX_CHOICES} choices', 400)
    names = [option.get('name') if isinstance(option, dict) else None for option in options]
    names = [name.strip() if isinstance(name, str) else '' for name in names]
    if not all(0 < len(name) <= MAX_CHOICE for name in names):
        raise Refused(f'A choice is 1 to {MAX_CHOICE} characters', 400)
    if len(set(names)) != len(names):
        raise Refused('Two choices are the same', 400)
    if obj.get('duration') not in DURATIONS:
        raise Refused(f"A poll lasts {', '.join(list(DURATIONS)[:-1])} or {list(DURATIONS)[-1]}", 400)
    local_only = obj.get('localOnly', False)
    if not isinstance(local_only, bool):
        raise Refused('localOnly is true or false', 400)
    return {'mode': 'single' if 'oneOf' in obj else 'multiple', 'local_only': local_only,
            'end_poll': end_poll_date(DURATIONS[obj['duration']]),
            'choices': [{'choice_text': name, 'sort_order': order} for order, name in enumerate(names)]}
