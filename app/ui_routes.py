"""The modern UI's own pages (plan P0 tasks 7 and 8): switching UI, and the style guide.

`POST /ui/switch` takes a CSRF token and `ui`, `classic` or `modern`; anything else is a 400. It is open to visitors
too (their choice is a cookie that lasts the browser session); a member's is also saved on their account.
"""
from __future__ import annotations

from flask import Blueprint, abort, request
from flask_babel import _
from flask_login import current_user
from flask_wtf.csrf import ValidationError, validate_csrf

from app import ui
from app.extensions import db
from app.tokens import default_tokens
from app.tokens.schema import PAIRS, ROLES
from app.tokens.validate import ratio
from app.utils import back, render_template
from app.modern_globals import register as register_modern_globals

bp = Blueprint('ui', __name__)
# the modern templates' names that read the app's higher layers (app.modern_globals): set once this module, and so
# the app's modules, are loaded
bp.record_once(lambda state: register_modern_globals(state.app))


@bp.route('/ui/switch', methods=['POST'])
def switch():
    try:
        validate_csrf(request.form.get('csrf_token'))
    except ValidationError:
        abort(400, description='The CSRF token is missing or invalid.')
    response = back('/')
    if not ui.set_choice(request.form.get('ui', ''), response):
        abort(400, description='Unknown interface.')
    if current_user.is_authenticated:
        db.session.commit()
    return response


@bp.route('/ui/styleguide', methods=['GET'])
def styleguide():
    """Every component of the modern UI in its states, with the token swatches: the reference for template work and
    the page the accessibility and screenshot checks run on. Only where the modern UI is offered, and always in it."""
    if not ui.modern_offered():
        abort(404)
    colours = default_tokens().colors
    pairs = [(fg, bg, minimum, round(ratio(colours[fg]['light'], colours[bg]['light']), 2),
              round(ratio(colours[fg]['dark'], colours[bg]['dark']), 2)) for fg, bg, minimum in PAIRS]
    return render_template('ui/modern/styleguide.html', title=_('Style guide'), roles=ROLES, pairs=pairs)


import app.timeline_routes  # noqa: E402,F401  (Microblog mode's pages, on this blueprint: modern UI P2)

import app.tube_routes  # noqa: E402,F401  (Tube mode's pages, on this blueprint: modern UI P3)

import app.profile_routes  # noqa: E402,F401  (profile customization's routes, on this blueprint: modern UI P4)
import app.theme_routes  # noqa: E402,F401  (the plain-form token editor, on this blueprint: modern UI P5)
