"""An unpublished post (a draft, a scheduled or a held one) is its author's and the community's moderators' only. Every
page, fragment and action about it, or about a comment under it, answers anyone else as for one that does not exist.
"""
from types import SimpleNamespace

import pytest
from flask import g, session
from flask_wtf.csrf import generate_csrf

from app import db
from app.api.alpha.views import post_view
from app.constants import POST_STATUS_DRAFT
from app.utils import set_setting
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


@pytest.fixture
def crossed(world):
    """The post, listed among the cross-posts of another one with the same link, in another community."""
    other = make_post(make_community('elsewhere'), world.reader, 'the other post')
    other.cross_posts = [world.post.id]
    db.session.commit()
    return other


@pytest.mark.parametrize('path', ['/post/{id}', '/post/{id}/lazy_replies/x', '/post/{id}/cross_posts'])
def test_a_cross_post_is_not_listed(ask, world, crossed, path):
    """The list's link holds the words of the title, and the thread the comments."""
    words = f'/post/{world.post.id}' if path.endswith('cross_posts') else 'the comment under it'
    path = path.format(id=crossed.id)
    world.post.slug = None
    db.session.commit()
    assert words in ask('GET', path, world.reader).get_data(as_text=True)
    world.post.status = POST_STATUS_DRAFT
    db.session.commit()
    assert words not in ask('GET', path, world.reader).get_data(as_text=True)


@pytest.mark.parametrize('signed_in', [True, False])
def test_the_api_names_no_unpublished_cross_post(app, world, crossed, signed_in):
    def named():
        with app.test_request_context():
            g.admin_ids = []
            viewer = world.reader.id if signed_in else None
            return ([row['post_id'] for row in post_view(post=crossed, variant=1, user_id=viewer)['cross_posts']],
                    [view['post']['id'] for view in post_view(post=crossed, variant=3, user_id=viewer)['cross_posts']])
    assert named() == ([world.post.id], [world.post.id])
    world.post.status = POST_STATUS_DRAFT
    db.session.commit()
    assert named() == ([], [])


@pytest.mark.usefixtures('nsfw_shown')
def test_more_comments_ask_what_the_post_page_asks(app, ask, world):
    """A login redirect would be no use to a fragment: it is a 404. A restricted country is a 403, as on the page."""
    path = f'/post/{world.post.id}/comment/{world.comment.id}/ajax/x'
    assert app.test_client().post(path).status_code == 200
    world.post.nsfw = True
    set_setting('nsfw_country_restriction', 'XX')
    world.reader.ip_address_country = 'XX'
    db.session.commit()
    forget_login()
    assert app.test_client().post(path).status_code == 404
    assert ask('POST', path, world.reader).status_code == 403
