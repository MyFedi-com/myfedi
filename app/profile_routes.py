"""Profile customization's routes, on the `ui` blueprint: pinning posts, reordering pins, and the featured section.

Every change is the signed-in person's own profile, checked again here (the templates only hide what one cannot do). A
change of pins federates the profile again (an Update of the Person carries its `featured` collection).
"""
from __future__ import annotations

from flask import abort, flash, redirect, url_for
from flask_babel import _
from flask_login import current_user
from sqlalchemy import func

from app.extensions import db
from app.models import Post, ProfilePin
from app.profiles import PINS_MAX, lock_person, move, pinnable, pins_of
from app.shared.tasks.people import federate_profile
from app.ui_actions import fragment_or_back, to_post
from app.ui_routes import bp
from app.utils import approval_required, login_required, render_template, validation_required

_PG_INT_MAX = 2 ** 31 - 1


def _post(post_id: int) -> Post:
    """The post, or a 404. Its callers check what the person may do with it."""
    post = db.session.get(Post, post_id) if 0 < post_id <= _PG_INT_MAX else None
    if post is None:
        abort(404)
    return post


@bp.route('/post/<int:post_id>/pin', methods=['POST'])
@fragment_or_back(to_post)
@login_required
@validation_required
@approval_required
def pin_post(post_id: int):
    """Pin one of the person's own posts to their profile, up to PINS_MAX. The person's row is locked first, so two pins
    at once cannot both pass the cap.
    """
    post = _post(post_id)
    if not pinnable(post, current_user):
        abort(403)
    lock_person(current_user)
    pins = pins_of(current_user)
    if any(pin.post_id == post.id for pin in pins):
        return render_template('user/_pin_state.html', post=post, pinned=True)
    if len(pins) >= PINS_MAX:
        abort(409, description=_('You can pin %(num)d posts at most. Unpin one first.', num=PINS_MAX))
    next_position = (db.session.query(func.max(ProfilePin.position)).filter_by(user_id=current_user.id).scalar() or 0) + 1
    db.session.add(ProfilePin(user_id=current_user.id, post_id=post.id, position=next_position if pins else 0))
    db.session.commit()
    federate_profile(current_user)
    return render_template('user/_pin_state.html', post=post, pinned=True)


@bp.route('/post/<int:post_id>/unpin', methods=['POST'])
@fragment_or_back(to_post)
@login_required
def unpin_post(post_id: int):
    """Unpin a post. One that is not pinned is no error."""
    post = _post(post_id)
    pin = ProfilePin.query.filter_by(user_id=current_user.id, post_id=post.id).first()
    if pin is not None:
        db.session.delete(pin)
        db.session.commit()
        federate_profile(current_user)
    return render_template('user/_pin_state.html', post=post, pinned=False)


@bp.route('/user/pins/<int:pin_id>/<direction>', methods=['POST'])
@login_required
def move_pin(pin_id: int, direction: str):
    """Move a pin one place up or down, then back to the profile form."""
    if direction not in ('up', 'down'):
        abort(404)
    pins = pins_of(current_user)
    if move(pins, pin_id, -1 if direction == 'up' else 1):
        db.session.commit()
        federate_profile(current_user)
    else:
        flash(_('That pin cannot move that way.'))
    return redirect(url_for('user.edit_profile', actor=current_user.link()) + '#pins')


import re   # noqa: E402

from flask import request   # noqa: E402

from app.local_names import named_by_actor   # noqa: E402
from app.models import Community, Feed, ProfileFeature   # noqa: E402
from app.profiles import (FEATURE_KINDS, FEATURES_MAX, TITLE_MAX, features_of, field_link,   # noqa: E402
                          visible_target)

_POST_ADDRESS = re.compile(r'(?:^|/post/)(\d{1,10})(?:[/?#].*)?$')


def _edit_page():
    """Back to the featured section of the profile form."""
    return redirect(url_for('user.edit_profile', actor=current_user.link()) + '#featured')


def _feature_target(kind: str, value: str):
    """What a feature names, from what the person typed: (target_id, url), or None if it names nothing they may
    feature (a post they may not see, an unknown community or feed, a link that is no http(s) link)."""
    value = (value or '').strip()[:1024]
    if kind == 'heading':
        return None, None
    if kind == 'link':   # stored as its address, a Markdown link or not
        link = field_link(value)
        return (None, link[0]) if link is not None else None
    if kind == 'post':
        match = _POST_ADDRESS.search(value)
        post = db.session.get(Post, int(match.group(1))) if match and int(match.group(1)) <= _PG_INT_MAX else None
        return (post.id, None) if visible_target('post', post, current_user) else None
    name = value.lstrip('!~').lower()
    if not name or len(name) > 255:
        return None
    model = Community if kind == 'community' else Feed
    row = model.query.filter(named_by_actor(model, name)).first()
    # One answer for what does not exist and what the person may not see: a name confirms nothing
    return (row.id, None) if visible_target(kind, row, current_user) else None


@bp.route('/user/features', methods=['POST'])
@login_required
def add_feature():
    """Add an item to the end of the person's featured section, up to FEATURES_MAX."""
    kind = request.form.get('kind', '')
    title = (request.form.get('title') or '').strip()[:TITLE_MAX]
    if kind not in FEATURE_KINDS:
        abort(400)
    lock_person(current_user)
    if len(features_of(current_user)) >= FEATURES_MAX:
        flash(_('Your featured section holds %(num)d items at most.', num=FEATURES_MAX), 'error')
        return _edit_page()
    if kind in ('heading', 'link') and not title:
        flash(_('A heading or a link needs a title.'), 'error')
        return _edit_page()
    target = _feature_target(kind, request.form.get('value', ''))
    if target is None:
        flash(_('That names nothing you can feature.'), 'error')
        return _edit_page()
    position = max((item.position for item in features_of(current_user)), default=-1) + 1
    db.session.add(ProfileFeature(user_id=current_user.id, kind=kind, target_id=target[0], url=target[1],
                                  title=title or None, position=position))
    db.session.commit()
    return _edit_page()


def _own_feature(feature_id: int) -> ProfileFeature:
    """The signed-in person's featured item, or a 404 for anybody else's."""
    feature = db.session.get(ProfileFeature, feature_id) if 0 < feature_id <= _PG_INT_MAX else None
    if feature is None or feature.user_id != current_user.id:
        abort(404)
    return feature


@bp.route('/user/features/<int:feature_id>/delete', methods=['POST'])
@login_required
def delete_feature(feature_id: int):
    """Remove an item from the person's featured section."""
    db.session.delete(_own_feature(feature_id))
    db.session.commit()
    return _edit_page()


@bp.route('/user/features/<int:feature_id>/<direction>', methods=['POST'])
@login_required
def move_feature(feature_id: int, direction: str):
    """Move a featured item one place up or down."""
    if direction not in ('up', 'down'):
        abort(404)
    _own_feature(feature_id)
    if move(features_of(current_user), feature_id, -1 if direction == 'up' else 1):
        db.session.commit()
    return _edit_page()
