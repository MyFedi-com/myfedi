"""Making, editing, listing and running communities in Lemmy's API. The requests go through the alpha API's handlers
where it has the path and the web pages' shared code where it does not, each with its permission check, and answer in
Lemmy 0.19.11's model.
"""
from datetime import timedelta

import pytest

from app.models import utcnow
from app import cache, db, limiter
from app.models import Community, CommunityDeletion, CommunityMember
from tests import lemmy_app_contract as contract
from tests.factories import grant_permission, make_community, make_user


def _bearer(user) -> dict:
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A community, its owner, whose headers are the default, and an ordinary member (`theirs`)."""
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    cache.clear()
    owner, member = make_user(None, 'lemmyowner', local=True, with_keys=True), make_user(None, 'lemmymember', local=True)
    owner.verified = True
    owner.created = utcnow() - timedelta(days=2)  # creating a community needs an account a day old
    community = make_community('lemmyowned')
    db.session.add(CommunityMember(user_id=owner.id, community_id=community.id, is_moderator=True, is_owner=True))
    db.session.add(CommunityMember(user_id=member.id, community_id=community.id))
    db.session.commit()
    return {'owner': owner, 'member': member, 'community': community, 'client': app.test_client(),
            'headers': _bearer(owner), 'theirs': _bearer(member)}


def _call(world, method, path, json, model, headers=None):
    """Make a request that must work, check the answer against Lemmy's `model`, and return its JSON."""
    response = getattr(world['client'], method)(path, json=json, headers=headers or world['headers'])
    assert response.status_code == 200, response.get_data(as_text=True)
    if model:
        assert (found := contract.problems(response.get_json(), model)) == [], found
    return response.get_json()


def test_a_community_is_made_and_edited_under_lemmys_names(world):
    made = _call(world, 'post', '/api/v3/community', {'name': 'lemmymade', 'title': 'Made in Jerboa',
                                                      'description': 'About it.', 'nsfw': None,
                                                      'posting_restricted_to_mods': True,
                                                      'visibility': 'LocalOnly'}, 'CommunityResponse')
    community = made['community_view']['community']
    stored = db.session.get(Community, community['id'])
    assert (community['name'], community['title'], community['posting_restricted_to_mods']) == \
        ('lemmymade', 'Made in Jerboa', True)
    assert stored.local_only is True and stored.is_owner(world['owner'])
    edited = _call(world, 'put', '/api/v3/community', {'community_id': stored.id, 'title': 'Renamed',
                                                       'visibility': 'Public'}, 'CommunityResponse')
    assert edited['community_view']['community']['title'] == 'Renamed' and stored.local_only is False


def test_a_member_does_not_edit_someone_elses_community(world):
    response = world['client'].put('/api/v3/community', json={'community_id': world['community'].id,
                                                              'title': 'Mine now'}, headers=world['theirs'])
    assert response.status_code == 400 and world['community'].title == 'lemmyowned'
    assert world['client'].post('/api/v3/community', json={'title': 'No name'},
                                headers=world['headers']).status_code == 400


def test_an_owner_deletes_and_restores_their_community(world):
    deleted = _call(world, 'post', '/api/v3/community/delete', {'community_id': world['community'].id,
                                                                'deleted': True}, 'CommunityResponse')
    assert world['community'].banned is True and deleted['community_view']['community']['id'] == world['community'].id
    _call(world, 'post', '/api/v3/community/delete', {'community_id': world['community'].id, 'deleted': False},
          'CommunityResponse')
    assert world['community'].banned is False
    refused = world['client'].post('/api/v3/community/delete', json={'community_id': world['community'].id,
                                                                     'deleted': True}, headers=world['theirs'])
    assert refused.status_code == 400 and world['community'].banned is False


@pytest.mark.parametrize('sort', [None, 'TopWeek', 'TopAll', 'MostComments', 'Scaled', 'New'])
def test_communities_are_listed_with_lemmys_sorts(world, sort):
    query = {'type_': 'All', 'limit': 50, **({'sort': sort} if sort else {})}
    response = world['client'].get('/api/v3/community/list', query_string=query, headers=world['headers'])
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert contract.problems(body, 'ListCommunitiesResponse') == []
    assert world['community'].id in [view['community']['id'] for view in body['communities']]


def test_an_owner_adds_and_removes_a_moderator(world):
    added = _call(world, 'post', '/api/v3/community/mod', {'community_id': world['community'].id,
                                                           'person_id': world['member'].id, 'added': True},
                  'AddModToCommunityResponse')
    assert world['member'].id in [row['moderator']['id'] for row in added['moderators']]
    removed = _call(world, 'post', '/api/v3/community/mod', {'community_id': world['community'].id,
                                                             'person_id': world['member'].id, 'added': False},
                    'AddModToCommunityResponse')
    assert world['member'].id not in [row['moderator']['id'] for row in removed['moderators']]


def test_an_owner_makes_a_moderator_an_owner(world):
    membership = CommunityMember.query.filter_by(user_id=world['member'].id).one()
    refused = world['client'].post('/api/v3/community/transfer', json={'community_id': world['community'].id,
                                                                       'person_id': world['member'].id},
                                   headers=world['headers'])
    assert refused.status_code == 400 and refused.get_json() == {'error': 'not_a_mod_or_admin'}
    membership.is_moderator = True
    db.session.commit()
    body = _call(world, 'post', '/api/v3/community/transfer', {'community_id': world['community'].id,
                                                               'person_id': world['member'].id},
                 'GetCommunityResponse')
    assert body['community_view']['community']['id'] == world['community'].id
    assert world['community'].is_owner(world['member']) and world['community'].is_owner(world['owner'])
    assert world['client'].post('/api/v3/community/transfer', json={'community_id': world['community'].id},
                                headers=world['headers']).get_json() == {'error': 'invalid_request'}


def test_only_an_owner_hands_a_community_on(world):
    other = make_user(None, 'lemmyothermod', local=True)
    db.session.add(CommunityMember(user_id=other.id, community_id=world['community'].id, is_moderator=True))
    db.session.commit()
    response = world['client'].post('/api/v3/community/transfer', json={'community_id': world['community'].id,
                                                                        'person_id': other.id},
                                    headers=world['theirs'])
    assert response.status_code == 400 and not world['community'].is_owner(other)


@pytest.fixture
def admin(world):
    """The world with the headers of someone who may administer communities, as `admin`."""
    holder = make_user(None, 'lemmycommunityadmin', local=True)
    grant_permission(holder, 'administer communities pages')
    return {**world, 'admin': _bearer(holder)}


def test_an_admin_removes_a_community_and_calls_it_off(admin):
    community = admin['community']
    removed = _call(admin, 'post', '/api/v3/community/remove', {'community_id': community.id, 'removed': True,
                                                                'reason': 'Spam'}, 'CommunityResponse',
                    admin['admin'])
    assert removed['community_view']['community']['id'] == community.id
    assert community.banned is True and db.session.get(CommunityDeletion, community.id).reason == 'Spam'
    _call(admin, 'post', '/api/v3/community/remove', {'community_id': community.id, 'removed': False},
          'CommunityResponse', admin['admin'])
    assert community.banned is False and db.session.get(CommunityDeletion, community.id) is None
    again = admin['client'].post('/api/v3/community/remove', json={'community_id': community.id, 'removed': False},
                                 headers=admin['admin'])
    assert again.status_code == 400 and again.get_json() == {'error': 'couldnt_update_community'}


@pytest.mark.parametrize('body,error', [({'removed': True}, 'not_an_admin'), ({'removed': 'yes'}, 'invalid_request'),
                                        ({'community_id': 'x', 'removed': True}, 'invalid_request')])
def test_only_an_admin_removes_a_community(admin, body, error):
    body = {'community_id': admin['community'].id, **body}
    headers = admin['headers'] if error == 'not_an_admin' else admin['admin']
    response = admin['client'].post('/api/v3/community/remove', json=body, headers=headers)
    assert response.status_code == 400 and response.get_json() == {'error': error}
    assert admin['community'].banned is False


def test_an_admin_hides_a_community_from_all(admin):
    community = admin['community']
    body = _call(admin, 'put', '/api/v3/community/hide', {'community_id': community.id, 'hidden': True,
                                                          'reason': 'Off topic'}, None, admin['admin'])
    assert body == {'success': True} and community.show_all is False
    _call(admin, 'put', '/api/v3/community/hide', {'community_id': community.id, 'hidden': False}, None,
          admin['admin'])
    assert community.show_all is True
    refused = admin['client'].put('/api/v3/community/hide', json={'community_id': community.id, 'hidden': True},
                                  headers=admin['headers'])
    assert refused.get_json() == {'error': 'not_an_admin'} and community.show_all is True
    assert admin['client'].put('/api/v3/community/hide', json={'community_id': community.id},
                               headers=admin['admin']).get_json() == {'error': 'invalid_request'}
    missing = admin['client'].put('/api/v3/community/hide', json={'community_id': 999999, 'hidden': True},
                                  headers=admin['admin'])
    assert missing.status_code == 404 and missing.get_json() == {'error': 'not_found'}


def test_making_communities_shares_alphas_limit(onion_guard_limits_limited_app, api_baseline, monkeypatch):
    monkeypatch.setitem(onion_guard_limits_limited_app.config, 'ENABLE_ALPHA_API', 'true')
    monkeypatch.setattr('app.lemmy.communities.COMMUNITY_LIMIT', '2/day')
    monkeypatch.setattr('app.api.alpha.routes.COMMUNITY_LIMIT', '2/day')
    with onion_guard_limits_limited_app.app_context():
        person = make_user(None, 'lemmycommunitylimit', local=True, with_keys=True)
        person.verified = True
        person.created = utcnow() - timedelta(days=2)  # creating a community needs an account a day old
        db.session.commit()
        headers, away = _bearer(person), {'REMOTE_ADDR': '203.0.113.9'}
        client = onion_guard_limits_limited_app.test_client()
        limiter.reset()
        limiter.enabled = True
        try:
            codes = [client.post('/api/alpha/community', json={'name': 'alphalimited', 'title': 'a'},
                                 headers=headers, environ_base=away).status_code]
            codes += [client.post('/api/v3/community', json={'name': f'lemmylimited{n}', 'title': 'l'},
                                  headers=headers, environ_base=away).status_code for n in range(2)]
        finally:
            limiter.reset()
            limiter.enabled = False
    assert codes == [200, 200, 429]
