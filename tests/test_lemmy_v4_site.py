"""The site, errors and paging of Lemmy 1.0's API. The site document is the same for everyone. Refusals have Lemmy
1.0's shape and codes, and a path not served is not_found. The cursors tested here are page numbers;
tests/test_lemmy_v4_bounded_reads.py covers those that name an entry.
"""
import pytest
from flask import abort as flask_abort
from flask_smorest import abort as smorest_abort
from marshmallow import ValidationError
from sqlalchemy.orm.exc import NoResultFound

from app import db, limiter
from app.lemmy.v4 import errors, paging
from app.models import Language
from tests import lemmy_v4_contract as contract
from tests.lemmy_v4_client import call, refused
from tests.factories import make_admin, make_user


def test_the_site_document_is_lemmy_1s_for_everyone(lemmy_v4, app):
    if not Language.query.filter_by(code='en').first():
        db.session.add(Language(code='en', name='English'))
    admin = make_admin(make_user(None, 'lemmyfouradmin', local=True))
    db.session.commit()
    body = call(lemmy_v4, 'get', '/site', headers={}, model='GetSiteResponse')
    assert body['version'] == app.config['VERSION'] and body['site_view']['local_site']['registration_mode'] in \
        ('closed', 'require_application')
    assert admin.id in [view['person']['id'] for view in body['admins']]
    assert 'en' in [language['code'] for language in body['all_languages']]
    assert call(lemmy_v4, 'get', '/site', model='GetSiteResponse') == body  # the person's own data is at /account


def test_the_site_document_is_served_where_alpha_is_not(lemmy_v4, monkeypatch, app):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'false')
    call(lemmy_v4, 'get', '/site', headers={}, model='GetSiteResponse')
    assert refused(lemmy_v4, 'get', '/account') == 'api_disabled'


def test_the_site_is_never_made_or_edited_here(lemmy_v4):
    assert refused(lemmy_v4, 'post', '/site', {'name': 'x'}) == 'already_exists'
    for method, path in (('put', '/site'), ('post', '/site/icon'), ('delete', '/site/icon'),
                         ('post', '/site/banner'), ('delete', '/site/banner')):
        assert refused(lemmy_v4, method, path, {}) == 'not_supported'
        assert refused(lemmy_v4, method, path, {}, headers={}, status=401) == 'incorrect_login'


@pytest.mark.parametrize('method', ['get', 'post', 'put', 'delete'])
def test_a_path_not_served_is_not_found(lemmy_v4, method):
    assert refused(lemmy_v4, method, '/no/such/thing', status=404) == 'not_found'
    response = getattr(lemmy_v4['client'], method)('/api/v4')
    assert response.status_code == 404 and response.get_json() == {'error': 'not_found'}


@pytest.mark.parametrize('raised, answer', [
    (Exception('incorrect login'), ({'error': 'incorrect_login'}, 401)),
    (Exception('post not found'), ({'error': 'not_found'}, 404)),
    (NoResultFound(), ({'error': 'not_found'}, 404)),
    (Exception('couldnt_update_post'), ({'error': 'couldnt_update'}, 400)),
    (Exception('site_already_exists'), ({'error': 'already_exists'}, 400)),
    (Exception('not_supported'), ({'error': 'not_supported'}, 400)),
    (Exception('Private community - membership required'),
     ({'error': 'unknown', 'message': 'Private community - membership required'}, 400)),
    (ValidationError({'id': ['Not a valid integer.']}),
     ({'error': 'unknown', 'message': "{'id': ['Not a valid integer.']}"}, 400)),
    (RuntimeError('a table name'), ({'error': 'unknown'}, 500)),
])
def test_alpha_s_refusals_are_named_by_lemmy_1_s_codes(app, raised, answer):
    with app.test_request_context('/api/v4/post'):
        response, status = errors.lemmy_v4_error(raised)
        assert (response.get_json(), status) == answer


def test_an_abort_keeps_its_status(app):
    with app.test_request_context('/api/v4/post'):
        for abort, status, answer in ((flask_abort, 404, {'error': 'not_found'}),
                                      (smorest_abort, 403, {'error': 'unknown', 'message': 'refused here'})):
            try:
                abort(status, message='refused here') if abort is smorest_abort else abort(status)
            except Exception as raised:
                response, answered = errors.lemmy_v4_error(raised)
            assert (response.get_json(), answered) == (answer, status)


def test_logins_share_v3_s_bucket_and_are_refused_as_lemmy_1_refuses(onion_guard_limits_limited_app, api_baseline,
                                                                    monkeypatch):
    monkeypatch.setitem(onion_guard_limits_limited_app.config, 'ENABLE_ALPHA_API', 'true')
    with onion_guard_limits_limited_app.app_context():
        person = make_user(None, 'lemmyfourlimit', local=True)
        person.set_password('a-good-password')
        db.session.commit()
        client = onion_guard_limits_limited_app.test_client()
        limiter.reset()
        limiter.enabled = True
        away = {'environ_base': {'REMOTE_ADDR': '203.0.113.9'}}  # the default 127.0.0.1 is exempt from limits
        wrong = {'username_or_email': 'lemmyfourlimit', 'password': 'wrong'}
        try:
            codes = [client.post(path, json=wrong, **away).status_code
                     for path in ['/api/v3/user/login'] * 10 + ['/api/v4/account/auth/login'] * 10]
            last = client.post('/api/v4/account/auth/login', json={**wrong, 'password': 'a-good-password'}, **away)
        finally:
            limiter.reset()
            limiter.enabled = False
    assert codes == [400] * 10 + [401] * 10
    assert last.status_code == 429 and last.get_json() == {'error': 'too_many_requests'}


@pytest.mark.parametrize('cursor', ['0', '-1', 'abc', '1.5'])
def test_a_cursor_that_is_no_page_is_refused(lemmy_v4, cursor):
    assert refused(lemmy_v4, 'get', '/account/invite/list', {'page_cursor': cursor}) == \
        'couldnt_parse_pagination_token'


@pytest.mark.parametrize('limit', ['0', '51', 'many'])
def test_a_limit_outside_lemmy_s_is_refused(lemmy_v4, limit):
    assert refused(lemmy_v4, 'get', '/account/invite/list', {'limit': limit}) == 'invalid_fetch_limit'


def test_a_page_names_the_pages_either_side(app):
    with app.test_request_context('/api/v4/x?page_cursor=3&limit=5'):
        assert paging.arguments() == {'page': 3, 'limit': 5}
        assert paging.paged(['a'], True) == {'items': ['a'], 'next_page': '4', 'prev_page': '2'}
    with app.test_request_context('/api/v4/x'):
        assert paging.arguments(7) == {'page': 1, 'limit': 7} and paging.arguments() == {'page': 1}
        assert paging.paged([], False) == {'items': []}


def test_nodeinfo_2_1_is_served_where_the_client_asks_for_it(lemmy_v4):
    """lemmy-js-client calls /nodeinfo/2.1 outside /api/v4 and gets the ordinary document. That has fields the client
    does not declare, which is fine, but every field it does declare must be as it reads it.
    """
    response = lemmy_v4['client'].get('/nodeinfo/2.1')
    assert response.status_code == 200
    found = [problem for problem in contract.problems(response.get_json(), 'NodeInfo')
             if not problem.endswith('not declared')]
    assert found == []
