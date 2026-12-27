"""v1.9.3's blocklists on the web: app/blocklist/routes.py, its forms and app/blocklist/util.py, and the ActivityPub
documents of the /b/ actor.
"""
from types import SimpleNamespace

import httpx
import pytest
from flask import g, session as flask_session, url_for
from flask_wtf.csrf import generate_csrf

import app.activitypub.util as activitypub_util
import app.blocklist.util as blocklist_util
import app.shared.blocklist as shared_blocklist
from app import db
from app.blocklist.forms import AddCopyBlocklistForm
from app.constants import SRC_API
from app.models import BannedInstances, Blocklist, BlocklistItem, BlocklistJoinRequest, BlocklistMember, Site, \
    User, UserBlock
from tests.factories import make_admin, make_community, make_instance, make_local_feed, make_user

pytestmark = pytest.mark.usefixtures('site')

BASE = 'https://test.piefed.local'
PEER = 'peer.example'
AP = {'Accept': 'application/activity+json'}


class Visitor:
    """A browser signed in as `user`, or signed out. Its session holds the CSRF token that each POST carries."""

    def __init__(self, app, user=None):
        self.client = app.test_client()
        with app.test_request_context():
            g.pop('csrf_token', None)
            self.token = generate_csrf()
            raw = flask_session['csrf_token']
        with self.client.session_transaction(base_url=BASE) as sess:
            sess['csrf_token'] = raw
            if user is not None:
                sess.update({'_user_id': str(user.id), '_fresh': True})

    def post(self, path, data=None, **kwargs):
        g.pop('_login_user', None)
        return self.client.post(path, data={**(data or {}), 'csrf_token': self.token}, base_url=BASE, **kwargs)

    def get(self, path, **kwargs):
        g.pop('_login_user', None)
        return self.client.get(path, base_url=BASE, **kwargs)

    def flashes(self):
        with self.client.session_transaction(base_url=BASE) as sess:
            return [message for _, message in sess.get('_flashes', [])]


@pytest.fixture
def world(app, monkeypatch):
    """`mylist`, which `owner` made and which blocks `troll`, and `theirs`, a peer's list. `bob` and `carol` are other
    members. Nothing is sent or fetched.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)  # the pages render form.csrf_token
    local = make_instance('test.piefed.local', software='piefed')
    make_user(local, 'burnseat', local=True)
    peer = make_instance(PEER, software='piefed')
    w = SimpleNamespace(local=local, peer=peer)
    w.owner = make_user(local, 'owner', local=True, with_keys=True)
    w.bob = make_user(local, 'bob', local=True, with_keys=True)
    w.carol = make_user(local, 'carol', local=True)
    w.troll = make_user(peer, 'troll')
    monkeypatch.setattr(shared_blocklist, 'authorise_api_user',
                        lambda auth, return_type=None: w.owner if return_type == 'model' else w.owner.id)
    monkeypatch.setattr(shared_blocklist, 'sync_remote_blocklist', lambda *args, **kwargs: None)
    monkeypatch.setattr(shared_blocklist, 'send_post_request', lambda *args, **kwargs: None)
    w.mylist, _ = shared_blocklist.make_blocklist({'url': 'mylist', 'title': 'My list', 'description': 'about it'},
                                                  SRC_API, 'token')
    shared_blocklist.add_to_blocklist(w.mylist, w.troll.id, federate=False)
    base = f'https://{PEER}/b/theirs'
    w.theirs = Blocklist(user_id=w.troll.id, title='Theirs', machine_name='theirs', ap_id=f'theirs@{PEER}',
                         ap_profile_id=base, ap_public_url=base, ap_inbox_url=f'{base}/inbox', ap_domain=PEER,
                         ap_following_url=f'{base}/following', instance_id=peer.id, subscriptions_count=5)
    db.session.add(w.theirs)
    db.session.commit()
    return w


def test_the_blocklists_page_shows_mine_subscribed_and_others(app, world):
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=world.theirs.id))
    db.session.commit()
    body = Visitor(app, world.bob).get('/blocklists').get_data(as_text=True)
    assert 'My list' in body and 'Theirs' in body


def test_the_blocklists_page_searches_by_title(app, world):
    response = Visitor(app).get('/blocklists?search=theirs')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Theirs' in body and 'My list' not in body


def test_a_blocklist_page_asks_an_anonymous_visitor_to_log_in(app, world):
    response = Visitor(app).get('/b/mylist')
    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']


def test_a_blocklist_page_lists_its_accounts(app, world):
    body = Visitor(app, world.bob).get('/b/mylist').get_data(as_text=True)
    assert 'My list' in body and 'troll' in body


def test_a_remote_blocklists_page_is_reached_by_its_address(app, world):
    assert Visitor(app, world.bob).get(f'/b/theirs@{PEER}').status_code == 200
    assert Visitor(app, world.bob).get('/b/nobody@nowhere.example').status_code == 404
    assert Visitor(app, world.bob).get('/b/nosuchlist').status_code == 404


def test_a_long_blocklist_pages_through_its_accounts(app, world):
    users = [User(user_name=f'zz{i:03}', email=f'zz{i}@example.com', instance_id=world.local.id, verified=True)
             for i in range(101)]
    db.session.add_all(users)
    db.session.commit()
    db.session.add_all(BlocklistItem(blocklist_id=world.mylist.id, user_id=u.id) for u in users)
    db.session.commit()
    first = Visitor(app, world.bob).get('/b/mylist').get_data(as_text=True)
    assert 'page=2' in first
    second = Visitor(app, world.bob).get('/b/mylist?page=2').get_data(as_text=True)
    assert 'zz100' in second and 'page=1' in second


def test_the_blocklist_actor_document(app, world):
    response = Visitor(app).get('/b/mylist', headers=AP)
    assert response.status_code == 200
    actor = response.json
    assert actor['type'] == 'Blocklist'
    assert actor['id'] == f'{BASE}/b/mylist'
    assert actor['attributedTo'] == world.owner.public_url()
    assert actor['following'] == f'{BASE}/b/mylist/following'
    assert actor['source'] == {'content': 'about it', 'mediaType': 'text/markdown'}
    assert response.headers['Link'] == f'<{BASE}/b/mylist>; rel="alternate"; type="text/html"'


def test_a_blocklist_with_no_description_has_no_summary(app, world):
    world.mylist.description_html = None
    db.session.commit()
    actor = Visitor(app).get('/b/mylist', headers=AP).json
    assert 'summary' not in actor and 'source' not in actor


def test_no_actor_document_is_served_for_a_remote_blocklist(app, world):
    assert Visitor(app).get(f'/b/theirs@{PEER}', headers=AP).status_code == 400


def test_a_blocklists_collections(app, world):
    visitor = Visitor(app)
    outbox = visitor.get('/b/mylist/outbox', headers=AP).json
    assert (outbox['id'], outbox['totalItems'], outbox['orderedItems']) == (f'{BASE}/b/mylist/outbox', 0, [])
    following = visitor.get('/b/mylist/following', headers=AP).json
    assert following['items'] == [world.troll.public_url()]
    moderators = visitor.get('/b/mylist/moderators', headers=AP).json
    assert moderators['orderedItems'] == [world.owner.public_url()]
    followers = visitor.get('/b/mylist/followers', headers=AP).json
    assert (followers['totalItems'], followers['items']) == (1, [])
    assert visitor.get('/b/theirs/outbox', headers=AP).status_code == 404


def test_webfinger_finds_a_blocklist_by_its_percent_name(app, world):
    response = Visitor(app).get('/.well-known/webfinger?resource=acct:%25MyList@test.piefed.local')
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json['subject'] == 'acct:mylist@test.piefed.local'   # its stored machine name, not the case asked
    links = response.json['links']
    assert any(link.get('href') == f'{BASE}/b/mylist' for link in links)
    missing = Visitor(app).get('/.well-known/webfinger?resource=acct:%25nosuchlist@test.piefed.local')
    assert missing.status_code == 404


def test_a_banned_account_is_shown_the_ban_message_on_every_form(app, world):
    world.bob.banned = True
    db.session.commit()
    for method, path in [('GET', '/blocklist/new'), ('GET', f'/blocklist/{world.mylist.id}/copy'),
                         ('GET', f'/blocklist/{world.mylist.id}/edit'), ('GET', '/blocklist/add_remote'),
                         ('POST', '/blocklist/mylist/subscribe')]:
        visitor = Visitor(app, world.bob)
        response = visitor.post(path) if method == 'POST' else visitor.get(path)
        assert response.status_code == 302, path
        with app.test_request_context():
            assert response.headers['Location'] == url_for('main.index'), path   # show_ban_message's, not a login
        assert response.headers.getlist('Set-Cookie') and any('sesion=' in c for c in response.headers.getlist('Set-Cookie'))


def test_the_new_blocklist_form_is_shown(app, world):
    response = Visitor(app, world.bob).get('/blocklist/new')
    assert response.status_code == 200
    assert 'name="url"' in response.get_data(as_text=True)


def test_making_a_blocklist_on_the_web(app, world):
    visitor = Visitor(app, world.bob)
    response = visitor.post('/blocklist/new', {'title': 'Bobs', 'url': 'bobs_list', 'members': 'carol\nghost'})
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/b/bobs_list')
    assert visitor.flashes() == ['Your new blocklist has been created.',
                                 'These accounts could not be found and were not added: ghost']
    blocklist = Blocklist.query.filter_by(machine_name='bobs_list').one()
    assert blocklist.user_id == world.bob.id
    assert UserBlock.query.filter_by(blocker_id=world.bob.id, blocked_id=world.carol.id).count() == 1


@pytest.mark.parametrize('url, message', [
    ('my-list', '- cannot be in Url. Use _ instead?'),
    ('my list!', 'Blocklist urls can only contain letters, numbers, and underscores.'),
    ('/b/mylist', 'A blocklist with this url already exists.'),
    ('carol', 'This name is in use already.'),
])
def test_a_bad_url_is_refused_by_the_form(app, world, url, message):
    response = Visitor(app, world.bob).post('/blocklist/new', {'title': 'X', 'url': url})
    assert response.status_code == 200
    assert message in response.get_data(as_text=True)
    assert Blocklist.query.count() == 2


def test_copying_a_blocklist_fills_the_form_from_it(app, world):
    response = Visitor(app, world.bob).get(f'/blocklist/{world.mylist.id}/copy')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'value="mylist"' in body and world.troll.ap_id in body
    assert Visitor(app, world.bob).get('/blocklist/999999/copy').status_code == 404


def test_copying_a_blocklist_saves_a_new_one(app, world):
    visitor = Visitor(app, world.bob)
    response = visitor.post(f'/blocklist/{world.mylist.id}/copy',
                            {'title': 'Copy', 'url': 'copied', 'members': world.troll.ap_id})
    assert response.status_code == 302
    assert visitor.flashes() == ['Your new blocklist has been created.']
    copy = Blocklist.query.filter_by(machine_name='copied').one()
    assert shared_blocklist.existing_blocklist_item_ids(copy.id) == [world.troll.id]


def test_the_edit_form_is_filled_from_the_list(app, world):
    body = Visitor(app, world.owner).get(f'/blocklist/{world.mylist.id}/edit').get_data(as_text=True)
    assert 'My list' in body and world.troll.ap_id in body


def test_editing_a_blocklist_on_the_web(app, world):
    visitor = Visitor(app, world.owner)
    response = visitor.post(f'/blocklist/{world.mylist.id}/edit', {'title': 'Edited', 'members': 'carol\nghost'})
    assert response.status_code == 302
    assert visitor.flashes() == ['Settings saved.', 'These accounts could not be found and were not added: ghost']
    db.session.refresh(world.mylist)
    assert world.mylist.title == 'Edited'
    assert shared_blocklist.existing_blocklist_item_ids(world.mylist.id) == [world.carol.id]


def test_only_the_owner_or_an_admin_reaches_a_local_lists_edit_and_delete(app, world):
    assert Visitor(app, world.bob).get(f'/blocklist/{world.mylist.id}/edit').status_code == 404
    assert Visitor(app, world.bob).post(f'/blocklist/{world.mylist.id}/delete').status_code == 404
    assert Visitor(app, world.owner).get(f'/blocklist/{world.theirs.id}/edit').status_code == 404   # remote
    assert Visitor(app, world.owner).get('/blocklist/999999/edit').status_code == 404
    make_admin(world.carol)
    assert Visitor(app, world.carol).get(f'/blocklist/{world.mylist.id}/edit').status_code == 200


def test_deleting_a_blocklist_on_the_web(app, world):
    visitor = Visitor(app, world.owner)
    response = visitor.post(f'/blocklist/{world.mylist.id}/delete')
    assert response.status_code == 302 and response.headers['Location'].endswith('/blocklists')
    assert visitor.flashes() == ['Blocklist deleted']
    assert Blocklist.query.filter_by(machine_name='mylist').count() == 0


def test_the_find_a_blocklist_form_is_shown(app, world):
    assert Visitor(app, world.bob).get('/blocklist/add_remote').status_code == 200


@pytest.mark.parametrize('address, searched', [
    (f'https://{PEER}/b/Theirs', f'%theirs@{PEER}'),
    (f'%theirs@{PEER}', f'%theirs@{PEER}'),
])
def test_finding_a_remote_blocklist_goes_to_its_page(app, world, monkeypatch, address, searched):
    asked = []
    monkeypatch.setattr('app.blocklist.routes.search_for_blocklist', lambda a: asked.append(a) or world.theirs)
    response = Visitor(app, world.bob).post('/blocklist/add_remote', {'address': address})
    assert asked == [searched]
    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/b/theirs@{PEER}')


def test_an_address_in_no_known_format_is_explained(app, world):
    visitor = Visitor(app, world.bob)
    response = visitor.post('/blocklist/add_remote', {'address': 'justaname'})
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Accepted address formats' in body and 'Blocklist not found.' in body


def test_a_blocked_instances_blocklist_is_refused_with_a_reason(app, world):
    db.session.add(BannedInstances(domain='bad.example', reason='spam'))
    db.session.commit()
    body = Visitor(app, world.bob).post('/blocklist/add_remote', {'address': '%list@bad.example'}).get_data(as_text=True)
    assert 'that instance is blocked' in body


def test_any_other_search_failure_propagates(app, world, monkeypatch):
    def boom(address):
        raise RuntimeError('unexpected')
    monkeypatch.setattr('app.blocklist.routes.search_for_blocklist', boom)
    with pytest.raises(RuntimeError, match='unexpected'):
        Visitor(app, world.bob).post('/blocklist/add_remote', {'address': '%list@x.example'})


def test_subscribing_returns_to_the_referrer(app, world):
    visitor = Visitor(app, world.bob)
    response = visitor.post('/blocklist/mylist/subscribe')
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/b/mylist')
    assert world.mylist.subscribed(world.bob.id) != 0
    assert UserBlock.query.filter_by(blocker_id=world.bob.id, blocked_id=world.troll.id).count() == 1


def test_subscribing_by_htmx_swaps_the_button_and_drops_the_flash(app, world):
    visitor = Visitor(app, world.bob)
    response = visitor.post('/blocklist/mylist/subscribe', headers={'HX-Request': 'true'})
    assert response.status_code == 200
    assert 'unsubscribe' in response.get_data(as_text=True)
    assert visitor.flashes() == []


def test_subscribing_or_unsubscribing_to_a_list_nobody_holds_is_404(app, world):
    assert Visitor(app, world.bob).post('/blocklist/nosuchlist/subscribe').status_code == 404
    assert Visitor(app, world.bob).post('/blocklist/nosuchlist/unsubscribe').status_code == 404


def test_unsubscribing(app, world):
    db.session.add(BlocklistMember(user_id=world.bob.id, blocklist_id=world.mylist.id))
    db.session.commit()
    response = Visitor(app, world.bob).post('/blocklist/mylist/unsubscribe')
    assert response.status_code == 302
    assert BlocklistMember.query.filter_by(user_id=world.bob.id).count() == 0


def test_unsubscribing_by_htmx_swaps_the_button(app, world):
    db.session.add(BlocklistJoinRequest(user_id=world.bob.id, blocklist_id=world.theirs.id))
    db.session.commit()
    response = Visitor(app, world.bob).post(f'/blocklist/theirs@{PEER}/unsubscribe', headers={'HX-Request': 'true'})
    assert response.status_code == 200
    assert 'subscribe' in response.get_data(as_text=True)
    assert BlocklistJoinRequest.query.count() == 0


def test_the_owner_unsubscribing_by_htmx_gets_nothing(app, world):
    response = Visitor(app, world.owner).post('/blocklist/mylist/unsubscribe', headers={'HX-Request': 'true'})
    assert response.status_code == 200 and response.get_data(as_text=True) == ''
    assert BlocklistMember.query.filter_by(user_id=world.owner.id, is_owner=True).count() == 1


def rules(url):
    """What the url rules make of `url`: whether it passes, the cleaned name, and the errors."""
    field = SimpleNamespace(data=url, errors=[])
    ok = blocklist_util.apply_blocklist_url_rules(field)
    return ok, field.data, [str(e) for e in field.errors]


def test_url_rules(app, world):
    with app.test_request_context(base_url=BASE):
        assert rules(' /b/New_List ') == (True, 'new_list', [])
        assert rules(None) == (False, '', ['Url is required.'])
        assert rules('a-b')[2] == ['- cannot be in Url. Use _ instead?']
        assert rules('a.b')[2] == ['Blocklist urls can only contain letters, numbers, and underscores.']
        assert rules('mylist')[2] == ['A blocklist with this url already exists.']
        assert rules('theirs')[0] is True   # a remote list's name is free here
        make_community('acommunity')
        assert rules('acommunity')[2] == ['A community with this url already exists.']
        make_local_feed('afeed')
        assert rules('afeed')[2] == ['A feed with this url already exists.']
        assert rules('carol')[2] == ['This name is in use already.']
        world.carol.deleted = True
        db.session.commit()
        assert rules('carol')[2] == ['This name was used in the past and cannot be reused.']


def test_the_form_validates_its_fields_then_the_url_rules(app, world, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', False)
    with app.test_request_context(base_url=BASE, method='POST', data={'title': 'T', 'url': 'free'}):
        assert AddCopyBlocklistForm().validate() is True
    with app.test_request_context(base_url=BASE, method='POST', data={'title': '', 'url': 'free'}):
        assert AddCopyBlocklistForm().validate() is False


class _Response:
    """What a fetch of an ActivityPub document returns."""

    def __init__(self, status, document=None):
        self.status_code, self.document = status, document

    def json(self):
        return self.document

    def close(self):
        pass


def serve(monkeypatch, *answers):
    """Each get_request call takes the next answer: a response, or an exception to raise. Returns the URLs asked for."""
    queue, asked = list(answers), []

    def fake_get(url, params=None, headers=None):
        asked.append(url)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(blocklist_util, 'get_request', fake_get)
    return asked


WEBFINGER = {'links': [{'rel': 'http://webfinger.net/rel/profile-page', 'href': 'x'},
                       {'rel': 'self', 'type': 'application/activity+json', 'href': f'https://{PEER}/b/new'}]}


def test_searching_needs_a_server(app, world):
    with app.test_request_context(base_url=BASE):
        assert blocklist_util.search_for_blocklist('%justaname') is None


def test_searching_a_banned_server_raises_with_or_without_a_reason(app, world):
    db.session.add(BannedInstances(domain='bad.example', reason='spam'))
    db.session.add(BannedInstances(domain='worse.example'))
    db.session.commit()
    with app.test_request_context(base_url=BASE):
        with pytest.raises(Exception, match=r'^bad.example is blocked. Reason: spam$'):
            blocklist_util.search_for_blocklist('%x@bad.example')
        with pytest.raises(Exception, match=r'^worse.example is blocked.$'):
            blocklist_util.search_for_blocklist('x@worse.example')


def test_searching_finds_our_own_and_known_lists_without_fetching(app, world, monkeypatch):
    asked = serve(monkeypatch)
    with app.test_request_context(base_url=BASE):
        assert blocklist_util.search_for_blocklist('%MyList@test.piefed.local') == world.mylist
        assert blocklist_util.search_for_blocklist(f'%theirs@{PEER}') == world.theirs
        assert blocklist_util.search_for_blocklist(f'%unknown@{PEER}', allow_fetch=False) is None
    assert asked == []


def test_searching_fetches_an_unknown_list_by_webfinger(app, world, monkeypatch):
    made = []
    monkeypatch.setattr(activitypub_util, 'actor_json_to_model',
                        lambda document, name, server: made.append((document['type'], name, server)) or 'MODEL')
    asked = serve(monkeypatch, httpx.ConnectError('flaky'), _Response(200, WEBFINGER),
                  _Response(200, {'type': 'Blocklist'}))
    with app.test_request_context(base_url=BASE):
        assert blocklist_util.search_for_blocklist(f'%new@{PEER}') == 'MODEL'
    assert asked == [f'https://{PEER}/.well-known/webfinger'] * 2 + [f'https://{PEER}/b/new']
    assert made == [('Blocklist', 'new', PEER)]


@pytest.mark.parametrize('answers', [
    [httpx.ConnectError('down'), httpx.ConnectError('still down')],
    [_Response(404)],
    [_Response(200, {'links': [{'rel': 'other', 'href': 'x'}]})],
    [_Response(200, WEBFINGER), _Response(410)],
    [_Response(200, WEBFINGER), _Response(200, {'type': 'Person'})],
], ids=['unreachable', 'no-webfinger', 'no-self-link', 'profile-gone', 'not-a-blocklist'])
def test_searching_answers_none_when_the_remote_list_cannot_be_had(app, world, monkeypatch, answers):
    serve(monkeypatch, *answers)
    with app.test_request_context(base_url=BASE):
        assert blocklist_util.search_for_blocklist(f'%new@{PEER}') is None


def test_resolving_member_lines(app, world, monkeypatch):
    found = {f'https://{PEER}/users/troll': world.troll, 'troll@peer.example': world.troll,
             f'https://{PEER}/c/group': SimpleNamespace(id=-1)}
    monkeypatch.setattr(activitypub_util, 'find_actor_or_create', lambda line: found.get(line))
    with app.test_request_context(base_url=BASE):
        assert blocklist_util.resolve_blocklist_member('   ') is None
        assert blocklist_util.resolve_blocklist_member('@') is None
        assert blocklist_util.resolve_blocklist_member(f'https://{PEER}/users/troll') == world.troll
        assert blocklist_util.resolve_blocklist_member(f'https://{PEER}/c/group') is None   # not an account
        assert blocklist_util.resolve_blocklist_member('@troll@peer.example') == world.troll
        assert blocklist_util.resolve_blocklist_member('@x@unknown.example') is None
        ids, unresolved = blocklist_util.form_members_to_ids('carol\n\n  \nghost\ntroll@peer.example\n')
    assert ids == {world.carol.id, world.troll.id}
    assert unresolved == ['ghost']


def test_the_site_must_be_public_for_an_anonymous_visitor(app, world):
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    assert Visitor(app).get('/blocklists').status_code == 302


def test_an_invalid_copy_or_edit_shows_the_form_again(app, world):
    response = Visitor(app, world.bob).post(f'/blocklist/{world.mylist.id}/copy', {'title': '', 'url': 'x'})
    assert response.status_code == 200
    assert 'This field is required.' in response.get_data(as_text=True)
    response = Visitor(app, world.owner).post(f'/blocklist/{world.mylist.id}/edit', {'title': ''})
    assert response.status_code == 200
    db.session.refresh(world.mylist)
    assert world.mylist.title == 'My list'
    assert Blocklist.query.count() == 2
