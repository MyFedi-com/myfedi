"""Blocklists in the alpha API: app/api/alpha/utils/blocklist.py behind /blocklist, /blocklist/list,
/blocklist/follow and /blocklist/delete, mostly driven over HTTP with the API switched on. Nothing is
sent to a remote server.
"""
from types import SimpleNamespace

import pytest
from flask import current_app, g
from sqlalchemy.exc import NoResultFound

import app.api.alpha.utils.blocklist as api_blocklist
import app.shared.blocklist as shared_blocklist
from app import db
from app.api.alpha.utils.blocklist import _blocklist_here, get_blocklist
from app.api.alpha.views import blocklist_view
from app.models import Blocklist, BlocklistItem, BlocklistJoinRequest, BlocklistMember, Site, UserBlock
from tests.factories import bearer, make_admin, make_user

TOO_BIG = 2 ** 31


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """`mylist`, a list `owner` made through the API that blocks `troll`, and `theirs`, a peer's list. `me` is another
    member. Nothing is sent or fetched.
    """
    g.admin_ids = [api_baseline.user1.id]
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    monkeypatch.setattr(shared_blocklist, 'send_post_request', lambda *args, **kwargs: None)
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', lambda *args, **kwargs: None)
    b = api_baseline
    w = SimpleNamespace(client=app.test_client(), owner=b.user2, me=b.user3, b=b)
    w.troll = make_user(b.instance_remote, 'troll')
    response = call(w, 'post', '/blocklist', w.owner, json={'name': 'Spam Bots', 'title': 'Spam bots',
                                                              'description': 'Accounts that spam',
                                                              'members': f'{w.troll.ap_id}\nghost'})
    assert response.status_code == 200, response.get_json()
    w.made = response.get_json()
    w.mylist = db.session.get(Blocklist, w.made['id'])
    base = f'https://{b.instance_remote.domain}/b/theirs'
    w.theirs = Blocklist(user_id=w.troll.id, title='Theirs', machine_name='theirs',
                         ap_id=f'theirs@{b.instance_remote.domain}', ap_profile_id=base, ap_public_url=base,
                         ap_inbox_url=f'{base}/inbox', ap_domain=b.instance_remote.domain,
                         instance_id=b.instance_remote.id, subscriptions_count=9)
    db.session.add(w.theirs)
    db.session.commit()
    return w


def call(env, method, path, user=None, **kwargs):
    headers = {'Authorization': bearer(user)} if user is not None else {}
    return getattr(env.client, method)(f'/api/alpha{path}', headers=headers, **kwargs)


def test_making_a_blocklist_slugifies_its_name_and_reports_unresolved_members(env):
    assert env.made['name'] == 'spam_bots'
    assert env.made['owner'] is True and env.made['local'] is True
    assert env.made['unresolved_members'] == ['ghost']
    assert [user['id'] for user in env.made['blocked']] == [env.troll.id]
    assert UserBlock.query.filter_by(blocker_id=env.owner.id, blocked_id=env.troll.id).count() == 1


def test_a_blocklist_name_already_taken_is_refused(env):
    response = call(env, 'post', '/blocklist', env.me, json={'name': 'spam-bots', 'title': 'Again'})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'A blocklist with this url already exists.'


def test_a_banned_account_makes_no_blocklist(env, monkeypatch):
    response = call(env, 'post', '/blocklist', env.b.banned_user, json={'name': 'mine', 'title': 'Mine'})
    assert response.status_code == 401   # refused at sign-in
    # post_blocklist checks again, for an account banned after it signed in.
    monkeypatch.setattr(api_blocklist, 'authorise_api_user', lambda auth, return_type=None: env.b.banned_user)
    with pytest.raises(Exception, match='^incorrect_login$'):
        api_blocklist.post_blocklist('token', {'name': 'mine', 'title': 'Mine'})
    assert Blocklist.query.filter_by(machine_name='mine').count() == 0


def test_reading_a_blocklist_by_id_or_by_name(env):
    by_id = call(env, 'get', '/blocklist', env.me, query_string={'id': env.mylist.id})
    assert by_id.status_code == 200, by_id.get_json()
    assert by_id.get_json()['owner'] is False and by_id.get_json()['subscribed'] is False
    by_name = call(env, 'get', '/blocklist', query_string={'name': '%spam_bots@TEST.piefed.local'})
    assert by_name.status_code == 200, by_name.get_json()
    assert by_name.get_json()['id'] == env.mylist.id
    remote = call(env, 'get', '/blocklist', query_string={'name': env.theirs.ap_id})
    assert remote.get_json()['id'] == env.theirs.id and remote.get_json()['local'] is False


@pytest.mark.parametrize('query, message', [
    ({}, 'invalid_request'),
    ({'name': 'nohost'}, 'invalid_request'),
    ({'name': 'nosuch@test.piefed.local'}, 'blocklist_not_found'),
    ({'id': 999999}, 'blocklist_not_found'),
    ({'id': TOO_BIG}, 'blocklist_not_found'),
    ({'id': -1}, 'blocklist_not_found'),
])
def test_reading_a_blocklist_nobody_holds(env, query, message):
    response = call(env, 'get', '/blocklist', query_string=query)
    assert response.status_code == 400
    assert response.get_json()['message'] == message


def test_an_id_that_is_no_whole_number_names_nothing(env):
    assert _blocklist_here('seven', True) is None
    assert _blocklist_here(None, True) is None
    assert _blocklist_here(str(env.mylist.id), True) == env.mylist


def test_listing_blocklists(env):
    everyone = call(env, 'get', '/blocklist/list')
    assert everyone.status_code == 200, everyone.get_json()
    assert [b['id'] for b in everyone.get_json()['blocklists']] == [env.theirs.id, env.mylist.id]   # most subscribed
    assert all(b['blocked'] == [] for b in everyone.get_json()['blocklists'])
    assert everyone.get_json()['next_page'] is None

    paged = call(env, 'get', '/blocklist/list', query_string={'limit': 1})
    assert paged.get_json()['next_page'] == '2'

    mine = call(env, 'get', '/blocklist/list', env.owner, query_string={'mine_only': True, 'include_blocked': True})
    assert [b['id'] for b in mine.get_json()['blocklists']] == [env.mylist.id]
    assert [u['id'] for u in mine.get_json()['blocklists'][0]['blocked']] == [env.troll.id]

    db.session.add(BlocklistMember(user_id=env.me.id, blocklist_id=env.theirs.id))
    db.session.commit()
    subscribed = call(env, 'get', '/blocklist/list', env.me, query_string={'subscribed_only': True})
    assert [(b['id'], b['subscribed']) for b in subscribed.get_json()['blocklists']] == [(env.theirs.id, True)]


@pytest.mark.parametrize('flag', ['mine_only', 'subscribed_only'])
def test_listing_my_blocklists_needs_an_account(env, flag):
    response = call(env, 'get', '/blocklist/list', query_string={flag: True})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'incorrect_login'


def test_following_and_unfollowing_a_blocklist(env):
    follow = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': env.mylist.id, 'follow': True})
    assert follow.status_code == 200, follow.get_json()
    assert follow.get_json()['subscribed'] is True
    assert UserBlock.query.filter_by(blocker_id=env.me.id, blocked_id=env.troll.id).count() == 1
    again = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': env.mylist.id, 'follow': True})
    assert again.status_code == 200   # following twice changes nothing
    assert BlocklistMember.query.filter_by(user_id=env.me.id).count() == 1

    unfollow = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': env.mylist.id, 'follow': False})
    assert unfollow.status_code == 200 and unfollow.get_json()['subscribed'] is False
    assert UserBlock.query.filter_by(blocker_id=env.me.id).count() == 0
    never = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': env.mylist.id, 'follow': False})
    assert never.status_code == 200


def test_unfollowing_a_pending_remote_blocklist(env):
    db.session.add(BlocklistJoinRequest(user_id=env.me.id, blocklist_id=env.theirs.id))
    db.session.commit()
    response = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': env.theirs.id, 'follow': False})
    assert response.status_code == 200, response.get_json()
    assert BlocklistJoinRequest.query.count() == 0


def test_the_owner_cannot_unfollow_their_own_blocklist(env):
    response = call(env, 'post', '/blocklist/follow', env.owner, json={'blocklist_id': env.mylist.id, 'follow': False})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'cannot_leave_own_blocklist'


def test_following_a_blocklist_nobody_holds(env):
    response = call(env, 'post', '/blocklist/follow', env.me, json={'blocklist_id': 999999, 'follow': True})
    assert response.status_code == 400
    assert response.get_json()['message'] == 'blocklist_not_found'


def test_editing_keeps_what_is_not_sent(env):
    response = call(env, 'put', '/blocklist', env.owner, json={'blocklist_id': env.mylist.id})
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body['title'], body['description']) == ('Spam bots', 'Accounts that spam')
    assert [u['id'] for u in body['blocked']] == [env.troll.id]
    assert body['unresolved_members'] == []


def test_editing_the_members_replaces_them(env):
    response = call(env, 'put', '/blocklist', env.owner, json={'blocklist_id': env.mylist.id,
                                                                'description': 'new', 'members': ''})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['blocked'] == []
    assert response.get_json()['description'] == 'new'
    assert BlocklistItem.query.filter_by(blocklist_id=env.mylist.id).count() == 0


def test_a_remote_blocklist_is_neither_edited_nor_deleted_here(env):
    make_admin(env.me)
    for method, path, body in [('put', '/blocklist', {'blocklist_id': env.theirs.id, 'title': 'X'}),
                               ('post', '/blocklist/delete', {'blocklist_id': env.theirs.id, 'deleted': True})]:
        response = call(env, method, path, env.me, json=body)
        assert response.status_code == 400
        assert response.get_json()['message'] == 'blocklist_not_found'
    assert db.session.get(Blocklist, env.theirs.id).title == 'Theirs'


def test_deleting_a_blocklist_answers_with_what_it_was(env):
    keep = call(env, 'post', '/blocklist/delete', env.owner, json={'blocklist_id': env.mylist.id, 'deleted': False})
    assert keep.status_code == 200 and db.session.get(Blocklist, env.mylist.id) is not None
    response = call(env, 'post', '/blocklist/delete', env.owner, json={'blocklist_id': env.mylist.id, 'deleted': True})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['name'] == 'spam_bots'
    db.session.expire_all()
    assert db.session.get(Blocklist, env.made['id']) is None
    assert UserBlock.query.filter_by(blocker_id=env.owner.id).count() == 0


def test_someone_elses_blocklist_is_not_deleted_but_an_admin_may(env):
    response = call(env, 'post', '/blocklist/delete', env.me, json={'blocklist_id': env.mylist.id, 'deleted': True})
    assert response.status_code == 400 and response.get_json()['message'] == 'blocklist_not_found'
    make_admin(env.me)
    response = call(env, 'post', '/blocklist/delete', env.me, json={'blocklist_id': env.mylist.id, 'deleted': True})
    assert response.status_code == 200, response.get_json()
    db.session.expire_all()
    assert db.session.get(Blocklist, env.made['id']) is None


def test_blocklist_view_by_id(env):
    assert blocklist_view(env.mylist.id, user_id=None, subscribed=[], include_blocked=False)['name'] == 'spam_bots'
    with pytest.raises(NoResultFound):
        blocklist_view(999999, user_id=None, subscribed=[], include_blocked=False)


def test_get_blocklist_without_auth_reads_as_the_given_user(env):
    view = get_blocklist(None, {'id': env.mylist.id}, user_id=env.owner.id)
    assert view['owner'] is True and view['subscribed'] is True
