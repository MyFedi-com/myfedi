"""Mastodon's features PieFed has no form of, answered as Mastodon answers for nothing there: lists' writes (a list
is a joined community), collections, annual reports, async refreshes, an announcement's reactions and filters'
statuses. Never a success for a write that did not happen."""
import pytest

from app import db
from app.models import Filter
from app.oauth_server import tokens
from app.utils import set_setting
from tests.factories import make_community, make_community_member, make_user


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'absentme', local=True)
    joined = make_community('absentjoined')
    make_community_member(me, joined)
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    reader, _refresh = tokens.issue_token(registered, me, 'read')
    api_baseline.site.private_instance = False
    db.session.commit()
    return {'me': me, 'joined': joined, 'token': access, 'reader': reader, 'client': app.test_client()}


def _call(world, method, path, token=None, **kwargs):
    headers = {'Authorization': f"Bearer {token or world['token']}"} if token is not False else {}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def test_a_list_is_changed_by_joining_or_leaving_its_community(world):
    joined = world['joined'].id
    created = _call(world, 'post', '/api/v1/lists', json={'title': 'Friends'})
    assert created.status_code == 422 and 'join or leave' in created.get_json()['error']
    for method, path in (('put', f'/api/v1/lists/{joined}'), ('delete', f'/api/v1/lists/{joined}'),
                         ('post', f'/api/v1/lists/{joined}/accounts'), ('delete', f'/api/v1/lists/{joined}/accounts')):
        assert _call(world, method, path, json={'account_ids': ['1']}).status_code == 422
        assert _call(world, method, path.replace(str(joined), '99999999')).status_code == 404
        assert _call(world, method, path.replace(str(joined), '99999999999')).status_code == 404
    assert _call(world, 'get', f'/api/v1/lists/{joined}/accounts').get_json() == []
    assert _call(world, 'get', '/api/v1/lists/99999999/accounts').status_code == 404
    assert _call(world, 'post', '/api/v1/lists', token=world['reader']).status_code == 403


def test_no_collection_is_kept(world):
    me = world['me'].id
    for path in (f'/api/v1/accounts/{me}/collections', f'/api/v1/accounts/{me}/in_collections'):
        assert _call(world, 'get', path, token=False).get_json() == {'collections': []}
        assert _call(world, 'get', path.replace(str(me), '99999999')).status_code == 404
    assert _call(world, 'post', '/api/v1/collections', json={'name': 'x'}).status_code == 422
    assert _call(world, 'get', '/api/v1/collections/abc').status_code == 404
    for method, path in (('patch', '/api/v1/collections/1'), ('delete', '/api/v1/collections/1'),
                         ('post', '/api/v1/collections/1/items'), ('delete', '/api/v1/collections/1/items/2'),
                         ('post', '/api/v1/collections/1/items/2/revoke')):
        assert _call(world, method, path).status_code == 404


def test_no_annual_report_is_made(world):
    assert _call(world, 'get', '/api/v1/annual_reports').get_json() == {'annual_reports': [], 'accounts': [],
                                                                         'statuses': []}
    assert _call(world, 'get', '/api/v1/annual_reports/2025').status_code == 404
    assert _call(world, 'get', '/api/v1/annual_reports/2025/state').get_json() == {'state': 'ineligible'}
    assert _call(world, 'post', '/api/v1/annual_reports/2025/generate').status_code == 422
    assert _call(world, 'post', '/api/v1/annual_reports/2025/read').status_code == 404
    assert _call(world, 'get', '/api/v1_alpha/async_refreshes/abc').status_code == 404


def test_the_announcement_takes_no_reaction(world):
    assert _call(world, 'put', '/api/v1/announcements/1/reactions/%F0%9F%91%8D').status_code == 404
    set_setting('announcement_html', '<p>Maintenance tonight</p>')
    for method in ('put', 'delete'):
        assert _call(world, method, '/api/v1/announcements/1/reactions/thumbsup').status_code == 422
        assert _call(world, method, '/api/v1/announcements/2/reactions/thumbsup').status_code == 404


def test_a_filter_holds_no_statuses(world):
    mine = Filter(title='Spoilers', user_id=world['me'].id, filter_home=True, filter_posts=True,
                  filter_replies=False, hide_type=0, keywords='spoiler')
    db.session.add(mine)
    db.session.commit()
    assert _call(world, 'get', f'/api/v2/filters/{mine.id}/statuses').get_json() == []
    assert _call(world, 'get', '/api/v2/filters/99999/statuses').status_code == 404
    assert _call(world, 'post', f'/api/v2/filters/{mine.id}/statuses', json={'status_id': '1'}).status_code == 422
    assert _call(world, 'post', '/api/v2/filters/99999/statuses').status_code == 404
    assert _call(world, 'get', '/api/v2/filters/statuses/1').status_code == 404
    assert _call(world, 'delete', '/api/v2/filters/statuses/1').status_code == 404
    assert _call(world, 'delete', '/api/v2/filters/statuses/1', token=world['reader']).status_code == 403
