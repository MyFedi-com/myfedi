"""The ActivityPub client-to-server API, stage 1 (spec docs/superpowers/specs/2026-12-18-c2s-api-design.md): the
actor names the OAuth endpoints (§1); a person's client posts activities to their outbox (§2) and reads it widened
(§3); every write goes through the shared actions, and nothing named is ever fetched (§5)."""
import json
from itertools import count

import pytest

import app.activitypub.actor as activitypub_actor
import app.activitypub.actor_lookup as actor_lookup
import app.activitypub.c2s as c2s
from app import db
from app.activitypub.person import person_document
from app.constants import COMMUNITY_KIND_MICROBLOGS, CONTENT_WARNING_MAX, POST_STATUS_REVIEWING, VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.models import ActivityPubLog, ChatMessage, CommunityMember, Language, Post, PostReply, PostReplyVote, PostVote, \
    UserFollower
from app.oauth_server import tokens
from tests.factories import make_community, make_community_ban, make_community_member, make_post, \
    make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    # C3: nothing named in an activity is ever fetched; any attempt fails the test
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    monkeypatch.setattr('app.shared.new_content.get_request', no_fetch)
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2sme', local=True, with_keys=True)
    other = make_user(None, 'c2sother', local=True, with_keys=True)
    for person in (me, other):   # as registration stores a local account's URL, which find_actor_by_url reads
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    microblogs = make_community('microblogs')
    microblogs.kind = COMMUNITY_KIND_MICROBLOGS
    cooking = make_community('cooking')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'other': other, 'microblogs': microblogs, 'cooking': cooking, 'app': registered,
            'token': access, 'client': app.test_client(), 'flask': app}


def _outbox(user) -> str:
    return f'/u/{user.user_name}/outbox'


def _post(world, body, token=None, user=None, content_type=AS):
    headers = {'Authorization': f"Bearer {token or world['token']}"}
    data = body if isinstance(body, (str, bytes)) else json.dumps(body)
    return world['client'].post(_outbox(user or world['me']), data=data, headers=headers, content_type=content_type)


def _get(world, path, token=None, scheme='Bearer'):
    headers = {'Accept': AS}
    if token is not None:
        headers['Authorization'] = f'{scheme} {token}'
    return world['client'].get(path, headers=headers)


def _created(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    assert response.headers['Location'] == response.get_json()['id']
    assert response.mimetype == AS
    return response.get_json()


def _note(content='Baked a pie today. It was good.', **fields) -> dict:
    return {'type': 'Note', 'source': {'content': content, 'mediaType': 'text/markdown'}, **fields}


def _comment(post, author) -> PostReply:
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/c2s{next(_SERIAL)}'
    db.session.commit()
    return reply


def _their_post(world, community=None, author=None) -> Post:
    return make_post(community or world['cooking'], author or world['other'],
                     ap_id=f'https://test.piefed.local/post/c2s{next(_SERIAL)}')


# ------------------------------------------------------------------------------------------------------------ §1


def test_a_person_names_the_oauth_endpoints_of_their_domain(world):
    endpoints = person_document(world['me'])['endpoints']
    assert endpoints['oauthAuthorizationEndpoint'] == 'https://test.piefed.local/oauth/authorize'
    assert endpoints['oauthTokenEndpoint'] == 'https://test.piefed.local/oauth/token'
    assert endpoints['sharedInbox'] == 'https://test.piefed.local/inbox'


# --------------------------------------------------------------------------------------------- §2.3 Create


def test_a_bare_public_note_is_wrapped_in_a_create_and_is_a_microblog_post(world):
    activity = _created(_post(world, _note(to=[PUBLIC], id='https://evil.example/mine', published='1999-01-01')))
    assert activity['type'] == 'Create' and activity['actor'] == world['me'].public_url()
    post = Post.query.filter_by(user_id=world['me'].id).one()
    assert post.community_id == world['microblogs'].id and post.visibility == VISIBILITY_PUBLIC
    assert post.title == 'Baked a pie today' and post.body == 'Baked a pie today. It was good.'
    assert activity['id'] != 'https://evil.example/mine' and activity['object']['id'] == post.ap_id
    assert post.ap_create_id == activity['id']
    served = _get(world, activity['id'].replace('https://test.piefed.local', ''))   # §2.5: Location resolves
    assert served.status_code == 200 and served.get_json()['type'] == 'Create'
    assert served.get_json()['object']['id'] == post.ap_id
    listed = _get(world, _outbox(world['me'])).get_json()['orderedItems']   # added to the outbox (§6)
    assert [item['id'] for item in listed] == [activity['id']]


def test_a_create_activity_is_taken_as_it_comes(world):
    body = {'type': 'Create', 'actor': world['me'].public_url(), 'to': [PUBLIC],
            'object': _note('A pie.', attributedTo=world['me'].public_url())}
    _created(_post(world, body))
    assert Post.query.filter_by(user_id=world['me'].id).one().community_id == world['microblogs'].id


def test_a_note_to_a_community_is_a_post_there_titled_by_its_name(world):
    _created(_post(world, {'type': 'Page', 'name': '  Best   crust ', 'content': '<p>Tips <b>please</b></p><p>a<br>b</p>',
                           'to': [world['cooking'].public_url()], 'cc': [PUBLIC], 'summary': ' cw ',
                           'sensitive': True}))
    post = Post.query.filter_by(user_id=world['me'].id).one()
    assert post.community_id == world['cooking'].id and post.title == 'Best crust'
    assert post.body == 'Tips please\n\na\nb' and post.content_warning == 'cw' and post.nsfw is True
    assert post.visibility == VISIBILITY_PUBLIC


def test_a_content_warning_is_at_most_the_websites_length(world):
    too_long = 'w' * (CONTENT_WARNING_MAX + 1)
    response = _post(world, _note(summary=too_long, to=[PUBLIC]))
    assert (response.status_code, response.get_json()) == (
        422, {'error': f'Validation failed: Content warning is longer than {CONTENT_WARNING_MAX} characters'})
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0
    _created(_post(world, _note(summary=f'  {too_long[1:]}  ', to=[PUBLIC])))   # the limit itself, once trimmed
    assert Post.query.filter_by(user_id=world['me'].id).one().content_warning == too_long[1:]


def test_a_note_to_two_communities_is_refused(world):
    other = make_community('baking')
    db.session.commit()
    response = _post(world, _note(to=[world['cooking'].public_url(), other.public_url()]))
    assert response.status_code == 422 and Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_reply_is_a_comment_on_the_post_or_under_the_comment(world):
    post = _their_post(world)
    _created(_post(world, _note('Lovely', inReplyTo=post.ap_id)))
    top = PostReply.query.filter_by(user_id=world['me'].id).one()
    assert top.post_id == post.id and top.parent_id is None
    comment = _comment(post, world['other'])
    activity = _created(_post(world, _note('Agreed', inReplyTo={'id': comment.ap_id})))
    nested = PostReply.query.filter_by(user_id=world['me'].id, parent_id=comment.id).one()
    assert nested.ap_create_id == activity['id']


def test_a_followers_only_note_is_for_followers_and_its_owner_sees_it(world):
    activity = _created(_post(world, _note('Just for you.', to=[world['me'].followers_url()])))
    post = Post.query.filter_by(user_id=world['me'].id).one()
    assert post.visibility == VISIBILITY_FOLLOWERS and post.community_id == world['microblogs'].id
    assert PUBLIC not in activity['to'] + activity['cc']
    assert _get(world, _outbox(world['me'])).get_json()['totalItems'] == 0   # the public outbox: not there
    own = _get(world, _outbox(world['me']), world['token'])
    assert own.status_code == 200 and own.headers['Cache-Control'] == 'private, no-store'
    item = own.get_json()['orderedItems'][0]
    assert item['id'] == activity['id'] and PUBLIC not in item['to'] + item['cc']
    assert _get(world, activity['id'].replace('https://test.piefed.local', '')).status_code == 404


def test_a_note_to_one_person_is_a_direct_message(world):
    world['me'].created = world['me'].created.replace(year=2020)   # a new account may not message yet
    db.session.commit()
    activity = _created(_post(world, _note('Hello there', to=[world['other'].public_url()],
                                           bcc=[world['other'].public_url()])))
    message = ChatMessage.query.filter_by(sender_id=world['me'].id).one()
    assert message.body == 'Hello there' and activity['object']['id'] == message.ap_id
    assert 'bcc' not in activity and activity['to'] == [world['other'].public_url()]
    logged = ActivityPubLog.query.filter_by(activity_id=activity['id']).one()
    assert logged.direction == 'out' and logged.activity_type == 'Create'


@pytest.mark.parametrize('recipients', ['unknown', 'two', 'person-and-unknown', 'only-me', 'nobody'])
def test_a_direct_message_needs_exactly_one_known_person(world, recipients):
    third = make_user(None, 'c2sthird', local=True)
    db.session.commit()
    to = {'unknown': ['https://far.example/u/nobody'],
          'two': [world['other'].public_url(), third.public_url()],
          'person-and-unknown': [world['other'].public_url(), 'https://far.example/u/nobody'],
          'only-me': [world['me'].public_url()], 'nobody': []}[recipients]
    response = _post(world, _note(to=to))
    assert response.status_code == 422
    assert ChatMessage.query.count() == 0 and Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_direct_message_to_a_hidden_person_is_refused_as_unknown(world, monkeypatch):
    monkeypatch.setattr('app.reads.users.hidden_here', lambda person, signed_in: True)   # off its own domain, say
    assert _post(world, _note(to=[world['other'].public_url()])).status_code == 422


def test_a_new_account_may_not_message_yet(world):
    response = _post(world, _note(to=[world['other'].public_url()]))   # the shared rule, unskipped
    assert response.status_code == 403 and ChatMessage.query.count() == 0


def test_a_direct_message_the_recipient_refuses_keeps_its_status(world, monkeypatch):
    def refused(recipient, text, files):
        raise c2s.DirectRefused('This person does not take messages', 403)
    monkeypatch.setattr(c2s, 'write_direct_to', refused)
    response = _post(world, _note(to=[world['other'].public_url()]))
    assert response.status_code == 403 and 'messages' in response.get_json()['error']


@pytest.mark.parametrize('body', [
    {'type': 'Create', 'object': 'https://test.piefed.local/post/1'},
    {'type': 'Create', 'object': {'type': 'Image'}},
    _note('   ', to=[PUBLIC]),
    _note('x' * 5001, to=[PUBLIC]),
    {'type': 'Note', 'to': [PUBLIC]},
    {'type': 'Note', 'content': 5, 'to': [PUBLIC]},
    {'type': 'Note', 'contentMap': {'en': 'a', 'fr': 'b'}, 'to': [PUBLIC]},
], ids=['object-is-a-link', 'not-a-note', 'blank', 'too-long', 'no-content', 'content-not-text', 'two-languages'])
def test_what_cannot_be_created_is_refused(world, body):
    response = _post(world, body)
    assert response.status_code == 422 and 'error' in response.get_json()
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_content_map_gives_the_text_and_the_language(world):
    db.session.add(Language(code='fr', name='French'))
    db.session.commit()
    _created(_post(world, {'type': 'Note', 'contentMap': {'FR': '<p>Une tarte.</p>'}, 'to': [PUBLIC]}))
    post = Post.query.filter_by(user_id=world['me'].id).one()
    assert post.body == 'Une tarte.' and post.language.code == 'fr'


def test_an_unknown_language_is_the_sites(world):
    _created(_post(world, {'type': 'Note', 'contentMap': {'zz': 'Pie.'}, 'source': {'mediaType': 'text/html'},
                           'to': [PUBLIC]}))
    assert Post.query.filter_by(user_id=world['me'].id).one().body == 'Pie.'


def test_a_reply_to_what_the_person_may_not_read_is_refused_as_unknown(world):
    post = _their_post(world)
    post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    assert _post(world, _note('hi', inReplyTo=post.ap_id)).status_code == 422
    assert _post(world, _note('hi', inReplyTo='https://far.example/post/1')).status_code == 422
    assert PostReply.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_person_banned_from_a_community_cannot_post_or_comment_there(world):
    make_community_ban(world['me'], world['cooking'])
    db.session.commit()
    assert _post(world, _note(to=[world['cooking'].public_url()])).status_code in (403, 422)
    assert _post(world, _note('hi', inReplyTo=_their_post(world).ap_id)).status_code in (403, 422)
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0
    assert PostReply.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_person_whose_posts_are_reviewed_still_goes_to_the_queue(world):
    world['me'].ban_posts = True   # the shared action decides; C2S skips nothing
    db.session.commit()
    _created(_post(world, _note(to=[world['cooking'].public_url()])))
    post = Post.query.filter_by(user_id=world['me'].id).one()
    assert post.status == POST_STATUS_REVIEWING
    assert _get(world, c2s.create_activity_of(post)['id'].replace('https://test.piefed.local', '')).status_code \
        == 404


# ------------------------------------------------------------------------------------------- §2.1 who may post


def test_no_token_or_a_bad_one_is_401(world):
    assert world['client'].post(_outbox(world['me']), data=json.dumps(_note(to=[PUBLIC])),
                                content_type=AS).status_code == 401
    assert _post(world, _note(to=[PUBLIC]), token='nonsense').status_code == 401  # noqa: S106 -- a made-up token


def test_another_persons_outbox_is_403_and_nobodys_404(world):
    assert _post(world, _note(to=[PUBLIC]), user=world['other']).status_code == 403
    response = world['client'].post('/u/nobody_here/outbox', data='{}', content_type=AS,
                                    headers={'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 404
    assert Post.query.count() == Post.query.filter(Post.user_id != world['me'].id).count()


def test_an_apps_own_token_is_422(world):
    app_token, _refresh = tokens.issue_token(world['app'], None, 'read')
    assert _post(world, _note(to=[PUBLIC]), token=app_token).status_code == 422


@pytest.mark.parametrize('scope, body', [
    ('read', _note(to=[PUBLIC])),
    ('write:favourites', _note(to=[PUBLIC])),
    ('write:statuses', {'type': 'Like', 'object': 'https://test.piefed.local/post/1'}),
    ('write:statuses', {'type': 'Follow', 'object': 'https://test.piefed.local/c/cooking'}),
    ('write:statuses', {'type': 'Undo', 'object': {'type': 'Follow', 'object': 'https://x.example/c/a'}}),
], ids=['read-only', 'favourites-for-create', 'statuses-for-like', 'statuses-for-follow', 'statuses-for-undo'])
def test_a_token_without_the_scope_is_refused_before_anything_is_written(world, scope, body):
    narrow, _refresh = tokens.issue_token(world['app'], world['me'], scope)
    response = _post(world, body, token=narrow)
    assert response.status_code == 403 and 'insufficient_scope' in response.headers['WWW-Authenticate']
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0
    assert PostVote.query.count() == 0 and CommunityMember.query.filter_by(user_id=world['me'].id).count() == 0


@pytest.mark.parametrize('body', [
    _note(to=[PUBLIC], attributedTo='https://test.piefed.local/u/c2sother'),
    {'type': 'Create', 'actor': 'https://test.piefed.local/u/c2sother', 'object': _note(), 'to': [PUBLIC]},
    {'type': 'Create', 'actor': {'id': 'https://test.piefed.local/u/c2sother'}, 'object': _note()},
    {'type': 'Create', 'object': _note(attributedTo=['https://test.piefed.local/u/c2sme']), 'to': [PUBLIC]},
    {'type': 'Like', 'actor': 5, 'object': 'https://test.piefed.local/post/1'},
    {'type': 'Undo', 'object': {'type': 'Like', 'actor': 'https://test.piefed.local/u/c2sother',
                                'object': 'https://test.piefed.local/post/1'}},
], ids=['note-of-another', 'create-by-another', 'actor-as-object', 'attributed-to-a-list', 'actor-not-a-url',
        'undo-of-anothers'])
def test_a_body_naming_another_actor_is_403(world, body):
    assert _post(world, body).status_code == 403
    assert Post.query.filter_by(user_id=world['me'].id).count() == 0


def test_the_owners_own_actor_is_fine_in_any_case(world):
    body = {'type': 'Create', 'actor': world['me'].public_url().upper(), 'object': _note(), 'to': [PUBLIC]}
    _created(_post(world, body))


def test_the_wrong_media_type_is_415_and_a_body_not_an_object_400(world):
    assert _post(world, _note(to=[PUBLIC]), content_type='application/json').status_code == 415
    assert _post(world, '[1, 2]').status_code == 400
    assert _post(world, 'not json').status_code == 400
    assert _post(world, _note(to=[PUBLIC]), content_type='application/ld+json; profile="https://www.w3.org/ns/'
                                                         'activitystreams"').status_code == 201


@pytest.mark.parametrize('kind', ['Move', None])   # Update: C2S stage 10; Block: stage 12; Announce: stage 22, their own test files
def test_an_activity_type_not_in_stage_1_is_422_with_nothing_done(world, kind):
    response = _post(world, {'type': kind, 'object': _their_post(world).ap_id})
    assert response.status_code == 422 and response.get_json()['error'] == 'unsupported activity'


def test_an_unexpected_fault_is_500_with_no_text(world, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('internal detail')
    monkeypatch.setattr(c2s.shared_post, 'make_post', broken)
    response = _post(world, _note(to=[PUBLIC]))
    assert response.status_code == 500 and 'internal' not in response.get_data(as_text=True)


# --------------------------------------------------------------------------------------- Like, Dislike, Undo


def _vote_of(world, row):
    model, column = (PostVote, 'post_id') if isinstance(row, Post) else (PostReplyVote, 'post_reply_id')
    vote = model.query.filter_by(user_id=world['me'].id, **{column: row.id}).first()
    return vote.effect if vote else None


@pytest.mark.parametrize('on', ['post', 'comment'])
def test_like_dislike_and_undo(world, on):
    post = _their_post(world)
    row = post if on == 'post' else _comment(post, world['other'])
    liked = _created(_post(world, {'type': 'Like', 'object': row.ap_id, 'to': [PUBLIC], 'bto': ['x']}))
    assert _vote_of(world, row) > 0 and liked['object'] == row.ap_id and liked['to'] == [PUBLIC]
    assert 'bto' not in liked
    _created(_post(world, {'type': 'Like', 'object': row.ap_id}))   # a repeat changes nothing
    assert _vote_of(world, row) > 0
    served = _get(world, liked['id'].replace('https://test.piefed.local', ''))   # public: served from the log
    assert served.status_code == 200 and served.get_json()['type'] == 'Like'
    _created(_post(world, {'type': 'Undo', 'object': liked['id']}))   # by the id this outbox returned
    assert not _vote_of(world, row)
    _created(_post(world, {'type': 'Dislike', 'object': {'id': row.ap_id}}))
    assert _vote_of(world, row) < 0
    _created(_post(world, {'type': 'Undo', 'object': {'type': 'Like', 'object': row.ap_id}}))   # not in force
    assert _vote_of(world, row) < 0
    undo = _created(_post(world, {'type': 'Undo', 'object': {'type': 'Dislike', 'object': row.ap_id}}))
    assert not _vote_of(world, row) and undo['object']['type'] == 'Dislike'


def test_a_vote_the_shared_action_declines_is_403(world):
    world['me'].ban_votes = True   # can_upvote says no, and vote_for_post returns without a word
    db.session.commit()
    response = _post(world, {'type': 'Like', 'object': _their_post(world).ap_id})
    assert response.status_code == 403 and PostVote.query.count() == 0


def test_the_vote_quota_still_applies(world, monkeypatch):
    monkeypatch.setitem(world['flask'].config, 'VOTE_QUOTA', 0)
    assert _post(world, {'type': 'Like', 'object': _their_post(world).ap_id}).status_code == 429


def test_a_vote_on_what_the_person_may_not_see_is_refused_as_unknown(world):
    hidden = make_community('secretclub')
    hidden.private = True
    db.session.commit()
    post = _their_post(world, community=hidden)
    assert _post(world, {'type': 'Like', 'object': post.ap_id}).status_code == 422
    assert _post(world, {'type': 'Like', 'object': 'https://far.example/post/9'}).status_code == 422
    assert _post(world, {'type': 'Like', 'object': 7}).status_code == 422
    assert PostVote.query.count() == 0


def test_a_banned_person_cannot_vote_in_the_community(world):
    make_community_ban(world['me'], world['cooking'])
    db.session.commit()
    assert _post(world, {'type': 'Like', 'object': _their_post(world).ap_id}).status_code in (403, 422)
    assert PostVote.query.count() == 0


@pytest.mark.parametrize('undone', ['https://test.piefed.local/activities/like/none', 'theirs', 'not-json',
                                    'unsupported'])
def test_an_undo_of_an_activity_not_this_outboxs_is_refused(world, undone):
    if undone == 'theirs':
        db.session.add(ActivityPubLog(direction='out', activity_id='https://test.piefed.local/activities/like/t',
                                      activity_json=json.dumps({'type': 'Like', 'actor': world['other'].public_url(),
                                                                'object': 'x'})))
        undone = 'https://test.piefed.local/activities/like/t'
    elif undone == 'not-json':
        db.session.add(ActivityPubLog(direction='out', activity_id='https://test.piefed.local/activities/like/n',
                                      activity_json=None))
        undone = 'https://test.piefed.local/activities/like/n'
    elif undone == 'unsupported':
        undone = {'type': 'Move', 'object': world['other'].public_url()}
    db.session.commit()
    assert _post(world, {'type': 'Undo', 'object': undone}).status_code == 422


# ----------------------------------------------------------------------------------------------- Follow, Undo


def test_follow_and_unfollow_a_community(world):
    followed = _created(_post(world, {'type': 'Follow', 'object': world['cooking'].public_url()}))
    assert CommunityMember.query.filter_by(user_id=world['me'].id, community_id=world['cooking'].id).count() == 1
    assert followed['object'] == world['cooking'].public_url()
    _created(_post(world, {'type': 'Follow', 'object': world['cooking'].public_url()}))   # a repeat: nothing new
    assert CommunityMember.query.filter_by(user_id=world['me'].id, community_id=world['cooking'].id).count() == 1
    _created(_post(world, {'type': 'Undo', 'object': followed['id']}))
    assert CommunityMember.query.filter_by(user_id=world['me'].id, community_id=world['cooking'].id).count() == 0
    _created(_post(world, {'type': 'Undo', 'object': {'type': 'Follow', 'object': world['cooking'].public_url()}}))


def test_follow_and_unfollow_a_person(world):
    _created(_post(world, {'type': 'Follow', 'object': world['other'].public_url()}))
    assert UserFollower.query.filter_by(local_user_id=world['me'].id, remote_user_id=world['other'].id,
                                        is_inward=False).count() == 1
    _created(_post(world, {'type': 'Follow', 'object': world['other'].public_url()}))
    _created(_post(world, {'type': 'Undo', 'object': {'type': 'Follow', 'object': world['other'].public_url()}}))
    assert UserFollower.query.filter_by(local_user_id=world['me'].id, remote_user_id=world['other'].id,
                                        is_inward=False).count() == 0


@pytest.mark.parametrize('target', ['me', 'unknown', 'banned-community', 'hidden-person', 'not-a-url'])
def test_a_follow_of_what_is_not_followable_is_refused_as_unknown(world, target, monkeypatch):
    banned = make_community('gone')
    banned.banned = True
    db.session.commit()
    if target == 'hidden-person':
        monkeypatch.setattr(c2s, 'visible_person', lambda person: None)
    url = {'me': world['me'].public_url(), 'unknown': 'https://far.example/u/somebody',
           'banned-community': banned.public_url(), 'hidden-person': world['other'].public_url(),
           'not-a-url': 12}[target]
    assert _post(world, {'type': 'Follow', 'object': url}).status_code == 422
    assert UserFollower.query.count() == 0


def test_a_person_banned_from_a_community_cannot_join_it(world):
    make_community_ban(world['me'], world['cooking'])
    db.session.commit()
    assert _post(world, {'type': 'Follow', 'object': world['cooking'].public_url()}).status_code == 422
    assert CommunityMember.query.filter_by(user_id=world['me'].id).count() == 0


def test_a_moderator_cannot_leave_by_undo(world):
    make_community_member(world['me'], world['cooking'], is_moderator=True)
    db.session.commit()
    response = _post(world, {'type': 'Undo', 'object': {'type': 'Follow', 'object': world['cooking'].public_url()}})
    assert response.status_code == 422 and 'moderator' in response.get_json()['error']


def test_an_instance_that_is_banned_is_never_looked_up(world, monkeypatch):
    monkeypatch.setattr(actor_lookup, 'validate_remote_actor', lambda url: False)
    assert _post(world, {'type': 'Follow', 'object': world['cooking'].public_url()}).status_code == 422


# -------------------------------------------------------------------------------------------------- Delete


@pytest.mark.parametrize('on', ['post', 'comment'])
def test_a_person_deletes_their_own_post_or_comment(world, on):
    post = _their_post(world, author=world['me'])
    row = post if on == 'post' else _comment(post, world['me'])
    deleted = _created(_post(world, {'type': 'Delete', 'object': {'type': 'Tombstone', 'id': row.ap_id}}))
    db.session.expire_all()
    assert db.session.get(type(row), row.id).deleted is True and deleted['object'] == row.ap_id


@pytest.mark.parametrize('on', ['post', 'comment'])
def test_nobody_deletes_anothers_post_or_comment(world, on):
    post = _their_post(world)
    row = post if on == 'post' else _comment(post, world['other'])
    assert _post(world, {'type': 'Delete', 'object': row.ap_id}).status_code == 403
    db.session.expire_all()
    assert not db.session.get(type(row), row.id).deleted
    assert _post(world, {'type': 'Delete', 'object': 'https://far.example/post/3'}).status_code == 422


# --------------------------------------------------------------------------------------------- §3 owner GET


def test_the_owners_outbox_lists_more_than_the_public_one(world, monkeypatch):
    monkeypatch.setattr('app.microblog_feed.shows_community_posts', lambda user: False)
    monkeypatch.setattr('app.microblog_feed.shows_replies', lambda user: False)
    elsewhere = _their_post(world, author=world['me'])   # in a community: the feed setting leaves it out
    reply = _comment(_their_post(world), world['me'])
    public = _get(world, _outbox(world['me'])).get_json()
    assert public['totalItems'] == 0
    own = _get(world, _outbox(world['me']), world['token']).get_json()
    ids = {item['object']['id'] for item in own['orderedItems']}
    assert own['totalItems'] == 2 and ids == {elsewhere.ap_id, reply.ap_id}


def test_someone_elses_token_or_another_scheme_reads_the_public_outbox(world):
    _their_post(world, author=world['me'])
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read')
    app_token, _refresh = tokens.issue_token(world['app'], None, 'read')
    for token, scheme in ((theirs, 'Bearer'), (app_token, 'Bearer'), ('keyId="x"', 'Signature')):
        response = _get(world, _outbox(world['me']), token, scheme)
        assert response.status_code == 200 and response.headers['Cache-Control'] != 'private, no-store'


def test_an_invalid_token_is_401_and_the_owners_without_read_403(world):
    assert _get(world, _outbox(world['me']), 'nonsense').status_code == 401
    writer, _refresh = tokens.issue_token(world['app'], world['me'], 'write')
    response = _get(world, _outbox(world['me']), writer)
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']


def test_a_create_id_resolves_only_while_its_object_is_public(world):
    activity = _created(_post(world, _note(to=[PUBLIC])))
    path = activity['id'].replace('https://test.piefed.local', '')
    assert _get(world, path).status_code == 200
    post = Post.query.filter_by(user_id=world['me'].id).one()
    post.deleted = True
    db.session.commit()
    assert _get(world, path).status_code == 404
    assert _get(world, '/activities/create/neverissued').status_code == 404


def test_a_remote_objects_create_id_is_never_served_from_the_object(world):
    remote = make_user(None, 'farperson', local=True)
    remote.ap_id = 'farperson@far.example'   # a remote account, as find_actor_or_create stores one
    post = _their_post(world, author=remote)
    post.ap_create_id = 'https://test.piefed.local/activities/create/spoofed'
    db.session.commit()
    assert _get(world, '/activities/create/spoofed').status_code == 404


def test_a_create_keeps_a_non_public_objects_addressing_given_as_one_string(world, monkeypatch):
    post = _their_post(world, author=world['me'])
    followers = world['me'].followers_url()
    monkeypatch.setattr('app.activitypub.util.post_to_page', lambda row: {'id': row.ap_id, 'to': followers})
    activity = c2s.create_activity_of(post)
    assert activity['to'] == [followers] and activity['cc'] == []
    monkeypatch.setattr('app.activitypub.util.post_to_page', lambda row: {'id': row.ap_id, 'cc': [PUBLIC]})
    assert c2s.create_activity_of(post)['to'] == [PUBLIC]   # a public one keeps the community's
