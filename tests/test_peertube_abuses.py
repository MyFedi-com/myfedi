"""Reports from PeerTube's app: a video, a comment or an account goes through PieFed's own report. What the reporter may
not read is refused as not there, and the person's own reports are listed back to them, naming only what they may still
read.
"""
import pytest

from app import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_RESOLVED
from app.models import Report
from tests.factories import make_post_reply, make_user
from tests.peertube_world import build, call


@pytest.fixture
def world(app, api_baseline):
    return build(app, 'ptab')


def _report(world, **body):
    return call(world, 'post', '/api/v1/abuses', json={'reason': 'This is spam', **body})


def test_a_video_is_reported_as_its_post(world):
    response = _report(world, video={'id': world['post'].id, 'startAt': 1}, predefinedReasons=['spamOrMisleading'])
    assert response.status_code == 200, response.get_data(as_text=True)
    report = db.session.get(Report, response.get_json()['abuse']['id'])
    assert report.reporter_id == world['person'].id and report.suspect_post_id == world['post'].id
    assert report.reasons == 'Spam or misleading' and report.description == 'This is spam'


def test_a_comment_is_reported_as_its_reply(world):
    reply = make_post_reply(world['post'], world['author'], 'rude words')
    response = _report(world, comment={'id': reply.id})
    assert response.status_code == 200, response.get_data(as_text=True)
    report = db.session.get(Report, response.get_json()['abuse']['id'])
    assert report.suspect_post_reply_id == reply.id and report.reasons == 'This is spam'


def test_an_account_is_reported_as_the_person(world):
    response = _report(world, account={'id': world['author'].id})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert db.session.get(Report, response.get_json()['abuse']['id']).suspect_user_id == world['author'].id


@pytest.mark.parametrize('body', [
    {'reason': ''}, {'reason': 'x'}, {'reason': 'x' * 3001}, {'reason': 7},
    {'predefinedReasons': ['nonsense']}, {'predefinedReasons': 'spamOrMisleading'},
    {'video': None}, {'video': {'id': ''}},
], ids=['blank', 'short', 'long', 'not-text', 'unknown-reason', 'not-a-list', 'none', 'empty-id'])
def test_a_report_must_be_well_formed_and_name_one_thing(world, body):
    fields = {'reason': 'This is spam', 'video': {'id': world['post'].id}, **body}
    if 'video' in body and body['video'] is None:
        fields.pop('video')
    response = call(world, 'post', '/api/v1/abuses', json=fields)
    assert response.status_code == 400 and response.get_json()['code'] == 'invalid_request'


def test_naming_two_things_is_refused(world):
    response = _report(world, video={'id': world['post'].id}, account={'id': world['author'].id})
    assert response.status_code == 400


@pytest.mark.parametrize('target', ['video', 'comment', 'account'])
def test_something_not_there_is_not_found(world, target):
    for key in ('99999999', '999999999999', 'abc'):
        assert _report(world, **{target: {'id': key}}).status_code == 404


def test_a_deleted_comment_or_account_is_not_found(world):
    reply = make_post_reply(world['post'], world['author'], 'gone')
    reply.deleted = True
    gone = make_user(None, 'ptabgone', local=True)
    gone.deleted = True
    db.session.commit()
    assert _report(world, comment={'id': reply.id}).status_code == 404
    assert _report(world, account={'id': gone.id}).status_code == 404


def test_a_comment_off_a_video_is_not_found(world):
    world['post'].type = 1   # no longer a video: its comments are not a video's
    db.session.commit()
    reply = make_post_reply(world['post'], world['author'], 'on a link')
    assert _report(world, comment={'id': reply.id}).status_code == 404


def test_the_shared_reports_refusal_is_a_400(world):
    response = _report(world, account={'id': world['person'].id})
    assert response.status_code == 400 and response.get_json()['detail'] == 'cannot_report_self'


def test_reporting_needs_a_token(world):
    assert call(world, 'post', '/api/v1/abuses', headers=None, json={'reason': 'spam'}).status_code == 401


def test_my_reports_are_mine_newest_first_with_what_i_may_read(world):
    reply = make_post_reply(world['post'], world['author'], 'rude')
    ids = [_report(world, **target).get_json()['abuse']['id'] for target in
           ({'video': {'id': world['post'].id}}, {'comment': {'id': reply.id}}, {'account': {'id': world['author'].id}})]
    other = build_other_report(world)
    body = call(world, 'get', '/api/v1/users/me/abuses').get_json()
    assert body['total'] == 3 and [row['id'] for row in body['data']] == ids[::-1]
    flagged, commented, video = body['data']
    assert video['video']['id'] == world['post'].id and video['comment'] is None and video['state']['id'] == 1
    assert commented['comment']['id'] == reply.id and commented['comment']['video']['id'] == world['post'].id
    assert flagged['flaggedAccount']['id'] == world['author'].id and flagged['reason'] == 'This is spam'
    assert other not in [row['id'] for row in body['data']]
    oldest = call(world, 'get', '/api/v1/users/me/abuses?sort=createdAt').get_json()['data']
    assert [row['id'] for row in oldest] == ids
    one = call(world, 'get', f'/api/v1/users/me/abuses?id={ids[0]}').get_json()
    assert one['total'] == 1


def build_other_report(world):
    report = Report(reasons='x', description='x', type=0, reporter_id=world['author'].id,
                    suspect_user_id=world['person'].id)
    db.session.add(report)
    db.session.commit()
    return report.id


def test_my_reports_filter_by_state_and_hide_what_i_may_no_longer_read(world):
    reply = make_post_reply(world['post'], world['author'], 'rude')
    made = [_report(world, comment={'id': reply.id}).get_json()['abuse']['id'],
            _report(world, video={'id': world['post'].id}).get_json()['abuse']['id']]
    db.session.get(Report, made[0]).status = REPORT_STATE_RESOLVED
    # as app.shared.report.ignore_report leaves it
    db.session.get(Report, made[1]).status = REPORT_STATE_DISCARDED
    reply.deleted = True
    world['post'].deleted = True
    db.session.commit()
    accepted = call(world, 'get', '/api/v1/users/me/abuses?state=3').get_json()
    assert [row['id'] for row in accepted['data']] == [made[0]]
    assert accepted['data'][0]['state'] == {'id': 3, 'label': 'Accepted'} and accepted['data'][0]['comment'] is None
    rejected = call(world, 'get', '/api/v1/users/me/abuses?state=2').get_json()['data'][0]
    assert rejected['state']['id'] == 2 and rejected['video'] is None
    assert call(world, 'get', '/api/v1/users/me/abuses?state=1').get_json()['total'] == 0


def test_a_reports_messages_are_none_and_none_can_be_added(world):
    mine = _report(world, video={'id': world['post'].id}).get_json()['abuse']['id']
    theirs = build_other_report(world)
    assert call(world, 'get', f'/api/v1/abuses/{mine}/messages').get_json() == {'total': 0, 'data': []}
    assert call(world, 'get', f'/api/v1/abuses/{theirs}/messages').status_code == 404
    added = call(world, 'post', f'/api/v1/abuses/{mine}/messages', json={'message': 'hello'})
    assert added.status_code == 403 and added.get_json()['code'] == 'forbidden'
    assert call(world, 'post', f'/api/v1/abuses/{theirs}/messages', json={'message': 'x'}).status_code == 404
    assert call(world, 'delete', f'/api/v1/abuses/{mine}/messages/1').status_code == 404
