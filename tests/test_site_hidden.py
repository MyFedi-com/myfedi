"""A post hidden from the whole site without being deleted, which is PeerTube's video blacklist
(app/shared/site_hidden.py).

Reads leave it and its comments out, for every reader, its author and admins included: web pages, lists and search, and
the alpha, Lemmy, Mastodon and PeerTube APIs. Streaming is in tests/test_mastodon_streaming_visibility.py. The API lists
and the community page are checked against a control post that they do show, so an empty answer cannot pass. Only the
admin list of hidden posts and PeerTube's blacklist have it, for those who may show it again.
"""
import uuid
from unittest.mock import patch
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import g
from sqlalchemy import inspect, select, text

from app import db
from app.constants import POST_TYPE_VIDEO
from app.local_only import hidden_here, hidden_here_clause, hidden_here_sql, site_hidden as is_site_hidden
from app.mastodon import ids
from app.models import ModLog, Post, PostReply, Role, RolePermission, Tag, utcnow
from app.oauth_server import admin_scopes, tokens
from app.shared import site_hidden
from app.shared.media import with_media
from app.utils import get_instance_stickies, set_setting
from tests.factories import grant_role, make_admin, make_community, make_community_member, make_instance, \
    make_post, make_post_reply, make_user
from tests.schema_history import load_revision
from tests.test_per_domain_html_routes import Visitor
from tests.two_domains import FIRST

SCOPES = 'read write admin:read admin:write'
HIDDEN, SHOWN = 'Hiddentitlezq', 'Showntitlezq'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


class _Anonymous:
    """A browser with nobody signed in: the counterpart of tests.test_per_domain_html_routes.Visitor."""

    def __init__(self, app):
        self.client = app.test_client()

    def get(self, path, **kwargs):
        g.pop('_login_user', None)   # the test's app context outlives a request, and Flask-Login's user with it
        return self.client.get(path, **kwargs)


def _logged_in(app, user):
    return Visitor(app, user, FIRST)


def _browser(world, who):
    return _Anonymous(world.flask) if who == 'anonymous' else _logged_in(world.flask, getattr(world, who))


def _video(community, author, title):
    server = 'https://test.piefed.local'
    post = make_post(community, author, ap_id=f'{server}/post/sh{uuid.uuid4().hex[:8]}', title=title)
    post.type = POST_TYPE_VIDEO
    post.url = f'{server}/static/media/posts/ab/cd/abcd{uuid.uuid4().hex[:11]}.mp4'
    with_media(post, status='ready', uuid=str(uuid.uuid4()), mime='video/mp4', bytes=1, duration_s=3, width=640,
               height=360, fps=30, codec='h264')
    return post


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A hidden video and a shown one, alike but for the title, each with a comment and the same tag; their author, a
    reader, an admin and a staffer. `headers(person)` signs in to the token APIs.
    """
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    staff = _role('Staff', 'remove and restore content')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Hider', ['https://app.example/cb'], SCOPES, None)
    author = make_user(None, 'shauthor', local=True)
    reader = make_user(None, 'shreader', local=True)
    admin = make_admin(make_user(None, 'shadmin', local=True))
    staffer = make_user(None, 'shstaff', local=True)
    grant_role(staffer, staff)
    community = make_community('shplace')
    community.show_all = True
    for person in (author, reader):
        make_community_member(person, community)
    hidden, shown = _video(community, author, HIDDEN), _video(community, author, SHOWN)
    tag = Tag(name='shtag', display_as='shtag')
    hidden.tags.append(tag)
    shown.tags.append(tag)
    reply = make_post_reply(hidden, author, body='Hiddenreplyzq')
    control_reply = make_post_reply(shown, author, body='Shownreplyzq')
    db.session.commit()

    def headers(person, scope=SCOPES):
        return {'Authorization': f'Bearer {tokens.issue_token(registered, person, scope)[0]}'}

    world = SimpleNamespace(flask=app, author=author, reader=reader, admin=admin, staffer=staffer,
                            community=community, hidden=hidden, shown=shown, reply=reply, control_reply=control_reply,
                            headers=headers, client=app.test_client())
    site_hidden.hide(hidden, admin, 'not for here')
    return world


def test_the_post_and_its_comments_are_hidden_for_every_reader(world):
    for signed_in in (True, False):
        assert hidden_here(world.hidden, signed_in) and hidden_here(world.reply, signed_in)
        assert not hidden_here(world.shown, signed_in) and not hidden_here(world.control_reply, signed_in)
    assert is_site_hidden(world.hidden) and is_site_hidden(world.reply) and not is_site_hidden(world.shown)
    orphan = PostReply(post_id=None)
    assert is_site_hidden(orphan) is False


@pytest.mark.parametrize('signed_in', [True, False])
def test_the_clause_and_the_raw_sql_agree_with_the_rule(world, signed_in):
    for model, rows in ((Post, (world.hidden, world.shown)), (PostReply, (world.reply, world.control_reply))):
        found = set(db.session.scalars(select(model.id).where(hidden_here_clause(model, signed_in))))
        raw = set(db.session.execute(text(f'SELECT r.id FROM {model.__tablename__} r WHERE '
                                          f'{hidden_here_sql("r", model, signed_in)}')).scalars())
        assert found == raw == {rows[0].id}


def test_hiding_is_recorded_once_for_admins_only_and_showing_restores(world):
    entry = ModLog.query.filter_by(action='site_hide_post').one()
    assert entry.public is False and entry.post_id == world.hidden.id and entry.reason == 'not for here'
    site_hidden.hide(world.hidden, world.admin, '  a better reason  ')
    assert ModLog.query.filter_by(action='site_hide_post').count() == 1
    assert world.hidden.site_hidden_reason == 'a better reason' and world.hidden.site_hidden_by == world.admin.id
    site_hidden.show(world.hidden, world.admin)
    site_hidden.show(world.hidden, world.admin)
    assert world.hidden.site_hidden_at is None and world.hidden.site_hidden_reason is None
    assert ModLog.query.filter_by(action='site_show_post').count() == 1
    assert not hidden_here(world.hidden, True)


def test_an_instance_sticky_post_hidden_leaves_the_cached_stickies(world):
    world.shown.instance_sticky = True
    db.session.commit()
    with world.flask.test_request_context('/'):
        g.pop('_login_user', None)
        assert [post.id for post in get_instance_stickies([-1], 'new')] == [world.shown.id]
        site_hidden.hide(world.shown, world.admin, '')
        assert get_instance_stickies([-1], 'new') == []
        site_hidden.show(world.shown, world.admin)
        assert [post.id for post in get_instance_stickies([-1], 'new')] == [world.shown.id]


def test_who_may_hide(world):
    assert site_hidden.may_hide(world.admin, world.shown)
    assert site_hidden.may_hide(world.staffer, world.shown)
    assert not site_hidden.may_hide(world.reader, world.shown) and not site_hidden.may_hide(None, world.shown)
    assert not site_hidden.may_hide(world.admin, None)
    admins_post = make_post(world.community, world.admin, ap_id='https://test.piefed.local/post/shadm', title='x')
    assert not site_hidden.may_hide(world.staffer, admins_post)   # nobody but an admin acts on an admin's
    assert site_hidden.may_hide(world.admin, admins_post)
    own = make_post(world.community, world.staffer, ap_id='https://test.piefed.local/post/shown', title='x')
    assert site_hidden.may_hide(world.staffer, own)
    remote = make_user(make_instance('far.example.test'), 'shremote', local=False)
    remotes = make_post(world.community, remote, ap_id='https://far.example.test/post/1', title='x')
    assert site_hidden.may_hide(world.staffer, remotes)
    authorless = make_post(world.community, world.author, ap_id='https://test.piefed.local/post/shnone', title='x')
    authorless.user_id = None
    assert site_hidden.may_hide(world.staffer, authorless)


@pytest.mark.parametrize('post_id', [None, 'x', 0, -1, 2 ** 31, 999999])
def test_an_id_that_names_no_hidden_post_finds_none(world, post_id):
    assert site_hidden.hidden_post(world.admin, post_id) is None


def test_a_shown_post_or_one_out_of_reach_is_not_found_to_show_again(world):
    assert site_hidden.hidden_post(world.admin, world.shown.id) is None
    assert site_hidden.hidden_post(world.reader, world.hidden.id) is None
    assert site_hidden.hidden_post(world.admin, world.hidden.id) is world.hidden


@pytest.mark.parametrize('who', ['anonymous', 'reader', 'author', 'admin'])
def test_the_post_page_and_its_comments_are_not_found_to_anyone(world, who):
    client = _browser(world, who)
    with patch('app.post.routes.render_template', return_value=world.flask.response_class('rendered')):
        for path in (f'/post/{world.hidden.id}', f'/post/{world.hidden.id}/options_menu',
                     f'/post/{world.hidden.id}/comment/{world.reply.id}'):
            assert client.get(path).status_code == 404, path
        assert client.get(f'/post/{world.shown.id}').status_code == 200


@pytest.mark.parametrize('who', ['anonymous', 'reader', 'author', 'admin'])
def test_every_web_list_leaves_it_out(world, who):
    client = _browser(world, who)
    for path in ('/c/shplace', '/community/shplace/feed', '/u/shauthor', '/u/shauthor/feed', '/?type=popular',
                 '/?type=all'):
        body = client.get(path, follow_redirects=True).get_data(as_text=True)
        assert HIDDEN not in body, path
        if path in ('/c/shplace', '/community/shplace/feed'):
            assert SHOWN in body, path


@pytest.mark.parametrize('who', ['anonymous', 'admin'])
def test_search_finds_it_as_it_finds_nothing(world, who):
    client = _browser(world, who)
    found = client.get(f'/search?q={HIDDEN}&search_for=posts').get_data(as_text=True)
    nothing = client.get('/search?q=Nosuchtermzqq&search_for=posts').get_data(as_text=True)
    assert found.count(HIDDEN) == nothing.count('Nosuchtermzqq')   # the query echoed back, and nothing else


def test_the_moderation_menu_offers_hiding_to_who_may(world):
    admin = _logged_in(world.flask, world.admin)
    assert b'Hide from the whole site' in admin.get(f'/post/{world.shown.id}/options_menu').data
    reader = _logged_in(world.flask, world.reader)
    assert b'Hide from the whole site' not in reader.get(f'/post/{world.shown.id}/options_menu').data


def test_the_web_hides_a_post_and_the_admin_list_shows_it_again(world):
    client = _logged_in(world.flask, world.staffer)
    assert client.get(f'/post/{world.shown.id}/site_hide').status_code == 200
    response = client.post(f'/post/{world.shown.id}/site_hide', data={'reason': 'spam'})
    assert response.status_code == 302
    assert world.shown.site_hidden_reason == 'spam' and world.shown.site_hidden_by == world.staffer.id
    page = client.get('/admin/hidden_posts').get_data(as_text=True)
    assert SHOWN in page and HIDDEN in page and 'spam' in page and 'shadmin' in page
    assert client.post(f'/admin/hidden_posts/{world.shown.id}/show',
                       data={}).status_code == 302
    assert world.shown.site_hidden_at is None
    with patch('app.post.routes.render_template', return_value=world.flask.response_class('rendered')):
        assert client.get(f'/post/{world.shown.id}').status_code == 200
    for post_id in (world.shown.id, 2 ** 30):
        assert client.post(f'/admin/hidden_posts/{post_id}/show', data={}).status_code == 404


def test_the_admin_list_pages(world, monkeypatch):
    for number in range(51):
        post = make_post(world.community, world.author, ap_id=f'https://test.piefed.local/post/shp{number}',
                         title=f'Paged{number}')
        post.site_hidden_at = utcnow()
    db.session.commit()
    client = _logged_in(world.flask, world.admin)
    first = client.get('/admin/hidden_posts').get_data(as_text=True)
    assert 'page=2' in first
    second = client.get('/admin/hidden_posts?page=2').get_data(as_text=True)
    assert 'page=1' in second and second.count('Show again') == 2


def test_the_web_refuses_who_may_not(world):
    reader = _logged_in(world.flask, world.reader)
    assert reader.get(f'/post/{world.shown.id}/site_hide').status_code == 403
    assert reader.post(f'/post/{world.shown.id}/site_hide', data={}).status_code == 403
    assert reader.get('/admin/hidden_posts').status_code == 302
    assert reader.post(f'/admin/hidden_posts/{world.hidden.id}/show',
                       data={}).status_code == 404
    assert world.shown.site_hidden_at is None and world.hidden.site_hidden_at is not None


def _listed(response, needle=HIDDEN, control=SHOWN) -> bool:
    """Whether `needle` is in the answer, after asserting that the control is."""
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_data(as_text=True)
    assert control in body, body[:500]
    return needle in body


LISTS = [  # each path, and whether it reads a Mastodon-style token (alpha and Lemmy sign in otherwise)
    ('/api/alpha/post/list?sort=New', False), ('/api/alpha/post/list?community_name=shplace&sort=New', False),
    ('/api/v3/post/list?community_name=shplace&sort=New', False),
    ('/api/v1/timelines/tag/shtag', True),
    ('/api/v1/videos?sort=-publishedAt', True), ('/api/v1/video-channels/shplace/videos', True)]


@pytest.mark.parametrize('path, who', [(path, who) for path, token in LISTS
                                       for who in (('anonymous', 'author', 'admin') if token else ('anonymous',))])
def test_no_api_lists_it(world, who, path):
    headers = {} if who == 'anonymous' else world.headers(getattr(world, who), 'read')
    assert not _listed(world.client.get(path, headers=headers)), path


def test_no_api_lists_its_comment(world):
    comments = f'/api/alpha/comment/list?community_id={world.community.id}&sort=New'
    assert not _listed(world.client.get(comments), 'Hiddenreplyzq', 'Shownreplyzq')


@pytest.mark.parametrize('who', ['anonymous', 'author', 'admin'])
def test_no_api_opens_it_or_its_comment(world, who):
    headers = {} if who == 'anonymous' else world.headers(getattr(world, who), 'read')
    pairs = [(f'/api/v1/statuses/{ids.status_id(world.hidden)}', f'/api/v1/statuses/{ids.status_id(world.shown)}'),
             (f'/api/v1/statuses/{ids.status_id(world.reply)}',
              f'/api/v1/statuses/{ids.status_id(world.control_reply)}'),
             (f'/api/v1/videos/{world.hidden.id}', f'/api/v1/videos/{world.shown.id}')]
    if who == 'anonymous':
        pairs += [(f'/api/alpha/post?id={world.hidden.id}', f'/api/alpha/post?id={world.shown.id}'),
                  (f'/api/v3/post?id={world.hidden.id}', f'/api/v3/post?id={world.shown.id}')]
    for path, control in pairs:
        assert world.client.get(control, headers=headers).status_code == 200, control
        assert world.client.get(path, headers=headers).status_code in (400, 404), path


def test_peertube_lists_blacklisted_videos(world):
    response = world.client.get('/api/v1/videos/blacklist', headers=world.headers(world.staffer))
    assert response.status_code == 200, response.get_data(as_text=True)
    [item] = response.get_json()['data']
    assert item['video']['id'] == world.hidden.id and item['reason'] == 'not for here' and item['unfederated'] is False
    assert item['video']['name'] == HIDDEN
    other = _video(world.community, world.author, 'Searchme')
    site_hidden.hide(other, world.admin, '')
    oldest = world.client.get('/api/v1/videos/blacklist?sort=createdAt', headers=world.headers(world.staffer))
    assert [row['video']['id'] for row in oldest.get_json()['data']] == [world.hidden.id, other.id]
    found = world.client.get('/api/v1/videos/blacklist?search=earch', headers=world.headers(world.staffer))
    assert [row['video']['id'] for row in found.get_json()['data']] == [other.id]
    assert found.get_json()['data'][0]['reason'] is None
    wild = world.client.get('/api/v1/videos/blacklist?search=%25', headers=world.headers(world.staffer))
    assert wild.get_json()['data'] == []
    automatic = world.client.get('/api/v1/videos/blacklist?type=2', headers=world.headers(world.staffer))
    assert automatic.get_json() == {'total': 0, 'data': []}


def test_peertube_blacklists_updates_and_removes(world):
    path = f'/api/v1/videos/{world.shown.id}/blacklist'
    assert world.client.post(path, json={'reason': 'r1', 'unfederate': True},
                             headers=world.headers(world.staffer)).status_code == 204
    assert world.shown.site_hidden_reason == 'r1'
    assert world.client.put(path, json={'reason': 'r2'}, headers=world.headers(world.staffer)).status_code == 204
    assert world.shown.site_hidden_reason == 'r2'
    assert world.client.delete(path, headers=world.headers(world.staffer)).status_code == 204
    assert world.shown.site_hidden_at is None
    for method in ('put', 'delete'):
        assert getattr(world.client, method)(path, json={}, headers=world.headers(world.staffer)).status_code == 404


def test_peertube_refuses_who_may_not_and_what_is_not_a_video(world):
    reader = world.headers(world.reader)
    for method, path in (('get', '/api/v1/videos/blacklist'), ('post', f'/api/v1/videos/{world.shown.id}/blacklist'),
                         ('put', f'/api/v1/videos/{world.hidden.id}/blacklist'),
                         ('delete', f'/api/v1/videos/{world.hidden.id}/blacklist')):
        assert getattr(world.client, method)(path, json={}, headers=reader).status_code == 403, (method, path)
    admins = _video(world.community, world.admin, 'Adminsvideo')
    db.session.commit()
    assert world.client.post(f'/api/v1/videos/{admins.id}/blacklist', json={},
                             headers=world.headers(world.staffer)).status_code == 403
    assert world.client.post('/api/v1/videos/999999/blacklist', json={},
                             headers=world.headers(world.staffer)).status_code == 404
    article = make_post(world.community, world.author, ap_id='https://test.piefed.local/post/sharticle', title='x')
    site_hidden.hide(article, world.admin)
    assert world.client.delete(f'/api/v1/videos/{article.id}/blacklist',
                               headers=world.headers(world.staffer)).status_code == 404
    assert article.site_hidden_at is not None


def test_the_migration_adds_and_drops_the_columns(world):
    migration = load_revision('c2e8f4a6b9d1_post_site_hidden.py')
    hidden_id = world.hidden.id
    db.session.commit()
    db.session.close()
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'site_hidden_at' not in {c['name'] for c in inspect(connection).get_columns('post')}
            migration.upgrade()
            columns = {c['name'] for c in inspect(connection).get_columns('post')}
            assert {'site_hidden_at', 'site_hidden_by', 'site_hidden_reason'} <= columns
            assert 'ix_post_site_hidden_at' in {i['name'] for i in inspect(connection).get_indexes('post')}
        connection.commit()
    db.session.expire_all()
    assert db.session.get(Post, hidden_id).site_hidden_at is None   # the downgrade showed it again
