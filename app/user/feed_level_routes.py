"""Subscription levels' pages: Settings → Your communities, and "Show less" in a post's More
menu. Every change is a plain POST answered with a redirect back, or with a fragment for the menu's htmx form
(`app.ui_actions`)."""
from flask import abort, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.extensions import db
from app.feed_levels import FRONT_PAGE, LEVELS, MEANINGS, NAMES, QUIET, memberships, parse_level, set_level
from app.models import Community
from app.ui_actions import FIELD, fragment_or_back
from app.user import bp
from app.utils import login_required, render_template


def _change(community_id: int) -> tuple[int, str]:
    """Set the posted level for the signed-in member and give it with the community's name, or abort: 400 for a level
    that is not one, 404 when they are not a member of the community."""
    level = parse_level(request.values.get('level'))
    if level is None:
        abort(400)
    if set_level(current_user.id, community_id, level) is None:
        abort(404)
    return level, db.session.get(Community, community_id).display_name()


def _say(name: str, level: int):
    """Queue the message that says what level a community now has, and what the level means."""
    flash(_('%(name)s: %(level)s. %(meaning)s', name=name, level=NAMES[level], meaning=MEANINGS[level]))


@bp.route('/user/settings/communities', methods=['GET', 'POST'])
@login_required
def user_feed_levels():
    """Settings → Your communities: each membership and its level, one form each."""
    if request.method == 'POST':
        community_id = request.form.get('community_id', type=int)
        if community_id is None:
            abort(400)
        level, name = _change(community_id)
        _say(name, level)
        return redirect(url_for('user.user_feed_levels') + f'#community-{community_id}')
    return render_template('user/feed_levels.html', title=_('Your communities'), rows=memberships(current_user.id),
                           levels=LEVELS, names=NAMES, meanings=MEANINGS)


def _to_settings(**_ignored) -> str:
    """Where a menu's change goes back to when the page it came from is not known."""
    return url_for('user.user_feed_levels')


@bp.route('/community/<int:community_id>/feed_level', methods=['POST'])
@fragment_or_back(_to_settings)
@login_required
def community_feed_level(community_id: int):
    """"Show less from <community>" and its Undo. htmx gets the form that replaces the menu item; a plain form post is
    sent back to the page it came from, with the same words as a message."""
    level, name = _change(community_id)
    if request.form.get(FIELD) == '1' and not request.headers.get('HX-Request'):
        _say(name, level)
    return render_template('ui/modern/community/_feed_level.html', community_id=community_id, name=name, level=level,
                           names=NAMES, meanings=MEANINGS, undo=FRONT_PAGE if level != FRONT_PAGE else QUIET)
