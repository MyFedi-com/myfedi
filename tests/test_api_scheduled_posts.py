"""Scheduled posts in the API. A post given `scheduled_for` is held (POST_STATUS_SCHEDULED) and answered as a scheduled
post view, and only its author may read or list it.

The first tests call the util functions. The ones named `over_http` go through the routes, so each response is also
loaded through its schema, as in production.
"""
from datetime import timedelta

import pytest

from app import db
from app.api.alpha.utils.post import (get_scheduled_post, get_scheduled_post_list, post_post, post_post_delete,
                                      put_post)
from app.constants import POST_STATUS_SCHEDULED
from app.models import Post, utcnow
from tests.conftest import forget_login
from tests.factories import make_community, make_community_member
from tests.test_api_post_actions import token


def later(hours):
    """A time that many hours from now, as the util functions take it. The routes want `on_the_wire`."""
    return (utcnow() + timedelta(hours=hours)).isoformat(timespec='seconds') + 'Z'


def schedule(env, title, hours, community=None, **data):
    """Schedule a post by `env.author` and return its id."""
    answer = post_post(token(env.author), {'title': title, 'community_id': (community or env.community).id,
                                           'scheduled_for': later(hours), **data})
    return answer['scheduled_post_view']['scheduled_post']['id']


def titles(answer):
    return [view['scheduled_post']['title'] for view in answer['scheduled_posts']]


def test_a_scheduled_post_is_held_and_answered_as_one(api_post_actions_env):
    post_id = schedule(api_post_actions_env, 'later on', 5, repeat='weekly')

    post = db.session.get(Post, post_id)
    assert post.status == POST_STATUS_SCHEDULED and post.repeat == 'weekly'
    view = get_scheduled_post(token(api_post_actions_env.author), {'id': post_id})['scheduled_post_view']['scheduled_post']
    assert view['repeat'] == 'Weekly' and view['next_scheduled_for'].startswith(post.scheduled_for.isoformat()[:16])


def test_only_its_author_may_read_it(api_post_actions_env):
    post_id = schedule(api_post_actions_env, 'later on', 5)

    with pytest.raises(Exception, match='Not authorized to view'):
        get_scheduled_post(token(api_post_actions_env.stranger), {'id': post_id})
    with pytest.raises(Exception, match='incorrect login'):
        get_scheduled_post(None, {'id': post_id})


def test_the_list_is_the_authors_soonest_first(api_post_actions_env):
    schedule(api_post_actions_env, 'in five hours', 5)
    schedule(api_post_actions_env, 'in one hour', 1)

    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {})) == ['in one hour', 'in five hours']
    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'sort': 'Old'})) == ['in five hours', 'in one hour']
    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'sort': 'Relevance'})) == ['in one hour',
                                                                                        'in five hours']
    assert titles(get_scheduled_post_list(token(api_post_actions_env.stranger), {})) == []
    with pytest.raises(Exception, match='incorrect login'):
        get_scheduled_post_list(None, {})


def test_the_list_pages(api_post_actions_env):
    for hours in (1, 2, 3):
        schedule(api_post_actions_env, f'in {hours}', hours)

    first = get_scheduled_post_list(token(api_post_actions_env.author), {'limit': 2})
    second = get_scheduled_post_list(token(api_post_actions_env.author), {'limit': 2, 'page_cursor': first['next_page']})
    third = get_scheduled_post_list(token(api_post_actions_env.author), {'limit': 2, 'page': 2})

    assert titles(first) == ['in 1', 'in 2'] and titles(second) == ['in 3'] and second['next_page'] is None
    assert titles(third) == ['in 3']


def test_the_list_narrows_to_one_community(api_post_actions_env):
    other = make_community('elsewhere')
    make_community_member(api_post_actions_env.author, other)
    schedule(api_post_actions_env, 'here', 1)
    schedule(api_post_actions_env, 'there', 2, community=other)

    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'community_id': other.id})) == ['there']
    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'community_name': 'elsewhere'})) == ['there']
    with pytest.raises(Exception, match='Community not found$'):
        get_scheduled_post_list(token(api_post_actions_env.author), {'community_id': 999999})
    with pytest.raises(Exception, match='case-sensitive'):
        get_scheduled_post_list(token(api_post_actions_env.author), {'community_name': 'nowhere'})


def test_a_community_hidden_here_is_not_found(app, local_only_invisible_world):
    """The onion's community, asked for on the primary domain, answers as one that does not exist, even to its owner."""
    world = local_only_invisible_world
    auth = token(world.alice)

    with app.test_request_context('/'):
        assert get_scheduled_post_list(auth, {'community_id': world.clearnet.id})['scheduled_posts'] == []
        with pytest.raises(Exception, match='Community not found$'):
            get_scheduled_post_list(auth, {'community_id': world.hidden.id})


def test_the_list_can_be_searched(api_post_actions_env):
    schedule(api_post_actions_env, 'about otters', 1)
    schedule(api_post_actions_env, 'about badgers', 2)

    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'q': 'otters'})) == ['about otters']


def test_a_deleted_one_is_listed_only_when_asked(api_post_actions_env):
    post_id = schedule(api_post_actions_env, 'withdrawn', 1)

    answer = post_post_delete(token(api_post_actions_env.author), {'post_id': post_id, 'deleted': True})

    assert answer['scheduled_post_view']['scheduled_post']['id'] == post_id
    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {})) == []
    assert titles(get_scheduled_post_list(token(api_post_actions_env.author), {'include_deleted': True})) == ['withdrawn']


def test_an_edit_keeps_it_scheduled_unless_told_otherwise(api_post_actions_env):
    post_id = schedule(api_post_actions_env, 'draft', 3)

    kept = put_post(token(api_post_actions_env.author), {'post_id': post_id, 'title': 'redrafted'})
    moved = put_post(token(api_post_actions_env.author), {'post_id': post_id, 'scheduled_for': later(9), 'repeat': 'daily'})

    assert kept['scheduled_post_view']['scheduled_post']['title'] == 'redrafted'
    post = db.session.get(Post, post_id)
    assert post.status == POST_STATUS_SCHEDULED and post.repeat == 'daily'
    assert moved['scheduled_post_view']['scheduled_post']['repeat'] == 'Daily'


def test_a_time_already_past_is_refused(api_post_actions_env):
    with pytest.raises(Exception, match='must be scheduled for the future'):
        schedule(api_post_actions_env, 'too late', -1)
    assert Post.query.filter_by(title='too late').count() == 0


@pytest.fixture
def http(app, api_post_actions_env, monkeypatch):
    """A client with the API on and nobody signed in."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    forget_login()
    return app.test_client()


def on_the_wire(hours):
    """A time as the schema takes it: microseconds and a Z, unlike `later`."""
    return (utcnow() + timedelta(hours=hours)).isoformat(timespec='microseconds') + 'Z'


def call(http, method, path, user, **kwargs):
    return getattr(http, method)(f'/api/alpha{path}', headers={'Authorization': token(user)}, **kwargs)


def test_creating_one_over_http(http, api_post_actions_env):
    env = api_post_actions_env
    response = call(http, 'post', '/post/scheduled', env.author,
                    json={'title': 'over the wire', 'community_id': env.community.id, 'scheduled_for': on_the_wire(4),
                          'repeat': 'Weekly'})

    assert response.status_code == 200, response.get_json()
    view = response.get_json()['scheduled_post_view']['scheduled_post']
    assert view['title'] == 'over the wire' and view['repeat'] == 'Weekly'
    assert db.session.get(Post, view['id']).status == POST_STATUS_SCHEDULED


def test_creating_one_without_a_time_is_a_schema_refusal(http, api_post_actions_env):
    env = api_post_actions_env
    response = call(http, 'post', '/post/scheduled', env.author,
                    json={'title': 'whenever', 'community_id': env.community.id})
    assert response.status_code == 400
    assert Post.query.filter_by(title='whenever').count() == 0


def test_reading_one_over_http_is_what_the_utils_answer(http, api_post_actions_env):
    env = api_post_actions_env
    post_id = schedule(env, 'readable', 2)

    response = call(http, 'get', f'/post/scheduled?id={post_id}', env.author)

    assert response.status_code == 200
    body = response.get_json()
    assert body['scheduled_post_view']['scheduled_post']['id'] == post_id
    assert body['scheduled_post_view']['scheduled_post'] == \
        get_scheduled_post(token(env.author), {'id': post_id})['scheduled_post_view']['scheduled_post']


def test_reading_someone_elses_over_http_is_refused(http, api_post_actions_env):
    env = api_post_actions_env
    post_id = schedule(env, 'private plans', 2)

    response = call(http, 'get', f'/post/scheduled?id={post_id}', env.stranger)

    assert response.status_code == 400
    assert 'private plans' not in response.get_data(as_text=True)


def test_listing_them_over_http(http, api_post_actions_env):
    env = api_post_actions_env
    schedule(env, 'second', 5)
    schedule(env, 'first', 1)

    response = call(http, 'get', '/post/scheduled/list', env.author)

    assert response.status_code == 200
    assert titles(response.get_json()) == ['first', 'second']
    assert titles(call(http, 'get', '/post/scheduled/list?sort=Old', env.author).get_json()) == ['second', 'first']
    assert titles(call(http, 'get', '/post/scheduled/list', env.stranger).get_json()) == []


def test_editing_one_over_http(http, api_post_actions_env):
    env = api_post_actions_env
    post_id = schedule(env, 'draft', 3)

    response = call(http, 'put', '/post/scheduled', env.author,
                    json={'post_id': post_id, 'title': 'redrafted', 'repeat': 'Daily'})

    assert response.status_code == 200, response.get_json()
    view = response.get_json()['scheduled_post_view']['scheduled_post']
    assert view['title'] == 'redrafted' and view['repeat'] == 'Daily'
    assert db.session.get(Post, post_id).title == 'redrafted'


def test_deleting_one_over_http(http, api_post_actions_env):
    env = api_post_actions_env
    post_id = schedule(env, 'withdrawn', 1)

    response = call(http, 'post', '/post/scheduled/delete', env.author, json={'post_id': post_id, 'deleted': True})

    assert response.status_code == 200, response.get_json()
    assert response.get_json()['scheduled_post_view']['scheduled_post']['id'] == post_id
    assert db.session.get(Post, post_id).deleted is True
    assert titles(call(http, 'get', '/post/scheduled/list', env.author).get_json()) == []


def test_deleting_someone_elses_over_http_is_refused(http, api_post_actions_env):
    env = api_post_actions_env
    post_id = schedule(env, 'not yours', 1)

    response = call(http, 'post', '/post/scheduled/delete', env.stranger, json={'post_id': post_id, 'deleted': True})

    assert response.status_code == 400
    assert db.session.get(Post, post_id).deleted is False
