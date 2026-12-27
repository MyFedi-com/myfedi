"""Polls from a Mastodon app: a poll post's Poll (on its status, and at /api/v1/polls/:id, whose id is the post's),
the poll a status is written with, and a vote by the options' indexes, through the shared vote
(app.shared.post.vote_for_poll). A poll that has ended takes no vote. Its limits are the ones app.mastodon.instance
tells apps.
"""
from datetime import timedelta

from flask import g, jsonify, request

from app.rfc3339 import utc_z
from app.extensions import db
from app.constants import POST_TYPE_POLL, SRC_API
from app.mastodon import bp
from app.mastodon.readable import readable
from app.mastodon.errors import failure
from app.models import Poll, PollChoice, PollChoiceVote, Post, utcnow
from app.oauth_server.protect import require_oauth
from app.shared import post as shared_post
from app.utils import Authorised

MIN_OPTIONS, MAX_OPTIONS, MAX_OPTION = 2, 10, 50
MIN_EXPIRY, MAX_EXPIRY = 300, 2629746
_PG_INT_MAX = 2 ** 31 - 1


class PollRefused(Exception):
    """A poll that cannot be written; its text is the reason shown to the app."""


def _timestamp(when):
    """The time as Mastodon writes it, or None."""
    return utc_z(when, 'milliseconds') if when else None


def _choices(post_id: int) -> list[PollChoice]:
    """The poll's options in the order shown. A vote names one by its index here."""
    return PollChoice.query.filter_by(post_id=post_id).order_by(PollChoice.sort_order, PollChoice.id).all()


def poll_entity(post: Post, viewer_id: int | None) -> dict | None:
    """Mastodon's Poll for a poll post, as the viewer is shown it; None for any other post."""
    if post.type != POST_TYPE_POLL:
        return None
    poll = db.session.get(Poll, post.id)
    if poll is None:
        return None
    choices = _choices(post.id)
    mine = {vote.choice_id for vote in poll.user_votes(viewer_id)} if viewer_id else set()
    voters = db.session.query(PollChoiceVote.user_id).filter(PollChoiceVote.post_id == post.id).distinct().count()
    entity = {'id': str(post.id), 'expires_at': _timestamp(poll.end_poll),
              'expired': bool(poll.end_poll and poll.end_poll <= utcnow()), 'multiple': poll.mode == 'multiple',
              'votes_count': sum(choice.num_votes or 0 for choice in choices), 'voters_count': voters,
              'options': [{'title': choice.choice_text, 'votes_count': choice.num_votes or 0} for choice in choices],
              'emojis': []}
    if viewer_id is not None:
        entity.update(voted=bool(mine), own_votes=[index for index, choice in enumerate(choices) if choice.id in mine])
    return entity


def poll_input(fields: dict) -> dict | None:
    """The `poll` of a status being written, as the shared post takes it (input['poll']), or None for none; JSON's
    object, or a form's poll[options][], poll[expires_in] and poll[multiple]."""
    poll = fields.get('poll')
    if poll is None and 'poll[options][]' in request.form:
        poll = {'options': request.form.getlist('poll[options][]'), 'expires_in': request.form.get('poll[expires_in]'),
                'multiple': request.form.get('poll[multiple]')}
    if poll is None:
        return None
    if not isinstance(poll, dict) or not isinstance(poll.get('options'), list):
        raise PollRefused('Validation failed: a poll has a list of options')
    options = [str(option).strip() for option in poll['options']]
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS or not all(options) or \
            any(len(option) > MAX_OPTION for option in options):
        raise PollRefused(f'Validation failed: a poll has {MIN_OPTIONS} to {MAX_OPTIONS} options of 1 to '
                          f'{MAX_OPTION} characters')
    try:
        expires_in = int(poll.get('expires_in'))
    except (TypeError, ValueError):
        raise PollRefused('Validation failed: a poll ends in a number of seconds') from None
    if not MIN_EXPIRY <= expires_in <= MAX_EXPIRY:
        raise PollRefused(f'Validation failed: a poll ends in {MIN_EXPIRY} to {MAX_EXPIRY} seconds')
    multiple = poll.get('multiple') is True or str(poll.get('multiple')).lower() in ('1', 'true')
    return {'mode': 'multiple' if multiple else 'single', 'local_only': False,
            'end_poll': utcnow() + timedelta(seconds=expires_in),
            'choices': [{'choice_text': option, 'sort_order': index} for index, option in enumerate(options, 1)]}


def _poll_post(raw: str) -> Post | None:
    """The poll post an id names, if the viewer may read it, or None."""
    if not raw.isdigit() or int(raw) > _PG_INT_MAX:
        return None
    post = db.session.get(Post, int(raw))
    if post is None or post.type != POST_TYPE_POLL or \
            not readable(post, g.oauth_user.id if g.oauth_user else None):
        return None
    return post


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


@bp.route('/api/v1/polls/<poll_id>')
@require_oauth('read:statuses', optional=True)
def get_poll(poll_id):
    """One poll."""
    post = _poll_post(poll_id)
    if post is None:
        return _not_found()
    return jsonify(poll_entity(post, g.oauth_user.id if g.oauth_user else None))


@bp.route('/api/v1/polls/<poll_id>/votes', methods=['POST'])
@require_oauth('write:statuses')
def vote(poll_id):
    """Votes in a poll, by the options' indexes."""
    post = _poll_post(poll_id)
    if post is None:
        return _not_found()
    fields = request.get_json(silent=True)
    wanted = fields.get('choices') if isinstance(fields, dict) else request.form.getlist('choices[]')
    poll, choices = db.session.get(Poll, post.id), _choices(post.id)
    if poll.end_poll and poll.end_poll <= utcnow():
        return jsonify({'error': 'Validation failed: The poll has already ended'}), 422
    if not isinstance(wanted, list) or not wanted or \
            not all(str(index).isdigit() and int(index) < len(choices) for index in wanted):
        return jsonify({'error': 'Validation failed: choices are the indexes of the poll\'s options'}), 422
    try:
        shared_post.vote_for_poll(post.id, [choices[int(index)].id for index in wanted], SRC_API,
                                  Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    return jsonify(poll_entity(post, g.oauth_user.id))
