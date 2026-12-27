"""The admin forms that take a file, submitted without one.

A browser always sends a file input, empty or not; other clients may leave it out, and `request.files['name']` answers
those with a 400. These tests post the community, account and ban list forms each way, and the last class checks that
the seven files it names read no file field by key without testing for it first."""
import io
import json
import os
from pathlib import Path

import pytest
from flask import current_app, g

from app import db
from app.models import BannedInstances, Community, Site, User
from tests.factories import (grant_permission, make_community,
                             make_community_member, make_user)


@pytest.fixture
def env(app, api_baseline):
    """A community with a member, an unused client, and the languages the edit form needs."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    # The community edit route always appends the 'und' language, which a test database does not have.
    from app.models import Language
    for code, name in (('en', 'English'), ('und', 'Undetermined')):
        db.session.add(Language(code=code, name=name))
    db.session.commit()
    community = make_community('probeland')
    member = api_baseline.user2
    db.session.commit()
    make_community_member(member, community)
    return SimpleNamespace(app=app, client=app.test_client(),
                           community=community, member=member,
                           baseline=api_baseline)


def an_admin(env, permission):
    """Log the client in as a new account holding only `permission`."""
    user = make_user(env.baseline.instance_local,
                     permission.replace(' ', '')[:20], local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, permission)
    with env.client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return user


def csrf(app, client):
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def a_png():
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', (10, 10), (1, 2, 3)).save(buffer, format='PNG')
    buffer.seek(0)
    return buffer


class TestEditingACommunityAsAnAdmin:
    """The community edit form: its files are optional, and a refused image changes nothing."""

    def payload(self, env, token, **overrides):
        data = {'title': 'A community', 'url': env.community.name,
                'description': '', 'rules': '', 'content_retention': '-1',
                'topic': '-1', 'default_layout': '', 'posting_warning': '',
                'downvote_accept_mode': '0', 'csrf_token': token}
        data.update(overrides)
        return data

    def test_a_submission_with_no_file_fields_at_all(self, env):
        make_community_member(an_admin(env, 'administer communities pages'), env.community,
                              is_moderator=True)  # its text is its moderators' to change
        token = csrf(env.app, env.client)
        response = env.client.post(f'/admin/community/{env.community.id}/edit',
                                   data=self.payload(env, token))
        assert response.status_code == 302
        db.session.expire_all()
        assert db.session.get(Community, env.community.id).title == \
            'A community'

    def test_one_with_the_fields_present_but_empty(self, env):
        an_admin(env, 'administer communities pages')
        token = csrf(env.app, env.client)
        data = self.payload(env, token)
        data['icon_file'] = (io.BytesIO(b''), '')
        data['banner_file'] = (io.BytesIO(b''), '')
        response = env.client.post(f'/admin/community/{env.community.id}/edit',
                                   data=data,
                                   content_type='multipart/form-data')
        assert response.status_code == 302

    def test_one_that_does_carry_an_icon(self, env):
        an_admin(env, 'administer communities pages')
        token = csrf(env.app, env.client)
        data = self.payload(env, token)
        data['icon_file'] = (a_png(), 'icon.png')
        response = env.client.post(f'/admin/community/{env.community.id}/edit',
                                   data=data,
                                   content_type='multipart/form-data')
        assert response.status_code == 302
        db.session.expire_all()
        community = db.session.get(Community, env.community.id)
        try:
            assert community.icon_id is not None
        finally:
            if community.icon and community.icon.file_path and \
                    os.path.exists(community.icon.file_path):
                os.unlink(community.icon.file_path)
            if community.icon and community.icon.thumbnail_path and \
                    os.path.exists(community.icon.thumbnail_path):
                os.unlink(community.icon.thumbnail_path)

    def test_a_community_nobody_hosts(self, env):
        an_admin(env, 'administer communities pages')
        token = csrf(env.app, env.client)
        response = env.client.post('/admin/community/999999/edit',
                                   data=self.payload(env, token))
        assert response.status_code == 404

    def test_somebody_with_another_permission_may_not(self, env):
        an_admin(env, 'edit cms pages')
        token = csrf(env.app, env.client)
        response = env.client.post(f'/admin/community/{env.community.id}/edit',
                                   data=self.payload(env, token))
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']


    @pytest.mark.parametrize('uploads', ['icon and banner', 'banner'])
    @pytest.mark.parametrize('storage', ['local', 's3'])
    def test_a_refused_banner_leaves_the_communitys_images_as_they_were(self, env, monkeypatch, request, storage,
                                                                        uploads):
        """Both new images are stored before anything old is touched, and the old files go only once the edit is
        committed: otherwise a refused banner would leave the community naming deleted files."""
        old = _an_old_icon_and_banner(env, monkeypatch, request, storage)
        an_admin(env, 'administer communities pages')
        names = iter(['storediconfile', 'refusedbanner0'] if uploads == 'icon and banner' else ['refusedbanner0'])
        monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')
        data = self.payload(env, csrf(env.app, env.client), title='Changed')
        data['banner_file'] = (io.BytesIO(b'not an image at all'), 'banner.png')
        if uploads == 'icon and banner':
            data['icon_file'] = (a_png(), 'icon.png')

        try:
            response = env.client.post(f'/admin/community/{env.community.id}/edit', data=data,
                                       content_type='multipart/form-data')

            assert response.status_code == 400
            db.session.expire_all()
            community = db.session.get(Community, env.community.id)
            assert (community.icon_id, community.image_id) == (old.icon_id, old.banner_id)
            assert old.still_stored()
            assert _stored_anywhere('storediconfile0') == _stored_anywhere('refusedbanner00') == []
        finally:
            old.remove()

    @pytest.mark.parametrize('storage', ['local', 's3'])
    def test_new_images_replace_the_old_ones_whose_files_go_after(self, env, monkeypatch, request, storage):
        old = _an_old_icon_and_banner(env, monkeypatch, request, storage)
        an_admin(env, 'administer communities pages')
        names = iter(['newiconfile000', 'newbannerfile0'])
        monkeypatch.setattr('app.community.util.gibberish', lambda length: next(names) + '0')
        data = self.payload(env, csrf(env.app, env.client))
        data['icon_file'] = (a_png(), 'icon.png')
        data['banner_file'] = (a_png(), 'banner.png')

        try:
            response = env.client.post(f'/admin/community/{env.community.id}/edit', data=data,
                                       content_type='multipart/form-data')

            assert response.status_code == 302
            db.session.expire_all()
            community = db.session.get(Community, env.community.id)
            assert community.icon.file_name.startswith('newiconfile0000')
            assert community.image.file_name.startswith('newbannerfile00')
            assert old.stored() == []
            community.icon.delete_from_disk(purge_cdn=False)
            community.image.delete_from_disk(purge_cdn=False)
        finally:
            old.remove()


def _stored_anywhere(name, directory='communities'):
    """Every file that save_icon_file or save_banner_file would have written under the name `name`, in the media
    directory or left in app/static/tmp. Looks in those exact directories, as app/static/media is too big to walk."""
    import glob

    return (glob.glob(f'app/static/media/{directory}/{name[0:2]}/{name[2:4]}/{name}*')
            + glob.glob(f'app/static/tmp/{name}*'))


def _an_old_icon_and_banner(env, monkeypatch, request, storage):
    """Gives the community an icon and a banner whose files exist, on disk or in the mock S3 bucket. The result says
    which are still stored, and removes them."""
    from types import SimpleNamespace

    import boto3

    from app.models import File

    keys = ['communities/ol/di/oldiconfile0.png', 'communities/ol/di/oldiconfile0_thumbnail.webp',
            'communities/ol/db/oldbannerfil0.png', 'communities/ol/db/oldbannerfil0_thumbnail.webp']
    if storage == 's3':
        bucket = request.getfixturevalue('s3_bucket')
        for key, value in (('S3_ACCESS_KEY', 'test-key'), ('S3_ACCESS_SECRET', 'test-secret'),
                           ('S3_ENDPOINT', 'https://s3.amazonaws.com'), ('S3_REGION', 'us-east-1'),
                           ('S3_BUCKET', bucket), ('S3_PUBLIC_URL', 'cdn.example.test')):
            monkeypatch.setitem(env.app.config, key, value)
        s3 = boto3.client('s3', region_name='us-east-1')
        for key in keys:
            s3.put_object(Bucket=bucket, Key=key, Body=b'old image')
        paths = [f'https://cdn.example.test/{key}' for key in keys]

        def stored():
            return sorted(item['Key'] for item in s3.list_objects_v2(Bucket=bucket).get('Contents', [])
                          if '/ol/' in item['Key'])
    else:
        paths = [f'app/static/media/{key}' for key in keys]
        for path in paths:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as stored_file:
                stored_file.write(b'old image')

        def stored():
            return sorted(path[len('app/static/media/'):] for path in paths if os.path.exists(path))

    icon = File(file_path=paths[0], thumbnail_path=paths[1], file_name='oldiconfile0.png')
    banner = File(file_path=paths[2], thumbnail_path=paths[3], file_name='oldbannerfil0.png')
    db.session.add_all([icon, banner])
    db.session.commit()
    env.community.icon_id, env.community.image_id = icon.id, banner.id
    db.session.commit()

    def remove():
        for path in paths:
            if not path.startswith('https://') and os.path.exists(path):
                os.unlink(path)

    return SimpleNamespace(icon_id=icon.id, banner_id=banner.id, stored=stored,
                           still_stored=lambda: stored() == sorted(keys), remove=remove)


class TestEditingAnAccountAsAnAdmin:
    """The account edit form saves the rest when its image fields are missing or empty."""

    def payload(self, env, token, **overrides):
        data = {'about': '', 'matrix_user_id': '', 'hide_nsfw': '1',
                'hide_nsfl': '1', 'role': '0', 'csrf_token': token}
        data.update(overrides)
        return data

    def test_a_submission_with_no_file_fields_at_all(self, env):
        an_admin(env, 'administer all users')
        token = csrf(env.app, env.client)
        response = env.client.post(f'/admin/user/{env.member.id}/edit',
                                   data=self.payload(env, token, hide_nsfw='2'))
        assert response.status_code == 302
        self.saved_without_images(env)

    def saved_without_images(self, env):
        """The rest of the form was saved, and no avatar or banner was made."""
        member = db.session.get(User, env.member.id)
        assert member.hide_nsfw == 2
        assert (member.avatar_id, member.cover_id) == (None, None)

    def test_one_with_the_fields_present_but_empty(self, env):
        an_admin(env, 'administer all users')
        token = csrf(env.app, env.client)
        data = self.payload(env, token, hide_nsfw='2')
        data['profile_file'] = (io.BytesIO(b''), '')
        data['banner_file'] = (io.BytesIO(b''), '')
        response = env.client.post(f'/admin/user/{env.member.id}/edit',
                                   data=data,
                                   content_type='multipart/form-data')
        assert response.status_code == 302
        self.saved_without_images(env)

    def test_an_account_nobody_holds(self, env):
        an_admin(env, 'administer all users')
        token = csrf(env.app, env.client)
        response = env.client.post('/admin/user/999999/edit',
                                   data=self.payload(env, token))
        assert response.status_code == 404


class TestImportingABanList:
    """The ban list form's import and export."""

    def test_a_submission_with_no_file_at_all(self, env):
        an_admin(env, 'change instance settings')
        token = csrf(env.app, env.client)
        response = env.client.post('/admin/federation/ban_lists',
                                   data={'import_submit': 'Import',
                                         'csrf_token': token})
        assert response.status_code == 302
        assert 'ban_lists' in response.headers['Location']

    def test_one_with_the_field_present_but_empty(self, env):
        an_admin(env, 'change instance settings')
        token = csrf(env.app, env.client)
        response = env.client.post(
            '/admin/federation/ban_lists',
            data={'import_submit': 'Import', 'csrf_token': token,
                  'import_file': (io.BytesIO(b''), '')},
            content_type='multipart/form-data')
        assert response.status_code == 302
        assert 'ban_lists' in response.headers['Location']
        assert BannedInstances.query.count() == 0

    def test_a_file_that_is_not_json(self, env):
        an_admin(env, 'change instance settings')
        token = csrf(env.app, env.client)
        response = env.client.post(
            '/admin/federation/ban_lists',
            data={'import_submit': 'Import', 'csrf_token': token,
                  'import_file': (io.BytesIO(b'not json'), 'bans.txt')},
            content_type='multipart/form-data')
        assert response.status_code == 400

    def test_a_list_that_names_instances_to_ban(self, env):
        """Asserts only that the upload is accepted: the import runs in a task. Its effects are tested in
        test_admin_federation.py."""
        import glob
        an_admin(env, 'change instance settings')
        before = set(glob.glob('app/static/media/*.json'))
        token = csrf(env.app, env.client)
        payload = json.dumps({'banned_instances': ['nasty.test']}).encode()
        try:
            response = env.client.post(
                '/admin/federation/ban_lists',
                data={'import_submit': 'Import', 'csrf_token': token,
                      'import_file': (io.BytesIO(payload), 'bans.json')},
                content_type='multipart/form-data')
            assert response.status_code in (200, 302)
        finally:
            for path in set(glob.glob('app/static/media/*.json')) - before:
                os.unlink(path)

    def test_exporting_gives_a_file_back(self, env):
        an_admin(env, 'change instance settings')
        db.session.add(BannedInstances(domain='nasty.test'))
        db.session.commit()
        token = csrf(env.app, env.client)
        response = env.client.post('/admin/federation/ban_lists',
                                   data={'export_submit': 'Export',
                                         'csrf_token': token})
        assert response.status_code == 200
        assert json.loads(response.data)['banned_instances'] == ['nasty.test']

    def test_the_screen_itself(self, env):
        an_admin(env, 'change instance settings')
        assert env.client.get('/admin/federation/ban_lists').status_code == 200

    def test_somebody_with_another_permission_may_not(self, env):
        an_admin(env, 'edit cms pages')
        response = env.client.get('/admin/federation/ban_lists')
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']


class TestTheShapeIsGoneEverywhere:
    """Reads the route files' own source, so a new `request.files['name']` fails when it is written. One guarded by
    `'name' in request.files` on a line just above is allowed."""

    FILES = ['app/admin/routes.py', 'app/admin/theme_routes.py', 'app/community/routes.py',
             'app/feed/routes.py', 'app/post/routes.py',
             'app/user/routes.py', 'app/community/forms.py']

    def test_no_route_reads_a_file_field_by_key(self, env):
        offenders = []
        for name in self.FILES:
            lines = Path(name).read_text().splitlines()
            for number, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith('#'):
                    continue
                if "request.files['" not in stripped:
                    continue
                guarded = any("in request.files" in previous
                              for previous in lines[max(0, number - 3):number])
                if not guarded:
                    offenders.append(f'{name}:{number}: {stripped}')
        assert offenders == []

    def test_the_sweep_is_looking_at_files_that_exist(self, env):
        for name in self.FILES:
            assert Path(name).is_file(), name
            assert 'request.files' in Path(name).read_text(), name
