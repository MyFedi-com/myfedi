"""What this branch took from v1.9.4 to v1.9.6, where no older test covers it.

The bearer token's 401, a site ban's expiry over the API, the modlog of a community ban, the notifications' pages, the
global tag cloud, the favicon, the refresh locks, and whose ban an expired instance_ban lifts."""
import importlib.util
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask_login import login_user
from sqlalchemy import text

import app as app_pkg
from app import db
from app.activitypub import util as ap_util
from app.constants import NOTIF_USER
from app.models import CommunityWikiPage, InstanceBan, ModLog, Notification, Site, Tag, User, post_tag, utcnow
from app.reads.replies import WHOLE_THREAD, thread_replies
from app.reads.viewer import Restrictions
from app.rfc3339 import utc_z
from app.shared.tasks.maintenance import process_expired_bans
from app.utils import ApiAuthError, auth_required_if_private, blockquote_text, handle_blockquotes
from tests.factories import (make_admin, make_community, make_community_member, make_instance, make_instance_ban,
                             make_notification, make_post, make_post_reply, make_user)
from tests.test_community_text import csrf

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    db.session.get(Site, 1).private_instance = False
    local = make_instance('test.piefed.local', software='piefed')
    admin = make_admin(make_user(local, 'founder', local=True))
    member = make_user(local, 'member', local=True)
    db.session.commit()
    return SimpleNamespace(local=local, admin=admin, member=member, client=app.test_client())


def bearer(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


# ---------------------------------------------------------------------------------------------------------------------
# A token that is refused is a 401, so an app knows to sign in again
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('headers', [{}, {'Authorization': 'Bearer not.a.token'}, {'Authorization': 'Token abc'}])
def test_a_request_with_no_usable_token_is_a_401(world, headers):
    answer = world.client.get('/api/alpha/user/me', headers=headers)
    assert answer.status_code == 401
    assert answer.get_json() == {'code': 401, 'message': 'incorrect_login', 'status': 'Unauthorized'}


def test_a_banned_accounts_token_is_a_401(world):
    headers = bearer(world.member)
    world.member.banned = True
    db.session.commit()
    answer = world.client.get('/api/alpha/user/me', headers=headers)
    assert (answer.status_code, answer.get_json()['message']) == (401, 'incorrect_login')


@pytest.mark.parametrize('module, status', [('app.mastodon.errors', 422), ('app.peertube.auth', 400)])
def test_the_other_protocols_still_read_it_as_a_refusal(app, db_session, module, status):
    """Not as a fault: both answer a 500 to an exception class they do not know."""
    import importlib
    with app.test_request_context('/'):
        answer = app.make_response(importlib.import_module(module).failure(ApiAuthError('incorrect_login')))
    assert answer.status_code == status
    assert 'incorrect_login' in answer.get_data(as_text=True)


def test_a_private_instances_api_view_lets_a_signed_in_browser_through(app, world, monkeypatch):
    """The web UI calls some of them with its session alone, an image upload from the comment editor among them."""
    monkeypatch.setattr('app.utils.login_required_here', lambda: True)
    view = auth_required_if_private(lambda: 'reached')
    with app.test_request_context('/api/alpha/upload/image', method='POST'):
        with pytest.raises(Exception, match='instance_is_private'):
            view()
        login_user(world.member)
        assert view() == 'reached'


# ---------------------------------------------------------------------------------------------------------------------
# POST /api/alpha/user/ban: expires_at
# ---------------------------------------------------------------------------------------------------------------------

def ban(world, **fields):
    with patch('app.shared.user.task_selector') as federated:
        answer = world.client.post('/api/alpha/user/ban', headers=bearer(world.admin), json={
            'person_id': world.member.id, 'ban_ip_address': False, 'purge_content': False, 'reason': 'spam', **fields})
    db.session.expire_all()
    return answer, federated


def test_a_ban_with_an_expiry_records_and_federates_it(world):
    until = utcnow() + timedelta(days=7)
    answer, federated = ban(world, expires_at=utc_z(until, 'microseconds'))
    assert answer.status_code == 200, answer.get_json()
    assert world.member.banned is True
    assert world.member.banned_until == until
    assert federated.call_args.kwargs['expiry'] == until
    assert ModLog.query.filter_by(action='ban_user').one().remove_data is False


@pytest.mark.parametrize('fields', [{}, {'expires_at': None}])
def test_a_ban_without_one_is_permanent(world, fields):
    world.member.banned_until = utcnow()   # left by an earlier ban
    db.session.commit()
    answer, _ = ban(world, **fields)
    assert answer.status_code == 200, answer.get_json()
    assert world.member.banned_until is None


def test_an_expiry_in_the_past_is_refused(world):
    answer, _ = ban(world, expires_at=utc_z(utcnow() - timedelta(days=1), 'microseconds'))
    assert answer.status_code == 400
    assert answer.get_json()['message'].startswith('expires_at must be a time in the future')
    assert world.member.banned is False


def test_an_unban_clears_the_expiry(world):
    ban(world, expires_at=utc_z(utcnow() + timedelta(days=7), 'microseconds'))
    with patch('app.shared.user.task_selector'):
        answer = world.client.post('/api/alpha/user/unban', json={'person_id': world.member.id}, headers=bearer(world.admin))
    assert answer.status_code == 200, answer.get_json()
    db.session.expire_all()
    assert (world.member.banned, world.member.banned_until) == (False, None)


# ---------------------------------------------------------------------------------------------------------------------
# An expired instance_ban
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('auto_ban, still_banned', [(True, False), (False, True), (None, True)])
def test_only_an_auto_bans_expiry_lifts_the_accounts_own_ban(world, auto_ban, still_banned):
    """Any other row only records that a peer banned the account there; an admin here may have banned it since."""
    peer = make_instance('peer.example')
    someone = make_user(make_instance('elsewhere.example'), 'someone')
    someone.banned = True
    row = make_instance_ban(someone, peer)
    row.banned_until = utcnow() - timedelta(minutes=1)
    row.auto_ban = auto_ban
    db.session.commit()
    process_expired_bans()
    db.session.expire_all()
    assert InstanceBan.query.count() == 0
    assert db.session.get(User, someone.id).banned is still_banned


def test_the_migration_keeps_what_lifted_older_bans(world):
    """Migration f2b7d9a4c6e8: a peer's auto-ban is marked; the expiry of a home instance's ban goes to the account."""
    home, peer = make_instance('home.example'), make_instance('peer.example')
    until = utcnow() + timedelta(days=3)

    def banned(name, by, banned_here=True, local=False):
        person = make_user(world.local if local else home, name, local=local)
        person.banned = banned_here
        row = make_instance_ban(person, by)
        row.banned_until, row.auto_ban = until, False
        return person, row
    auto, at_home = banned('auto', peer), banned('at_home', home)
    monitored, ours = banned('monitored', peer, banned_here=False), banned('ours', peer, local=True)
    db.session.commit()
    path = next(Path(__file__).parent.parent.glob('migrations/versions/f2b7d9a4c6e8_*.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(db.session.connection())):
        migration.upgrade()
        migration.downgrade()   # the joined chains undo their own columns
    db.session.expire_all()
    assert [row.auto_ban for _person, row in (auto, at_home, monitored, ours)] == [True, False, False, False]
    assert [person.banned_until for person, _row in (auto, at_home, monitored, ours)] == [None, until, None, None]


# ---------------------------------------------------------------------------------------------------------------------
# The site document
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('mode, question, told', [('RequireApplication', 'Why?', 'Why?'), ('RequireApplication', '', None),
                                                  ('Open', 'Why?', None)])
def test_the_site_document_asks_the_application_question_where_there_is_one(world, mode, question, told):
    site = db.session.get(Site, 1)
    site.registration_mode, site.application_question, site.allow_local_image_posts = mode, question, False
    db.session.commit()
    answer = world.client.get('/api/alpha/site')
    assert answer.status_code == 200, answer.get_json()
    said = answer.get_json()['site']
    assert said.get('application_question') == told
    assert said['allow_local_image_posts'] is False
    assert isinstance(said['captcha_enabled'], bool)


# ---------------------------------------------------------------------------------------------------------------------
# The list of tags: the busiest first
# ---------------------------------------------------------------------------------------------------------------------

def test_the_tag_list_starts_with_the_busiest_and_settles_ties_by_name(world):
    for name, count in (('quiet', 0), ('never', None), ('busy', 9), ('also', 0)):
        db.session.add(Tag(name=name, display_as=name, banned=False, post_count=count))
    db.session.commit()
    db.session.execute(text("UPDATE tag SET post_count = NULL WHERE name = 'never'"))
    db.session.commit()
    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        world.client.get('/tags')
    assert [tag.name for tag in render.call_args.kwargs['tags'].items] == ['busy', 'also', 'quiet', 'never']


# ---------------------------------------------------------------------------------------------------------------------
# The modlog of a community ban made over the API
# ---------------------------------------------------------------------------------------------------------------------

def test_a_community_ban_and_its_end_are_in_the_modlog(world):
    community = make_community('gardening')
    make_community_member(world.admin, community, is_moderator=True)
    body = {'community_id': community.id, 'user_id': world.member.id}
    with patch('app.api.alpha.utils.community.task_selector'):
        banned = world.client.post('/api/alpha/community/moderate/ban', headers=bearer(world.admin),
                                   json={**body, 'reason': 'spam', 'permanent': True})
        unbanned = world.client.put('/api/alpha/community/moderate/unban', headers=bearer(world.admin), json=body)
    assert (banned.status_code, unbanned.status_code) == (200, 200), (banned.get_json(), unbanned.get_json())
    entries = ModLog.query.order_by(ModLog.id).all()
    assert [(e.action, e.community_id, e.target_user_id) for e in entries] == [
        ('ban_user', community.id, world.member.id), ('unban_user', community.id, world.member.id)]


# ---------------------------------------------------------------------------------------------------------------------
# Notifications: filtered before they are paged
# ---------------------------------------------------------------------------------------------------------------------

def test_a_page_of_unread_notifications_skips_the_read_ones(world):
    """It took a page of every notification and then dropped the read ones, so a page could be empty with unread
    ones still to come."""
    post = make_post(make_community('gardening'), world.admin, 'https://test.piefed.local/post/1')
    for read in (False, True, True):   # newest last
        row = make_notification(world.member, post, notif_type=NOTIF_USER)
        row.subtype = 'new_post_from_followed_user'
        row.read, row.created_at = read, utcnow() + timedelta(seconds=Notification.query.count())
    db.session.commit()

    def page(status):
        answer = world.client.get('/api/alpha/user/notifications', headers=bearer(world.member),
                                  query_string={'status': status, 'page': 1, 'limit': 1})
        assert answer.status_code == 200, answer.get_json()
        return [item['status'] for item in answer.get_json()['items']]
    assert page('Unread') == ['Unread']
    assert page('Read') == ['Read']
    assert len(page('All')) == 1


# ---------------------------------------------------------------------------------------------------------------------
# A member's own comments are never hidden from them
# ---------------------------------------------------------------------------------------------------------------------

def test_the_hide_threshold_spares_the_viewers_own_replies(world):
    post = make_post(make_community('gardening'), world.admin, 'https://test.piefed.local/post/1')
    mine, theirs = make_post_reply(post, world.member, 'mine'), make_post_reply(post, world.admin, 'theirs')
    for reply in (mine, theirs):
        reply.score, reply.collapsible = -50, True
    world.member.reply_hide_threshold = -10
    db.session.commit()
    shown = thread_replies(post, world.member, Restrictions(world.member.id), 'new', WHOLE_THREAD, (),
                           leave_out_hidden_here=True)
    assert [reply.id for reply in shown.all()] == [mine.id]


# ---------------------------------------------------------------------------------------------------------------------
# The global tag cloud
# ---------------------------------------------------------------------------------------------------------------------

def tagged(name, community, author, number, **values):
    tag = Tag.query.filter_by(name=name).first()
    if tag is None:
        tag = Tag(name=name, display_as=name, banned=False, post_count=0)
        db.session.add(tag)
    post = make_post(community, author, f'https://test.piefed.local/post/{number}')
    for key, value in values.items():
        setattr(post, key, value)
    db.session.flush()
    db.session.execute(post_tag.insert().values(post_id=post.id, tag_id=tag.id))
    db.session.commit()


def test_the_global_cloud_draws_the_last_months_public_posts(world):
    public, invited = make_community('gardening'), make_community('secret')
    invited.private = True
    tagged('roses', public, world.member, 1)
    tagged('winter', public, world.member, 2, posted_at=utcnow() - timedelta(days=31))
    tagged('cabal', invited, world.member, 3)
    tagged('gone', public, world.member, 4, deleted=True)
    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        assert world.client.get('/tags/cloud').status_code == 200
    assert [entry['text'] for entry in render.call_args.kwargs['tags_data']] == ['roses']


def test_the_global_clouds_page_renders(world):
    tagged('roses', make_community('gardening'), world.member, 1)
    page = world.client.get('/tags/cloud')
    assert page.status_code == 200
    assert 'Tags in all communities' in page.get_data(as_text=True)


def test_the_global_clouds_list_pages_stay_global(world, monkeypatch):
    community = make_community('gardening')
    for number in range(51):
        tagged(f'tag{number}', community, world.member, number)
    with patch('app.tag.routes.render_template', return_value='rendered') as render:
        world.client.get('/tags/cloud?view=list&page=1')
        first = render.call_args.kwargs
        world.client.get('/tags/cloud?view=list&page=2')
        second = render.call_args.kwargs
    assert (first['prev_url'], first['next_url']) == (None, '/tags/cloud?view=list&page=2')
    assert (second['prev_url'], second['next_url']) == ('/tags/cloud?view=list&page=1', None)


# ---------------------------------------------------------------------------------------------------------------------
# /favicon.ico
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('logo, served', [(None, 'images/favicon.ico'), ('https://cdn.example/x.png', 'images/favicon.ico'),
                                          ('/static/images/favicon-16x16.png', 'images/favicon-16x16.png')])
@pytest.mark.parametrize('private', [False, True])
def test_the_favicon_is_the_sites_small_logo_or_the_default(app, world, logo, served, private):
    import os
    site = db.session.get(Site, 1)
    site.logo_16, site.private_instance = logo, private   # a members-only site shows its icon on its login page too
    db.session.commit()
    answer = world.client.get('/favicon.ico')
    assert answer.status_code == 200
    with open(os.path.join(app.static_folder, served), 'rb') as file:
        assert answer.get_data() == file.read()


# ---------------------------------------------------------------------------------------------------------------------
# A wiki page belongs to its community
# ---------------------------------------------------------------------------------------------------------------------

def test_a_wiki_page_is_not_reached_through_another_community(app, world):
    mine, other = make_community('gardening'), make_community('cooking')
    make_community_member(world.admin, mine, is_moderator=True)
    page = CommunityWikiPage(community_id=other.id, slug='rules', title='Rules', body='be kind', body_html='be kind', who_can_edit=1)
    db.session.add(page)
    db.session.commit()
    with world.client.session_transaction() as session:
        session['_user_id'], session['_fresh'] = str(world.admin.id), True
    form = {'data': {'csrf_token': csrf(app, world.client)}}
    for method, action, sent in (('get', 'edit', {}), ('get', 'revisions', {}), ('post', 'delete', form)):
        answer = getattr(world.client, method)(f'/community/{mine.link()}/moderate/wiki/{page.id}/{action}', **sent)
        assert answer.status_code == 404, action
    assert db.session.get(CommunityWikiPage, page.id) is not None


# ---------------------------------------------------------------------------------------------------------------------
# One refresh of an actor at a time
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('kind', ['user', 'community', 'feed'])
def test_a_second_refresh_waits_for_the_first_unless_it_brings_the_actor(app, db_session, monkeypatch, kind):
    monkeypatch.setattr(app, 'debug', False)
    key = f'refreshing_{kind}_987654'
    app_pkg.redis_client.delete(key)
    refresh = getattr(ap_util, f'refresh_{kind}_profile')
    with patch.object(getattr(ap_util, f'refresh_{kind}_profile_task'), 'apply_async') as queued:
        refresh(987654)
        refresh(987654)
        assert queued.call_count == 1
        refresh(987654, {'id': 'https://peer.example/actor'})   # an Update: what it says is newer
        assert queued.call_count == 2
    getattr(ap_util, f'refresh_{kind}_profile_task')(987654)   # there is no such actor; the lock goes all the same
    assert not app_pkg.redis_client.exists(key)


# ---------------------------------------------------------------------------------------------------------------------
# Quoting
# ---------------------------------------------------------------------------------------------------------------------

def test_blockquote_text_quotes_every_line():
    assert blockquote_text('  one  \n\ntwo ') == '> one\n> \n> two'


def test_nested_quotes_close_where_they_end():
    quoted = handle_blockquotes('> > inner\n> outer\n')
    assert quoted.index('inner') < quoted.index('</blockquote>') < quoted.index('outer')


# ---------------------------------------------------------------------------------------------------------------------
# The lightbox's captions
# ---------------------------------------------------------------------------------------------------------------------

def test_the_lightbox_writes_a_caption_as_text(app):
    """A caption is an image's alt text, which any peer may write. The library's own release writes it with innerHTML,
    so a plain upgrade of the file would let a peer's alt text run script in the page."""
    import os
    with open(os.path.join(app.static_folder, 'js/lightbox/baguetteBox.js'), encoding='utf-8') as file:
        source = file.read()
    assert 'figcaption.textContent = imageCaption;' in source
    assert 'figcaption.innerHTML' not in source
