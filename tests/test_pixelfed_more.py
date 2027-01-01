"""More of Pixelfed's own API: its /api/pixelfed/v1 paths, served by the views of the same operations; what maps onto
PieFed; and the answers for what PieFed has no form of.
"""
import io
import uuid
from unittest.mock import patch

import pytest
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from app import db
from app.constants import POST_TYPE_LINK
from app.mastodon import ids
from app.models import OAuthToken, Tag, UserFollower, UserTotpSecret
from app.oauth_server import tokens
from tests.factories import make_community, make_instance, make_post, make_user

SCOPES = 'read write follow push security:read security:write'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Pixelfed', ['https://app.example/cb'], SCOPES, None)
    me, author = make_user(None, 'pfmme', local=True), make_user(None, 'pfmauthor', local=True)
    community = make_community('pfmphotos')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, SCOPES)
    return {'me': me, 'author': author, 'community': community, 'client': app.test_client(), 'app': registered,
            'headers': {'Authorization': f'Bearer {access}'}, 'token': access}


def _call(world, method, path, headers=True, **kwargs):
    """Call the API as `me`; pass headers=None to call signed out."""
    chosen = world['headers'] if headers is True else (headers or {})
    return getattr(world['client'], method)(path, headers=chosen, **kwargs)


@pytest.mark.parametrize('method, path', [
    ('get', '/api/pixelfed/v1/collections/self'), ('get', '/api/pixelfed/v1/compose/settings'),
    ('get', '/api/pixelfed/v1/discover/accounts/popular'), ('get', '/api/pixelfed/v1/discover/posts/hashtags'),
    ('get', '/api/pixelfed/v1/discover/posts/trending'), ('get', '/api/v1/discover/posts'),
    ('get', '/api/v1.1/stories/carousel'), ('get', '/api/pixelfed/v1/stories/carousel'),
    ('get', '/api/v1.1/accounts/timelines/home'),
    ('get', '/api/pixelfed/v1/accounts/timelines/home'), ('delete', '/api/pixelfed/v1/accounts/avatar'),
])
def test_pixelfeds_other_paths_answer_as_their_operations_do(world, method, path):
    response = _call(world, method, path)
    assert response.status_code == 200, response.get_data(as_text=True)


@pytest.mark.parametrize('prefix', ['/api/v1.1', '/api/pixelfed/v1'])
def test_an_accounts_posts_are_its_statuses(world, prefix):
    """The author is remote because a local one's feed carries only their microblog posts by default."""
    peer = make_instance('pfm.example')
    remote = make_user(peer, 'pfmremote')
    post = make_post(world['community'], remote, ap_id=f'https://pfm.example/post/{uuid.uuid4().hex}')
    post.type = POST_TYPE_LINK
    db.session.commit()
    body = _call(world, 'get', f"{prefix}/accounts/{remote.id}/posts").get_json()
    assert [status['id'] for status in body] == [ids.status_id(post)]


def test_update_credentials_takes_a_post_as_pixelfeds_app_sends_it(world):
    response = _call(world, 'post', '/api/v1/accounts/update_credentials', data={'display_name': 'Posted Name'})
    assert response.status_code == 200 and response.get_json()['display_name'] == 'Posted Name'


def test_status_create_is_a_status(world):
    response = _call(world, 'post', '/api/v1.1/status/create', json={'status': ''})
    assert response.status_code == 422   # the Mastodon create's own validation answers, as for /api/v1/statuses


@pytest.mark.parametrize('path', ['/api/pixelfed/v1/report', '/api/pixelfed/v1/direct/lookup',
                                  '/api/pixelfed/v1/stories/seen', '/api/pixelfed/v1/stories/comment',
                                  '/api/pixelfed/v1/stories/add', '/api/pixelfed/v1/stories/publish',
                                  '/api/pixelfed/v1/stories/self-expire/99999999'])
def test_the_aliased_writes_validate_as_their_operations_do(world, path):
    response = _call(world, 'post', path, json={})
    assert 400 <= response.status_code < 500 and 'error' in response.get_json()


def test_health_check_is_ok_signed_out(world):
    response = _call(world, 'get', '/api/service/health-check', headers=None)
    assert response.status_code == 200 and response.get_data(as_text=True) == 'OK'


def test_an_avatar_is_updated_through_the_profile_page(world):
    with patch('app.mastodon.pixelfed_more.replace_avatar') as replaced:
        response = _call(world, 'post', '/api/v1/avatar/update', data={'upload': (io.BytesIO(b'png'), 'a.png')},
                         content_type='multipart/form-data')
    assert response.get_json() == {'code': 200, 'msg': 'Avatar successfully updated'}
    assert replaced.call_args.args[0].id == world['me'].id
    assert _call(world, 'post', '/api/v1/avatar/update', data={}).status_code == 422
    with patch('app.mastodon.pixelfed_more.replace_avatar', side_effect=BadRequest()):
        refused = _call(world, 'post', '/api/v1/avatar/update', data={'upload': (io.BytesIO(b'x'), 'a.png')},
                        content_type='multipart/form-data')
    assert refused.status_code == 422
    with patch('app.mastodon.pixelfed_more.replace_avatar', side_effect=RequestEntityTooLarge()):
        refused = _call(world, 'post', '/api/v1/avatar/update', data={'upload': (io.BytesIO(b'x'), 'a.png')},
                        content_type='multipart/form-data')
    assert refused.status_code == 422 and 'too large' in refused.get_json()['error']


def test_a_status_card_is_its_cards_or_none(world):
    link = make_post(world['community'], world['author'], ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}')
    link.type, link.url = POST_TYPE_LINK, 'https://elsewhere.example/page'
    db.session.commit()
    card = _call(world, 'get', f'/api/v1/statuses/{ids.status_id(link)}/card').get_json()
    assert card['url'] == 'https://elsewhere.example/page'
    link.type, link.url = 1, None
    db.session.commit()
    assert _call(world, 'get', f'/api/v1/statuses/{ids.status_id(link)}/card').get_json() == {}
    assert _call(world, 'get', '/api/v1/statuses/99999999/card').status_code == 404


def test_related_tags_are_none(world):
    db.session.add(Tag(name='photos', display_as='photos'))
    db.session.commit()
    assert _call(world, 'get', '/api/v1/tags/photos/related').get_json() == []
    assert _call(world, 'get', '/api/v1/tags/nosuchtag/related').status_code == 404


def test_streaming_config_says_none_is_run(world):
    assert _call(world, 'get', '/api/v2/streaming/config').get_json() == []


def test_mention_autocomplete_offers_ones_followers_by_name(world):
    fan, other = make_user(None, 'pfmfan', local=True), make_user(None, 'pfmfanother', local=True)
    stranger = make_user(None, 'pfmfanstranger', local=True)
    for person in (fan, other):
        db.session.add(UserFollower(local_user_id=person.id, remote_user_id=world['me'].id, is_inward=False,
                                    is_accepted=True))
    db.session.commit()
    found = _call(world, 'get', '/api/v1.2/stories/mention-autocomplete?q=@pfmfan').get_json()
    assert [entry['username'] for entry in found] == ['pfmfan', 'pfmfanother']
    assert stranger.user_name not in [entry['username'] for entry in found]
    assert _call(world, 'get', '/api/v1.2/stories/mention-autocomplete?q=%25').get_json() == []
    assert _call(world, 'get', '/api/v1.2/stories/mention-autocomplete').status_code == 422


@pytest.mark.parametrize('prefix', ['/api/v1.1', '/api/pixelfed/v1'])
def test_two_factor_says_whether_it_is_on(world, prefix):
    assert _call(world, 'get', f'{prefix}/accounts/two-factor').get_json() == {'active': False, 'setup_at': None}
    db.session.add(UserTotpSecret(user_id=world['me'].id, totp_secret='encrypted'))
    db.session.commit()
    body = _call(world, 'get', f'{prefix}/accounts/two-factor').get_json()
    assert body['active'] is True and body['setup_at'].endswith('Z')


def test_two_factor_needs_the_security_scope(world):
    narrow, _refresh = tokens.issue_token(world['app'], world['me'], 'read')
    assert _call(world, 'get', '/api/v1.1/accounts/two-factor',
                 headers={'Authorization': f'Bearer {narrow}'}).status_code == 403


@pytest.mark.parametrize('path', ['/api/v1.1/accounts/login-activity', '/api/pixelfed/v1/accounts/login-activity',
                                  '/api/v1.1/accounts/emails-from-pixelfed',
                                  '/api/pixelfed/v1/accounts/emails-from-pixelfed',
                                  '/api/v1.1/compose/search/location', '/api/pixelfed/v1/compose/search/location',
                                  '/api/v1.1/collections/accounts/1', '/api/pixelfed/v1/collections/accounts/1'])
def test_what_is_not_kept_is_an_empty_list(world, path):
    assert _call(world, 'get', path).get_json() == []


def test_authorised_apps_are_ones_own_tokens_and_revoked_but_this_one(world):
    other_app, _secret = tokens.register_app('Other', ['https://other.example/cb'], 'read', None)
    tokens.issue_token(other_app, world['me'], 'read')
    tokens.issue_token(other_app, world['author'], 'read')
    body = _call(world, 'get', '/api/v1.1/accounts/apps-and-applications').get_json()
    assert len(body) == 2 and sum(1 for app in body if app['current_session']) == 1
    assert {app['name'] for app in body} == {'Pixelfed', 'Other'} and body[0]['status'] == 'active'
    first = _call(world, 'get', '/api/pixelfed/v1/accounts/apps-and-applications?limit=1')
    assert len(first.get_json()) == 1 and 'cursor=' in first.headers['Link']
    cursor = first.headers['Link'].split('cursor=')[1].split('>')[0]
    rest = _call(world, 'get', f'/api/v1.1/accounts/apps-and-applications?limit=1&cursor={cursor}').get_json()
    assert len(rest) == 1 and rest[0]['id'] != first.get_json()[0]['id']
    spare = next(app['id'] for app in body if not app['current_session'])
    current = next(app['id'] for app in body if app['current_session'])
    assert _call(world, 'post', f'/api/v1.1/accounts/apps-and-applications/{current}/revoke').status_code == 422
    assert _call(world, 'post', f'/api/v1.1/accounts/apps-and-applications/{spare}/revoke').get_json() == \
        {'id': spare, 'revoked': True}
    assert db.session.get(OAuthToken, spare).revoked_at is not None
    assert _call(world, 'post', f'/api/v1.1/accounts/apps-and-applications/{spare}/revoke').status_code == 200
    revoked = _call(world, 'get', '/api/v1.1/accounts/apps-and-applications?filter=revoked').get_json()
    assert [app['id'] for app in revoked] == [spare] and revoked[0]['status'] == 'revoked'
    assert len(_call(world, 'get', '/api/v1.1/accounts/apps-and-applications?filter=active').get_json()) == 1
    theirs = OAuthToken.query.filter_by(user_id=world['author'].id).one().id
    assert _call(world, 'post', f'/api/v1.1/accounts/apps-and-applications/{theirs}/revoke').status_code == 404
    for query in ('filter=nonsense', 'limit=0', 'limit=41', 'cursor=x'):
        assert _call(world, 'get', f'/api/v1.1/accounts/apps-and-applications?{query}').status_code == 422


def test_timeline_settings_are_the_defaults_and_only_they_are_taken(world):
    defaults = {'reblogs_enabled': False, 'photo_reblogs_only': False}
    assert _call(world, 'get', '/api/v2.1/account/timeline/settings').get_json() == defaults
    assert _call(world, 'post', '/api/v2.1/account/timeline/settings',
                 json={'reblogs_enabled': False}).get_json() == defaults
    assert _call(world, 'post', '/api/v2.1/account/timeline/settings', data={'photo_reblogs_only': '0'}) \
        .get_json() == defaults
    refused = _call(world, 'post', '/api/v2.1/account/timeline/settings', json={'reblogs_enabled': True})
    assert refused.status_code == 422


def test_the_landing_directory_lists_this_domains_findable_people(world):
    for person in (world['me'], world['author']):
        person.searchable = True
    hidden = make_user(None, 'pfmhidden', local=True)
    hidden.searchable = False
    db.session.commit()
    body = _call(world, 'get', '/api/landing/v1/directory', headers=None).get_json()
    names = [entry['username'] for entry in body['data']]
    assert 'pfmme' in names and 'pfmauthor' in names and 'pfmhidden' not in names
    assert body['meta']['per_page'] == 20 and set(body['data'][0]) >= {'id', 'avatar', 'followers_count', 'bio'}


def test_the_landing_directory_pages_by_position(world, monkeypatch):
    """Following the cursors to the end shows everybody who may be listed once, newest account first."""
    monkeypatch.setattr('app.mastodon.pixelfed_more.DIRECTORY_PAGE', 1)
    for person in (world['me'], world['author']):
        person.searchable = True
    db.session.commit()
    path = '/api/landing/v1/directory'
    pages, cursor = [], ''
    while cursor is not None:
        page = _call(world, 'get', path + cursor, headers=None).get_json()
        assert len(page['data']) == 1 and len(pages) < 20
        pages.append(page['data'][0]['id'])
        following = page['meta']['next_cursor']
        cursor = None if following is None else f'?cursor={following}'
        assert page['links']['next'] is None if cursor is None else page['links']['next'].endswith(path + cursor)
    assert {world['me'].id, world['author'].id} <= set(pages)
    assert pages == sorted(set(pages), reverse=True)
    assert _call(world, 'get', '/api/landing/v1/directory?cursor=abc', headers=None).status_code == 400


@pytest.mark.parametrize('method, path, status', [
    ('post', '/api/v1.1/collections/add', 422), ('post', '/api/pixelfed/v1/collections/add', 422),
    ('get', '/api/v1.1/collections/items/1', 404), ('get', '/api/pixelfed/v1/stories/viewers?id=99999999', 404), ('get', '/api/pixelfed/v1/collections/view/1', 404),
    ('get', '/api/v1.1/places/posts/1/somewhere', 404), ('get', '/api/pixelfed/v1/places/posts/1/somewhere', 404),
    ('post', '/api/v1.1/collections/update/1', 404), ('delete', '/api/pixelfed/v1/collections/delete/1', 404),
    ('post', '/api/v1.1/collections/remove', 404),
    ('get', '/api/v1.1/directory/listing', 404), ('get', '/api/pixelfed/v1/directory/listing', 404),
    ('post', '/api/auth/app-code-verify', 404), ('post', '/api/auth/onboarding', 404),
    ('post', '/api/v1.1/auth/iar', 404), ('get', '/api/v1.1/auth/iarer', 404),
    ('post', '/api/v1.1/auth/invite/admin/verify', 404),
    ('get', '/api/v0/groups', 404), ('get', '/api/v0/groups/config', 404), ('post', '/api/v0/groups/create', 404),
    ('get', '/api/admin/stats', 404), ('post', '/api/admin/users/action', 404),  # served to admins alone
    ('get', '/api/admin/posts/list', 404), ('post', '/api/admin/moderate/post/1', 403),
    ('get', '/api/admin/nothing/here', 403),
    ('get', '/api/v1/admin/domain_blocks', 403), ('post', '/api/v1/admin/domain_blocks', 403),
    ('get', '/api/v1/admin/domain_blocks/1', 403), ('put', '/api/v1/admin/domain_blocks/1', 403),
    ('delete', '/api/v1/admin/domain_blocks/1', 403),
])
def test_what_is_not_offered_is_refused_in_mastodons_shape(world, method, path, status):
    response = _call(world, method, path, json={})
    assert response.status_code == status and 'error' in response.get_json()


def test_what_administration_has_no_piefed_form_is_refused_to_admins_too(world, api_baseline):
    """app.mastodon.pixelfed_admin serves the admin paths that do map."""
    admin_token, _refresh = tokens.issue_token(world['app'], api_baseline.user1, SCOPES)
    response = _call(world, 'get', '/api/admin/no/such/screen', headers={'Authorization': f'Bearer {admin_token}'})
    assert response.status_code == 403 and 'web pages' in response.get_json()['error']
    assert _call(world, 'get', '/api/admin/no/such/screen', headers=None).status_code == 401
