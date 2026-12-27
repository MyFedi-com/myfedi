"""Favourite emoji in a member's settings, and the emoji search the reaction picker uses."""
from flask import flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.extensions import db, limiter
from app.emoji_favourites import FAVOURITE_EMOJI_MAX, QUERY_MAX, add_favourite, favourite_emoji, \
    move_favourite, remove_favourite, search_emoji
from app.models import Instance
from app.storefront import hosted_instance_ids
from app.user import bp
from app.utils import approval_required, login_required, render_template, validation_required

_PG_INT_MAX = 2 ** 31 - 1


def _emoji_id() -> int | None:
    """The form's `emoji_id`, or None when it is not a usable row id (a fuzzed 10**30 must not reach the database)."""
    value = request.form.get('emoji_id', type=int)
    return value if value is not None and 0 < value <= _PG_INT_MAX else None


def _sources(*lists) -> dict:
    """{instance id: domain} of another server's emoji in `lists`, for the page to say where each is from."""
    ids = {emoji.instance_id for emoji_list in lists for emoji in emoji_list} - set(hosted_instance_ids()) - {None}
    rows = db.session.query(Instance.id, Instance.domain).filter(Instance.id.in_(ids)).all() if ids else []
    return dict(rows)


def _query() -> str:
    """The search text of this request, cut to the longest allowed."""
    return (request.values.get('q') or '').strip()[:QUERY_MAX]


@bp.route('/user/settings/emoji', methods=['GET', 'POST'])
@login_required
@limiter.limit('120 per minute', key_func=lambda: f'emoji-search:{current_user.id}')   # the picker's search too
def user_favourite_emoji():
    """Settings → Favourite emoji: add, remove and reorder them, and search for more. Each change redirects back to the
    same search.
    """
    query = _query()
    if request.method == 'POST':
        action, emoji_id = request.form.get('action'), _emoji_id()
        if action == 'add':
            outcome = add_favourite(current_user.id, emoji_id) if emoji_id else 'missing'
            if outcome == 'added':
                flash(_('Added to your favourite emoji.'))
            elif outcome == 'already':
                flash(_('That emoji is already one of your favourites.'), 'warning')
            elif outcome == 'full':
                flash(_('You have %(max)d favourite emoji, the most you can have. Remove one to add another.',
                        max=FAVOURITE_EMOJI_MAX), 'warning')
            else:
                flash(_('That emoji is no longer available.'), 'error')
        elif action == 'remove' and emoji_id:
            if remove_favourite(current_user.id, emoji_id):
                flash(_('Removed from your favourite emoji.'))
        elif action in ('up', 'down') and emoji_id:
            move_favourite(current_user.id, emoji_id, -1 if action == 'up' else 1)
        return redirect(url_for('user.user_favourite_emoji', q=query or None))
    favourites = favourite_emoji(current_user.id)
    results = search_emoji(query) if query else []
    return render_template('user/favourite_emoji.html', title=_('Favourite emoji'), favourites=favourites,
                           favourite_ids={emoji.id for emoji in favourites}, query=query, results=results,
                           sources=_sources(favourites, results), most=FAVOURITE_EMOJI_MAX)


@bp.route('/emoji/search', methods=['GET'])
@login_required
@validation_required
@approval_required
@limiter.limit('120 per minute', key_func=lambda: f'emoji-search:{current_user.id}')
def emoji_search():
    """The reaction picker's search: a fragment of result buttons (classic, or the modern picker's submit buttons)."""
    query = _query()
    return render_template('emoji/search_results.html', results=search_emoji(query) if query else [], query=query)
