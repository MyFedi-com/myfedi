"""app/post/routes.py: a teaser image's measured dimensions, the adult-content and restricted-country gates of the
continue-discussion page, the target of the comment-edit preview, and the 404 of a vanished post or reply on the
bookmark and notification toggles.
"""
from unittest.mock import patch

import pytest
from flask import g
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.models import File, NotificationSubscription
from app.utils import set_setting
from tests.factories import make_file, make_post_reply, seed_post_context
from tests.v193_helpers import csrf, logged_in

pytestmark = pytest.mark.usefixtures('db_session')


@pytest.fixture
def s(app, db_session):
    """A post in a public community, with nobody signed in."""
    world = seed_post_context(private=False, community_name='posts')
    g.pop('_login_user', None)
    return world


def post_as(app, user, url, data=None):
    """POST as `user`, with the CSRF token a form carries."""
    g.pop('_login_user', None)
    client = logged_in(app, user)
    return client.post(url, data={**(data or {}), 'csrf_token': csrf(app, client)})


def test_measured_dimensions_fill_a_file_that_has_none(app, s):
    file = make_file(source_url='https://example.com/pic.jpg')
    response = post_as(app, s.voter, f'/post_image/{file.id}/set_dimensions', {'width': '640', 'height': '480'})
    assert response.status_code == 200 and response.data == b''
    stored = db.session.get(File, file.id)
    assert (stored.width, stored.height) == (640, 480)


@pytest.mark.parametrize('known', ['width', 'height'])
def test_a_dimension_already_known_is_never_changed(app, s, known):
    file = make_file(source_url='https://example.com/pic.jpg')
    setattr(file, known, 100)
    db.session.commit()
    post_as(app, s.voter, f'/post_image/{file.id}/set_dimensions', {'width': '640', 'height': '480'})
    stored = db.session.get(File, file.id)
    expected = {'width': 640, 'height': 480, known: 100}
    assert (stored.width, stored.height) == (expected['width'], expected['height'])


@pytest.mark.parametrize('form', [
    {},
    {'width': '640'},
    {'height': '480'},
    {'width': 'wide', 'height': '480'},
    {'width': '0', 'height': '480'},
    {'width': '640', 'height': '-1'},
    {'width': '100001', 'height': '480'},
    {'width': '640', 'height': '100001'},
])
def test_a_missing_or_absurd_dimension_is_a_400_and_stores_nothing(app, s, form):
    file = make_file(source_url='https://example.com/pic.jpg')
    response = post_as(app, s.voter, f'/post_image/{file.id}/set_dimensions', form)
    assert response.status_code == 400
    stored = db.session.get(File, file.id)
    assert (stored.width, stored.height) == (None, None)


def test_the_largest_dimension_allowed_is_stored(app, s):
    file = make_file(source_url='https://example.com/pic.jpg')
    response = post_as(app, s.voter, f'/post_image/{file.id}/set_dimensions', {'width': '100000', 'height': '1'})
    assert response.status_code == 200
    assert db.session.get(File, file.id).width == 100000


def test_dimensions_for_an_unknown_file_are_a_404(app, s):
    assert post_as(app, s.voter, '/post_image/9999/set_dimensions', {'width': '1', 'height': '1'}).status_code == 404


def test_setting_dimensions_needs_a_login(app, s):
    file = make_file(source_url='https://example.com/pic.jpg')
    response = app.test_client().post(f'/post_image/{file.id}/set_dimensions', data={'width': '1', 'height': '1'})
    assert response.status_code == 302 and '/auth/login' in response.headers['Location']
    assert db.session.get(File, file.id).width is None


@pytest.mark.usefixtures('nsfw_shown')
def test_an_anonymous_reader_of_an_nsfl_discussion_is_sent_to_log_in(app, s, monkeypatch):
    monkeypatch.setitem(app.config, 'ANOOBIS', False)
    s.post.nsfl = True
    db.session.commit()
    reply = make_post_reply(s.post, s.voter)
    g.pop('_login_user', None)
    response = app.test_client().get(f'/post/{s.post.id}/comment/{reply.id}')
    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/auth/login?next=/post/{s.post.id}')


@pytest.mark.usefixtures('nsfw_shown')
def test_a_reader_in_a_restricted_country_may_not_open_an_nsfw_discussion(app, s):
    set_setting('nsfw_country_restriction', 'XX\nYY')
    s.post.nsfw = True
    s.voter.ip_address_country = 'YY'
    db.session.commit()
    reply = make_post_reply(s.post, s.author)
    g.pop('_login_user', None)
    assert logged_in(app, s.voter).get(f'/post/{s.post.id}/comment/{reply.id}').status_code == 403


def test_a_comment_edit_preview_targets_that_replys_edit_box(app, s):
    g.pop('_login_user', None)
    client = logged_in(app, s.voter)
    response = client.post('/post_preview?type=comment_edit&id=7',
                           data={'body': 'some *words*', 'csrf_token': csrf(app, client)})
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'hx-target="#textarea_reply_edit_preview_7"' in page
    assert 'id = "comment_preview_7"' in page
    assert '<em>words</em>' in page


def test_notifications_for_a_deleted_post_are_a_404(app, s):
    s.post.deleted = True
    db.session.commit()
    response = post_as(app, s.voter, f'/post/{s.post.id}/notification')
    assert response.status_code == 404
    assert NotificationSubscription.query.count() == 0


def test_notifications_for_a_deleted_reply_are_a_404(app, s):
    reply = make_post_reply(s.post, s.author)
    reply.deleted = True
    db.session.commit()
    response = post_as(app, s.voter, f'/post_reply/{reply.id}/notification')
    assert response.status_code == 404
    assert NotificationSubscription.query.count() == 0


@pytest.mark.parametrize('target, path', [
    ('app.shared.post.bookmark_post', '/post/{post}/bookmark'),
    ('app.shared.post.remove_bookmark_post', '/post/{post}/remove_bookmark'),
    ('app.post.routes.bookmark_reply', '/post/{post}/comment/{reply}/bookmark'),
    ('app.post.routes.remove_bookmark_reply', '/post/{post}/comment/{reply}/remove_bookmark'),
])
def test_a_bookmark_on_something_that_vanishes_before_the_write_is_a_404(app, s, target, path):
    """refuse_invisible_ids answers a missing id first. A row that goes between that check and the write raises
    NoResultFound in the shared layer, and must be a 404 too.
    """
    reply = make_post_reply(s.post, s.author)
    with patch(target, side_effect=NoResultFound) as shared:
        response = post_as(app, s.voter, path.format(post=s.post.id, reply=reply.id))
    assert shared.call_count == 1
    assert response.status_code == 404
