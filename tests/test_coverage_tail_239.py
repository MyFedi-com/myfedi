"""Three admin pages: replacing a community's icon and banner, the day window of the deleted-content list, and the
registrations queue with its list of disposable email domains.

An old picture is deleted from disk only once the new one is committed. Deleting the wrong file, or too early, would
lose somebody's picture.
"""
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.models import (Community, File, Language, Site, User, UserRegistration, utcnow)
from tests.factories import COMMUNITY_ADMINISTRATION, grant_permissions, grant_permission, make_community, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = [api_baseline.user1.id]
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.enable_nsfw = True
    site.enable_nsfl = True
    g.site = site
    for code, name in (('en', 'English'), ('und', 'Undetermined')):
        if Language.query.filter(Language.code == code).first() is None:
            db.session.add(Language(code=code, name=name))
    db.session.commit()
    admin = api_baseline.user1
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
    grant_permission(admin, 'approve registrations')
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, client=client, site=site, admin=admin,
                           baseline=api_baseline)


def csrf(app, client):
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def _payload(env, community, **overrides):
    data = {'csrf_token': csrf(env.app, env.client),
            'url': community.name, 'title': community.title or 'A Title',
            'description': '', 'rules': '', 'content_retention': -1,
            'topic': -1, 'default_layout': '', 'posting_warning': '',
            'downvote_accept_mode': 0}
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def _png():
    import io

    return io.BytesIO(
        b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06'
        b'\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00'
        b'\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')


class TestReplacingACommunitysImages:

    @pytest.fixture
    def seeded(self, env):
        community = make_community('picturetown')
        old_icon = File(file_path='app/static/media/communities/old_icon.png',
                        source_url='https://test.piefed.local/old_icon.png')
        old_banner = File(file_path='app/static/media/communities/old_banner.png',
                          source_url='https://test.piefed.local/old_banner.png')
        db.session.add_all([old_icon, old_banner])
        db.session.commit()
        community.icon_id = old_icon.id
        community.image_id = old_banner.id
        db.session.commit()
        env.community = community
        env.old_icon = old_icon
        env.old_banner = old_banner
        return env

    def _edit(self, env, files=None, **overrides):
        data = _payload(env, env.community, **overrides)
        if files:
            data.update(files)
        return env.client.post(f'/admin/community/{env.community.id}/edit',
                               data=data, content_type='multipart/form-data')

    def test_a_new_icon_replaces_the_old_one_and_deletes_it_from_disk(self, seeded):
        """The old File row stays; only its file on disk is deleted."""
        deleted = []
        new_file = File(file_path='app/static/media/communities/new_icon.png',
                        source_url='https://test.piefed.local/new_icon.png')

        with patch('app.admin.routes.save_icon_file', return_value=new_file), \
                patch.object(File, 'delete_from_disk',
                             autospec=True,
                             side_effect=lambda self: deleted.append(self.file_path)):
            response = self._edit(
                seeded, files={'icon_file': (_png(), 'new_icon.png')})

        assert response.status_code == 302
        db.session.expire_all()
        community = db.session.get(Community, seeded.community.id)
        assert community.icon.file_path == 'app/static/media/communities/new_icon.png'
        assert deleted == ['app/static/media/communities/old_icon.png']

    def test_a_new_banner_does_the_same_for_the_banner(self, seeded):
        """The banner has code of its own, so the icon must be untouched."""
        deleted = []
        new_file = File(file_path='app/static/media/communities/new_banner.png',
                        source_url='https://test.piefed.local/new_banner.png')

        with patch('app.admin.routes.save_banner_file', return_value=new_file), \
                patch.object(File, 'delete_from_disk',
                             autospec=True,
                             side_effect=lambda self: deleted.append(self.file_path)):
            self._edit(seeded, files={'banner_file': (_png(), 'new_banner.png')})

        db.session.expire_all()
        community = db.session.get(Community, seeded.community.id)
        assert community.image.file_path == 'app/static/media/communities/new_banner.png'
        assert community.icon.file_path == 'app/static/media/communities/old_icon.png'
        assert deleted == ['app/static/media/communities/old_banner.png']

    def test_an_empty_file_field_changes_nothing(self, seeded):
        """A browser submits the field with an empty filename when nothing is picked."""
        deleted = []

        with patch('app.admin.routes.save_icon_file') as save, \
                patch.object(File, 'delete_from_disk',
                             autospec=True,
                             side_effect=lambda self: deleted.append(self.file_path)):
            self._edit(seeded, files={'icon_file': (_png(), '')})

        assert save.call_count == 0
        assert deleted == []
        db.session.expire_all()
        assert db.session.get(Community, seeded.community.id).icon.file_path == \
            'app/static/media/communities/old_icon.png'

    def test_a_save_that_returns_nothing_leaves_the_old_icon_alone(self, seeded):
        """Nothing replaced the old icon, so its file must stay."""
        deleted = []

        with patch('app.admin.routes.save_icon_file', return_value=None), \
                patch.object(File, 'delete_from_disk',
                             autospec=True,
                             side_effect=lambda self: deleted.append(self.file_path)):
            self._edit(seeded, files={'icon_file': (_png(), 'new_icon.png')})

        assert deleted == []
        db.session.expire_all()
        assert db.session.get(Community, seeded.community.id).icon_id == \
            seeded.old_icon.id

    def test_a_community_with_no_icon_yet_just_gets_one(self, env):
        community = make_community('newlywed')
        db.session.commit()
        env.community = community
        deleted = []
        new_file = File(file_path='app/static/media/communities/first_icon.png',
                        source_url='https://test.piefed.local/first_icon.png')

        with patch('app.admin.routes.save_icon_file', return_value=new_file), \
                patch.object(File, 'delete_from_disk',
                             autospec=True,
                             side_effect=lambda self: deleted.append(self.file_path)):
            self._edit(env, files={'icon_file': (_png(), 'first_icon.png')})

        assert deleted == []
        db.session.expire_all()
        assert db.session.get(Community, community.id).icon.file_path == \
            'app/static/media/communities/first_icon.png'


class TestTheDeletedContentWindow:
    """`/admin/content?show=deleted&days=` filters on when the content was posted."""

    @pytest.fixture
    def seeded(self, env):
        from datetime import timedelta

        from tests.factories import make_post

        community = make_community('deletedland')
        author = make_user(env.baseline.instance_local, 'deletedauthor', local=True)
        db.session.commit()
        recent = make_post(community, author,
                           ap_id='https://test.piefed.local/d/recent',
                           title='a recently deleted post')
        old = make_post(community, author, ap_id='https://test.piefed.local/d/old',
                        title='a long deleted post')
        for post in (recent, old):
            post.deleted = True
        recent.posted_at = utcnow() - timedelta(days=1)
        old.posted_at = utcnow() - timedelta(days=90)
        db.session.commit()
        return env

    def test_a_window_hides_content_older_than_it(self, seeded):
        response = seeded.client.get('/admin/content?show=deleted&days=7')

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'a recently deleted post' in body
        assert 'a long deleted post' not in body

    def test_no_window_shows_everything(self, seeded):
        """The page offers "all time" as `days=0`."""
        response = seeded.client.get('/admin/content?show=deleted&days=0')

        body = response.get_data(as_text=True)
        assert 'a recently deleted post' in body
        assert 'a long deleted post' in body

    def test_the_default_window_is_three_days(self, seeded):
        response = seeded.client.get('/admin/content?show=deleted')

        body = response.get_data(as_text=True)
        assert 'a recently deleted post' in body
        assert 'a long deleted post' not in body


class TestTheRegistrationsQueue:
    """The queue flags an applicant whose email domain is on a list of disposable addresses. The list is a file this
    repository does not ship, at a fixed relative path, and it is read only when `FLAG_THROWAWAY_EMAILS` is on.
    """

    LISTING = 'app/static/tmp/disposable_domains.txt'

    @pytest.fixture
    def applicant(self, env):
        user = make_user(env.baseline.instance_local, 'hopeful', local=True)
        user.email = 'someone@throwaway.example'
        db.session.commit()
        registration = UserRegistration(user_id=user.id, answer='because', status=0)
        db.session.add(registration)
        db.session.commit()
        env.applicant = user
        return env

    def test_the_queue_lists_an_application_awaiting_review(self, applicant):
        response = applicant.client.get('/admin/approve_registrations')

        assert response.status_code == 200
        assert 'hopeful' in response.get_data(as_text=True)

    def test_an_approved_application_is_listed_separately(self, applicant, monkeypatch):
        """The two lists are taken as the template receives them, because an application in both would look the same on
        the page.
        """
        other = make_user(applicant.baseline.instance_local, 'accepted', local=True)
        db.session.commit()
        db.session.add(UserRegistration(user_id=other.id, answer='sure', status=1,
                                        approved_at=utcnow()))
        db.session.commit()
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return ''

        monkeypatch.setattr('app.admin.routes.render_template', fake_render)

        applicant.client.get('/admin/approve_registrations')

        assert [r.user_id for r in captured['registrations']] == \
            [applicant.applicant.id]
        assert other.id in [r.user_id for r in captured['recently_approved']]

    def test_the_domain_list_is_read_when_the_flag_and_the_file_are_both_there(
            self, applicant, monkeypatch):
        """The route's path is fixed, so the test writes the file there and removes it afterwards."""
        monkeypatch.setitem(applicant.app.config, 'FLAG_THROWAWAY_EMAILS', True)
        os.makedirs('app/static/tmp', exist_ok=True)
        existed = os.path.isfile(self.LISTING)
        if not existed:
            with open(self.LISTING, 'w', encoding='utf-8') as handle:
                handle.write('throwaway.example\nanother.example\n')
        try:
            captured = {}
            real = __import__('flask').render_template

            def fake_render(template, **kwargs):
                captured.update(kwargs)
                return ''

            monkeypatch.setattr('app.admin.routes.render_template', fake_render)

            applicant.client.get('/admin/approve_registrations')

            assert 'throwaway.example' in captured['disposable_domains']
            # the newline is stripped, so a domain compares equal to that of an email address
            assert all('\n' not in domain
                       for domain in captured['disposable_domains'])
            assert real is not None
        finally:
            if not existed:
                os.remove(self.LISTING)

    def test_the_list_is_empty_when_the_flag_is_off(self, applicant, monkeypatch):
        """The file exists here too, so it is the flag that keeps the list empty."""
        monkeypatch.setitem(applicant.app.config, 'FLAG_THROWAWAY_EMAILS', False)
        os.makedirs('app/static/tmp', exist_ok=True)
        existed = os.path.isfile(self.LISTING)
        if not existed:
            with open(self.LISTING, 'w', encoding='utf-8') as handle:
                handle.write('throwaway.example\n')
        try:
            captured = {}

            def fake_render(template, **kwargs):
                captured.update(kwargs)
                return ''

            monkeypatch.setattr('app.admin.routes.render_template', fake_render)

            applicant.client.get('/admin/approve_registrations')

            assert captured['disposable_domains'] == []
        finally:
            if not existed:
                os.remove(self.LISTING)

    def test_an_account_without_the_permission_cannot_see_the_queue(self, applicant):
        ordinary = make_user(applicant.baseline.instance_local, 'nosy', local=True)
        ordinary.verified = True
        db.session.commit()
        client = applicant.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(ordinary.id)
            session['_fresh'] = True

        response = client.get('/admin/approve_registrations')

        assert response.status_code == 302
