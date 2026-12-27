"""Reports from a Mastodon app (POST /api/v1/reports; Pixelfed's: tests/test_pixelfed_routes.py): each reported
status is a report on its post or comment, as the web's and the alpha API's are (app.shared.post.report_post,
app.shared.reply.report_reply); an account reported with no status is a report on the person
(app.shared.user.report_user)."""
import re
from itertools import count

import pytest

from app import db
from app.constants import REPORT_TYPE_POST, REPORT_TYPE_REPLY, REPORT_TYPE_USER
from app.mastodon import ids
from app.models import Report
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_post_reply, make_user

_SERIAL = count(1)


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'reporter', local=True)
    author = make_user(None, 'reported', local=True)
    community = make_community('reportable')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/r{next(_SERIAL)}')
    reply = make_post_reply(post, author)
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'author': author, 'post': post, 'reply': reply, 'token': access, 'client': app.test_client()}


def _send(world, path, body, token=None):
    return world['client'].post(path, json=body, headers={'Authorization': f"Bearer {token or world['token']}"})


def _reports(world):
    return Report.query.filter_by(reporter_id=world['me'].id).order_by(Report.id).all()


def test_a_reported_status_is_a_report_on_its_post(world):
    response = _send(world, '/api/v1/reports', {
        'account_id': str(world['author'].id), 'status_ids': [ids.status_id(world['post'])],
        'comment': 'Selling things', 'category': 'spam', 'forward': False})
    assert response.status_code == 200, response.get_data(as_text=True)
    [report] = _reports(world)
    assert (report.type, report.suspect_post_id, report.suspect_user_id) == (REPORT_TYPE_POST, world['post'].id,
                                                                            world['author'].id)
    assert report.reasons == 'Spam' and report.description == 'Selling things'
    body = response.get_json()
    assert body['id'] == str(report.id) and body['category'] == 'spam' and body['comment'] == 'Selling things'
    assert body['status_ids'] == [ids.status_id(world['post'])] and body['action_taken'] is False
    assert body['target_account']['id'] == str(world['author'].id) and body['forwarded'] is False
    # The fixed shape every other Mastodon entity has (app.mastodon.entities.timestamp), not isoformat's.
    assert body['created_at'] == report.created_at.strftime('%Y-%m-%dT%H:%M:%S.000Z')
    assert re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.000Z', body['created_at'])


def test_each_reported_status_is_reported_a_comment_on_its_comment(world):
    response = _send(world, '/api/v1/reports', {
        'account_id': str(world['author'].id), 'category': 'violation',
        'status_ids': [ids.status_id(world['post']), ids.status_id(world['reply'])]})
    assert response.status_code == 200, response.get_data(as_text=True)
    post_report, reply_report = _reports(world)
    assert post_report.type == REPORT_TYPE_POST and reply_report.type == REPORT_TYPE_REPLY
    assert reply_report.suspect_post_reply_id == world['reply'].id and reply_report.reasons == 'Breaks the rules'
    assert response.get_json()['id'] == str(post_report.id)


def test_an_account_reported_without_a_status_is_a_report_on_the_person(world):
    response = _send(world, '/api/v1/reports', {'account_id': str(world['author'].id), 'comment': 'Harassing me'})
    assert response.status_code == 200, response.get_data(as_text=True)
    [report] = _reports(world)
    assert (report.type, report.suspect_user_id) == (REPORT_TYPE_USER, world['author'].id)
    assert report.reasons == 'Other' and report.description == 'Harassing me'
    assert world['author'].reports == 1
    assert response.get_json()['status_ids'] == [] and response.get_json()['category'] == 'other'


@pytest.mark.parametrize('body, status', [
    ({}, 422),
    ({'account_id': '999999999'}, 404),
    ({'account_id': 'x'}, 404),
    ({'account_id': 'SELF'}, 422),
    ({'account_id': 'AUTHOR', 'status_ids': 'POST'}, 422),
    ({'account_id': 'AUTHOR', 'category': 'nonsense'}, 422),
], ids=['no-account', 'nobody', 'not-an-id', 'oneself', 'not-a-list', 'category'])
def test_what_cannot_be_reported_is_refused_and_reports_nothing(world, body, status):
    names = {'SELF': str(world['me'].id), 'AUTHOR': str(world['author'].id), 'POST': ids.status_id(world['post'])}
    body = {key: ([names.get(item, item) for item in value] if isinstance(value, list) else names.get(value, value))
            for key, value in body.items()}
    response = _send(world, '/api/v1/reports', body)
    assert response.status_code == status, response.get_data(as_text=True)
    assert 'error' in response.get_json() and _reports(world) == []


def test_a_report_needs_a_token_that_may_write(world, app):
    registered, _secret = tokens.register_app('Reader', ['https://app.example/cb'], 'read', None)
    reader, _refresh = tokens.issue_token(registered, world['me'], 'read')
    response = _send(world, '/api/v1/reports', {'account_id': str(world['author'].id)}, token=reader)
    assert response.status_code == 403 and _reports(world) == []   # RFC 6750 §3.1: insufficient_scope
    assert response.headers['WWW-Authenticate'] == 'Bearer error="insufficient_scope", scope="write:reports"'



def test_a_refusal_of_the_shared_report_is_a_422(world):
    world['author'].reports = -1   # the value a moderator's assessment leaves
    db.session.commit()
    response = _send(world, '/api/v1/reports', {'account_id': str(world['author'].id)})
    assert response.status_code == 422 and response.get_json()['error'] == 'already_assessed'


def test_the_shared_report_of_a_person_refuses_oneself_and_someone_banned(world):
    from app.constants import SRC_API
    from app.shared.user import report_user
    from app.utils import Authorised
    with pytest.raises(Exception, match='cannot_report_self'):
        report_user(world['me'], 'Other', '', SRC_API, Authorised(world['me']))
    world['author'].banned = True
    db.session.commit()
    with pytest.raises(Exception, match='user_banned'):
        report_user(world['author'], 'Other', '', SRC_API, Authorised(world['me']))
    assert _reports(world) == []


def test_a_report_named_in_the_query_string_as_pixeldroid_sends_it(world):
    response = world['client'].post('/api/v1/reports', headers={'Authorization': f"Bearer {world['token']}"},
                                    query_string={'account_id': str(world['author'].id),
                                                  'status_ids[]': [ids.status_id(world['post'])],
                                                  'comment': 'Query', 'forward': 'false'})
    assert response.status_code == 200, response.get_data(as_text=True)
    [report] = _reports(world)
    assert report.suspect_post_id == world['post'].id and report.description == 'Query'


def test_statuses_not_the_accounts_are_left_out_as_mastodon_leaves_them(world):
    """Mastodon keeps the target account's own statuses among those named and drops the rest. With none left, it is a
    report of the account.
    """
    other = make_user(None, 'someoneelse', local=True)
    theirs = make_post(world['post'].community, other, ap_id=f'https://test.piefed.local/post/r{next(_SERIAL)}')
    db.session.commit()
    response = _send(world, '/api/v1/reports', {'account_id': str(world['author'].id),
                                                'status_ids': [ids.status_id(theirs), '12345']})
    assert response.status_code == 200, response.get_data(as_text=True)
    [report] = _reports(world)
    assert report.type == REPORT_TYPE_USER and response.get_json()['status_ids'] == []

