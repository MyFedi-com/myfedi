"""Polls from a Mastodon app: a status with a poll is a PieFed poll post (its options its choices, `multiple` its mode,
`expires_in` its end), a poll post's status carries Mastodon's Poll, and a vote (POST /api/v1/polls/:id/votes, by
the options' indexes) goes through the shared vote (app.shared.post.vote_for_poll)."""
from datetime import timedelta

import pytest

from app import db
from app.constants import COMMUNITY_KIND_MICROBLOGS, POST_TYPE_POLL
from app.mastodon import ids
from app.models import Poll, PollChoice, PollChoiceVote, Post, utcnow
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_user


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'pollster', local=True, with_keys=True)
    voter = make_user(None, 'pollvoter', local=True, with_keys=True)
    microblogs = make_community('microblogs')
    microblogs.kind = COMMUNITY_KIND_MICROBLOGS
    cooking = make_community('pollcooking')
    make_community_member(voter, cooking)
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write')
    theirs, _refresh = tokens.issue_token(registered, voter, 'read write')
    return {'me': me, 'voter': voter, 'cooking': cooking, 'token': access, 'theirs': theirs,
            'client': app.test_client()}


def _send(world, method, path, token=None, **kwargs):
    return getattr(world['client'], method)(path, headers={'Authorization': f"Bearer {token or world['token']}"},
                                            **kwargs)


def _made(response) -> Post:
    assert response.status_code == 200, response.get_data(as_text=True)
    return ids.find_status(response.get_json()['id'])


def test_a_status_with_a_poll_is_a_poll_post(world):
    response = _send(world, 'post', '/api/v1/statuses', json={
        'status': 'Pie or cake? !pollcooking@test.piefed.local',
        'poll': {'options': ['Pie', 'Cake'], 'expires_in': 3600, 'multiple': False}})
    post = _made(response)
    assert post.type == POST_TYPE_POLL and post.community_id == world['cooking'].id
    poll = db.session.get(Poll, post.id)
    assert poll.mode == 'single' and abs((poll.end_poll - utcnow()) - timedelta(hours=1)) < timedelta(minutes=1)
    assert [choice.choice_text for choice in sorted(poll.choices, key=lambda c: c.sort_order)] == ['Pie', 'Cake']
    shown = response.get_json()['poll']
    assert shown['id'] == str(post.id) and shown['multiple'] is False and shown['expired'] is False
    assert [option['title'] for option in shown['options']] == ['Pie', 'Cake']
    assert shown['votes_count'] == 0 and shown['voted'] is False and shown['own_votes'] == []


def test_a_form_encoded_poll_of_several_choices(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', data={
        'status': 'Which fillings?', 'poll[options][]': ['Apple', 'Cherry', 'Plum'], 'poll[expires_in]': '86400',
        'poll[multiple]': 'true'}))
    assert post.type == POST_TYPE_POLL and db.session.get(Poll, post.id).mode == 'multiple'


def test_a_vote_by_index_is_counted_and_shown(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Fillings? !pollcooking@test.piefed.local',
        'poll': {'options': ['Apple', 'Cherry', 'Plum'], 'expires_in': 3600, 'multiple': True}}))
    voted = _send(world, 'post', f'/api/v1/polls/{post.id}/votes', token=world['theirs'], json={'choices': ['0', 2]})
    assert voted.status_code == 200, voted.get_data(as_text=True)
    body = voted.get_json()
    assert body['voted'] is True and body['own_votes'] == [0, 2] and body['votes_count'] == 2
    assert [option['votes_count'] for option in body['options']] == [1, 0, 1] and body['voters_count'] == 1
    assert PollChoiceVote.query.filter_by(user_id=world['voter'].id, post_id=post.id).count() == 2
    read = _send(world, 'get', f'/api/v1/polls/{post.id}', token=world['theirs']).get_json()
    assert read == body
    status = _send(world, 'get', f'/api/v1/statuses/{ids.status_id(post)}', token=world['theirs']).get_json()
    assert status['poll']['own_votes'] == [0, 2]


def test_a_poll_once_ended_is_expired(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Ended? !pollcooking@test.piefed.local', 'poll': {'options': ['Yes', 'No'], 'expires_in': 3600}}))
    db.session.get(Poll, post.id).end_poll = utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert _send(world, 'get', f'/api/v1/polls/{post.id}').get_json()['expired'] is True


@pytest.mark.parametrize('poll', [
    {'options': ['Only one'], 'expires_in': 3600},
    {'options': [str(n) for n in range(11)], 'expires_in': 3600},
    {'options': ['x' * 51, 'y'], 'expires_in': 3600},
    {'options': ['A', ' '], 'expires_in': 3600},
    {'options': ['A', 'B'], 'expires_in': 60},
    {'options': ['A', 'B'], 'expires_in': 2629747},
    {'options': ['A', 'B'], 'expires_in': 'soon'},
    {'options': 'A, B', 'expires_in': 3600},
    'not a poll',
], ids=['one-option', 'eleven', 'long-option', 'blank-option', 'too-soon', 'too-late', 'expiry-text',
        'options-text', 'not-an-object'])
def test_what_cannot_be_a_poll_is_refused(world, poll):
    response = _send(world, 'post', '/api/v1/statuses', json={'status': 'A poll?', 'poll': poll})
    assert response.status_code == 422, response.get_data(as_text=True)
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_poll_takes_no_media_and_a_comment_no_poll(world):
    with_media = _send(world, 'post', '/api/v1/statuses', json={'status': 'Poll', 'media_ids': ['1'],
                                                                 'poll': {'options': ['A', 'B'], 'expires_in': 3600}})
    assert with_media.status_code == 422
    parent = _made(_send(world, 'post', '/api/v1/statuses', json={'status': 'Parent'}))
    reply = _send(world, 'post', '/api/v1/statuses', json={'status': 'Reply', 'in_reply_to_id': ids.status_id(parent),
                                                            'poll': {'options': ['A', 'B'], 'expires_in': 3600}})
    assert reply.status_code == 422 and parent.reply_count == 0


def test_votes_that_cannot_be_counted_are_refused(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Single? !pollcooking@test.piefed.local', 'poll': {'options': ['A', 'B'], 'expires_in': 3600}}))
    for body in ({'choices': [5]}, {'choices': []}, {'choices': 'A'}, {'choices': ['x']}, {'choices': [0, 1]}):
        response = _send(world, 'post', f'/api/v1/polls/{post.id}/votes', token=world['theirs'], json=body)
        assert response.status_code == 422, (body, response.get_data(as_text=True))
    assert PollChoiceVote.query.filter_by(post_id=post.id).count() == 0
    assert _send(world, 'post', '/api/v1/polls/99999999/votes', json={'choices': [0]}).status_code == 404
    assert _send(world, 'get', '/api/v1/polls/99999999').status_code == 404
    assert _send(world, 'get', '/api/v1/polls/x').status_code == 404
    plain = _made(_send(world, 'post', '/api/v1/statuses', json={'status': 'No poll here'}))
    assert _send(world, 'get', f'/api/v1/polls/{plain.id}').status_code == 404
    assert _send(world, 'get', f"/api/v1/statuses/{ids.status_id(plain)}").get_json()['poll'] is None


def test_an_ended_poll_takes_no_vote(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Over? !pollcooking@test.piefed.local', 'poll': {'options': ['A', 'B'], 'expires_in': 3600}}))
    db.session.get(Poll, post.id).end_poll = utcnow() - timedelta(minutes=1)
    db.session.commit()
    response = _send(world, 'post', f'/api/v1/polls/{post.id}/votes', token=world['theirs'], json={'choices': [0]})
    assert response.status_code == 422 and PollChoice.query.filter_by(post_id=post.id).first().num_votes == 0


def test_a_reader_signed_out_is_told_no_votes_of_theirs_and_a_poll_post_without_its_poll_shows_none(world):
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Public? !pollcooking@test.piefed.local', 'poll': {'options': ['A', 'B'], 'expires_in': 3600}}))
    anonymous = world['client'].get(f'/api/v1/polls/{post.id}').get_json()
    assert 'voted' not in anonymous and 'own_votes' not in anonymous and anonymous['options'][0]['title'] == 'A'
    db.session.delete(db.session.get(Poll, post.id))
    db.session.commit()
    assert _send(world, 'get', f'/api/v1/statuses/{ids.status_id(post)}').get_json()['poll'] is None


def test_a_poll_is_listed_in_a_timeline_with_its_poll(world):
    """The Owner (2026-12-26, C2S stage 28): the shared keyset listing lists polls, so a Mastodon app's timelines
    show them too; it used to leave every poll out."""
    post = _made(_send(world, 'post', '/api/v1/statuses', json={
        'status': 'Pie or cake? !pollcooking@test.piefed.local',
        'poll': {'options': ['Pie', 'Cake'], 'expires_in': 3600, 'multiple': False}}))
    listed = _send(world, 'get', '/api/v1/timelines/public', token=world['theirs']).get_json()
    shown = [status for status in listed if status['id'] == ids.status_id(post)]
    assert len(shown) == 1 and [option['title'] for option in shown[0]['poll']['options']] == ['Pie', 'Cake']
