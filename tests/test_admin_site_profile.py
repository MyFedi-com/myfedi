"""`admin_site`, the site profile page: its logo upload and its text fields.

The upload writes to `app/static/media`, which is served, and removes the logo files it replaces. These tests use the
real directory, so each one that uploads takes `media_is_clean`."""
import glob
import io
import os

import pytest
from unittest.mock import patch

from PIL import Image
from werkzeug.exceptions import HTTPException

from app import db
from app.models import Site
from tests.factories import grant_permission, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

MEDIA = 'app/static/media'

SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
       b'<rect width="10" height="10"/></svg>')

# An SVG that sanitize_svg() refuses.
HOSTILE_SVG = (b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "'
               + b'x' * 64 + b'"><!ENTITY b "&a;&a;&a;">]>'
               b'<svg xmlns="http://www.w3.org/2000/svg">&b;&b;&b;&b;&b;&b;'
               b'&b;&b;&b;&b;</svg>')


def _png(width, height):
    """A real PNG: the route decodes it and makes thumbnails from it."""
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), (10, 20, 30)).save(buffer, format='PNG')
    return buffer.getvalue()


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1  # user 1 passes every permission check
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    return instance, ordinary


def _settings_admin(instance, name='settingsadmin'):
    """An admin holding only 'change instance settings'. Not user 1, who passes every check."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, 'change instance settings')
    return user


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts. `login_required(csrf=True)` checks it whatever WTF_CSRF_ENABLED
    says."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def _payload(token, **overrides):
    """A SiteProfileForm submission that validates, with `overrides` applied."""
    data = {'name': 'Test Instance', 'description': 'a tagline', 'about': '',
            'sidebar': '', 'legal_information': '', 'tos_url': '',
            'announcement': '', 'contact_email': 'admin@example.com',
            'submit': 'Save', 'csrf_token': token}
    data.update(overrides)
    return data


def _post(client, token, **overrides):
    """Post the profile form, with `icon` as the uploaded logo. The template is patched out, so the render mock shows
    the form it was given."""
    overrides['logo'] = overrides.pop('icon', (io.BytesIO(b''), ''))
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.post('/admin/site',
                               data=_payload(token, **overrides),
                               content_type='multipart/form-data')
    return response, render


def _media_files():
    return set(glob.glob(f'{MEDIA}/logo_*')) | set(glob.glob(f'{MEDIA}/existing*'))


@pytest.fixture
def media_is_clean():
    """Removes only what the test created: the directory is the real one and may hold other files."""
    before = _media_files()
    yield
    for path in _media_files() - before:
        os.unlink(path)


def _existing_logo():
    """Gives the site a logo: seven files on disk, named as an upload names them (only those are ever removed), and the
    seven settings that point at them."""
    from app.utils import set_setting

    os.makedirs(MEDIA, exist_ok=True)
    names = {'logo': '_100', 'logo_180': '_180', 'logo_152': '_152',
             'logo_32': '_32', 'logo_16': '_16'}
    site = db.session.get(Site, 1)
    for column, suffix in names.items():
        with open(f'{MEDIA}/logo_exist{suffix}.png', 'wb') as handle:
            handle.write(b'the bytes that were already there')
        setattr(site, column, f'/static/media/logo_exist{suffix}.png')
    for setting, suffix in (('logo_512', '_512'), ('logo_192', '_192')):
        with open(f'{MEDIA}/logo_exist{suffix}.png', 'wb') as handle:
            handle.write(b'the bytes that were already there')
        set_setting(setting, f'/static/media/logo_exist{suffix}.png')
    db.session.commit()
    return site


def test_the_site_profile_needs_the_settings_permission(app, db_session):
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get('/admin/site')

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_an_undecodable_upload_leaves_the_existing_logo_alone(admin_site_profile_admin_client,
                                                              media_is_clean):
    """The old files may go only once the new image is known to be usable. Both halves matter: the files are still
    there, and the row still names them."""
    client, token = admin_site_profile_admin_client
    site = _existing_logo()
    previous = {column: getattr(site, column)
                for column in ('logo', 'logo_180', 'logo_152', 'logo_32', 'logo_16')}

    response, _ = _post(client, token,
                        icon=(io.BytesIO(b'this is not a PNG at all'), 'evil.png'))

    assert response.status_code == 400

    for suffix in ('_100', '_180', '_152', '_32', '_16', '_512', '_192'):
        assert os.path.isfile(f'{MEDIA}/logo_exist{suffix}.png'), (
            f'logo_exist{suffix}.png was deleted by an upload that failed')

    db.session.expire_all()
    site = db.session.get(Site, 1)
    for column, value in previous.items():
        assert getattr(site, column) == value


def test_an_undecodable_upload_does_not_leave_its_bytes_in_the_media_root(
        admin_site_profile_admin_client, media_is_clean):
    """The directory is served, and nothing else would ever remove a refused upload."""
    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token,
                        icon=(io.BytesIO(b'not an image'), 'evil.png'))

    assert response.status_code == 400
    assert glob.glob(f'{MEDIA}/logo_*') == []


def test_a_good_upload_does_remove_the_superseded_files(admin_site_profile_admin_client,
                                                        media_is_clean):
    """The other half: keeping the old files on a failure must not become never deleting them."""
    client, token = admin_site_profile_admin_client
    _existing_logo()

    response, _ = _post(client, token, icon=(io.BytesIO(_png(200, 200)), 'new.png'))

    assert response.status_code == 302
    for suffix in ('_100', '_180', '_152', '_32', '_16', '_512', '_192'):
        assert not os.path.isfile(f'{MEDIA}/logo_exist{suffix}.png'), (
            f'logo_exist{suffix}.png survived a successful replacement')


def test_an_uppercase_svg_is_stored_as_an_svg(admin_site_profile_admin_client, media_is_clean):
    """Every check of the extension must ignore case: `.SVG` handed to Pillow as a raster image cannot be decoded."""
    client, token = admin_site_profile_admin_client
    _existing_logo()

    response, _ = _post(client, token, icon=(io.BytesIO(SVG), 'LOGO.SVG'))

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)
    assert site.logo.endswith('.SVG')
    assert os.path.isfile(f'app{site.logo}')
    # _existing_logo() set these: on a fresh site they are already empty.
    assert (site.logo_180, site.logo_152, site.logo_32, site.logo_16) == ('', '', '', '')


def test_a_lowercase_svg_is_stored_the_same_way(admin_site_profile_admin_client, media_is_clean):
    client, token = admin_site_profile_admin_client
    _existing_logo()

    response, _ = _post(client, token, icon=(io.BytesIO(SVG), 'logo.svg'))

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)
    assert site.logo.endswith('.svg')
    assert os.path.isfile(f'app{site.logo}')
    assert (site.logo_180, site.logo_152, site.logo_32, site.logo_16) == ('', '', '', '')


def test_an_svg_upload_clears_the_pwa_logo_settings(admin_site_profile_admin_client, media_is_clean):
    """The old PNG paths would have the manifest name files this request deleted."""
    from app.utils import get_setting

    client, token = admin_site_profile_admin_client
    _existing_logo()

    _post(client, token, icon=(io.BytesIO(SVG), 'logo.svg'))

    assert get_setting('logo_512', 'unset') == ''
    assert get_setting('logo_192', 'unset') == ''


def test_an_svg_that_cannot_be_sanitized_is_refused(admin_site_profile_admin_client, media_is_clean):
    """An SVG is stored as uploaded and served from this origin on every page, so sanitizing it is all that stands
    between a hostile document and every visitor."""
    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token, icon=(io.BytesIO(HOSTILE_SVG), 'hostile.svg'))

    assert response.status_code == 400
    assert glob.glob(f'{MEDIA}/logo_*') == []
    db.session.expire_all()
    assert db.session.get(Site, 1).logo in (None, '')


@pytest.mark.parametrize('filename', ['hostile.svg', 'HOSTILE.SVG'])
def test_an_svg_that_cannot_be_sanitized_is_refused_in_either_case(
        admin_site_profile_admin_client, media_is_clean, filename):
    """If only the sanitizer checked the case, a `.SVG` would skip it and still be stored as an SVG."""
    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token,
                        icon=(io.BytesIO(HOSTILE_SVG), filename))

    assert response.status_code == 400
    assert glob.glob(f'{MEDIA}/logo_*') == []
    db.session.expire_all()
    assert db.session.get(Site, 1).logo in (None, '')


def test_a_large_png_is_thumbnailed_to_every_size(admin_site_profile_admin_client, media_is_clean):
    """Each size is checked: the logo alone would pass with every other thumbnail missing."""
    from app.utils import get_setting

    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token, icon=(io.BytesIO(_png(400, 400)), 'big.png'))

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)

    assert site.logo.endswith('_100.png')
    for column, edge in ((site.logo, 100), (site.logo_180, 180),
                         (site.logo_152, 152), (site.logo_32, 32),
                         (site.logo_16, 16)):
        assert os.path.isfile(f'app{column}')
        with Image.open(f'app{column}') as image:
            assert max(image.size) == edge

    for setting, edge in (('logo_512', 400), ('logo_192', 192)):
        path = get_setting(setting, '')
        assert os.path.isfile(f'app{path}')
        with Image.open(f'app{path}') as image:
            # thumbnail() never enlarges, so a 400px source stays 400 at 512
            assert max(image.size) == edge

    assert glob.glob(f'{MEDIA}/big.png') == []


def test_a_small_png_is_stored_without_being_scaled_up(admin_site_profile_admin_client, media_is_clean):
    """A small image is saved as `<base>.png`, which for a PNG is the uploaded file itself. Deleting the original must
    not delete the logo just stored."""
    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token, icon=(io.BytesIO(_png(64, 64)), 'small.png'))

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)

    assert site.logo.endswith('.png')
    assert not site.logo.endswith('_100.png')
    assert os.path.isfile(f'app{site.logo}'), (
        f'{site.logo} is committed as the site logo but is not on disk')
    with Image.open(f'app{site.logo}') as image:
        assert image.size == (64, 64)


def test_a_small_upload_in_another_format_still_removes_the_original(
        admin_site_profile_admin_client, media_is_clean):
    """A small WEBP becomes `<base>.png`, so the upload is a different file and must still go."""
    client, token = admin_site_profile_admin_client
    buffer = io.BytesIO()
    Image.new('RGB', (64, 64), (1, 2, 3)).save(buffer, format='WEBP')

    response, _ = _post(client, token, icon=(io.BytesIO(buffer.getvalue()),
                                             'small.webp'))

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)
    assert os.path.isfile(f'app{site.logo}')
    assert glob.glob(f'{MEDIA}/logo_*.webp') == []


def test_a_png_of_exactly_100_pixels_takes_the_small_arm(admin_site_profile_admin_client,
                                                         media_is_clean):
    """The two sizes give different filenames."""
    client, token = admin_site_profile_admin_client

    _post(client, token, icon=(io.BytesIO(_png(100, 100)), 'edge.png'))

    db.session.expire_all()
    assert not db.session.get(Site, 1).logo.endswith('_100.png')


def test_a_disallowed_extension_is_refused_by_the_form(admin_site_profile_admin_client,
                                                       media_is_clean):
    """The first of two checks: the form's, which answers with a field error rather than a 400."""
    client, token = admin_site_profile_admin_client

    response, render = _post(client, token,
                             icon=(io.BytesIO(_png(50, 50)), 'payload.php'))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'].errors == {'logo': ['Images only!']}
    assert glob.glob(f'{MEDIA}/logo_*') == []


@pytest.mark.parametrize('filename', ['payload.php', 'icon.gif'])
def test_the_routes_own_extension_check_still_refuses_what_the_form_would_let_by(
        app, db_session, media_is_clean, filename):
    """The second check, in the route, which writes into a served directory. The form normally refuses first, so its
    validator is removed here to reach it."""
    from flask import g, session as flask_session
    from flask_login import login_user
    from flask_wtf.csrf import generate_csrf

    from app.admin.forms import SiteProfileForm
    from app.admin.routes import admin_site

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    site_row = db.session.get(Site, 1)

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']

    payload = _payload(token, logo=(io.BytesIO(_png(50, 50)), filename))
    with app.test_request_context('/admin/site', method='POST', data=payload,
                                  content_type='multipart/form-data'):
        flask_session['csrf_token'] = raw
        g.site = site_row
        login_user(admin)
        # The field is unbound until the form is made, so its validators are in its kwargs.
        with patch.dict(SiteProfileForm.logo.kwargs, {'validators': []}):
            with pytest.raises(HTTPException) as refused:
                admin_site()

    assert refused.value.code == 400
    assert glob.glob(f'{MEDIA}/logo_*') == []


def test_an_empty_icon_field_leaves_the_logo_untouched(admin_site_profile_admin_client,
                                                       media_is_clean):
    client, token = admin_site_profile_admin_client
    _existing_logo()

    response, _ = _post(client, token)

    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(Site, 1).logo == '/static/media/logo_exist_100.png'
    assert os.path.isfile(f'{MEDIA}/logo_exist_100.png')


def test_the_profile_text_is_saved_and_rendered_to_html(admin_site_profile_admin_client):
    """Each Markdown field is stored twice: as written for the edit form, and as HTML for the page."""
    client, token = admin_site_profile_admin_client

    response, _ = _post(client, token, name='PieFed Test',
                        description='the tagline', about='# About us',
                        sidebar='## Sidebar', legal_information='**Legal**',
                        tos_url='https://example.com/tos',
                        contact_email='contact@example.com')

    assert response.status_code == 302
    db.session.expire_all()
    site = db.session.get(Site, 1)

    assert site.name == 'PieFed Test'
    assert site.description == 'the tagline'
    assert site.tos_url == 'https://example.com/tos'
    assert site.contact_email == 'contact@example.com'
    assert site.about == '# About us'
    assert '<h1>About us</h1>' in site.about_html
    assert site.sidebar == '## Sidebar'
    assert '<h2>Sidebar</h2>' in site.sidebar_html
    assert site.legal_information == '**Legal**'
    assert '<strong>Legal</strong>' in site.legal_information_html


@pytest.mark.parametrize('field, html_field', [
    ('about', 'about_html'),
    ('sidebar', 'sidebar_html'),
    ('legal_information', 'legal_information_html'),
])
def test_clearing_a_text_field_clears_its_html(admin_site_profile_admin_client, field, html_field):
    """Stale HTML would keep publishing text the admin deleted."""
    client, token = admin_site_profile_admin_client

    _post(client, token, **{field: 'something'})
    db.session.expire_all()
    assert getattr(db.session.get(Site, 1), html_field) != ''

    _post(client, token, **{field: ''})
    db.session.expire_all()
    assert getattr(db.session.get(Site, 1), html_field) == ''


def test_the_announcement_is_stored_raw_and_rendered(admin_site_profile_admin_client):
    from app.utils import get_setting

    client, token = admin_site_profile_admin_client

    _post(client, token, announcement='# Heads up')

    assert get_setting('announcement', '') == '# Heads up'
    assert '<h1>Heads up</h1>' in get_setting('announcement_html', '')


def test_saving_the_profile_invalidates_the_cached_site(admin_site_profile_admin_client):
    """Every request reads the site through that memoized helper."""
    from app.utils import get_site_as_dict

    client, token = admin_site_profile_admin_client

    with patch('app.admin.routes.cache.delete_memoized') as delete_memoized:
        _post(client, token, name='Renamed')

    # set_setting drops its own memoized readers too
    assert (get_site_as_dict,) in [call.args for call in delete_memoized.call_args_list]


def test_an_invalid_submission_is_redisplayed_with_its_errors(admin_site_profile_admin_client):
    client, token = admin_site_profile_admin_client

    _response, render = _post(client, token, name='typed but not saved',
                              contact_email='')

    form = render.call_args.kwargs['form']
    assert 'contact_email' in form.errors
    assert form.name.data == 'typed but not saved'
    db.session.expire_all()
    assert db.session.get(Site, 1).name != 'typed but not saved'


def test_the_form_is_prefilled_from_the_stored_settings(admin_site_profile_admin_client):
    """A column never set must not show as the text 'None'."""
    from app.utils import set_setting

    client, token = admin_site_profile_admin_client
    site = db.session.get(Site, 1)
    site.name = 'Stored Name'
    site.description = 'stored tagline'
    site.about = None
    site.sidebar = None
    site.legal_information = None
    site.tos_url = 'https://example.com/stored'
    site.contact_email = 'stored@example.com'
    db.session.commit()
    set_setting('announcement', 'stored announcement')

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/site')

    form = render.call_args.kwargs['form']
    assert form.name.data == 'Stored Name'
    assert form.description.data == 'stored tagline'
    assert form.tos_url.data == 'https://example.com/stored'
    assert form.contact_email.data == 'stored@example.com'
    assert form.announcement.data == 'stored announcement'
    assert (form.about.data, form.sidebar.data, form.legal_information.data) == ('', '', '')


def test_a_set_text_column_is_prefilled_as_itself(admin_site_profile_admin_client):
    client, token = admin_site_profile_admin_client
    site = db.session.get(Site, 1)
    site.about = 'the about text'
    site.sidebar = 'the sidebar text'
    site.legal_information = 'the legal text'
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/site')

    form = render.call_args.kwargs['form']
    assert form.about.data == 'the about text'
    assert form.sidebar.data == 'the sidebar text'
    assert form.legal_information.data == 'the legal text'


def test_the_profile_creates_a_site_row_when_there_is_none(app, db_session):
    """The view is called directly: over HTTP, `get_site_as_dict` runs first and creates the missing row itself."""
    from flask import g, session as flask_session
    from flask_login import login_user
    from flask_wtf.csrf import generate_csrf

    from app.admin.routes import admin_site

    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    site_row = db.session.get(Site, 1)

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']

    payload = _payload(token, icon=(io.BytesIO(b''), ''))
    with app.test_request_context('/admin/site', method='POST', data=payload,
                                  content_type='multipart/form-data'):
        flask_session['csrf_token'] = raw
        g.site = site_row
        login_user(admin)
        db.session.delete(site_row)
        db.session.commit()
        assert Site.query.count() == 0

        response = admin_site()
        # A form that did not validate would answer 200 and leave the code under test unrun.
        assert response.status_code == 302

    assert Site.query.count() == 1
    assert db.session.execute(db.select(Site)).scalar_one().name == 'Test Instance'
