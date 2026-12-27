"""Actions that work without JavaScript (app/ui_actions.py).

A modern action form posts `back=1`. With scripts off, the route's fragment becomes a redirect back to the page; htmx
(which sends `HX-Request`) and every request without the field get the fragment itself.
"""
from unittest.mock import patch

import pytest
from flask import Response, abort, redirect
from werkzeug.exceptions import Forbidden

from app import db
from app.models import Notification
from app.ui_actions import FIELD, fragment_or_back, to_comment, to_community, to_post, to_reply
from tests.factories import make_notification
from tests.test_admin_site_profile import csrf
from tests.test_post_actions import a_reply, as_user, env  # noqa: F401  (env is a fixture)

pytestmark = pytest.mark.usefixtures('site')

HERE = 'https://test.piefed.local/c/general'   # a page on this site the form was on


def view_returning(result):
    """A view under the decorator that answers `result`, called first when it is callable."""
    @fragment_or_back(lambda thing_id: f'/thing/{thing_id}')
    def view(thing_id):
        return result() if callable(result) else result
    return view


@pytest.mark.parametrize('method, data, headers, expected', [
    ('POST', {FIELD: '1'}, {}, 302),                              # scripts off, from a modern form
    ('POST', {FIELD: '1'}, {'HX-Request': 'true'}, 200),          # htmx: the fragment
    ('POST', {}, {}, 200),                                        # no field: classic and other clients
    ('POST', {FIELD: 'yes'}, {}, 200),                            # only the exact value
    ('GET', None, {}, 200),
])
def test_only_a_modern_form_without_htmx_is_sent_back(app, method, data, headers, expected):
    with app.test_request_context('/thing/7', method=method, data=data, headers={'Referer': HERE, **headers}):
        response = view_returning('<p>fragment</p>')(thing_id=7)
    assert response.status_code == expected
    if expected == 302:
        assert response.location == HERE


def test_without_a_usable_referer_it_goes_to_the_default(app):
    for referer in ({}, {'Referer': 'https://elsewhere.example/'}):
        with app.test_request_context('/thing/7', method='POST', data={FIELD: '1'}, headers=referer):
            assert view_returning('<p>fragment</p>')(thing_id=7).location == '/thing/7'


def test_a_fixed_default(app):
    @fragment_or_back('/notifications')
    def view():
        return 'fragment'
    with app.test_request_context('/x', method='POST', data={FIELD: '1'}):
        assert view().location == '/notifications'


@pytest.mark.parametrize('result', [
    lambda: redirect('/login'),                                       # the route's own redirect
    lambda: ('gone', 404),
    lambda: Response('{}', mimetype='application/json'),
])
def test_what_is_not_a_fragment_passes_through(app, result):
    with app.test_request_context('/thing/7', method='POST', data={FIELD: '1'}, headers={'Referer': HERE}):
        response = view_returning(result)(thing_id=7)
    assert response.status_code != 302 or response.location == '/login'
    assert response.location != HERE


def test_a_refusal_is_never_turned_into_a_redirect(app):
    with app.test_request_context('/thing/7', method='POST', data={FIELD: '1'}):
        with pytest.raises(Forbidden):
            view_returning(lambda: abort(403))(thing_id=7)


def test_the_defaults():
    assert to_post(post_id=3, vote_direction='upvote') == '/post/3'
    assert to_comment(comment_id=4, post_id=3) == '/comment/4'
    assert to_reply(post_reply_id=5) == '/comment/5'
    assert to_community(community_id=6) == '/community/6'


def routes(post, reply, notification, community):
    """(path, what to patch so only the answer's shape is under test, or None to run it for real)."""
    return [
        (f'/post/{post.id}/upvote/default', 'app.shared.post.vote_for_post'),
        (f'/post/{post.id}/upvote/default/x', 'app.shared.post.vote_for_post'),
        (f'/comment/{reply.id}/downvote/default', 'app.post.routes.vote_for_reply'),
        (f'/post/{post.id}/bookmark', None),
        (f'/post/{post.id}/remove_bookmark', None),
        (f'/post/{post.id}/comment/{reply.id}/bookmark', None),
        (f'/post/{post.id}/comment/{reply.id}/remove_bookmark', None),
        (f'/post/{post.id}/notification', 'app.shared.post.subscribe_post'),
        (f'/post_reply/{reply.id}/notification', 'app.post.routes.subscribe_reply'),
        (f'/notification/{notification.id}/read', None),
        (f'/notification/{notification.id}/unread', None),
        (f'/community/{community.id}/notification', 'app.shared.community.subscribe_community'),
        (f'/community/{community.id}/fave', 'app.shared.community.favorite_community'),
    ]


@pytest.fixture
def setup(app, env):  # noqa: F811
    """A signed-in client, its CSRF token and every route that carries the decorator."""
    _anon, community, post, _mod, author, outsider = env
    reply = a_reply(post, author)
    notification = make_notification(outsider, post)
    client = as_user(app, outsider)
    return client, csrf(app, client), routes(post, reply, notification, community)


def send(client, path, target, data, headers):
    """Post to the route with `target` patched to answer a fragment, or for real when it is None."""
    if target is None:
        return client.post(path, data=data, headers=headers)
    with patch(target, return_value='<p>fragment</p>'):
        return client.post(path, data=data, headers=headers)


def test_each_route_sends_a_modern_form_back(app, setup):
    client, token, paths = setup
    for path, target in paths:
        response = send(client, path, target, {'csrf_token': token, FIELD: '1'}, {'Referer': HERE})
        assert (path, response.status_code, response.location) == (path, 302, HERE)


def test_each_route_still_answers_htmx_and_classic_with_the_fragment(app, setup):
    client, token, paths = setup
    for path, target in paths:
        for data, headers in (({'csrf_token': token, FIELD: '1'}, {'HX-Request': 'true'}), ({'csrf_token': token}, {})):
            response = send(client, path, target, data, headers)
            assert (path, response.status_code) == (path, 200), data


def test_the_notification_routes_still_refuse_someone_elses(app, env):  # noqa: F811
    _anon, _community, post, _mod, author, outsider = env
    notification = make_notification(author, post)
    client = as_user(app, outsider)
    token = csrf(app, client)
    for action in ('read', 'unread'):
        response = client.post(f'/notification/{notification.id}/{action}', data={'csrf_token': token, FIELD: '1'},
                               headers={'Referer': HERE})
        assert response.status_code == 403
    assert db.session.get(Notification, notification.id).read is False


def test_a_post_without_the_csrf_token_is_refused_not_sent_back(app, setup):
    client, _token, paths = setup
    path, _target = paths[3]   # a bookmark, run for real
    assert client.post(path, data={FIELD: '1'}, headers={'Referer': HERE}).status_code == 400
