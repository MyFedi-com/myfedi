"""User administration: the user list, adding, editing and deleting an account, its roles panel, and resending the
verification email. Also the background tasks a deletion queues.

Most tests use `users_admin`: a logged-in admin who is not user 1, because user 1 passes every permission check."""
import io
import re
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app import cache, db
from app.models import Role, RolePermission, Site, User, role_grant
from app.tables.payments import MemberSubscription, Offer
from tests.test_user_moderation import resolvable
from app.utils import user_access
from tests.factories import grant_permissions, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _roles():
    roles = {}
    for name in ('Anonymous user', 'Authenticated user', 'Staff', 'Admin'):
        role = Role(name=name, built_in=name == 'Admin')
        db.session.add(role)
        roles[name] = role
    db.session.commit()
    return roles


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts: `login_required(csrf=True)` checks one even with WTF_CSRF_ENABLED
    off."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture(autouse=True)
def no_memoized_answers():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def users_admin(app, db_session):
    """A client logged in as an admin who is not user 1 and holds the built-in Admin role, which alone may change roles.
    Returns the client, a CSRF token, the roles by name and the admin."""
    instance = _instance()
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1
    admin = make_user(instance, 'useradmin', local=True)
    admin.verified = True
    db.session.commit()
    assert admin.id != 1

    roles = _roles()
    db.session.execute(role_grant.insert().values(user_id=admin.id,
                                                 role_id=roles['Admin'].id))
    db.session.commit()

    client = app.test_client()
    login(client, admin)
    return client, csrf(app, client), roles, admin


def _instance(domain='test.piefed.local', software='piefed'):
    """Get or create: `instance.domain` is unique and make_instance always inserts."""
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    if existing is not None:
        return existing
    return make_instance(domain, software=software)


def _target(name='target', local=True, domain='test.piefed.local'):
    user = make_user(_instance(domain), name, local=local)
    db.session.commit()
    return user


def _add_payload(token, **overrides):
    data = {'user_name': 'newbie', 'email': 'newbie@example.com',
            'password': 'password123', 'password2': 'password123',
            'about': '', 'matrix_user_id': '', 'ignore_bots': '0',
            'hide_nsfw': '1', 'hide_nsfl': '1',
            'submit': 'Save', 'csrf_token': token,
            'profile_file': (io.BytesIO(b''), ''),
            'banner_file': (io.BytesIO(b''), '')}
    data.update(overrides)
    return data


def _add(client, token, **overrides):
    """Post the add-user form as a browser does, with the page render and the account setup patched out."""
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        with patch('app.shared.admin.finalize_user_setup') as finalize:
            response = client.post('/admin/users/add',
                                   data=_add_payload(token, **overrides),
                                   content_type='multipart/form-data')
    return response, render, finalize


def _edit_payload(token, **overrides):
    data = {'admin_note': '', 'hide_nsfw': '1', 'hide_nsfl': '1',
            'submit': 'Save', 'csrf_token': token}
    data.update(overrides)
    return data


def _edit(client, token, user_id, **overrides):
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.post(f'/admin/user/{user_id}/edit',
                               data=_edit_payload(token, **overrides))
    return response, render


@pytest.mark.parametrize('method, path', [
    ('get', '/admin/users'),
    ('get', '/admin/users/add'),
    ('get', '/admin/user/2/edit'),
    ('post', '/admin/user/2/delete'),
    ('post', '/admin/user/2/resend_email'),
])
def test_the_user_pages_need_administer_all_users(app, db_session, method, path):
    instance = _instance()
    make_user(instance, 'founder', local=True)
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    client = app.test_client()
    login(client, ordinary)

    # login_required checks the token before permission_required can refuse
    data = {'csrf_token': csrf(app, client)} if method == 'post' else None
    response = getattr(client, method)(path, data=data)

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


def test_an_editor_who_is_not_admin_saves_the_form_and_changes_no_role(app, db_session):
    """The page needs only 'administer all users', but only Admin may change roles, so a stray `role` field must change
    nothing while the rest is saved."""
    instance = _instance()
    make_user(instance, 'founder', local=True)
    admin = make_user(instance, 'editor', local=True)
    admin.verified = True
    db.session.commit()
    roles = _roles()
    # Not the built-in Admin: only Admin may change a role
    editor = Role(name='Editor')
    db.session.add(editor)
    db.session.commit()
    db.session.add(RolePermission(role_id=editor.id, permission='administer all users'))
    db.session.execute(role_grant.insert().values(user_id=admin.id, role_id=editor.id))
    db.session.commit()

    target = _target()
    db.session.execute(role_grant.insert().values(user_id=target.id,
                                                 role_id=roles['Staff'].id))
    db.session.commit()

    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    _edit(client, token, target.id, role=str(roles['Admin'].id),
          admin_note='a note that should be saved')

    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert target.admin_note == 'a note that should be saved'
    assert [role.name for role in target.roles] == ['Staff'], (
        'the role changed for an editor who is not Admin')


def test_adding_a_user_honours_the_banned_and_verified_checkboxes(users_admin):
    client, token, roles, admin = users_admin

    response, _render, _finalize = _add(client, token, banned='y', verified='y')

    assert response.status_code == 302
    created = User.query.filter_by(user_name='newbie').one()
    assert created.banned is True
    assert created.verified is True


def test_adding_a_user_without_those_boxes_leaves_them_off(users_admin):
    client, token, roles, admin = users_admin

    _add(client, token)

    created = User.query.filter_by(user_name='newbie').one()
    assert created.banned is False
    assert created.verified is False


def test_adding_a_user_stores_the_rest_of_the_form(users_admin):
    client, token, roles, admin = users_admin

    _add(client, token, user_name='newbie', email='newbie@example.com',
         about='# hello', matrix_user_id='@n:matrix.org', bot='y',
         newsletter='y', ignore_bots='2', hide_nsfw='3', hide_nsfl='0',
         grants=str(roles['Staff'].id))

    created = User.query.filter_by(user_name='newbie').one()
    assert created.title == 'newbie'
    assert created.email == 'newbie@example.com'
    assert created.about == '# hello'
    assert '<h1>hello</h1>' in created.about_html
    assert created.matrix_user_id == '@n:matrix.org'
    assert (created.bot, created.newsletter) == (True, True)
    assert (created.ignore_bots, created.hide_nsfw, created.hide_nsfl) == (2, 3, 0)
    assert created.instance_id == 1
    assert created.verification_token
    assert created.check_password('password123')
    assert [role.name for role in created.roles] == ['Staff']


def test_adding_a_user_finalizes_the_account(users_admin):
    """`finalize_user_setup` makes the keypair and the local actor. Without a private key the account cannot federate,
    not even its own deletion."""
    client, token, roles, admin = users_admin

    _response, _render, finalize = _add(client, token)

    created = User.query.filter_by(user_name='newbie').one()
    assert finalize.call_args.args == (created,)


def test_adding_a_user_saves_an_avatar_and_a_banner(users_admin):
    from app.models import File

    client, token, roles, admin = users_admin
    avatar = File(source_url='https://example.com/avatar.png', file_path='a.png')
    banner = File(source_url='https://example.com/banner.png', file_path='b.png')
    db.session.add_all([avatar, banner])
    db.session.commit()

    with patch('app.admin.routes.save_icon_file', return_value=avatar) as save_icon:
        with patch('app.admin.routes.save_banner_file', return_value=banner) as save_banner:
            _add(client, token,
                 profile_file=(io.BytesIO(b'avatar bytes'), 'avatar.png'),
                 banner_file=(io.BytesIO(b'banner bytes'), 'banner.png'))

    created = User.query.filter_by(user_name='newbie').one()
    assert save_icon.call_args.args[1] == 'users'
    assert save_banner.call_args.args[1] == 'users'
    assert created.avatar_id == avatar.id
    assert created.cover_id == banner.id


def test_an_upload_the_saver_rejects_leaves_no_avatar(users_admin):
    """`save_icon_file` returns None for a file it will not accept."""
    client, token, roles, admin = users_admin

    with patch('app.admin.routes.save_icon_file', return_value=None):
        _add(client, token,
             profile_file=(io.BytesIO(b'not an image'), 'avatar.png'))

    created = User.query.filter_by(user_name='newbie').one()
    assert created.avatar is None


def _a_png():
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 20, 30)).save(buffer, format='PNG')
    buffer.seek(0)
    return buffer


@pytest.mark.parametrize('uploads', ['avatar and banner', 'banner'])
@pytest.mark.parametrize('storage', ['local', 's3'])
def test_an_avatar_stored_before_its_banner_is_refused_is_removed(app, users_admin, monkeypatch, request, storage,
                                                                  uploads):
    """The avatar is stored, in every size, before the banner is looked at. When the banner is refused no account is
    made, so nothing would ever refer to the avatar's files."""
    import glob

    import boto3

    client, token, roles, admin = users_admin
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        for key, value in (('S3_ACCESS_KEY', 'test-key'), ('S3_ACCESS_SECRET', 'test-secret'),
                           ('S3_ENDPOINT', 'https://s3.amazonaws.com'), ('S3_REGION', 'us-east-1'),
                           ('S3_BUCKET', bucket), ('S3_PUBLIC_URL', 'cdn.example.test')):
            monkeypatch.setitem(app.config, key, value)
    names = iter(['storedavatarfi', 'refusedbanner0'] if uploads == 'avatar and banner' else ['refusedbanner0'])
    monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')
    files = {'banner_file': (io.BytesIO(b'not an image at all'), 'banner.png')}
    if uploads == 'avatar and banner':
        files['profile_file'] = (_a_png(), 'avatar.png')

    response, render, finalize = _add(client, token, **files)

    assert response.status_code == 400
    assert User.query.filter_by(user_name='newbie').count() == 0
    for name in ('storedavatarfi0', 'refusedbanner00'):
        assert glob.glob(f'app/static/media/users/{name[0:2]}/{name[2:4]}/{name}*') == []
        assert glob.glob(f'app/static/tmp/{name}*') == []
    if storage == 's3':
        assert boto3.client('s3', region_name='us-east-1').list_objects_v2(Bucket=bucket).get('Contents', []) == []


def test_a_duplicate_email_is_refused(users_admin):
    client, token, roles, admin = users_admin
    existing = _target('existing')
    existing.email = 'taken@example.com'
    db.session.commit()

    response, render, _finalize = _add(client, token, email='taken@example.com')

    assert response.status_code == 200
    assert 'email' in render.call_args.kwargs['form'].errors
    assert User.query.filter_by(user_name='newbie').count() == 0


def test_the_add_user_page_renders_a_blank_form(users_admin):
    client, token, roles, admin = users_admin

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/users/add')

    assert response.status_code == 200
    assert render.call_args.args == ('admin/add_user.html',)
    assert render.call_args.kwargs['user'].id is None


def test_a_refused_edit_keeps_what_the_admin_typed(users_admin):
    """Refilling a refused form from the database would silently discard the admin's note and Banned tick. An
    out-of-range choice for `hide_nsfw` is what gets the form refused."""
    client, token, roles, admin = users_admin
    target = _target()
    target.admin_note = 'the stored note'
    db.session.commit()

    _response, render = _edit(client, token, target.id, hide_nsfw='99',
                              admin_note='what the admin just typed', banned='y')

    form = render.call_args.kwargs['form']
    assert 'hide_nsfw' in form.errors
    assert form.admin_note.data == 'what the admin just typed'
    assert form.banned.data is True
    db.session.expire_all()
    assert db.session.get(User, target.id).admin_note == 'the stored note'


def test_the_edit_form_is_prefilled_on_a_get(users_admin):
    client, token, roles, admin = users_admin
    target = _target()
    target.bot = True
    target.bot_override = True
    target.suppress_crossposts = True
    target.verified = True
    target.banned = True
    target.ban_posts = True
    target.ban_comments = True
    target.hide_nsfw = 3
    target.hide_nsfl = 0
    target.can_send_pm = False
    target.admin_note = 'stored note'
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=target.id,
                                                 role_id=roles['Staff'].id))
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get(f'/admin/user/{target.id}/edit')

    form = render.call_args.kwargs['form']
    assert (form.bot.data, form.bot_override.data, form.suppress_crossposts.data) == \
        (True, True, True)
    assert (form.verified.data, form.banned.data) == (True, True)
    assert (form.ban_posts.data, form.ban_comments.data) == (True, True)
    assert (form.hide_nsfw.data, form.hide_nsfl.data) == (3, 0)
    assert form.can_send_pm.data is False
    assert form.admin_note.data == 'stored note'
    assert [row['role'].name for row in render.call_args.kwargs['grants']] == ['Staff']


def test_a_user_with_no_grants_has_an_empty_roles_panel(users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    body = client.get(f'/admin/user/{target.id}/edit').get_data(as_text=True)

    assert 'id="roles"' in body and 'No grants.' in body


def test_the_roles_panel_is_not_shown_to_an_editor_who_is_not_admin(app, db_session):
    """Only Admin may change roles, so another editor sees the form without the panel."""
    instance = _instance()
    make_user(instance, 'founder', local=True)
    editor = make_user(instance, 'editor', local=True)
    editor.verified = True
    db.session.commit()
    grant_permissions(editor, 'administer all users')
    client = app.test_client()
    login(client, editor)

    body = client.get(f'/admin/user/{_target().id}/edit').get_data(as_text=True)

    assert 'id="add_local_user_form"' in body and 'id="roles"' not in body


def test_an_editor_who_is_not_admin_cannot_add_a_user_with_a_grant(app, db_session):
    instance = _instance()
    make_user(instance, 'founder', local=True)
    editor = make_user(instance, 'editor', local=True)
    editor.verified = True
    db.session.commit()
    grant_permissions(editor, 'administer all users')
    roles = _roles()
    from app.models import Site
    db.session.get(Site, 1).registration_mode = 'Open'   # else the domain is 'admin' and refused before the grants
    db.session.commit()
    client = app.test_client()
    login(client, editor)

    response, _render, _finalize = _add(client, csrf(app, client), grants=str(roles['Staff'].id))

    assert response.status_code == 403
    assert User.query.filter_by(user_name='newbie').first() is None


def test_editing_a_remote_user_warns_that_it_will_be_overwritten(users_admin):
    """Most of these fields are overwritten when the remote actor is next refreshed."""
    client, token, roles, admin = users_admin
    remote = _target('remoteuser', local=False, domain='remote.example')

    with patch('app.admin.routes.flash') as flashed:
        with patch('app.admin.routes.render_template', return_value='rendered'):
            client.get(f'/admin/user/{remote.id}/edit')

    assert flashed.call_args.args[0].startswith('This is a remote user')
    assert flashed.call_args.args[1] == 'warning'


def test_editing_a_local_user_does_not_warn(users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    with patch('app.admin.routes.flash') as flashed:
        with patch('app.admin.routes.render_template', return_value='rendered'):
            client.get(f'/admin/user/{target.id}/edit')

    assert flashed.call_args_list == []


def test_an_edit_saves_every_field(users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    _edit(client, token, target.id, bot='y', bot_override='y',
          suppress_crossposts='y', banned='y', ban_posts='y', ban_comments='y',
          can_send_pm='y', hide_nsfw='2', hide_nsfl='3',
          admin_note='a note')

    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert (target.bot, target.bot_override, target.suppress_crossposts) == \
        (True, True, True)
    assert (target.banned, target.ban_posts, target.ban_comments) == (False, True, True)  # banned is read-only here
    assert target.can_send_pm is True
    assert (target.hide_nsfw, target.hide_nsfl) == (2, 3)
    assert target.admin_note == 'a note'


def test_marking_a_user_verified_finalizes_their_account(users_admin):
    """An account that was never verified has no keypair, so verifying it by hand must do the setup that the
    verification link would have done."""
    client, token, roles, admin = users_admin
    target = _target()
    target.verified = False
    db.session.commit()

    with patch('app.shared.admin.finalize_user_setup') as finalize:
        _edit(client, token, target.id, verified='y')

    assert finalize.call_args.args[0].id == target.id
    db.session.expire_all()
    assert db.session.get(User, target.id).verified is True


def test_the_address_of_an_application_still_waiting_is_not_marked_verified(users_admin):
    """Ticking the box would set the account up and skip the registration queue, so the page leaves it off and says
    why."""
    from tests.factories import make_user_registration
    client, token, roles, admin = users_admin
    target = _target()
    target.verified = False
    db.session.commit()
    make_user_registration(target, status=0)

    with patch('app.shared.admin.finalize_user_setup') as finalize:
        with patch('app.admin.routes.flash') as flashed:
            _edit(client, token, target.id, verified='y')

    assert finalize.call_args_list == []
    assert any('still waiting' in call.args[0] for call in flashed.call_args_list)
    db.session.expire_all()
    assert db.session.get(User, target.id).verified is False


def test_an_already_verified_user_is_not_finalized_again(users_admin):
    """Running the setup twice could replace the keypair of an account that is already federating."""
    client, token, roles, admin = users_admin
    target = _target()
    target.verified = True
    db.session.commit()

    with patch('app.shared.admin.finalize_user_setup') as finalize:
        _edit(client, token, target.id, verified='y')

    assert finalize.call_args_list == []


@pytest.mark.parametrize('field, column', [('remove_avatar', 'avatar_id'),
                                           ('remove_banner', 'cover_id')])
def test_removing_an_image_deletes_the_file_from_disk_and_the_row(
        users_admin, field, column):
    """All three must go: the file, its row and the column that names it."""
    from app.models import File

    client, token, roles, admin = users_admin
    target = _target()
    image = File(source_url='https://example.com/a.png', file_path='a.png')
    db.session.add(image)
    db.session.commit()
    setattr(target, column, image.id)
    db.session.commit()

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        _edit(client, token, target.id, **{field: 'y'})

    assert delete_from_disk.call_count == 1
    db.session.expire_all()
    assert getattr(db.session.get(User, target.id), column) is None
    assert db.session.get(File, image.id) is None


@pytest.mark.parametrize('field', ['remove_avatar', 'remove_banner'])
def test_removing_an_image_that_is_not_there_does_nothing(users_admin, field):
    from app.models import File

    client, token, roles, admin = users_admin
    target = _target()

    with patch.object(File, 'delete_from_disk') as delete_from_disk:
        response, _render = _edit(client, token, target.id, **{field: 'y'})

    assert response.status_code == 302
    assert delete_from_disk.call_args_list == []


def test_a_revoke_from_the_roles_panel_invalidates_the_permission_cache(users_admin):
    """`user_access` is memoized, so without this a demoted admin keeps passing permission checks until the entry
    expires. The tests run with a NullCache, where that cannot be seen, so the call itself is checked."""
    client, token, roles, admin = users_admin
    target = _target()
    db.session.execute(role_grant.insert().values(user_id=target.id,
                                                 role_id=roles['Admin'].id))
    db.session.commit()
    grant_id = db.session.execute(text('SELECT id FROM role_grant WHERE user_id = :u'), {'u': target.id}).scalar()

    with patch('app.roles.permissions_changed') as changed:
        client.post(f'/admin/grants/{grant_id}/revoke', data={'csrf_token': token})

    # one bump of the target's permission version retires every cached answer about them
    assert [call.args for call in changed.call_args_list] == [(target.id,)]


def test_a_demotion_actually_removes_the_role(users_admin):
    client, token, roles, admin = users_admin
    target = _target()
    db.session.execute(role_grant.insert().values(user_id=target.id,
                                                 role_id=roles['Admin'].id))
    db.session.commit()
    assert user_access('ban users', target.id) is True
    grant_id = db.session.execute(text('SELECT id FROM role_grant WHERE user_id = :u'), {'u': target.id}).scalar()

    client.post(f'/admin/grants/{grant_id}/revoke', data={'csrf_token': token})

    assert user_access('ban users', target.id) is False


def test_an_admin_grant_refreshes_the_cached_admin_ids(users_admin):
    """The `admin_ids` setting is a cache of who is an admin. A grant of Admin empties it and the next request rebuilds
    it, always with user 1 in it."""
    from app.utils import get_setting

    client, token, roles, admin = users_admin
    target = _target()
    client.get('/')   # the setting as it was
    assert target.id not in get_setting('admin_ids', [])

    client.post(f'/admin/user/{target.id}/grants',
                data={'csrf_token': token, 'grant-role': roles['Admin'].id})
    assert get_setting('admin_ids', None) is None
    client.get('/')

    admin_ids = get_setting('admin_ids', None)
    assert 1 in admin_ids
    assert target.id in admin_ids


def test_a_banned_user_is_not_counted_as_an_admin(users_admin):
    from app.utils import get_setting

    client, token, roles, admin = users_admin
    target = _target()
    db.session.execute(role_grant.insert().values(user_id=target.id,
                                                 role_id=roles['Admin'].id))
    db.session.commit()

    target.banned = True
    db.session.commit()
    client.get('/')

    assert target.id not in get_setting('admin_ids', [])


def test_the_edit_form_no_longer_bans(users_admin):
    """Banning here would skip the reason, the modlog and the federation of the ban flow, so the box is read-only and a
    forged value is ignored."""
    client, token, roles, admin = users_admin
    target = _target()

    _edit(client, token, target.id, banned='y')

    db.session.expire_all()
    assert db.session.get(User, target.id).banned is False


def test_saving_a_banned_users_edit_form_keeps_the_ban(users_admin):
    """A disabled box posts nothing, so storing its value would unban the account on every save."""
    client, token, roles, admin = users_admin
    target = _target()
    target.banned = True
    db.session.commit()

    _edit(client, token, target.id, admin_note='checked')

    db.session.expire_all()
    edited = db.session.get(User, target.id)
    assert edited.banned is True
    assert edited.admin_note == 'checked'


def test_the_edit_page_points_to_the_ban_flow(users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    body = client.get(f'/admin/user/{target.id}/edit').get_data(as_text=True)

    box = re.search(r'<input [^>]*id="banned"[^>]*>', body).group(0)
    assert 'disabled' in box
    assert f'href="/u/{target.link()}/ban?redirect=/admin/user/{target.id}/edit"' in body
    assert 'Ban this account' in body


def test_the_edit_page_of_a_banned_user_points_to_the_profile(users_admin):
    client, token, roles, admin = users_admin
    target = _target()
    target.banned = True
    db.session.commit()

    body = client.get(f'/admin/user/{target.id}/edit').get_data(as_text=True)

    assert 'To unban this account, use Unban on its profile' in body
    assert f'<a href="/u/{target.link()}">Open profile</a>' in body


def test_the_ban_page_starts_on_the_reason_and_warns_about_purging(users_admin, app, monkeypatch):
    """With focus on the Ban button, one Enter after the page loads would ban the account and purge its content."""
    client, token, roles, admin = users_admin
    target = _target()

    resolvable(target)
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the page renders form.csrf_token

    body = client.get(f'/u/{target.link()}/ban').get_data(as_text=True)

    reason = re.search(r'<input [^>]*id="reason"[^>]*>', body).group(0)
    assert 'autofocus' in reason
    submit = re.search(r'<input [^>]*id="submit"[^>]*>', body).group(0)
    assert 'autofocus' not in submit
    assert 'Removes every post and comment this account has made. This cannot be undone.' in body


def test_editing_a_user_that_does_not_exist_is_a_404(users_admin):
    client, token, roles, admin = users_admin

    response = client.get('/admin/user/999999/edit')

    assert response.status_code == 404


def test_user_one_cannot_be_deleted(users_admin):
    """User 1 passes every permission check; deleting them could leave an instance nobody can administer."""
    client, token, roles, admin = users_admin

    with patch('app.admin.routes.admin_user_delete_task') as task:
        with patch('app.admin.routes.flash') as flashed:
            response = client.post('/admin/user/1/delete',
                                   data={'csrf_token': token})

    assert response.status_code == 302
    assert task.delay.call_args_list == []
    assert flashed.call_args.args[0] == 'This user cannot be deleted.'
    assert db.session.get(User, 1).deleted is False


def test_deleting_a_user_bans_them_immediately_and_queues_the_task(users_admin):
    """The deletion task can take a long time; the ban hides the account while it runs."""
    client, token, roles, admin = users_admin
    target = _target()

    with patch('app.admin.routes.admin_user_delete_task') as task:
        response = client.post(f'/admin/user/{target.id}/delete',
                               data={'csrf_token': token})

    assert response.status_code == 302
    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert target.banned is True
    assert target.deleted_by == admin.id
    assert task.delay.call_args.args == (target.id, admin.id)


def test_deleting_a_user_says_the_deletion_is_still_running(users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    with patch('app.admin.routes.admin_user_delete_task'), patch('app.admin.routes.flash') as flashed:
        client.post(f'/admin/user/{target.id}/delete', data={'csrf_token': token})

    assert flashed.call_args.args[0] == 'The account is hidden and is being deleted in the background.'


def test_the_admin_navigation_has_unique_ids(users_admin):
    """A repeated id breaks label and ARIA references."""
    client, token, roles, admin = users_admin

    body = client.get('/admin/users').get_data(as_text=True)

    nav = body[body.index('<nav class="admin_menu'):]
    nav = nav[:nav.index('</nav>')]
    ids = re.findall(r'id="([a-z_-]+)"', nav)
    assert 'users-tab' in ids and 'admin-section-people' in ids
    assert len(ids) == len(set(ids)), ids
    assert 'view-transition-name' not in nav


def test_the_registrations_queue_spells_verified(users_admin):
    client, token, roles, admin = users_admin
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    db.session.commit()

    body = client.get('/admin/approve_registrations').get_data(as_text=True)

    assert '<th>Email verified</th>' in body
    assert 'verifed' not in body


def test_deleting_a_user_runs_inline_in_debug(app, users_admin):
    client, token, roles, admin = users_admin
    target = _target()

    with patch('app.admin.routes.admin_user_delete_task') as task:
        with patch.dict(app.config, {'DEBUG': True}):
            client.post(f'/admin/user/{target.id}/delete',
                        data={'csrf_token': token})

    assert task.call_args.args == (target.id, admin.id)
    assert task.delay.call_args_list == []


def test_deleting_a_user_that_does_not_exist_is_a_404(users_admin):
    client, token, roles, admin = users_admin

    response = client.post('/admin/user/999999/delete', data={'csrf_token': token})

    assert response.status_code == 404


@pytest.mark.parametrize('local, finalized, expect_unsubscribe', [
    (True, True, True),
    (True, False, False),
    (False, False, False),
])
def test_the_delete_task_writes_a_modlog_entry_for_every_kind_of_user(
        app, db_session, local, finalized, expect_unsubscribe):
    """Each kind of user takes a different branch of the task, and every one must leave an audit trail."""
    from app.admin.routes import admin_user_delete_task

    instance = _instance()
    actor = make_user(instance, 'founder', local=True)
    target = make_user(_instance('remote.example', 'mastodon') if not local
                       else instance, 'victim', local=local)
    target.private_key = 'a key' if finalized else None
    db.session.commit()

    target_id, actor_id = target.id, actor.id

    # The ids are read inside the call: the task closes its own session, and afterwards the objects it passed are
    # detached and cannot be refreshed.
    logged = []

    def record(action, **kwargs):
        logged.append((action, kwargs['actor'].id, kwargs['target_user'].id))

    with patch('app.admin.routes.add_to_modlog', side_effect=record):
        with patch('app.admin.routes.unsubscribe_from_everything_then_delete') as unsub:
            admin_user_delete_task(target_id, actor_id)

    assert logged == [('delete_user', actor_id, target_id)]
    assert (unsub.call_args_list != []) is expect_unsubscribe


@pytest.mark.parametrize('local', [True, False])
def test_a_non_federated_user_is_marked_deleted_directly(app, db_session, local):
    """The task deletes these itself instead of handing them to the unsubscribe task."""
    from app.admin.routes import admin_user_delete_task

    instance = _instance()
    actor = make_user(instance, 'founder', local=True)
    target = make_user(_instance('remote.example', 'mastodon') if not local
                       else instance, 'victim', local=local)
    target.private_key = None
    db.session.commit()

    with patch('app.admin.routes.add_to_modlog'):
        admin_user_delete_task(target.id, actor.id)

    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert (target.deleted, target.banned) == (True, True)


def test_the_delete_task_does_nothing_for_a_user_that_is_already_gone(
        app, db_session):
    """The row may be gone when a worker picks the task up: two admins pressing Delete, or a retry."""
    from app.admin.routes import admin_user_delete_task

    instance = _instance()
    actor = make_user(instance, 'founder', local=True)
    db.session.commit()

    with patch('app.admin.routes.add_to_modlog') as modlog:
        admin_user_delete_task(999999, actor.id)

    assert modlog.call_args_list == []


def test_the_delete_task_rolls_back_and_re_raises(app, db_session):
    from app.admin.routes import admin_user_delete_task

    instance = _instance()
    actor = make_user(instance, 'founder', local=True)
    target = make_user(instance, 'victim', local=True)
    target.private_key = None
    db.session.commit()

    with patch('app.admin.routes.add_to_modlog', side_effect=ValueError('boom')):
        with pytest.raises(ValueError):
            admin_user_delete_task(target.id, actor.id)

    db.session.expire_all()
    assert db.session.get(User, target.id).deleted is False


def test_the_unsubscribe_task_does_nothing_for_a_user_that_is_already_gone(
        app, db_session):
    """The row may be gone when a worker picks the task up: two admins pressing Delete, or a retry."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task

    _instance()
    db.session.commit()
    before = [(user.id, user.deleted) for user in User.query.order_by(User.id)]

    unsubscribe_from_everything_then_delete_task(999999)  # must not raise

    assert [(user.id, user.deleted) for user in User.query.order_by(User.id)] == before


def test_the_user_list_carries_every_filter_into_its_pagination_links(
        users_admin):
    """Paging that drops a filter silently shows the wrong list. Both links are built separately, so both are
    checked."""
    client, token, roles, admin = users_admin
    instance = _instance()
    for index in range(501):
        make_user(instance, f'bulk{index}', local=True)
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users?verified=verified&search=bulk&local_remote=local'
                   '&last_seen=7&sort_by=user_name&subscription=never')

    next_url = render.call_args.kwargs['next_url']
    assert next_url is not None
    for fragment in ('verified=verified', 'search=bulk', 'local_remote=local',
                     'last_seen=7', 'sort_by=user_name', 'subscription=never'):
        assert fragment in next_url, f'{fragment} was dropped from next_url'

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users?page=2&verified=verified&search=bulk'
                   '&local_remote=local&last_seen=7&sort_by=user_name&subscription=never')

    prev_url = render.call_args.kwargs['prev_url']
    assert prev_url is not None
    for fragment in ('verified=verified', 'search=bulk', 'local_remote=local',
                     'last_seen=7', 'sort_by=user_name', 'subscription=never'):
        assert fragment in prev_url, f'{fragment} was dropped from prev_url'


def test_the_previous_link_is_absent_on_the_first_page(users_admin):
    client, token, roles, admin = users_admin

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users')

    assert render.call_args.kwargs['prev_url'] is None


@pytest.mark.parametrize('query, expected', [
    ('local_remote=local', {'localuser'}),
    ('local_remote=remote', {'remoteuser'}),
    ('search=remote', {'remoteuser'}),
    # the address belongs to localuser and the name to remoteuser, so each half of the search is tested by itself
    ('search=onlyintheaddress', {'localuser'}),
    ('search=remoteus', {'remoteuser'}),
    ('verified=verified', {'localuser'}),
    ('verified=unverified', {'remoteuser'}),
    ('', {'localuser', 'remoteuser'}),
])
def test_each_user_list_filter_selects_its_own_rows(users_admin, query, expected):
    """The names are checked, not a count, which would pass when a filter selects the wrong row."""
    client, token, roles, admin = users_admin
    local = make_user(_instance(), 'localuser', local=True)
    local.verified = True
    local.email = 'onlyintheaddress@example.com'
    remote = make_user(_instance('remote.example', 'mastodon'), 'remoteuser',
                       local=False)
    remote.verified = False
    remote.email = 'nothing-in-common@example.com'
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get(f'/admin/users?{query}')

    listed = {user.user_name for user in render.call_args.kwargs['users']}
    assert expected <= listed
    assert not (({'localuser', 'remoteuser'} - expected) & listed)


def test_a_deleted_user_is_never_listed(users_admin):
    """A deleted account's dependencies are gone, so listing it offers actions that cannot work."""
    client, token, roles, admin = users_admin
    gone = _target('gone')
    gone.deleted = True
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users')

    assert 'gone' not in {user.user_name for user in render.call_args.kwargs['users']}


def test_sorting_by_attitude_excludes_users_who_have_none(users_admin):
    """A NULL attitude sorts to one end and would fill the first page with accounts nobody has rated."""
    client, token, roles, admin = users_admin
    rated = _target('rated')
    rated.attitude = 0.5
    _target('unrated')
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users?sort_by=attitude DESC')

    listed = {user.user_name for user in render.call_args.kwargs['users']}
    assert 'rated' in listed
    assert 'unrated' not in listed


def test_the_last_seen_filter_excludes_older_accounts(users_admin):
    from datetime import timedelta

    from app.models import utcnow

    client, token, roles, admin = users_admin
    recent = _target('recent')
    recent.last_seen = utcnow()
    stale = _target('stale')
    stale.last_seen = utcnow() - timedelta(days=90)
    db.session.commit()

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users?last_seen=7')

    listed = {user.user_name for user in render.call_args.kwargs['users']}
    assert 'recent' in listed
    assert 'stale' not in listed


def test_the_sort_button_redirects_and_carries_the_filters(users_admin):
    client, token, roles, admin = users_admin

    response = client.get('/admin/users?sort_by_btn=user_name&search=bob'
                          '&local_remote=local&last_seen=7')

    assert response.status_code == 302
    location = response.headers['Location']
    assert 'sort_by=user_name' in location
    for fragment in ('search=bob', 'local_remote=local', 'last_seen=7'):
        assert fragment in location


def test_an_unknown_sort_column_is_refused(users_admin):
    """`sort_by` comes from the query string and goes into an ORDER BY."""
    client, token, roles, admin = users_admin
    _target('someone')

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/users?sort_by=password_hash DESC')

    assert response.status_code == 200
    assert 'someone' in {user.user_name for user in render.call_args.kwargs['users']}


def test_the_resend_endpoint_refuses_a_non_htmx_request(users_admin):
    """The answer is a bare fragment, which a browser would show as the whole page."""
    client, token, roles, admin = users_admin
    target = _target()

    response = client.post(f'/admin/user/{target.id}/resend_email',
                           data={'csrf_token': token})

    assert response.status_code == 400


def test_the_resend_endpoint_sends_the_email(users_admin):
    client, token, roles, admin = users_admin
    target = _target()
    target.verification_token = 'existingtoken12'
    db.session.commit()

    with patch('app.admin.routes.send_email_verification') as send:
        response = client.post(f'/admin/user/{target.id}/resend_email',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true'})

    assert send.call_args.args[0].id == target.id
    assert response.get_data(as_text=True) == 'Verification email sent!'


def test_the_resend_endpoint_creates_a_missing_verification_token(users_admin):
    """Without a token the verification link cannot be built."""
    client, token, roles, admin = users_admin
    target = _target()
    target.verification_token = None
    db.session.commit()

    with patch('app.admin.routes.send_email_verification'):
        client.post(f'/admin/user/{target.id}/resend_email',
                    data={'csrf_token': token}, headers={'HX-Request': 'true'})

    db.session.expire_all()
    assert db.session.get(User, target.id).verification_token


def test_an_existing_verification_token_is_not_replaced(users_admin):
    """Replacing it would break a link the user may already have received."""
    client, token, roles, admin = users_admin
    target = _target()
    target.verification_token = 'theirtoken12345'
    db.session.commit()

    with patch('app.admin.routes.send_email_verification'):
        client.post(f'/admin/user/{target.id}/resend_email',
                    data={'csrf_token': token}, headers={'HX-Request': 'true'})

    db.session.expire_all()
    assert db.session.get(User, target.id).verification_token == 'theirtoken12345'


def test_a_mail_failure_does_not_reach_the_browser(users_admin, caplog):
    """A mail error can name the relay, the credentials in use or the recipient's provider, so it goes to the log
    only."""
    client, token, roles, admin = users_admin
    target = _target()
    secret = 'SMTP AUTH failed for smtp-relay.internal as postmaster@example.com'

    # caplog, not a patched current_app: patching the LocalProxy replaces every config lookup the route makes, and mock
    # would make `logger.exception` an AsyncMock that is never awaited.
    with patch('app.admin.routes.send_email_verification',
               side_effect=RuntimeError(secret)):
        response = client.post(f'/admin/user/{target.id}/resend_email',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true'})

    body = response.get_data(as_text=True)
    assert secret not in body
    assert 'server log' in body
    assert secret in caplog.text


def test_the_resend_endpoint_is_a_404_for_an_unknown_user(users_admin):
    client, token, roles, admin = users_admin

    response = client.post('/admin/user/999999/resend_email',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true'})

    assert response.status_code == 404


def test_the_file_deletion_task_removes_every_file_a_user_owns(app, db_session):
    from app.admin.routes import delete_user_files_in_background
    from app.models import File, user_file

    instance = _instance()
    owner = make_user(instance, 'owner', local=True)
    db.session.commit()
    files = []
    for index in range(2):
        image = File(source_url=f'https://example.com/{index}.png',
                     file_path=f'{index}.png')
        db.session.add(image)
        files.append(image)
    db.session.commit()
    for image in files:
        db.session.execute(user_file.insert().values(user_id=owner.id,
                                                     file_id=image.id))
    db.session.commit()

    with patch('app.admin.routes.process_file_delete') as process:
        delete_user_files_in_background(owner.id)

    assert sorted(call.args[0] for call in process.call_args_list) == [
        'https://example.com/0.png', 'https://example.com/1.png']
    assert {call.args[1] for call in process.call_args_list} == {owner.id}


def test_the_file_deletion_task_leaves_another_users_files_alone(app, db_session):
    from app.admin.routes import delete_user_files_in_background
    from app.models import File, user_file

    instance = _instance()
    owner = make_user(instance, 'owner', local=True)
    other = make_user(instance, 'other', local=True)
    db.session.commit()
    image = File(source_url='https://example.com/theirs.png', file_path='t.png')
    db.session.add(image)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=other.id,
                                                 file_id=image.id))
    db.session.commit()

    with patch('app.admin.routes.process_file_delete') as process:
        delete_user_files_in_background(owner.id)

    assert process.call_args_list == []


def test_the_file_deletion_task_rolls_back_and_re_raises(app, db_session):
    from app.admin.routes import delete_user_files_in_background
    from app.models import File, user_file

    instance = _instance()
    owner = make_user(instance, 'owner', local=True)
    db.session.commit()
    image = File(source_url='https://example.com/a.png', file_path='a.png')
    db.session.add(image)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=owner.id,
                                                 file_id=image.id))
    db.session.commit()

    with patch('app.admin.routes.process_file_delete',
               side_effect=OSError('disk gone')):
        with pytest.raises(OSError):
            delete_user_files_in_background(owner.id)


def test_deleting_a_local_user_unsubscribes_and_federates_the_deletion(
        app, db_session):
    """The whole task for a finalized local account: an Undo Follow to each remote community, a Delete to every live
    instance, then the local row. Without the first, a community goes on sending to a user who is gone; without the
    second, peers keep a live copy of the account."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task
    from app.models import CommunityMember, Instance
    from tests.factories import make_community

    instance = _instance()
    make_user(instance, 'owner', local=True)
    user = make_user(instance, 'victim', local=True)
    user.private_key = 'a private key'
    community = make_community('somewhere', host='remote.example')
    db.session.commit()
    remote = _instance('remote.example', 'lemmy')
    remote.inbox = 'https://remote.example/inbox'
    remote.dormant = False
    remote.gone_forever = False
    community.instance_id = remote.id
    community.ap_inbox_url = 'https://remote.example/c/somewhere/inbox'
    community.ap_id = 'somewhere@remote.example'  # a remote community: a local one is left without telling anybody
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id))
    db.session.commit()
    user_id = user.id

    with patch('app.admin.util.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=True):
            unsubscribe_from_everything_then_delete_task(user_id)

    sent = [call.args[1]['type'] for call in send.call_args_list]
    assert 'Undo' in sent, 'the community was never told the user left'
    assert 'Delete' in sent, 'peers were never told the actor was deleted'

    db.session.expire_all()
    deleted = db.session.get(User, user_id)
    assert (deleted.deleted, deleted.banned) == (True, True)


def test_deleting_a_remote_user_does_not_federate_a_delete(app, db_session):
    """Neither a Delete nor an Undo of its Follow: both are its own server's to send, and we hold no key to sign
    them."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task
    from app.models import CommunityMember, Instance
    from tests.factories import make_community

    instance = _instance()
    make_user(instance, 'owner', local=True)
    remote = _instance('remote.example', 'lemmy')
    remote.inbox = 'https://remote.example/inbox'
    user = make_user(remote, 'theirs', local=False)
    community = make_community('local_community')
    community.ap_inbox_url = 'https://test.piefed.local/c/local_community/inbox'
    db.session.commit()
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id))
    db.session.commit()
    user_id = user.id

    with patch('app.admin.util.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=True):
            unsubscribe_from_everything_then_delete_task(user_id)

    sent = [call.args[1]['type'] for call in send.call_args_list]
    assert sent == []


def test_a_community_on_a_dead_instance_is_not_contacted(app, db_session):
    """Posting to an instance known to be gone would cost a timeout for each membership."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task
    from app.models import CommunityMember, Instance
    from tests.factories import make_community

    instance = _instance()
    make_user(instance, 'owner', local=True)
    user = make_user(instance, 'victim', local=True)
    user.private_key = 'a private key'
    community = make_community('gone', host='dead.example')
    db.session.commit()
    dead = _instance('dead.example', 'lemmy')
    dead.gone_forever = True
    community.instance_id = dead.id
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id))
    db.session.commit()
    user_id = user.id

    with patch('app.admin.util.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=False):
            unsubscribe_from_everything_then_delete_task(user_id)

    assert send.call_args_list == []


def test_the_deletion_is_not_sent_to_this_instance_or_to_dormant_peers(
        app, db_session):
    """Nor to one with no inbox or one gone for good. A reachable peer beside them does get it."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task

    instance = _instance()
    instance.inbox = 'https://test.piefed.local/inbox'
    make_user(instance, 'owner', local=True)
    user = make_user(instance, 'victim', local=True)
    user.private_key = 'a private key'
    for domain, columns in (('reachable.example', {}), ('dormant.example', {'dormant': True}),
                            ('gone.example', {'gone_forever': True}), ('inboxless.example', {'inbox': None})):
        peer = _instance(domain, 'lemmy')
        peer.inbox = f'https://{domain}/inbox'
        for column, value in columns.items():
            setattr(peer, column, value)
    db.session.commit()

    with patch('app.admin.util.send_post_request') as send:
        unsubscribe_from_everything_then_delete_task(user.id)

    assert [call.args[0] for call in send.call_args_list] == ['https://reachable.example/inbox']


def test_this_instance_is_never_sent_its_own_delete(app, db_session):
    """A Delete sent to our own inbox would be processed as if a peer had sent it. The peer here is live and does
    receive one, which shows that the local instance was left out on purpose."""
    from app.admin.util import unsubscribe_from_everything_then_delete_task
    from app.models import Instance

    local = _instance()
    local.inbox = 'https://test.piefed.local/inbox'
    local.dormant = False
    local.gone_forever = False
    make_user(local, 'owner', local=True)
    user = make_user(local, 'victim', local=True)
    user.private_key = 'a private key'
    peer = _instance('peer.example', 'lemmy')
    peer.inbox = 'https://peer.example/inbox'
    peer.dormant = False
    peer.gone_forever = False
    db.session.commit()
    assert local.id == 1
    user_id = user.id

    with patch('app.admin.util.send_post_request') as send:
        with patch.object(Instance, 'online', return_value=True):
            unsubscribe_from_everything_then_delete_task(user_id)

    inboxes = [call.args[0] for call in send.call_args_list]
    assert inboxes == ['https://peer.example/inbox']


def test_the_unsubscribe_task_rolls_back_and_re_raises(app, db_session):
    from app.admin.util import unsubscribe_from_everything_then_delete_task

    instance = _instance()
    make_user(instance, 'owner', local=True)
    user = make_user(instance, 'victim', local=True)
    user.private_key = 'a private key'
    db.session.commit()
    user_id = user.id

    with patch.object(User, 'delete_dependencies', side_effect=ValueError('boom')):
        with pytest.raises(ValueError):
            unsubscribe_from_everything_then_delete_task(user_id)

    db.session.expire_all()
    assert db.session.get(User, user_id).deleted is False


def test_sorting_keeps_every_filter(users_admin):
    """The sort buttons redirect, and the redirect builds its own link."""
    client, token, roles, admin = users_admin
    response = client.get('/admin/users?sort_by_btn=user_name+ASC&verified=verified&subscription=lapsed'
                          '&search=x&local_remote=local&last_seen=7')
    assert response.status_code == 302
    for fragment in ('verified=verified', 'subscription=lapsed', 'search=x', 'local_remote=local', 'last_seen=7',
                     'sort_by=user_name'):
        assert fragment in response.headers['Location'], fragment


def _subscriber(name, **values):
    member = make_user(_instance(), name, local=True)
    offer = Offer(provider_kind='btcpay', kind='subscription', title=f'Tier of {name}', offer_group='tiers',
                  amount_minor=666, currency='usd', interval='month')
    db.session.add(offer)
    db.session.commit()
    db.session.add(MemberSubscription(user_id=member.id, offer_id=offer.id, provider_kind='btcpay',
                                      provider_reference=f'ref_{name}', **values))
    db.session.commit()
    return member


def test_the_list_shows_each_local_members_subscription(users_admin):
    client, token, roles, admin = users_admin
    _subscriber('prepaid', status='active', current_period_end=datetime(2026, 12, 15), created_at=datetime(2026, 11, 15))
    _subscriber('renewing', status='active', renews_at=datetime(2027, 1, 2))
    _subscriber('stopping', status='active', ends_at=datetime(2026, 12, 1))
    _subscriber('gone', status='ended', ended_at=datetime(2026, 10, 30))
    _subscriber('odd', status='mismatch')
    body = client.get('/admin/users?local_remote=local').get_data(as_text=True)
    assert 'Tier of prepaid · paid until 2026-12-15' in body
    assert 'title="Since 2026-11-15"' in body
    assert 'Tier of renewing · renews 2027-01-02' in body
    assert 'Tier of stopping · cancelled, ends 2026-12-01' in body
    assert 'Tier of gone · lapsed 2026-10-30' in body
    assert 'payment does not match its offer' in body


def test_a_remote_account_is_never_looked_up(users_admin):
    client, token, roles, admin = users_admin
    remote = make_user(make_instance('far.example'), 'faraway')
    db.session.add(MemberSubscription(user_id=remote.id, provider_kind='stripe', provider_reference='odd',
                                      status='active'))
    db.session.commit()
    with patch('app.admin.routes.subscription_statuses', wraps=lambda ids: {}) as look:
        client.get('/admin/users')
    assert remote.id not in look.call_args.args[0]


@pytest.mark.parametrize('choice, shown, hidden', [('active', 'renewing', 'gone'), ('lapsed', 'gone', 'renewing'),
                                                   ('never', 'plain', 'gone')], ids=['active', 'lapsed', 'never'])
def test_the_filter(users_admin, choice, shown, hidden):
    client, token, roles, admin = users_admin
    _subscriber('renewing', status='active')
    _subscriber('gone', status='ended')
    make_user(_instance(), 'plain', local=True)
    db.session.commit()
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get(f'/admin/users?subscription={choice}')
    names = {user.user_name for user in render.call_args.kwargs['users'].items}
    assert shown in names and hidden not in names
    assert render.call_args.kwargs['subscription'] == choice


def test_an_unknown_filter_is_ignored(users_admin):
    client, token, roles, admin = users_admin
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        client.get('/admin/users?subscription=everyone')
    assert render.call_args.kwargs['subscription'] == ''
