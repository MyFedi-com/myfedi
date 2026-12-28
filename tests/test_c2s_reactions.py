"""Emoji reactions through the C2S API (docs/superpowers/specs/2026-12-28-c2s-reactions-design.md): what a read item
says of its reactions (E1), reacting with a Like that carries the emoji (E2), taking it back (E3), the picker (E4), the
tag a custom reaction federates with (E5) and the classic interface's own-reaction mark (E6).
"""
import json
from itertools import count

import pytest
from flask import g

import app.activitypub.actor as activitypub_actor
import app.shared.post as shared_post
import app.shared.reply as shared_reply
from app import db
from app.activitypub import c2s, c2s_reactions
from app.activitypub.custom_emoji import reaction_emoji, reaction_tag
from app.emoji_favourites import POPULAR_REACTIONS, add_favourite
from app.models import Emoji, Post, PostReply, PostReplyVote, PostVote
from app.oauth_server import tokens
from app.utils import set_setting
from tests.factories import make_community, make_community_ban, make_community_member, make_post, make_post_reply, \
    make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'
BASE = 'https://test.piefed.local'
PARTY, ROCKET, THUMBS = '\N{PARTY POPPER}', '\N{ROCKET}', '\N{THUMBS UP SIGN}'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """`me` reacts to what `other` posts in a community both belong to; `me` also holds a token without
    read:favourites. `tasks` records what would tell other servers; a fetch of any URL fails the test."""
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    tasks = []
    for module in (shared_post, shared_reply):
        monkeypatch.setattr(module, 'task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write', None)
    people = {name: make_user(None, f'react33{name}', local=True, with_keys=True) for name in ('me', 'other')}
    for person in people.values():
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
    community = make_community('reacted33')
    db.session.commit()
    for person in people.values():
        make_community_member(person, community)
    tokens_by = {name: tokens.issue_token(registered, person, 'read write')[0] for name, person in people.items()}
    tokens_by['no_favourites'] = tokens.issue_token(registered, people['me'], 'read:statuses write:favourites')[0]
    return {**people, 'community': community, 'tokens': tokens_by, 'client': app.test_client(), 'tasks': tasks}


def _post(world, author='other') -> Post:
    post = make_post(world['community'], world[author], f'{BASE}/post/r33-{next(_SERIAL)}', title='Reacted')
    db.session.commit()
    return post


def _comment(world, post, author='other') -> PostReply:
    reply = make_post_reply(post, world[author], 'a comment')
    reply.ap_id = f'{BASE}/comment/r33-{next(_SERIAL)}'
    reply.community_id = post.community_id
    db.session.commit()
    return reply


def _item(world, kind):
    post = _post(world)
    return post if kind == 'post' else _comment(world, post)


def _emoji(shortcode=':blobcat:', url='https://emoji.example/blobcat.png', instance_id=1) -> Emoji:
    found = Emoji(token=shortcode, url=url, category='custom', aliases='',  # noqa: S106 - an emoji's shortcode
                  instance_id=instance_id)
    db.session.add(found)
    db.session.commit()
    return found


def _send(world, body, who='me'):
    person = world['me']
    return world['client'].post(f'/u/{person.user_name}/outbox', data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {world['tokens'][who]}"}, content_type=AS)


def _react(world, item, emoji, kind='Like'):
    return _send(world, {'type': kind, 'object': item.ap_id, 'content': emoji})


def _get(world, path, who='me'):
    headers = {'Accept': AS}
    if who is not None:
        headers['Authorization'] = f"Bearer {world['tokens'][who]}"
    return world['client'].get(path, headers=headers)


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error}), response.get_data(as_text=True)


def _vote(world, item, who='me'):
    """`who`'s vote row on the item, None without one."""
    if isinstance(item, Post):
        return PostVote.query.filter_by(user_id=world[who].id, post_id=item.id).first()
    return PostReplyVote.query.filter_by(user_id=world[who].id, post_reply_id=item.id).first()


def _state(world, item, who='me') -> dict:
    db.session.refresh(item)
    g.pop('c2s_moderation_grants', None)
    return c2s.reader_state(item, world[who])


def _emoji_tasks(world) -> list:
    return [kwargs.get('emoji') for name, kwargs in world['tasks'] if name in ('vote_for_post', 'vote_for_reply')]


# E1. Reading an item's reactions

@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_an_item_nobody_reacted_to_has_none_and_may_be_reacted_to(world, kind):
    state = _state(world, _item(world, kind))
    assert (state['reactions'], state['reactable'], 'reacted' in state) == ([], True, False)


@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_an_item_lists_its_reactions_most_first_and_the_readers_own(world, kind):
    _emoji()
    item = _item(world, kind)
    third = make_user(None, 'react33third', local=True)
    item.vote(world['other'], 'upvote', PARTY)
    item.vote(third, 'upvote', PARTY)
    item.vote(world['me'], 'upvote', ':blobcat:')
    state = _state(world, item)
    assert state['reactions'] == [{'emoji': PARTY, 'count': 2},
                                  {'emoji': ':blobcat:', 'count': 1, 'icon': 'https://emoji.example/blobcat.png'}]
    assert state['reacted'] == ':blobcat:'
    assert _state(world, item, 'other')['reacted'] == PARTY


def test_a_custom_emoji_with_no_https_image_has_no_icon(world):
    _emoji(url='http://emoji.example/blobcat.png')
    post = _post(world)
    post.vote(world['other'], 'upvote', ':blobcat:')
    assert _state(world, post)['reactions'] == [{'emoji': ':blobcat:', 'count': 1}]


def test_a_plain_upvote_is_no_reaction(world):
    post = _post(world)
    post.vote(world['me'], 'upvote', None)
    state = _state(world, post)
    assert (state['reactions'], 'reacted' in state) == ([], False)


def test_who_may_not_upvote_may_not_react(world):
    post = _post(world)
    make_community_ban(world['me'], world['community'])
    db.session.commit()
    assert _state(world, post)['reactable'] is False


def test_the_reactions_reach_the_reads_with_their_terms(world):
    post = _post(world)
    post.vote(world['other'], 'upvote', ROCKET)
    response = _get(world, f"/u/{world['me'].user_name}/communities/{world['community'].id}?page=true")
    assert response.status_code == 200, response.get_data(as_text=True)
    item = response.get_json()['orderedItems'][0]['object']
    assert (item['reactions'], item['reactable']) == ([{'emoji': ROCKET, 'count': 1}], True)
    terms = next(part for part in response.get_json()['@context'] if isinstance(part, dict) and 'reactions' in part)
    assert terms['reactable'] == {'@id': 'c2s:reactable'}


# E2. Reacting

@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_a_like_with_an_emoji_is_an_upvote_carrying_it(world, kind):
    item = _item(world, kind)
    response = _react(world, item, PARTY)
    assert response.status_code == 201, response.get_data(as_text=True)
    vote = _vote(world, item)
    assert (vote.effect, vote.emoji) == (1, PARTY)
    assert _state(world, item)['reactions'] == [{'emoji': PARTY, 'count': 1}]
    assert _emoji_tasks(world) == [PARTY]


def test_a_reaction_over_a_plain_upvote_sets_its_emoji(world):
    post = _post(world)
    assert _send(world, {'type': 'Like', 'object': post.ap_id}).status_code == 201
    assert _react(world, post, ROCKET).status_code == 201
    vote = _vote(world, post)
    assert (vote.effect, vote.emoji) == (1, ROCKET)


def test_another_emoji_replaces_the_reaction_and_the_same_one_changes_nothing(world):
    post = _post(world)
    _react(world, post, PARTY)
    assert _react(world, post, ROCKET).status_code == 201
    assert _state(world, post)['reactions'] == [{'emoji': ROCKET, 'count': 1}]
    assert _react(world, post, ROCKET).status_code == 201
    assert _emoji_tasks(world) == [PARTY, ROCKET]
    assert PostVote.query.filter_by(user_id=world['me'].id).count() == 1


def test_a_reaction_over_a_downvote_becomes_the_upvote(world):
    post = _post(world)
    assert _send(world, {'type': 'Dislike', 'object': post.ap_id}).status_code == 201
    assert _react(world, post, THUMBS).status_code == 201
    vote = _vote(world, post)
    assert (vote.effect, vote.emoji) == (1, THUMBS)


def test_a_plain_like_keeps_a_reaction(world):
    post = _post(world)
    _react(world, post, PARTY)
    assert _send(world, {'type': 'Like', 'object': post.ap_id}).status_code == 201
    assert _vote(world, post).emoji == PARTY


def test_a_custom_emoji_is_stored_as_the_server_spells_it(world):
    _emoji(shortcode=':BlobCat:')
    post = _post(world)
    assert _react(world, post, ':blobcat:').status_code == 201
    assert _vote(world, post).emoji == ':BlobCat:'


@pytest.mark.parametrize('content', ['hello', PARTY + PARTY, '', ' ' + PARTY, ':nosuch:', None, 7, 'x' * 51,
                                     ':' + 'a' * 50 + ':'])
def test_what_is_not_an_emoji_this_server_knows_is_refused(world, content):
    post = _post(world)
    _refused(_react(world, post, content), 400, 'Not an emoji this server knows')
    assert _vote(world, post) is None and world['tasks'] == []


def test_a_custom_emoji_without_an_https_image_or_filtered_out_is_refused(world):
    _emoji(shortcode=':plain:', url='http://emoji.example/plain.png')
    _emoji(shortcode=':hidden:', url='https://filtered.example/hidden.png')
    set_setting('emoji_filter', 'filtered.example')
    post = _post(world)
    for token in (':plain:', ':hidden:'):
        _refused(_react(world, post, token), 400, 'Not an emoji this server knows')
    assert _vote(world, post) is None


def test_a_dislike_with_an_emoji_is_refused(world):
    post = _post(world)
    _refused(_react(world, post, PARTY, 'Dislike'), 400, 'A reaction is an upvote')
    assert _vote(world, post) is None


def test_who_may_not_upvote_cannot_react(world):
    post = _post(world)
    make_community_ban(world['me'], world['community'])
    db.session.commit()
    assert _react(world, post, PARTY).status_code in (403, 422)
    assert _vote(world, post) is None


def test_a_reaction_the_shared_vote_declines_is_refused(world, monkeypatch):
    post = _post(world)
    monkeypatch.setattr(shared_post, 'vote_for_post', lambda *args, **kwargs: None)
    _refused(_react(world, post, PARTY), 403, 'This vote is not allowed here')


# E3. Taking a reaction back

@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_the_undo_of_the_like_takes_the_reaction_and_the_vote_back(world, kind):
    item = _item(world, kind)
    _react(world, item, PARTY)
    undo = {'type': 'Undo', 'object': {'type': 'Like', 'actor': world['me'].public_url(), 'object': item.ap_id}}
    assert _send(world, undo).status_code == 201
    assert _vote(world, item) is None
    assert _state(world, item)['reactions'] == []


@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_the_websites_upvote_clicked_again_rebuilds_the_reactions(world, kind):
    item = _item(world, kind)
    item.vote(world['me'], 'upvote', PARTY)
    item.vote(world['me'], 'upvote', None)
    db.session.refresh(item)
    assert item.emoji_reactions == []


# E4. The picker

def _picker(world, who='me', query=None):
    path = f"/u/{world['me'].user_name}/emoji" + ('' if query is None else f'?q={query}')
    return _get(world, path, who)


def test_every_actor_names_its_picker(world):
    response = world['client'].get(f"/u/{world['other'].user_name}", headers={'Accept': AS})
    assert response.get_json()['reactionEmoji'] == f"{BASE}/u/{world['other'].user_name}/emoji"


def test_the_picker_gives_the_popular_emoji_the_owners_favourites_and_the_search(world):
    first, second = _emoji(':first:', 'https://emoji.example/1.png'), _emoji(':second:', 'https://emoji.example/2.png')
    add_favourite(world['me'].id, second.id)
    add_favourite(world['me'].id, first.id)
    response = _picker(world)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.headers['Cache-Control'] == 'private, no-store'
    document = response.get_json()
    own = f"{BASE}/u/{world['me'].user_name}/emoji"
    assert document['id'] == own and document['search'] == f'{own}?q={{query}}'
    assert document['favouritesPage'] == f'{BASE}/user/settings/emoji'
    assert document['popular'] == list(POPULAR_REACTIONS) and len(POPULAR_REACTIONS) == 24
    assert document['favourites'] == [{'emoji': ':second:', 'icon': 'https://emoji.example/2.png'},
                                      {'emoji': ':first:', 'icon': 'https://emoji.example/1.png'}]


def test_the_search_finds_as_the_websites_does(world):
    _emoji(':blobcat:')
    _emoji(':other:', 'https://emoji.example/o.png')
    assert _picker(world, query='blob').get_json() == {
        '@context': _picker(world, query='blob').get_json()['@context'],
        'results': [{'emoji': ':blobcat:', 'icon': 'https://emoji.example/blobcat.png'}]}
    assert _picker(world, query='').get_json()['results'] == []
    assert _picker(world, query='   ').get_json()['results'] == []
    assert _picker(world, query='blob' + 'x' * 60).get_json()['results'] == []


def test_the_picker_is_the_owners_alone(world):
    _refused(_picker(world, who='other'), 403, "This token cannot read another person's reaction emoji")
    assert _picker(world, who=None).status_code == 401
    assert _picker(world, who='no_favourites').status_code == 403


def test_a_browser_is_sent_to_the_profile(world):
    response = world['client'].get(f"/u/{world['me'].user_name}/emoji")
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_the_settings_name_the_favourites_page(world):
    response = _get(world, f"/u/{world['me'].user_name}/settings")
    assert response.get_json()['accountPages']['emoji'] == f'{BASE}/user/settings/emoji'


# E5. Federation of a custom reaction

def test_a_custom_reaction_carries_its_emoji(world):
    ours = _emoji(':blobcat:', f'{BASE}/static/media/emoji/blobcat.png')
    _emoji(':blobcat:', 'https://elsewhere.example/blobcat.png', instance_id=None)
    found = reaction_emoji(world['me'], ':BLOBCAT:')
    assert found.id == ours.id
    assert reaction_tag(found, 'https://other.example') == {
        'type': 'Emoji', 'name': ':blobcat:',
        'icon': {'type': 'Image', 'mediaType': 'image/png', 'url': 'https://other.example/static/media/emoji/blobcat.png'}}
    assert reaction_emoji(world['me'], ':nosuch:') is None


def test_c2s_reactions_chosen_emoji_spells_a_unicode_one_as_sent(world):
    assert c2s_reactions.chosen_emoji(PARTY, world['me']) == PARTY


def test_the_search_limit_is_the_members_and_shared_with_the_websites(world, app):
    """Keyed by the token's member, as the website's search is by the signed-in member, so the two share one limit."""
    import app.activitypub.routes as ap_routes
    me = world['me']
    with app.test_request_context(f'/u/{me.user_name}/emoji',
                                  headers={'Authorization': f"Bearer {world['tokens']['me']}"}):
        assert ap_routes._emoji_search_key() == f'emoji-search:{me.id}'
    with app.test_request_context(f'/u/{me.user_name}/emoji', environ_base={'REMOTE_ADDR': '198.51.100.7'}):
        assert ap_routes._emoji_search_key() == 'emoji-search-anonymous:198.51.100.7'
