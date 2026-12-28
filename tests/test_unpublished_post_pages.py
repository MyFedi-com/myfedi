"""An unpublished post (a draft, a scheduled or a held one) is its author's and the community's moderators' only. Every
page, fragment and action about it, or about a comment under it, answers anyone else as for one that does not exist.
"""
from types import SimpleNamespace

import pytest
from flask import session
from flask_wtf.csrf import generate_csrf

from app import db
from app.constants import POST_STATUS_DRAFT
from tests.conftest import forget_login
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', '')
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the post page renders its reply form's token
    instance = make_instance('test.piefed.local')
    author, reader = (make_user(instance, name, local=True) for name in ('author', 'reader'))
    post = make_post(make_community('plain'), author, 'the title of it')
    post.body = 'the text of it'
    comment = make_post_reply(post, author, 'the comment under it')
    db.session.commit()
    return SimpleNamespace(author=author, reader=reader, post=post, comment=comment)


@pytest.fixture
def ask(app, world):
    """Ask for a path as somebody signed in, with the form token a POST needs."""
    with app.test_request_context():
        token, raw = generate_csrf(), session['csrf_token']

    def request(method, path, user):
        forget_login()
        client = app.test_client()
        with client.session_transaction() as signed_in:
            signed_in.update(_user_id=str(user.id), _fresh=True, csrf_token=raw)
        return client.open(path, method=method, headers={'HX-Request': 'true', 'X-CSRFToken': token})
    return request


@pytest.mark.parametrize('method, path', [
    ('GET', '/post/{post}'), ('GET', '/post/{post}/options_menu'), ('POST', '/post/{post}/translate'),
    ('GET', '/post/{post}/comment/{comment}'), ('POST', '/post/{post}/comment/{comment}/ajax/x'),
    ('POST', '/post_reply/{comment}/translate')])
def test_a_page_is_404_to_a_reader(ask, world, method, path):
    path = path.format(post=world.post.id, comment=world.comment.id)
    assert ask(method, path, world.reader).status_code == 200
    world.post.status = POST_STATUS_DRAFT
    db.session.commit()
    assert ask(method, path, world.reader).status_code == 404
    assert ask(method, path, world.author).status_code == 200


@pytest.mark.parametrize('path, words', [('/post/{post}/source/show', 'the text of it'),
                                         ('/post/{post}/comment/{comment}/source/show', 'the comment under it')])
def test_view_source_gives_no_text(ask, world, path, words):
    path = path.format(post=world.post.id, comment=world.comment.id)
    assert words in ask('GET', path, world.reader).get_data(as_text=True)
    world.post.status = POST_STATUS_DRAFT
    db.session.commit()
    assert words not in ask('GET', path, world.reader).get_data(as_text=True)
    assert words in ask('GET', path, world.author).get_data(as_text=True)


@pytest.mark.parametrize('removed', ['post', 'comment', 'community'])
def test_more_comments_are_not_given_of_what_was_removed(ask, world, removed):
    """The fragment refuses what the page it belongs to refuses."""
    path = f'/post/{world.post.id}/comment/{world.comment.id}/ajax/x'
    assert ask('POST', path, world.reader).status_code == 200
    if removed == 'community':
        world.post.community.banned = True
    else:
        getattr(world, removed).deleted = True
    db.session.commit()
    assert ask('POST', path, world.reader).status_code == 404
