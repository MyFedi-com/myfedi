"""Blocklists on a site with a local-only (onion) domain. Off the onion, a blocklist owned by an onion account answers
like one that does not exist, on every route that names it, and no list names an account hidden here.

The pages go through app/hidden_routes.py, and the alpha API through `_blocklist_here` in
app/api/alpha/utils/blocklist.py.
"""
import pytest

from app import db
from app.blocklist.util import blocklist_members_for_edit, resolve_blocklist_member
from app.models import Blocklist, BlocklistItem, BlocklistMember, Site
from tests.factories import make_instance, make_user
from tests.test_hidden_routes import NOBODY, answer, assert_same, visit
from tests.test_local_only_actors_hidden import ONION_BOB
from tests.test_onion_hidden_on_clearnet import api
from tests.test_per_domain_ap_routes import onion_proxy  # noqa: F401 (an autouse fixture)
from tests.two_domains import FIRST, ONION, primary_request, onion_request

pytestmark = pytest.mark.usefixtures('site')

AP = {'Accept': 'application/activity+json'}


def a_blocklist(owner, name: str, title: str, instance_id: int, *members) -> Blocklist:
    """A stored blocklist named on the primary domain, with its owner as a member and `members` blocked on it."""
    base = f'https://{FIRST}/b/{name}'
    blocklist = Blocklist(user_id=owner.id, title=title, machine_name=name, ap_profile_id=base, ap_public_url=base,
                          ap_followers_url=f'{base}/followers', ap_following_url=f'{base}/following',
                          ap_inbox_url=f'{base}/inbox', ap_outbox_url=f'{base}/outbox', ap_domain=FIRST,
                          public_key='a key', private_key='a key', subscriptions_count=1, num_blocked=len(members),
                          instance_id=instance_id)
    db.session.add(blocklist)
    db.session.flush()
    db.session.add(BlocklistMember(user_id=owner.id, blocklist_id=blocklist.id, is_owner=True))
    for member in members:
        db.session.add(BlocklistItem(blocklist_id=blocklist.id, user_id=member.id))
    db.session.commit()
    return blocklist


@pytest.fixture
def lists(onion_hidden_on_clearnet_onion, two_domains):
    """An onion account's blocklist, and a primary-domain one that blocks an account on each domain."""
    world = onion_hidden_on_clearnet_onion
    instance_id = two_domains.domains[0].instance_id
    world.onion_list = a_blocklist(world.onion_bob, 'onionlist', 'ONIONLIST', instance_id, world.admin)
    world.first_list = a_blocklist(world.admin, 'firstlist', 'FIRSTLIST', instance_id, world.first_bob,
                                   world.onion_bob)
    world.peer_user = make_user(make_instance('blockpeer.example', software='lemmy'), 'rem')
    return world


@pytest.mark.parametrize('method, path', [('GET', '/b/{}'), ('POST', '/blocklist/{}/subscribe'),
                                          ('POST', '/blocklist/{}/unsubscribe')])
def test_a_route_naming_an_onion_accounts_blocklist_answers_as_a_name_nobody_holds(app, lists, method, path):
    assert_same(app, lists.first_bob, method, path.format('onionlist'), path.format('nosuchlist'))
    assert BlocklistMember.query.filter_by(blocklist_id=lists.onion_list.id).count() == 1


def test_the_default_domains_own_blocklist_page_is_shown(app, lists):
    """The control: the check lets a visible list through."""
    assert visit(app, lists.first_bob, 'GET', '/b/firstlist').status_code == 200


@pytest.mark.parametrize('path', ['/blocklist/{}/copy', '/blocklist/{}/edit'])
def test_a_route_naming_an_onion_accounts_blocklist_by_id_answers_as_an_id_nobody_holds(app, lists, path):
    assert_same(app, lists.admin, 'GET', path.format(lists.onion_list.id), path.format(NOBODY))


def test_deleting_an_onion_accounts_blocklist_answers_as_an_id_nobody_holds(app, lists):
    assert_same(app, lists.admin, 'POST', f'/blocklist/{lists.onion_list.id}/delete', f'/blocklist/{NOBODY}/delete')
    assert db.session.get(Blocklist, lists.onion_list.id) is not None


def test_the_default_domains_own_blocklist_copy_page_is_shown(app, lists, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)  # the page renders form.csrf_token
    assert visit(app, lists.admin, 'GET', f'/blocklist/{lists.first_list.id}/copy').status_code == 200


@pytest.mark.parametrize('suffix', ['', '/outbox', '/following', '/followers', '/moderators'])
def test_its_activitypub_documents_answer_as_a_name_nobody_holds(app, lists, suffix):
    client = app.test_client()
    found = client.get(f'/b/onionlist{suffix}', headers=AP, base_url=f'https://{FIRST}')
    absent = client.get(f'/b/nosuchlist{suffix}', headers=AP, base_url=f'https://{FIRST}')
    assert answer(found) == answer(absent)
    assert found.status_code == 404


def test_the_following_collection_names_no_account_hidden_here(app, lists):
    response = app.test_client().get('/b/firstlist/following', headers=AP, base_url=f'https://{FIRST}')
    assert response.status_code == 200
    assert response.json['items'] == [lists.first_bob.public_url()]
    assert response.json['totalItems'] == 1


def test_the_blocklist_page_lists_no_account_hidden_here(app, lists):
    body = visit(app, lists.admin, 'GET', '/b/firstlist').get_data(as_text=True)
    assert ONION not in body
    assert f'/u/{lists.first_bob.user_name}' in body  # the visible account is listed


def test_the_blocklists_page_lists_no_blocklist_of_an_account_hidden_here(app, lists):
    body = visit(app, lists.first_bob, 'GET', '/blocklists').get_data(as_text=True)
    assert 'FIRSTLIST' in body
    assert 'ONIONLIST' not in body


def test_on_the_onion_its_owners_blocklist_is_listed(app, lists):
    """It is hidden only off its owner's domain."""
    body = visit(app, lists.onion_bob, 'GET', '/blocklists', host=ONION).get_data(as_text=True)
    assert 'ONIONLIST' in body


def test_the_blocklists_page_asks_for_a_login_on_a_private_instance(app, lists):
    db.session.get(Site, 1).private_instance = True
    db.session.commit()
    response = app.test_client().get('/blocklists', base_url=f'https://{FIRST}')
    assert response.status_code == 302
    assert '/auth/login' in response.headers['Location']


def test_the_api_answers_an_onion_accounts_blocklist_as_an_id_nobody_holds(app, lists, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    found = api(app, f'/api/alpha/blocklist?id={lists.onion_list.id}', lists.first_bob)
    absent = api(app, f'/api/alpha/blocklist?id={NOBODY}', lists.first_bob)
    assert (found.status_code, found.get_data()) == (absent.status_code, absent.get_data())
    assert found.status_code == 400
    shown = api(app, f'/api/alpha/blocklist?id={lists.first_list.id}', lists.first_bob)
    assert shown.status_code == 200, shown.get_data()
    assert [user['id'] for user in shown.json['blocked']] == [lists.first_bob.id]


def test_a_member_line_naming_an_account_hidden_here_is_left_unresolved(app, lists):
    with primary_request(app):
        assert resolve_blocklist_member(ONION_BOB) is None
        assert resolve_blocklist_member(f'@{ONION_BOB}') is None
        assert resolve_blocklist_member('bob') == lists.first_bob  # a bare name is an account here
        assert resolve_blocklist_member(f'bob@{FIRST}') == lists.first_bob
        assert resolve_blocklist_member('nosuchbob') is None
        assert resolve_blocklist_member('a@b@c') is None
    with onion_request(app):
        assert resolve_blocklist_member('bob') == lists.onion_bob


def test_a_deleted_account_is_left_unresolved(app, lists):
    lists.first_bob.deleted = True
    db.session.commit()
    with primary_request(app):
        assert resolve_blocklist_member('bob') is None


def test_the_members_box_names_each_local_account_on_its_own_domain(app, lists):
    lists.first_list.items.append(BlocklistItem(user_id=lists.peer_user.id))
    db.session.commit()
    with primary_request(app):
        lines = blocklist_members_for_edit(lists.first_list.id).split('\n')
    assert f'bob@{FIRST}' in lines
    assert lists.peer_user.ap_id in lines


def test_someone_elses_blocklist_is_not_edited_through_the_api(app, lists, monkeypatch):
    """Another account's list answers as one nobody holds."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    token = {'Authorization': f'Bearer {lists.first_bob.encode_jwt_token()}'}

    def put(blocklist_id):
        return app.test_client().put('/api/alpha/blocklist', base_url=f'https://{FIRST}', headers=token,
                                     json={'blocklist_id': blocklist_id, 'title': 'TAKEN'})

    theirs, absent = put(lists.first_list.id), put(NOBODY)
    assert (theirs.status_code, theirs.get_json()) == (absent.status_code, absent.get_json())
    assert theirs.status_code == 400 and theirs.get_json()['message'] == 'blocklist_not_found'
    db.session.refresh(lists.first_list)
    assert lists.first_list.title == 'FIRSTLIST'


def test_the_owner_edits_their_blocklist_through_the_api(app, lists, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    response = app.test_client().put('/api/alpha/blocklist', base_url=f'https://{FIRST}',
                                     headers={'Authorization': f'Bearer {lists.admin.encode_jwt_token()}'},
                                     json={'blocklist_id': lists.first_list.id, 'title': 'RENAMED'})
    assert response.status_code == 200, response.get_data(as_text=True)
    db.session.refresh(lists.first_list)
    assert lists.first_list.title == 'RENAMED'


def test_the_members_box_leaves_out_an_account_hidden_here_and_the_onion_names_it(app, lists):
    """The box would show on the primary domain that the account exists."""
    with primary_request(app):
        clearnet = blocklist_members_for_edit(lists.first_list.id).split('\n')
    with onion_request(app):
        onion = blocklist_members_for_edit(lists.first_list.id).split('\n')
    assert f'bob@{FIRST}' in clearnet and not any(ONION in line for line in clearnet)
    assert any(ONION in line for line in onion)


def test_saving_the_box_off_the_onion_keeps_the_account_it_could_not_name(app, lists):
    """Saving rewrites the list from the box, so an account the box left out must be kept, not removed."""
    from app.shared.blocklist import edit_blocklist
    from app.constants import SRC_API

    with primary_request(app):
        members = blocklist_members_for_edit(lists.first_list.id)
        edit_blocklist({'title': 'FIRSTLIST', 'members': members}, lists.first_list, SRC_API,
                       f'Bearer {lists.admin.encode_jwt_token()}')
    on_list = {item.user_id for item in db.session.query(BlocklistItem).filter_by(blocklist_id=lists.first_list.id)}
    assert on_list == {lists.first_bob.id, lists.onion_bob.id}


def test_the_edit_page_says_how_many_accounts_it_does_not_show(app, lists, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)  # the page renders form.csrf_token
    response = visit(app, lists.admin, 'GET', f'/blocklist/{lists.first_list.id}/edit')
    text = response.get_data(as_text=True)
    assert response.status_code == 200, text[:300]
    assert 'also holds 1 account not shown on this domain' in text
