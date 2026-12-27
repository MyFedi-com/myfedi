"""The plain-form token editor's pages, on the `ui` blueprint: a route for each kind of set, all through one `_editor`.
A community's other appearance choices, its sidebar and a merged page's theme are here too.

- `/community/<id>/appearance/theme`: a local community's (its moderators, and admins who may moderate it);
- `/user/appearance/profile`: what visitors to the signed-in person's profile see;
- `/user/appearance/theme`: the signed-in person's own theme, over every page they view;
- `/admin/appearance/theme`: the current domain's (admins who may change the site's settings);
- `/admin/themes/<id>/look`: a custom theme's counterpart (its holders).

Who may edit a set is asked of `app.tokens.sets.may_edit` on every request (`app.merged_theme.may_choose` for a merged
page's theme), and anyone else gets the same 404 as for an owner that does not exist. Every posted set is validated by
the server whatever the form held.
"""
from __future__ import annotations

import re

from flask import abort, flash, redirect, request, url_for
from flask_babel import _
from flask_login import current_user

from app.extensions import db
from app.models import Community
from app.tables.themes import CustomTheme
import app.storefront as storefront
from app.tokens import default_tokens, find
from app.tokens.editor import (FIELD_LABELS, ROLE_LABELS, SCHEME_LABELS, colour_name, data_from, font_choices,
                               form_values, name, overlaid)
from app.tokens.schema import DIMENSIONS, FAMILIES, FLAGS, NUMBERS, ROLES, SCHEMES
from app.tokens.sets import (discard_draft, history, may_edit, publish, remove, rollback, row_of, save_draft)
from app.tokens.validate import parse
from app.ui_routes import bp
from app.utils import login_required, render_template
from app.tables.themes import TokenAsset
from app.tokens.assets import IMAGE_BYTES, AssetError, add, remove as remove_asset
from app.tokens.assets import ASSETS_MAX, FONT_BYTES, asset_kinds, asset_url, assets_of
from app.community_look import ALT_MAX, HEADER_STYLES, LAYOUTS, MODES, SORTS, look_of, sidebar_of, with_look
from app.community_look import sidebar_changed
from app.merged_theme import choose, may_choose
from app.plain_names import community_href, merged_view_members
from app.community.util import community_theme_list
from app.shared.tasks import task_selector

ACTIONS = ('save', 'publish', 'discard', 'remove', 'restore', 'upload', 'delete_asset')
_ROLE = re.compile('|'.join(sorted((re.escape(role) for role in ROLES), key=len, reverse=True)))


def readable(failure: str) -> str:
    """A validation failure with role names as the form labels them: 'light: Quieter text on Page background ...'."""
    failure = failure.replace('color.', '')
    return _ROLE.sub(lambda match: str(ROLE_LABELS[match.group(0)]), failure)


def _publisher(version, kind: str, owner_id: int) -> str:
    """Who published a kept version, as the editor names them: an admin acting on a community is named to admins only,
    as the modlog names actors.
    """
    person = version.published_by
    if person is None:
        return ''
    if kind != 'community' or current_user.is_admin():
        return person.display_name()
    community = db.session.get(Community, owner_id)
    return person.display_name() if community is not None and community.is_moderator(person) else _('An admin')


def _asset_action(kind: str, owner_id: int, action: str) -> tuple[list[str], str]:
    """Upload one file, or remove one upload; the failures and the message for success. The upload to remove must be
    this owner's.
    """
    try:
        if action == 'upload':
            upload = request.files.get('file')
            if upload is None or not upload.filename:
                return [_('Choose a file to upload.')], ''
            add(kind, owner_id, upload.filename, upload.stream.read(IMAGE_BYTES + 1))
            return [], _('Uploaded.')
        asset_id = request.form.get('asset', '')
        row = db.session.get(TokenAsset, int(asset_id)) if asset_id.isascii() and asset_id.isdigit() and \
            len(asset_id) <= 10 else None
        if row is None or (row.owner_kind, row.owner_id) != (kind, owner_id):
            abort(404)
        remove_asset(row)
        return [], _('The upload was removed.')
    except AssetError as refused:
        return [str(refused)], ''


def _beneath(kind: str):
    """What the layers under the set show: the defaults, and for any set but a domain's or a custom theme's (a
    domain's look in its own right), the domain's set."""
    tokens = default_tokens()
    if kind not in ('domain', 'theme'):
        row = find('domain', storefront.current_storefront().instance_id)
        if row is not None and row.published is not None:
            tokens = overlaid(tokens, parse(row.published)[0])
    return tokens


EDITORS = frozenset({'ui.community_theme', 'ui.profile_theme', 'ui.own_theme', 'ui.domain_theme', 'ui.theme_look'})


@bp.before_request
def _small_bodies():
    """The editors' posts are at most an upload's size, refused before the body is read: login_required reads the form
    for its CSRF check before the view runs.
    """
    if request.endpoint in EDITORS:
        request.max_content_length = IMAGE_BYTES + 64 * 1024


def _editor(kind: str, owner_id: int, heading: str, back: str):
    """Show the editor of owner (`kind`, `owner_id`)'s set, or do what the posted form asks of it. Every page here goes
    through it, as it is where `may_edit` is asked. A set that cannot be published is kept as the draft.
    """
    if not may_edit(kind, owner_id, current_user):
        abort(404)
    failures, posted = [], None
    if request.method == 'POST':
        action = request.form.get('action')
        if action not in ACTIONS:
            abort(400)
        if action in ('save', 'publish'):
            posted, failures = data_from(request.form)
            if not failures and action == 'save':
                failures = save_draft(kind, owner_id, posted)
            elif not failures:
                failures = publish(kind, owner_id, current_user, data=posted)
                if failures and not save_draft(kind, owner_id, posted):   # the work is kept as the draft
                    db.session.commit()
            message = _('Draft saved.') if action == 'save' else _('Published.')
        elif action == 'discard':
            discard_draft(kind, owner_id)
            message = _('Draft discarded.')
        elif action == 'remove':
            remove(kind, owner_id, current_user)
            message = _('The theme was removed.')
        elif action in ('upload', 'delete_asset'):
            failures, message = _asset_action(kind, owner_id, action)
        else:
            try:
                version = int(request.form.get('version', ''))
            except ValueError:
                abort(400)
            failures = rollback(kind, owner_id, version, current_user)
            message = _('Version %(version)d was published again.', version=version)
        if not failures:
            db.session.commit()
            flash(message)
            return redirect(request.path)
    row = row_of(kind, owner_id)
    current = posted if posted is not None else (row.draft if row is not None and row.draft is not None
                                                 else row.published if row is not None else None)
    uploads = assets_of(kind, owner_id)
    return render_template('ui/modern/tokens/editor.html', title=heading, heading=heading, back=back, row=row,
                           values=form_values(current, _beneath(kind), asset_kinds(kind, owner_id)),
                           failures=[readable(f) for f in failures], uploads=uploads, asset_url=asset_url,
                           limits={'assets': ASSETS_MAX, 'font_kb': FONT_BYTES // 1024,
                                   'image_mb': IMAGE_BYTES // (1024 * 1024)},
                           kept=history(kind, owner_id), roles=ROLES, schemes=SCHEMES, role_labels=ROLE_LABELS,
                           scheme_labels=SCHEME_LABELS, colour_name=colour_name, field_name=name,
                           field_labels=FIELD_LABELS, families=FAMILIES, numbers=NUMBERS, dimensions=DIMENSIONS,
                           flags=FLAGS, fonts=font_choices(),
                           publisher=lambda version: _publisher(version, kind, owner_id), kind=kind, owner_id=owner_id)


@bp.route('/community/<int:community_id>/appearance/theme', methods=['GET', 'POST'])
@login_required
def community_theme(community_id: int):
    """The editor of a community's token set."""
    community = db.session.get(Community, community_id) if 0 < community_id < 2 ** 31 else None
    if community is None:
        abort(404)
    return _editor('community', community.id, _('Theme of %(name)s', name=community.display_name()),
                   f'/c/{community.link()}')


@bp.route('/user/appearance/profile', methods=['GET', 'POST'])
@login_required
def profile_theme():
    """The editor of the set visitors to the person's profile see."""
    return _editor('profile', current_user.id, _('Your profile\'s theme'), f'/u/{current_user.link()}')


@bp.route('/user/appearance/theme', methods=['GET', 'POST'])
@login_required
def own_theme():
    """The editor of the person's own set."""
    return _editor('user', current_user.id, _('Your theme'), url_for('user.user_settings'))


@bp.route('/admin/appearance/theme', methods=['GET', 'POST'])
@login_required
def domain_theme():
    """The editor of the current domain's set."""
    return _editor('domain', storefront.current_storefront().instance_id, _('This site\'s theme'), '/admin/')


@bp.route('/admin/themes/<int:theme_id>/look', methods=['GET', 'POST'])
@login_required
def theme_look(theme_id: int):
    """A custom theme's look in the modern UI: its counterpart, for its holders."""
    theme = db.session.get(CustomTheme, theme_id) if 0 < theme_id < 2 ** 31 else None
    if theme is None:
        abort(404)
    return _editor('theme', theme.id, _('Modern look of %(name)s', name=theme.name),
                   url_for('admin.admin_domain_themes', domain_id=theme.site_domain_id))


def _editable_community(community_id: int) -> Community:
    """The community, or the same 404 for one that does not exist and one the person may not edit."""
    community = db.session.get(Community, community_id) if 0 < community_id < 2 ** 31 else None
    if community is None or not may_edit('community', community.id, current_user):
        abort(404)
    return community


def _int(raw, low: int, high: int):
    """`raw` as a whole number from `low` to `high`, or None."""
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


@bp.route('/community/<int:community_id>/appearance', methods=['GET', 'POST'])
@login_required
def community_appearance(community_id: int):
    """A community's appearance beyond its token set: its theme, header, banner description and defaults. A change of
    theme is federated.
    """
    community = _editable_community(community_id)
    errors = {}
    look = look_of(community)
    themes = [(value, str(label)) for value, label in
              community_theme_list(community.home_domain().id, community.theme)]
    if request.method == 'POST':
        form = request.form
        theme = form.get('theme') or community.theme   # none picked (a community that never chose): kept
        if theme != community.theme and theme not in {value for value, _label in themes}:
            errors['theme'] = _('Choose one of the themes.')
        alt = (form.get('banner_alt') or '').strip()
        decorative = bool(form.get('banner_decorative'))
        focus = [_int(form.get('banner_focus_x'), 0, 100), _int(form.get('banner_focus_y'), 0, 100)]
        if form.get('header') not in HEADER_STYLES:
            errors['header'] = _('Choose a header style.')
        if len(alt) > ALT_MAX:
            errors['banner_alt'] = _('At most %(num)d characters.', num=ALT_MAX)
        elif community.image_id and not alt and not decorative:
            errors['banner_alt'] = _('Describe the banner, or say it is only decoration.')
        if None in focus:
            errors['banner_focus'] = _('Each is a whole number from 0 to 100.')
        for key, allowed in (('default_sort', SORTS), ('default_layout', LAYOUTS), ('default_mode', MODES)):
            if (form.get(key) or '') not in ('', *allowed):
                errors[key] = _('Choose one of the options.')
        if not errors:
            community.appearance = with_look(community, header=form['header'], banner_alt=alt,
                                             banner_decorative=decorative, banner_focus=focus)
            community.default_sort = form.get('default_sort') or None
            community.default_layout = form.get('default_layout') or ''
            community.default_mode = form.get('default_mode') or None
            theme_changed = theme != community.theme
            community.theme = theme
            db.session.commit()
            if theme_changed:   # its theme federates, as the classic edit form's does
                task_selector('edit_community', user_id=current_user.id, community_id=community.id)
            flash(_('The community\'s appearance was saved.'))
            return redirect(request.path)
        look = dict(look, header=form.get('header'), banner_alt=alt, banner_decorative=decorative,
                    banner_focus=[form.get('banner_focus_x', ''), form.get('banner_focus_y', '')])
    values = {'default_sort': request.form.get('default_sort', community.default_sort or ''),
              'default_layout': request.form.get('default_layout', community.default_layout or ''),
              'default_mode': request.form.get('default_mode', community.default_mode or ''),
              'theme': request.form.get('theme', community.theme or '')}
    return render_template('ui/modern/community/appearance.html', title=_('Appearance of %(name)s',
                                                                          name=community.display_name()),
                           community=community, look=look, values=values, errors=errors, themes=themes,
                           boxes=sidebar_of(community)), 200 if not errors else 400


@bp.route('/community/<int:community_id>/appearance/sidebar', methods=['POST'])
@login_required
def community_sidebar(community_id: int):
    """Move, show or hide one box of the community's sidebar."""
    community = _editable_community(community_id)
    order = sidebar_changed(community, request.form.get('op', ''), request.form.get('box', ''))
    if order is None:
        abort(400)
    community.appearance = with_look(community, sidebar=order)
    db.session.commit()
    return redirect(url_for('ui.community_appearance', community_id=community.id) + '#sidebar')


@bp.route('/community/<actor>/merged_theme', methods=['POST'])
@login_required
def merged_theme(actor):
    """Choose whose theme the merged page of same-named communities takes."""
    members = merged_view_members(actor)
    if not may_choose(current_user) or len(members) < 2:
        abort(404)
    if not choose(members, request.form.get('choice', '')):
        abort(400)
    db.session.commit()
    flash(_('The page\'s theme was saved.'))
    return redirect('/c/' + community_href(members[0]))
