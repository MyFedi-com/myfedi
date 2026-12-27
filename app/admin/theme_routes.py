"""The admin pages for each domain's themes: import, copy, edit, code, files and preview."""
from io import BytesIO

from flask import request, flash, url_for, current_app, redirect, abort, send_file, session
from flask_babel import _, ngettext
from flask_login import current_user

from app.admin.audit import log_settings_changes, settings_snapshot
from app.admin.blueprint import bp
from app.admin.branding_checks import flash_offsite_warning
from app.admin.forms import CustomThemeForm, CustomizerForm
from app.admin.scope import SESSION_KEY
from app.admin.tenant import tenant_for
from app.branding import offsite_references
from app.custom_themes import THEME_PREVIEW, ThemeFileError, ThemeNameError, add_theme_file, check_name, copy_theme, \
    custom_identifier, custom_themes_for, in_use, is_shipped, manages_themes, remove_theme_files, shipped_css, \
    shipped_name, shipped_themes, owned_theme, theme_file_paths, unique_copy_name, uses
from app.extensions import db
from app.models import utcnow, SiteDomain
from app.storefront import current_storefront
from app.tables.themes import CustomTheme, CustomThemeTemplate
from app.theme_code import ThemeCodeError, archive_name, check_template_name, check_template_source, last_failure, \
    app_template_names, read_archive, write_archive
from app.tokens import sets as token_sets
from app.tokens.customizer import origin_of
from app.tokens.seed import remove_theme_looks, seed_theme
from app.utils import render_template, set_setting, get_setting, human_filesize, add_to_modlog, login_required, \
    referrer, user_access


def may_manage_themes(row: SiteDomain) -> bool:
    """Whether the current user manages domain `row`'s custom themes."""
    return manages_themes(current_user.get_id(), row)


def _themes_domain(domain_id: int) -> SiteDomain:
    """The domain whose themes a request is about; 404 when there is none, 403 unless the user manages its themes."""
    row = db.session.get(SiteDomain, domain_id) or abort(404)
    if not may_manage_themes(row):
        abort(403)
    return row


def _domain_theme(row: SiteDomain, theme_id: int) -> CustomTheme:
    """Domain `row`'s custom theme `theme_id`; 404 for one it does not own, so another domain's is never reached."""
    theme = db.session.get(CustomTheme, theme_id)
    if theme is None or theme.site_domain_id != row.id:
        abort(404)
    return theme


def _log_theme(action: str, row: SiteDomain, name: str, reason: str = '') -> None:
    """One modlog entry for a change to a domain's theme, linked to that domain's Themes page."""
    # Relative, as every modlog link is: the modlog writes '/' + link, and '//admin/…' would name another host
    add_to_modlog(action, actor=current_user, reason=reason, link_text=name,
                  link=url_for('admin.admin_domain_themes', domain_id=row.id).lstrip('/'), site_domain_id=row.id)


def _describe_uses(found: dict) -> str:
    """Where a theme is in use, in words, from `app.custom_themes.uses`."""
    parts = []
    if found['domain_default']:
        parts.append(_('the domain\'s default theme'))
    if found['users']:
        parts.append(ngettext('%(num)d person\'s own theme', '%(num)d people\'s own theme', found['users']))
    if found['communities']:
        parts.append(ngettext('%(num)d community\'s theme', '%(num)d communities\' theme', found['communities']))
    return ', '.join(parts)


def may_manage_any_themes(domain) -> bool:
    """Whether the current user manages `domain`'s custom themes, a domain with a row."""
    return domain.id is not None and may_manage_themes(domain)


@bp.route('/themes', methods=['GET'])
@login_required
def admin_themes():
    """The picked domain's themes."""
    tenant = tenant_for(may_manage_any_themes)
    if tenant is None:
        return redirect(url_for('auth.permission_denied'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=tenant.domain.id))


@bp.route('/domains/<int:domain_id>/themes', methods=['GET'])
@login_required
def admin_domain_themes(domain_id):
    """A domain's themes: the shipped ones, to view and copy, and its own. The picker here
    opens another domain's (/admin/themes)."""
    row = _themes_domain(domain_id)
    form = CustomizerForm(data={'customizer_url': get_setting('customizer_url', '')}) if _may_set_customizer() else None
    return _domain_themes_page(row, form)


def _may_set_customizer() -> bool:
    """Whether the current user changes the instance-wide theme customizer address: `change instance settings` holders
    only, since it decides who may frame a preview.
    """
    return user_access('change instance settings', current_user.get_id())


def _domain_themes_page(row: SiteDomain, customizer_form):
    """One domain's Themes page. It picks that domain for the other admin pages too."""
    session[SESSION_KEY] = row.id
    tenant_for(may_manage_any_themes)
    shipped = [(name, shipped_name(name)) for name in shipped_themes()]
    custom = [(theme, uses(theme)) for theme in custom_themes_for(row.id, include_retired=True)]
    return render_template('admin/domain_themes.html', title=_('Themes: %(domain)s', domain=row.domain), row=row,
                           shipped=shipped, custom=custom, describe_uses=_describe_uses,
                           on_this_domain=current_storefront().id == row.id, customizer_form=customizer_form)


@bp.route('/domains/<int:domain_id>/themes/customizer', methods=['POST'])
@login_required
def admin_domain_themes_customizer(domain_id):
    """Save the theme customizer's address from a domain's Themes page. It is instance-wide: the same on every
    domain's page, and stored as the bare origin. A refused address shows the page again with the error."""
    row = _themes_domain(domain_id)
    if not _may_set_customizer():
        abort(403)
    form = CustomizerForm()
    if not form.validate_on_submit():
        return _domain_themes_page(row, form)
    before = settings_snapshot()
    set_setting('customizer_url', origin_of(form.customizer_url.data) or '')
    log_settings_changes(current_user, _('Themes'), f'admin/domains/{row.id}/themes', before, row.id)
    flash(_('Settings saved.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/import', methods=['POST'])
@login_required
def admin_domain_theme_import(domain_id):
    """A new custom theme of this domain from an exported archive. All or nothing: every check
    runs first, and a refusal is a 400 naming the entry and the reason. Code needs `manage theme code` here."""
    row = _themes_domain(domain_id)
    upload = request.files.get('archive')
    if upload is None or not upload.filename:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_ARCHIVE_BYTES']
    data = upload.stream.read(limit + 1)
    try:
        if len(data) > limit:
            raise ThemeCodeError(_('The archive is too big (at most %(size)s).', size=human_filesize(limit)))
        found = read_archive(data)
        if found.has_code and not may_change_theme_code(row):
            abort(403)
        if found.base_theme != 'piefed' and not is_shipped(found.base_theme):
            raise ThemeCodeError(_('The theme needs base theme %(base)s, which this site does not have.',
                                   base=found.base_theme))
        offsite = offsite_references(css=found.css, own_host=row.domain)
        if offsite and row.is_onion:
            raise ThemeCodeError(_('styles.css: off the onion: %(references)s', references=', '.join(offsite)))
        limits = theme_file_limits()
        if len(found.files) > limits['files'] or sum(len(d) for d in found.files.values()) > limits['theme_bytes']:
            raise ThemeCodeError(_('files/: more than a theme may hold.'))
    except ThemeCodeError as error:
        flash(_('The theme was not imported: %(why)s', why=str(error)), 'error')
        return admin_domain_themes(domain_id), 400
    try:
        name = check_name(found.name, row.id)
    except ThemeNameError:
        name = unique_copy_name(found.name, row.id)
    theme = CustomTheme(site_domain_id=row.id, name=name, base_theme=found.base_theme, css=found.css,
                        script=found.script, updated_by=current_user.id)
    db.session.add(theme)
    db.session.flush()
    db.session.add_all([CustomThemeTemplate(custom_theme_id=theme.id, name=template, source=source,
                                            updated_at=utcnow()) for template, source in found.templates.items()])
    db.session.commit()
    for filename, content in found.files.items():
        add_theme_file(theme, filename, content, False, limits)
    seed_theme(theme, data=found.tokens)
    _log_theme('import_theme', row, theme.name,
               reason=upload.filename + (_(', with code') if found.has_code else ''))
    flash(_('Imported %(name)s.', name=theme.name))
    if offsite:
        flash_offsite_warning({'css': offsite})
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/shipped/<name>', methods=['GET'])
@login_required
def admin_domain_shipped_theme(domain_id, name):
    """A shipped theme's CSS, read-only."""
    row = _themes_domain(domain_id)
    if name != 'piefed' and not is_shipped(name):
        abort(404)
    return render_template('admin/domain_theme_view.html', title=shipped_name(name), row=row, name=name,
                           display_name=shipped_name(name), css=shipped_css(name))


@bp.route('/domains/<int:domain_id>/themes/copy', methods=['POST'])
@login_required
def admin_domain_theme_copy(domain_id):
    """Copy a shipped theme, or one of this domain's own, into a new custom theme of this domain, its modern look
    included.
    """
    row = _themes_domain(domain_id)
    try:
        source = request.form.get('source', '')
        theme = copy_theme(source, row.id, current_user.id)
    except ValueError:
        abort(400)
    seed_theme(theme, source=owned_theme(source, row.id))
    _log_theme('create_theme', row, theme.name)
    flash(_('Theme "%(name)s" created.', name=theme.name))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/edit', methods=['GET', 'POST'])
@login_required
def admin_domain_theme_edit(domain_id, theme_id):
    """A custom theme's CSS. Over the size cap is a form error. An off-site reference is refused on
    the onion and advised elsewhere, as branding's are."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    form = CustomThemeForm()
    if form.validate_on_submit():
        css = (form.css.data or '').replace('\r\n', '\n')
        limit = current_app.config['CUSTOM_THEME_MAX_CSS_BYTES']
        offsite = offsite_references(css=css, own_host=row.domain)
        if len(css.encode('utf-8')) > limit:
            form.css.errors.append(_('The CSS is over %(size)s.', size=human_filesize(limit)))
        elif offsite and row.is_onion:
            form.css.errors.append(_('Off the onion: %(references)s', references=', '.join(offsite)))
        else:
            theme.css, theme.updated_at, theme.updated_by = css, utcnow(), current_user.id
            db.session.commit()
            _log_theme('edit_theme', row, theme.name)
            flash(_('Theme saved.'))
            flash_offsite_warning({'css': offsite} if offsite else {})
            return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))
    elif request.method == 'GET':
        form.css.data = theme.css
    # Not `theme`: that is the Jinja global the page's layout calls
    return render_template('admin/domain_theme_edit.html', title=_('Theme: %(name)s', name=theme.name), row=row,
                           custom_theme=theme, form=form,
                           file_limit=human_filesize(current_app.config['CUSTOM_THEME_MAX_FILE_BYTES']),
                           may_code=may_change_theme_code(row), failure=last_failure(theme.id))


def may_change_theme_code(row: SiteDomain) -> bool:
    """Whether the current user may change theme code on domain `row`: one of its theme holders
    (checked by `_themes_domain`) who also holds `manage theme code` there."""
    return user_access('manage theme code', current_user.get_id(), on=row)


def _code_theme(domain_id: int, theme_id: int) -> tuple[SiteDomain, CustomTheme]:
    """The domain and theme a theme code request is about: 404 or 403 as `_themes_domain`, and 403 without
    `manage theme code` on that domain."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if not may_change_theme_code(row):
        abort(403)
    return row, theme


def _code_changed(theme: CustomTheme, action: str, row: SiteDomain, reason: str = ''):
    """After a theme code change: a new version (so no worker serves the old code), no recorded failure, a mod log
    entry, and back to the theme's page."""
    theme.updated_at, theme.updated_by = utcnow(), current_user.id
    theme.code_failed_template = theme.code_failure = theme.code_failed_at = None
    db.session.commit()
    _log_theme(action, row, theme.name, reason=reason)
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/export', methods=['POST'])
@login_required
def admin_domain_theme_export(domain_id, theme_id):
    """A custom theme as one zip, code included. Any theme holder may; it changes nothing."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    look = token_sets.row_of('theme', theme.id)
    data, missing = write_archive(theme, look.published if look is not None else None)
    if missing:
        flash(_('These files of %(theme)s could not be read and were left out of the export: %(files)s',
                theme=theme.name, files=', '.join(missing)), 'warning')
    return send_file(BytesIO(data), mimetype='application/zip', as_attachment=True,
                     download_name=archive_name(theme.name))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template', methods=['GET'])
@login_required
def admin_domain_theme_template(domain_id, theme_id):
    """The form to add one of a theme's template overrides, or (`?name=`) to change one."""
    row, theme = _code_theme(domain_id, theme_id)
    name = request.args.get('name', '')
    found = next((t for t in theme.templates if t.name == name), None)
    return render_template('admin/domain_theme_template.html', title=_('Theme: %(name)s', name=theme.name),
                           row=row, custom_theme=theme, name=name, source=found.source if found else '',
                           names=sorted(app_template_names()))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template', methods=['POST'])
@login_required
def admin_domain_theme_template_save(domain_id, theme_id):
    """Add or replace one of a theme's template overrides. A name or source that cannot be used is flashed back, as a
    file that cannot be added is."""
    row, theme = _code_theme(domain_id, theme_id)
    name, source = request.form.get('name'), request.form.get('source')
    if name is None or source is None:
        abort(400)
    source = source.replace('\r\n', '\n')
    existing = next((t for t in theme.templates if t.name == name), None)
    try:
        check_template_name(name)
        check_template_source(source)
        if existing is None and len(theme.templates) >= current_app.config['CUSTOM_THEME_MAX_TEMPLATES']:
            raise ThemeCodeError(_('A theme may override at most %(num)d templates.',
                                   num=current_app.config['CUSTOM_THEME_MAX_TEMPLATES']))
    except ThemeCodeError as error:
        flash(_('The template was not saved: %(why)s', why=str(error)), 'error')
        return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))
    if existing is None:
        db.session.add(CustomThemeTemplate(custom_theme_id=theme.id, name=name, source=source, updated_at=utcnow()))
    else:
        existing.source, existing.updated_at = source, utcnow()
    flash(_('Saved the override of %(name)s.', name=name))
    return _code_changed(theme, 'edit_theme_template', row, reason=name)


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/template/remove', methods=['POST'])
@login_required
def admin_domain_theme_template_remove(domain_id, theme_id):
    """Remove one of a theme's template overrides, so the app's own template is used again."""
    row, theme = _code_theme(domain_id, theme_id)
    name = request.form.get('name')
    if name is None:
        abort(400)
    found = next((t for t in theme.templates if t.name == name), None) or abort(404)
    db.session.delete(found)
    flash(_('Removed the override of %(name)s.', name=name))
    return _code_changed(theme, 'remove_theme_template', row, reason=name)


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/script', methods=['POST'])
@login_required
def admin_domain_theme_script(domain_id, theme_id):
    """Set a theme's own scripts.js; it replaces its base theme's."""
    row, theme = _code_theme(domain_id, theme_id)
    script = (request.form.get('script') or '').replace('\r\n', '\n')
    if not script:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_SCRIPT_BYTES']
    if len(script.encode('utf-8')) > limit:
        flash(_('The script is over %(size)s.', size=human_filesize(limit)), 'error')
    elif '\x00' in script:
        flash(_('The script may not contain a NUL character.'), 'error')
    else:
        theme.script = script
        flash(_('Script saved.'))
        return _code_changed(theme, 'edit_theme_script', row)
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/script/remove', methods=['POST'])
@login_required
def admin_domain_theme_script_remove(domain_id, theme_id):
    """Remove a theme's own script, so its base theme's is used again."""
    row, theme = _code_theme(domain_id, theme_id)
    if not theme.script:
        abort(404)
    theme.script = None
    flash(_('Removed the script: the theme uses %(base)s\'s again.', base=theme.base_theme))
    return _code_changed(theme, 'remove_theme_script', row)


def theme_file_limits() -> dict:
    """The configured limits on a theme's files, as `add_theme_file` takes them."""
    config = current_app.config
    return {'file_bytes': config['CUSTOM_THEME_MAX_FILE_BYTES'], 'theme_bytes': config['CUSTOM_THEME_MAX_BYTES'],
            'files': config['CUSTOM_THEME_MAX_FILES']}


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/files', methods=['POST'])
@login_required
def admin_domain_theme_upload(domain_id, theme_id):
    """Add an image or font to a theme, or replace one of the same name."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        abort(400)
    limit = current_app.config['CUSTOM_THEME_MAX_FILE_BYTES']
    data = upload.stream.read(limit + 1)
    try:
        added = add_theme_file(theme, upload.filename, data, bool(request.form.get('replace')), theme_file_limits())
    except ThemeFileError as error:
        flash(_('The file was not added: %(why)s', why=str(error)), 'error')
    else:
        theme.updated_by = current_user.id
        db.session.commit()
        _log_theme('add_theme_file', row, theme.name, reason=added.filename)
        flash(_('Added %(name)s. Use it in the CSS as url(files/%(name)s).', name=added.filename))
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/files/<int:file_id>/delete', methods=['POST'])
@login_required
def admin_domain_theme_file_delete(domain_id, theme_id, file_id):
    """Remove an image or font from a theme, and from disk once the row is gone."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    file = next((file for file in theme.files if file.id == file_id), None) or abort(404)
    filename, path = file.filename, file.path
    db.session.delete(file)
    theme.updated_at, theme.updated_by = utcnow(), current_user.id
    db.session.commit()
    remove_theme_files([path])
    _log_theme('remove_theme_file', row, theme.name, reason=filename)
    flash(_('Removed %(name)s.', name=filename))
    return redirect(url_for('admin.admin_domain_theme_edit', domain_id=row.id, theme_id=theme.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/preview', methods=['POST'])
@login_required
def admin_domain_theme_preview(domain_id, theme_id):
    """Show this domain's pages in a theme for the theme holder alone, changing no default. The session
    is per host, so it is started from the domain itself."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if current_storefront().id != row.id:
        abort(400)
    session[THEME_PREVIEW] = {'domain_id': row.id, 'theme': custom_identifier(theme.id)}
    return redirect('/')


@bp.route('/theme-preview/stop', methods=['POST'])
@login_required
def admin_theme_preview_stop():
    """End the theme preview kept in the session."""
    session.pop(THEME_PREVIEW, None)
    return redirect(referrer('/'))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/rename', methods=['POST'])
@login_required
def admin_domain_theme_rename(domain_id, theme_id):
    """Rename a theme. A name this domain already uses is refused."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    try:
        name = check_name(request.form.get('name', ''), row.id, theme.id)
    except ThemeNameError as error:
        flash(_('The theme was not renamed: %(why)s', why=str(error)), 'error')
    else:
        old, theme.name, theme.updated_by = theme.name, name, current_user.id
        db.session.commit()
        _log_theme('rename_theme', row, name, reason=old)
        flash(_('Theme renamed.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/<any(retire, unretire):change>', methods=['POST'])
@login_required
def admin_domain_theme_retire(domain_id, theme_id, change):
    """Retire a theme (offered in no picker, still shown where chosen), or offer it again."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    theme.retired, theme.updated_by = change == 'retire', current_user.id
    db.session.commit()
    _log_theme(f'{change}_theme', row, theme.name)
    flash(_('Theme retired.') if theme.retired else _('Theme offered again.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))


@bp.route('/domains/<int:domain_id>/themes/<int:theme_id>/delete', methods=['POST'])
@login_required
def admin_domain_theme_delete(domain_id, theme_id):
    """Delete a theme nobody uses. One in use stays, and the message says where it is used."""
    row = _themes_domain(domain_id)
    theme = _domain_theme(row, theme_id)
    if in_use(theme):
        flash(_('"%(name)s" is in use as %(uses)s, so it was not deleted. Retire it to stop offering it.',
                name=theme.name, uses=_describe_uses(uses(theme))), 'error')
    else:
        name, paths = theme.name, theme_file_paths([theme])
        remove_theme_looks([theme.id])
        db.session.delete(theme)
        db.session.commit()
        remove_theme_files(paths)
        _log_theme('delete_theme', row, name)
        flash(_('Theme deleted.'))
    return redirect(url_for('admin.admin_domain_themes', domain_id=row.id))
