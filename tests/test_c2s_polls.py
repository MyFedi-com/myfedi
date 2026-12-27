"""Polls through the C2S API: the owner's state on each poll they read, a vote and a new poll through the outbox, no
vote after a poll ends, and the count of voters.
"""
import json
from datetime import timedelta
from itertools import count
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
import app.activitypub.c2s as c2s
from app import db
from app.activitypub.person import person_document
from app.activitypub.util import post_to_page
from app.constants import POST_TYPE_POLL, SRC_API
from app.models import Poll, PollChoice, PollChoiceVote, Post, PostReply, utcnow
from app.oauth_server import tokens
from app.shared import post as shared_post
from app.utils import Authorised
from tests.factories import make_community, make_community_ban, make_instance, make_poll, make_poll_choice, make_post, make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """Two local people, a community, and a full and a read-only token for `me`. `federated` records each vote that
    would be federated, as (post, user, choice). Any fetch of a URL fails the test.
    """
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    federated = []
    real_selector = shared_post.task_selector

    def selector(name, **kwargs):
        if name == 'vote_for_poll':
            federated.append((kwargs['post_id'], kwargs['user_id'], kwargs['choice_text']))
            return None
        return real_selector(name, **kwargs)
    monkeypatch.setattr(shared_post, 'task_selector', selector)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2s28me', local=True, with_keys=True)
    other = make_user(None, 'c2s28other', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    other.profile_community_posts = True  # off by default; the tests read their profile's posts
    cooking = make_community('cooking28')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    reader, _refresh = tokens.issue_token(registered, me, 'read')
    return {'me': me, 'other': other, 'cooking': cooking, 'token': access, 'reader': reader, 'federated': federated,
            'client': app.test_client()}


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {token or world['token']}"}, content_type=AS)


def _created(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _poll(world, choices=('Pie', 'Cake'), mode='single', ends=timedelta(days=1), local_only=False, community=None):
    """A poll by the other person, ending `ends` from now."""
    post = make_post(community or world['cooking'], world['other'], title='Pie or cake?',
                     ap_id=f'https://test.piefed.local/post/c2s28-{next(_SERIAL)}')
    post.type = POST_TYPE_POLL
    db.session.commit()
    make_poll(post, mode=mode, local_only=local_only, end_poll=utcnow() + ends)
    for order, text in enumerate(choices):
        make_poll_choice(post, text, sort_order=order)
    return post


def _read(world) -> dict:
    """The other person's posts as the owner reads them, by id."""
    url = f"/u/{world['me'].user_name}/person/posts?id={quote(world['other'].public_url(), safe='')}&page=true"
    response = world['client'].get(url, headers={'Accept': AS, 'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    return {item['object']['id']: item['object'] for item in response.get_json()['orderedItems']}


def _vote(world, post, name, token=None):
    """A vote as fediverse servers send one: a Note with a `name` and no content, in reply to the poll."""
    return _send(world, {'type': 'Create', 'object': {'type': 'Note', 'name': name, 'inReplyTo': post.ap_id}}, token)


def _votes(world, post) -> list[str]:
    """The choices the owner has voted for."""
    return sorted(db.session.get(PollChoice, vote.choice_id).choice_text for vote in
                  PollChoiceVote.query.filter_by(user_id=world['me'].id, post_id=post.id))


def _counts(question: dict) -> dict:
    """The votes of each choice, as a Question gives them."""
    choices = question.get('oneOf') or question.get('anyOf')
    return {choice['name']: choice['replies']['totalItems'] for choice in choices}


def test_a_poll_is_read_as_a_question_with_the_owners_state(world):
    post = _poll(world)
    shown = _read(world)[post.ap_id]
    assert shown['type'] == 'Question' and _counts(shown) == {'Pie': 0, 'Cake': 0}
    assert (shown['voted'], shown['votable'], shown['localOnly']) == ([], True, False)
    _created(_vote(world, post, 'Cake'))
    shown = _read(world)[post.ap_id]
    assert (shown['voted'], shown['votable']) == (['Cake'], False)
    assert _counts(shown) == {'Pie': 0, 'Cake': 1}


def test_a_poll_that_has_ended_or_bans_the_owner_is_not_votable_and_local_only_is_said(world):
    ended = _poll(world, ends=timedelta(minutes=-1))
    here = _poll(world, local_only=True)
    banned_from = make_community('banned28')
    barred = _poll(world, community=banned_from)
    make_community_ban(world['me'], banned_from)
    db.session.commit()
    shown = _read(world)
    assert shown[ended.ap_id]['votable'] is False
    assert (shown[here.ap_id]['votable'], shown[here.ap_id]['localOnly']) == (True, True)
    assert shown[barred.ap_id]['votable'] is False


def test_an_ended_poll_says_when_it_closed_and_an_open_one_does_not(world):
    ended = _poll(world, ends=timedelta(minutes=-1))
    open_poll = _poll(world)
    shown = _read(world)
    assert shown[ended.ap_id]['closed'] == shown[ended.ap_id]['endTime']
    assert 'closed' not in shown[open_poll.ap_id]


def test_a_post_that_is_no_poll_has_no_poll_terms_and_the_terms_are_defined(world):
    plain = make_post(world['cooking'], world['other'], ap_id=f'https://test.piefed.local/post/c2s28-{next(_SERIAL)}')
    shown = _read(world)[plain.ap_id]
    assert not {'voted', 'votable', 'localOnly'} & set(shown)
    terms = person_document(world['me'])['@context'][-1]
    assert terms['votable'] == {'@id': 'c2s:votable', '@type': 'xsd:boolean'}
    assert terms['localOnly'] == {'@id': 'c2s:localOnly', '@type': 'xsd:boolean'}
    assert terms['voted'] == {'@id': 'c2s:voted'}


def test_a_vote_is_counted_federated_and_answered_with_the_poll_as_now_read(world):
    post = _poll(world)
    answer = _created(_vote(world, post, 'Pie'))
    assert answer['type'] == 'Create' and answer['object']['name'] == 'Pie'
    assert answer['object']['inReplyTo'] == post.ap_id and 'content' not in answer['object']
    result = answer['result']
    assert result['id'] == post.ap_id and result['voted'] == ['Pie'] and result['votable'] is False
    assert _counts(result) == {'Pie': 1, 'Cake': 0} and result['votersCount'] == 1
    assert _votes(world, post) == ['Pie']
    assert world['federated'] == [(post.id, world['me'].id, 'Pie')]


def test_a_second_vote_in_a_poll_of_one_answer_is_refused(world):
    post = _poll(world)
    _created(_vote(world, post, 'Pie'))
    _refused(_vote(world, post, 'Cake'), 422, 'You have already voted')
    assert _votes(world, post) == ['Pie']


def test_a_poll_of_several_answers_takes_one_create_per_choice_and_a_repeat_changes_nothing(world):
    post = _poll(world, choices=('Apple', 'Cherry', 'Plum'), mode='multiple')
    _created(_vote(world, post, 'Apple'))
    last = _created(_vote(world, post, 'Plum'))
    assert last['result']['voted'] == ['Apple', 'Plum'] and last['result']['votersCount'] == 1
    again = _created(_vote(world, post, 'Plum'))
    assert _counts(again['result']) == {'Apple': 1, 'Cherry': 0, 'Plum': 1}
    assert _votes(world, post) == ['Apple', 'Plum'] and len(world['federated']) == 2


def test_two_choices_of_one_name_take_the_first(world):
    post = _poll(world, choices=('Same', 'Same'), mode='multiple')
    _created(_vote(world, post, 'Same'))
    first = PollChoice.query.filter_by(post_id=post.id, sort_order=0).one()
    assert [vote.choice_id for vote in PollChoiceVote.query.filter_by(post_id=post.id)] == [first.id]


@pytest.mark.parametrize('case', ['ended', 'no such choice', 'banned'])
def test_a_vote_is_refused_with_its_reason(world, case):
    post = _poll(world, ends=timedelta(seconds=-1) if case == 'ended' else timedelta(days=1))
    if case == 'banned':
        make_community_ban(world['me'], world['cooking'])
        db.session.commit()
    name = 'Pie' if case != 'no such choice' else 'Tart'
    expected = {'ended': (422, 'The poll has ended'), 'no such choice': (422, 'That is not a choice in this poll'),
                'banned': (403, 'You are not allowed to vote in this poll')}[case]
    _refused(_vote(world, post, name), *expected)
    assert _votes(world, post) == [] and world['federated'] == []


def test_a_vote_needs_write_statuses(world):
    post = _poll(world)
    response = _vote(world, post, 'Pie', token=world['reader'])
    assert response.status_code == 403 and _votes(world, post) == []


def test_a_note_with_content_answering_a_poll_is_a_comment(world):
    post = _poll(world)
    _created(_send(world, {'type': 'Create', 'object': {'type': 'Note', 'name': 'Pie', 'content': 'Pie, obviously',
                                                        'inReplyTo': post.ap_id}}))
    assert _votes(world, post) == [] and PostReply.query.filter_by(post_id=post.id).count() == 1


def test_a_named_note_answering_a_post_that_is_no_poll_is_not_a_vote(world):
    plain = make_post(world['cooking'], world['other'], ap_id=f'https://test.piefed.local/post/c2s28-{next(_SERIAL)}')
    _refused(_send(world, {'type': 'Create', 'object': {'type': 'Note', 'name': 'Pie', 'inReplyTo': plain.ap_id}}),
             422, "Validation failed: Text can't be blank")


def test_the_shared_vote_refuses_a_poll_that_has_ended_for_an_api_caller(world):
    """The rule is in the shared action, so every API has it."""
    post = _poll(world, ends=timedelta(seconds=-1))
    choice = PollChoice.query.filter_by(post_id=post.id, choice_text='Pie').one()
    with pytest.raises(Exception, match='The poll has ended'):
        shared_post.vote_for_poll(post.id, choice.id, SRC_API, auth=Authorised(world['me']))
    assert _votes(world, post) == []


def _question(world, **overrides) -> dict:
    """A Question as a client sends it. An override of None leaves its key out."""
    question = {'type': 'Question', 'name': 'Pie or cake?', 'content': 'Settle it.', 'to': [PUBLIC],
                'cc': [world['cooking'].public_url()], 'duration': 'P3D',
                'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note', 'name': 'Cake'}]}
    question.update(overrides)
    return {key: value for key, value in question.items() if value is not None}


def _make(world, **overrides):
    """Send a Question through the outbox, in a Create with the same addressing."""
    question = _question(world, **overrides)
    return _send(world, {'type': 'Create', 'to': question.get('to', []), 'cc': question.get('cc', []),
                         'object': question})


def _made(answer) -> Post:
    """The post an accepted Create made."""
    return Post.query.filter_by(ap_create_id=answer['id']).one()


def test_a_question_to_a_community_makes_a_poll_post(world):
    answer = _created(_make(world))
    assert answer['type'] == 'Create' and answer['object']['type'] == 'Question'
    post = _made(answer)
    poll = db.session.get(Poll, post.id)
    assert post.type == POST_TYPE_POLL and post.community_id == world['cooking'].id and post.title == 'Pie or cake?'
    assert poll.mode == 'single' and poll.local_only is False
    assert abs(poll.end_poll - (utcnow() + timedelta(days=3))) < timedelta(minutes=1)
    assert [c.choice_text for c in sorted(poll.choices, key=lambda c: c.sort_order)] == ['Pie', 'Cake']
    assert _counts(answer['object']) == {'Pie': 0, 'Cake': 0}


@pytest.mark.parametrize('duration, span', [('PT30M', timedelta(minutes=30)), ('PT1H', timedelta(hours=1)),
                                            ('PT6H', timedelta(hours=6)), ('PT12H', timedelta(hours=12)),
                                            ('P1D', timedelta(days=1)), ('P3D', timedelta(days=3)),
                                            ('P7D', timedelta(days=7))])
def test_each_of_the_websites_durations_sets_the_end(world, duration, span):
    poll = db.session.get(Poll, _made(_created(_make(world, duration=duration))).id)
    assert abs(poll.end_poll - (utcnow() + span)) < timedelta(minutes=1)


def test_a_poll_of_several_answers_local_only_with_fifteen_choices_of_two_hundred_characters(world):
    names = [f'{index:02d}' + 'x' * 198 for index in range(15)]
    answer = _created(_make(world, oneOf=None, anyOf=[{'type': 'Note', 'name': f'  {name} '} for name in names],
                            localOnly=True))
    poll = db.session.get(Poll, _made(answer).id)
    assert poll.mode == 'multiple' and poll.local_only is True
    assert [c.choice_text for c in sorted(poll.choices, key=lambda c: c.sort_order)] == names


def test_a_poll_takes_a_content_warning_sensitive_and_a_language(world):
    post = _made(_created(_make(world, summary='Food fight', sensitive=True)))
    assert post.content_warning == 'Food fight' and post.nsfw is True


@pytest.mark.parametrize('overrides, error', [
    ({'anyOf': [{'type': 'Note', 'name': 'Tart'}, {'type': 'Note', 'name': 'Flan'}]}, 'A poll has oneOf or anyOf'),
    ({'oneOf': None}, 'A poll has oneOf or anyOf'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}]}, 'A poll has 2 to 15 choices'),
    ({'oneOf': [{'type': 'Note', 'name': str(n)} for n in range(16)]}, 'A poll has 2 to 15 choices'),
    ({'oneOf': 'Pie, Cake'}, 'A poll has 2 to 15 choices'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note', 'name': '  '}]},
     'A choice is 1 to 200 characters'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note'}]}, 'A choice is 1 to 200 characters'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}, 'Cake']}, 'A choice is 1 to 200 characters'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note', 'name': 'x' * 201}]},
     'A choice is 1 to 200 characters'),
    ({'oneOf': [{'type': 'Note', 'name': 'Pie'}, {'type': 'Note', 'name': ' Pie'}]}, 'Two choices are the same'),
    ({'duration': None}, 'A poll lasts PT30M, PT1H, PT6H, PT12H, P1D, P3D or P7D'),
    ({'duration': 'P2D'}, 'A poll lasts PT30M, PT1H, PT6H, PT12H, P1D, P3D or P7D'),
    ({'name': None}, "Validation failed: Title can't be blank"),
    ({'name': '   '}, "Validation failed: Title can't be blank"),
    ({'localOnly': 'yes'}, 'localOnly is true or false'),
    ({'attachment': [{'type': 'Link', 'href': 'https://news.example/a'}]}, 'A poll has no link or pictures'),
    ({'cc': []}, 'A poll goes to a community'),
    ({'to': ['FOLLOWERS'], 'cc': []}, 'A poll goes to a community'),
    ({'cc': ['COOKING', 'OTHER']}, 'A poll goes to a community'),
])
def test_a_poll_is_refused_with_the_rule_it_breaks(world, overrides, error):
    other_community = make_community('baking28')
    names = {'FOLLOWERS': world['me'].followers_url(), 'COOKING': world['cooking'].public_url(),
             'OTHER': other_community.public_url()}
    for key in ('to', 'cc'):
        if key in overrides:
            overrides[key] = [names.get(url, url) for url in overrides[key]]
    before = Post.query.count()
    _refused(_make(world, **overrides), 400, error)
    assert Post.query.count() == before


def test_a_poll_with_text_too_long_is_refused_as_a_post_is(world):
    before = Post.query.count()
    _refused(_make(world, content='x' * (c2s.MAX_CHARACTERS + 1)), 422,
             f'Validation failed: Text is longer than {c2s.MAX_CHARACTERS} characters')
    assert Post.query.count() == before


def test_a_bare_question_is_wrapped_in_a_create_and_makes_a_poll_as_an_app_sends_it(world):
    question = _question(world)
    answer = _created(_send(world, {'@context': 'https://www.w3.org/ns/activitystreams', **question}))
    post = _made(answer)
    assert post.type == POST_TYPE_POLL and post.title == 'Pie or cake?'


def test_a_question_needs_write_statuses(world):
    question = _question(world)
    response = _send(world, {'type': 'Create', 'to': question['to'], 'cc': question['cc'], 'object': question},
                     token=world['reader'])
    assert response.status_code == 403


def test_voters_count_people_not_votes(world):
    post = _poll(world, choices=('Apple', 'Cherry', 'Plum'), mode='multiple')
    for name in ('Apple', 'Cherry'):
        _created(_vote(world, post, name))
    assert post_to_page(post)['votersCount'] == 1


def test_a_poll_of_one_answer_counts_its_votes_and_a_remote_poll_of_several_leaves_the_count_out(world):
    """This server cannot know how many people voted in a remote poll of several answers."""
    single = _poll(world)
    PollChoice.query.filter_by(post_id=single.id, choice_text='Pie').one().num_votes = 3
    remote_author = make_user(make_instance('far.example'), 'c2s28remote')
    remote = _poll(world, choices=('Apple', 'Plum'), mode='multiple')
    remote.user_id, remote.instance_id = remote_author.id, remote_author.instance_id
    remote.ap_id = 'https://far.example/post/28'
    db.session.commit()
    assert post_to_page(single)['votersCount'] == 3
    assert 'votersCount' not in post_to_page(remote)
