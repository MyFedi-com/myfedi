"""Custom emoji in profiles, reactions, private messages, outgoing tags, the Mastodon client API and the name
templates (spec 2026-12-10-mastodon-custom-emoji)."""
from datetime import timedelta

import httpx
import pytest
from flask import render_template_string

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub.routes import process_upvote
from app.activitypub import util as ap_util
from app.activitypub.util import actor_json_to_model, refresh_user_profile_task
from app.mastodon.entities import account, custom_emojis
from app.mastodon.statuses import Page, status
from app.models import ChatMessage, Emoji, PostReplyVote, PostVote
from app.utils import forget_emoji, utcnow
from app.emoji_html import emoji_img
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_site, make_user, \
    peer_actor_json
from tests.test_inbox_dispatch_chat import chat_activity
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch

PEER = 'toot.example'
OTHER = 'other.example'
BLOB = 'https://toot.example/emoji/blobcat.png'
OTHER_BLOB = 'https://other.example/emoji/blobcat.png'
OURS = 'https://cdn.example/blobcat.png'


def tag(name=':blobcat:', url=BLOB):
    return {'type': 'Emoji', 'name': name, 'icon': {'type': 'Image', 'url': url}}


@pytest.fixture
def scene(app, db_session):
    forget_emoji()
    make_site()
    make_instance('piefed.example')                       # row 1: this site's
    peer, other = make_instance(PEER), make_instance(OTHER)
    make_user(peer, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    author = make_user(peer, 'author')
    post = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
    db.session.commit()
    yield {'peer': peer, 'other': other, 'author': author, 'post': post, 'community': community}
    forget_emoji()


def _learned(instance):
    return {(e.token, e.url) for e in Emoji.query.filter_by(instance_id=instance.id)}


# --- profiles -----------------------------------------------------------------------------------------------------

def _person(name='catperson', **fields):
    return peer_actor_json('Person', name=name, server=PEER,
                           fields={'inbox': f'https://{PEER}/users/{name}/inbox', 'name': 'Cat :blobcat:',
                                   'tag': [tag()], **fields})


def test_a_new_remote_persons_bio_and_name_emoji_are_learned_and_drawn(scene):
    user = actor_json_to_model(_person(summary='<p>I like :blobcat:</p>'), 'catperson', PEER)
    db.session.commit()
    assert 'class="custom-emoji"' in user.about_html and BLOB in user.about_html
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}


def test_a_new_remote_persons_markdown_bio_is_drawn_with_their_emoji(scene):
    user = actor_json_to_model(_person(summary='<p>x</p>', source={'content': 'I like :blobcat:',
                                                                   'mediaType': 'text/markdown'}),
                               'catperson', PEER)
    assert BLOB in user.about_html


def test_a_refreshed_profile_learns_its_emoji_even_without_a_bio(scene, http_mock):
    user = make_user(scene['peer'], 'wakko')
    user.ap_public_url = user.ap_profile_id = f'https://{PEER}/u/wakko'
    db.session.commit()
    http_mock.get(user.ap_public_url).mock(return_value=httpx.Response(200, json={
        'type': 'Person', 'id': user.ap_profile_id, 'preferredUsername': 'wakko', 'name': ':blobcat: Wakko',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'}, 'tag': [tag()]}))
    refresh_user_profile_task(user.id)
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}


@pytest.mark.parametrize('fields', [{'summary': '<p>hi :blobcat:</p>'},
                                    {'summary': 'x', 'source': {'content': 'hi :blobcat:',
                                                                'mediaType': 'text/markdown'}}])
def test_a_refreshed_bio_is_drawn_with_its_emoji(scene, http_mock, fields):
    user = make_user(scene['peer'], 'wakko')
    user.ap_public_url = user.ap_profile_id = f'https://{PEER}/u/wakko'
    db.session.commit()
    http_mock.get(user.ap_public_url).mock(return_value=httpx.Response(200, json={
        'type': 'Person', 'id': user.ap_profile_id, 'preferredUsername': 'wakko',
        'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'}, 'tag': [tag()], **fields}))
    refresh_user_profile_task(user.id)
    db.session.refresh(user)
    assert BLOB in user.about_html


# --- reactions ----------------------------------------------------------------------------------------------------

def test_an_emoji_react_learns_its_image_and_the_reaction_shows_it(app, scene, monkeypatch):
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)
    voter = make_user(scene['peer'], 'voter')
    process_upvote(voter, False, {'id': f'https://{PEER}/r/1', 'type': 'EmojiReact', 'object': scene['post'].ap_id,
                                  'content': ':blobcat:', 'tag': [tag()]}, False)
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}
    db.session.refresh(scene['post'])
    assert scene['post'].emoji_reactions[0]['url'] == BLOB


def test_a_relayed_emoji_react_teaches_nothing(app, scene, monkeypatch):
    """A relay (an Announce) could put its own image under the reactor's server, so only the reactor's own server's
    word is learned. The reaction is still recorded, drawn with what is already known."""
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)
    db.session.add(Emoji(instance_id=scene['peer'].id, token=':blobcat:', url=BLOB))
    db.session.commit()
    voter = make_user(scene['peer'], 'voter')
    react = {'type': 'EmojiReact', 'object': scene['post'].ap_id, 'content': ':blobcat:',
             'tag': [tag(url='https://relay.example/evil.png'), tag(':new:', 'https://relay.example/new.png')]}
    process_upvote(voter, False, {'id': 'https://relay.example/a/1', 'object': react}, True)
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}
    db.session.refresh(scene['post'])
    assert scene['post'].emoji_reactions[0]['url'] == BLOB


def test_a_unicode_reaction_learns_nothing(app, scene, monkeypatch):
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)
    voter = make_user(scene['peer'], 'voter')
    process_upvote(voter, False, {'id': f'https://{PEER}/r/2', 'type': 'EmojiReact', 'object': scene['post'].ap_id,
                                  'content': '\U0001F44D', 'tag': [tag()]}, False)
    assert Emoji.query.count() == 0


def _react(user, target, emoji):
    vote_model = PostVote if hasattr(target, 'reply_count') else PostReplyVote
    fields = {'post_id': target.id, 'author_id': target.user_id} if vote_model is PostVote else \
        {'post_reply_id': target.id, 'author_id': target.user_id}
    db.session.add(vote_model(user_id=user.id, effect=1.0, emoji=emoji, **fields))
    db.session.commit()


@pytest.mark.parametrize('on_reply', [False, True])
def test_a_reaction_shows_the_reactors_instances_image_then_ours(scene, on_reply):
    target = make_post_reply(scene['post'], scene['author']) if on_reply else scene['post']
    db.session.add_all([Emoji(instance_id=scene['peer'].id, token=':blobcat:', url=BLOB),
                        Emoji(instance_id=scene['other'].id, token=':blobcat:', url=OTHER_BLOB),
                        Emoji(instance_id=1, token=':blobcat:', url=OURS)])
    db.session.commit()
    peer_one, peer_two = make_user(scene['peer'], 'p1'), make_user(scene['peer'], 'p2')
    other_one = make_user(scene['other'], 'o1')
    third = make_user(make_instance('third.example'), 't1')
    for user, emoji in ((peer_one, ':blobcat:'), (peer_two, ':blobcat:'), (other_one, ':blobcat:'),
                        (third, ':blobcat:'), (other_one, None)):
        if emoji:
            _react(user, target, emoji)
    _react(make_user(scene['peer'], 'u1'), target, '\U0001F44D')
    target.update_reaction_cache()
    shown = {(r['token'], r['url'], r['count']) for r in target.emoji_reactions}
    assert shown == {(':blobcat:', BLOB, 2), (':blobcat:', OTHER_BLOB, 1), (':blobcat:', OURS, 1),
                     ('\U0001F44D', '', 1)}


# --- private messages ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize('fields', [{'content': '<p>hi :blobcat:</p>'},
                                    {'content': '<p>x</p>', 'source': {'content': 'hi :blobcat:'}}])
@pytest.mark.parametrize('existing', [False, True])
def test_a_private_message_is_drawn_with_the_senders_emoji(app, scene, monkeypatch, fields, existing):
    sender = make_user(scene['peer'], 'sender')
    sender.created = utcnow() - timedelta(days=2)
    recipient = make_user(None, 'recipient', local=True)
    recipient.ap_profile_id = f"{app.config['SERVER_URL']}/u/recipient".lower()
    db.session.commit()
    record_moderation(monkeypatch, 'publish_sse_event')
    if existing:
        dispatch(chat_activity(sender, to=recipient.ap_profile_id, content='<p>first</p>', id=f'https://{PEER}/pm/1'))
    dispatch(chat_activity(sender, to=recipient.ap_profile_id, id=f'https://{PEER}/pm/1', tag=[tag()], **fields))
    db.session.expire_all()
    assert BLOB in db.session.query(ChatMessage).one().body_html


# --- outgoing -----------------------------------------------------------------------------------------------------

def test_our_post_sends_one_tag_a_token_ours_first_in_any_case(scene):
    local = make_user(None, 'localauthor', local=True)
    post = make_post(scene['community'], local, ap_id=None)
    post.body = 'look :BlobCat: and :blobcat: and :' + 'a' * 30 + ':'
    db.session.add_all([Emoji(instance_id=scene['peer'].id, token=':BlobCat:', url=BLOB),
                        Emoji(instance_id=1, token=':blobcat:', url=OURS),
                        Emoji(instance_id=scene['peer'].id, token=':' + 'a' * 30 + ':', url=BLOB)])
    db.session.commit()
    emoji = [t for t in post.tags_for_activitypub() if t['type'] == 'Emoji']
    assert [(t['name'], t['icon']['url']) for t in emoji] == [(':blobcat:', OURS), (':' + 'a' * 30 + ':', BLOB)]
    reply = make_post_reply(post, local, body='hi :blobcat:')
    reply.body = 'hi :BLOBCAT:'
    assert [t['name'] for t in reply.tags_for_activitypub() if t['type'] == 'Emoji'] == [':blobcat:']


# --- Mastodon client API ------------------------------------------------------------------------------------------

def test_a_remote_status_gives_its_emoji_as_text_and_entities(app, scene):
    db.session.add_all([Emoji(instance_id=scene['peer'].id, token=':BlobCat:', url=BLOB),
                        Emoji(instance_id=1, token=':ours:', url=OURS)])
    post = scene['post']
    post.body_html = '<p>hi ' + emoji_img(':BlobCat:', BLOB) + ' :blobcat: :ours: :unknown:</p>'
    post.content_warning = 'cw :blobcat:'
    db.session.commit()
    with app.test_request_context('/'):
        entity = status(post, Page(None, [post]))
    assert 'custom-emoji' not in entity['content'] and 'hi :BlobCat: :blobcat:' in entity['content']
    assert entity['emojis'] == [{'shortcode': 'BlobCat', 'url': BLOB, 'static_url': BLOB, 'visible_in_picker': False,
                                 'category': None}]


def test_a_local_status_and_account_use_every_known_emoji(app, scene):
    local = make_user(None, 'localauthor', local=True)
    local.title = 'Me :blobcat:'
    local.about_html = '<p>' + emoji_img(':ours:', OURS) + '</p>'
    db.session.add_all([Emoji(instance_id=scene['peer'].id, token=':blobcat:', url=BLOB),
                        Emoji(instance_id=1, token=':ours:', url=OURS)])
    db.session.commit()
    forget_emoji()
    with app.test_request_context('/'):
        entity = account(local, None)
    assert entity['note'] == '<p>:ours:</p>'
    assert [e['shortcode'] for e in entity['emojis']] == ['blobcat', 'ours']


def test_a_remote_accounts_emojis_are_its_instances(app, scene):
    author = scene['author']
    author.title = ':blobcat: :ours:'
    db.session.add_all([Emoji(instance_id=scene['peer'].id, token=':blobcat:', url=BLOB),
                        Emoji(instance_id=1, token=':ours:', url=OURS)])
    db.session.commit()
    with app.test_request_context('/'):
        assert [e['url'] for e in account(author, None)['emojis']] == [BLOB]
        assert custom_emojis([None, ''], author) == []


# --- templates ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('source', [
    '{% from "_macros.html" import render_username %}{{ render_username(user) }}',
    '{% from "themes/dillo/_macros.html" import render_username %}{{ render_username(user) }}',
])
def test_the_author_line_draws_a_remote_persons_emoji(app, scene, source):
    author = scene['author']
    author.title = '<b>Cat</b> :blobcat:'
    db.session.add(Emoji(instance_id=scene['peer'].id, token=':blobcat:', url=BLOB))
    db.session.commit()
    with app.test_request_context('/'):
        html = render_template_string(source, user=author)
    assert '&lt;b&gt;Cat&lt;/b&gt; <img class="custom-emoji" alt=":blobcat:"' in html


# --- relayed reactions: learned from the reactor's own server ------------------------------------------------------

REACTION_ID = f'https://{PEER}/activities/like/1'
RELAY = 'https://relay.example/c/cats'
RELAY_BLOB = 'https://relay.example/evil.png'


def _relayed_voter(scene):
    voter = make_user(scene['peer'], 'voter')
    voter.ap_profile_id = f'https://{PEER}/u/voter'
    db.session.commit()
    return voter


def _relayed_like(scene, voter, **changes):
    like = {'id': REACTION_ID, 'type': 'Like', 'actor': voter.ap_profile_id, 'object': scene['post'].ap_id,
            'content': ':blobcat:', 'tag': [tag(url=RELAY_BLOB)]}
    like.update(changes)
    return like


def _origin_copy(voter, **changes):
    origin = {'id': REACTION_ID, 'type': 'Like', 'actor': voter.ap_profile_id, 'object': f'https://{PEER}/objects/1',
              'content': ':blobcat:', 'tag': [tag()]}
    origin.update(changes)
    return origin


@pytest.fixture
def no_announce(monkeypatch):
    monkeypatch.setattr(activitypub_routes, 'announce_activity_to_followers', lambda *a, **k: None)


def test_a_relayed_reaction_with_an_unknown_emoji_is_learned_from_the_reactors_own_server(app, scene, http_mock,
                                                                                          no_announce):
    """A community relays its members' votes in Announces, so without this a remote reactor's custom emoji was only
    ever drawn as text. The relay's copy still teaches nothing: the image comes from the reactor's server's copy."""
    voter = _relayed_voter(scene)
    route = http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(voter)))
    _relay(scene, voter)
    assert route.call_count == 1
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}
    db.session.refresh(scene['post'])
    assert scene['post'].emoji_reactions[0]['url'] == BLOB


def test_a_relayed_emoji_react_whose_actor_is_an_object_is_learned(app, scene, http_mock, no_announce):
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(
        voter, type='EmojiReact', actor={'id': voter.ap_profile_id.upper().replace('HTTPS', 'https')})))
    _relay(scene, voter)
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}


def test_a_relayed_reaction_with_a_known_emoji_fetches_nothing(app, scene, http_mock, no_announce):
    """http_mock has no route, so any fetch fails the test: an emoji the instance has is never fetched again."""
    db.session.add(Emoji(instance_id=scene['peer'].id, token=':BlobCat:', url=BLOB))
    db.session.commit()
    voter = _relayed_voter(scene)
    _relay(scene, voter)
    assert _learned(scene['peer']) == {(':BlobCat:', BLOB)}


@pytest.mark.parametrize('changes', [
    {'id': 'https://relay.example/activities/like/1'},           # not on the reactor's server: never fetched
    {'id': f'https://{PEER}:8443/activities/like/1'},             # the reactor's host, another port
    {'id': f'https://{PEER}:99999/activities/like/1'},            # a port out of range
    {'id': f'http://{PEER}/activities/like/1'},                   # not https
    {'id': 'https://[::1/activities/like/1'},                      # does not parse
    {'id': None},                                                  # no id to fetch
    {'content': '\U0001F44D'},                                     # a Unicode reaction has no image
    {'content': ':not a token:'},                                  # not a shortcode
])
def test_a_relayed_reaction_that_cannot_be_checked_at_its_origin_fetches_nothing(app, scene, http_mock, no_announce,
                                                                                 changes):
    voter = _relayed_voter(scene)
    process_upvote(voter, False, {'id': 'https://relay.example/a/1', 'actor': RELAY,
                                  'object': _relayed_like(scene, voter, **changes)}, True)
    assert Emoji.query.count() == 0


@pytest.mark.parametrize('changes', [
    {'id': f'https://{PEER}/activities/like/2'},                   # another object
    {'type': 'Dislike'},
    {'actor': f'https://{PEER}/u/someone-else'},
    {'content': ':other:'},
])
def test_a_fetched_reaction_that_is_not_the_relayed_one_teaches_nothing(app, scene, http_mock, no_announce, changes):
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(voter, **changes)))
    _relay(scene, voter)
    assert Emoji.query.count() == 0


def test_a_relayed_reaction_whose_origin_refuses_the_fetch_is_still_recorded_as_text(app, scene, http_mock,
                                                                                    no_announce):
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(404))
    _relay(scene, voter)
    assert Emoji.query.count() == 0
    db.session.refresh(scene['post'])
    assert scene['post'].emoji_reactions[0] == {'url': '', 'token': ':blobcat:', 'authors': ['voter'], 'count': 1}


def test_a_relayed_reaction_from_a_banned_server_fetches_nothing(app, scene, http_mock, no_announce, monkeypatch):
    from app.activitypub import custom_emoji
    monkeypatch.setattr(custom_emoji, 'instance_banned', lambda domain: True)
    voter = _relayed_voter(scene)
    learned = ap_util.learn_relayed_reaction_emoji(_relayed_like(scene, voter), voter, ':blobcat:', RELAY)
    assert learned == {} and Emoji.query.count() == 0


@pytest.mark.parametrize('actor_id', [None, f'http://{PEER}/u/voter'])
def test_a_relayed_reaction_by_an_actor_without_an_https_id_fetches_nothing(app, scene, http_mock, actor_id):
    from app.activitypub import custom_emoji
    voter = _relayed_voter(scene)
    like = _relayed_like(scene, voter)
    voter.ap_profile_id = actor_id
    assert ap_util.learn_relayed_reaction_emoji(like, voter, ':blobcat:', RELAY) == {}


def test_the_default_https_port_may_be_spelled_out(app, scene, http_mock, no_announce):
    voter = _relayed_voter(scene)
    spelled = f'https://{PEER}:443/activities/like/1'
    http_mock.get(spelled).mock(return_value=httpx.Response(200, json=_origin_copy(voter, id=spelled)))
    process_upvote(voter, False, {'id': 'https://relay.example/a/1', 'actor': RELAY,
                                  'object': _relayed_like(scene, voter, id=spelled)}, True)
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}


# --- relayed reactions: an origin that failed is backed off, per instance ------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    from app.activitypub import custom_emoji
    fake = _Clock()
    monkeypatch.setattr(custom_emoji, 'time', fake)
    return fake


def _relay(scene, voter, **changes):
    process_upvote(voter, False, {'id': 'https://relay.example/a/1', 'actor': RELAY,
                                  'object': _relayed_like(scene, voter, **changes)}, True)


def test_after_a_failed_fetch_the_instance_is_not_asked_again_until_its_backoff_ends(app, scene, http_mock,
                                                                                     no_announce, clock):
    from app.activitypub.custom_emoji import RELAYED_FETCH_BACKOFF_FIRST, relayed_fetch_waiting
    voter = _relayed_voter(scene)
    route = http_mock.get(REACTION_ID).mock(side_effect=[httpx.Response(503),
                                                         httpx.Response(200, json=_origin_copy(voter))])
    _relay(scene, voter)                                       # fails: backs off a minute
    assert route.call_count == 1 and relayed_fetch_waiting('relay.example', scene['peer'].id)
    clock.now += RELAYED_FETCH_BACKOFF_FIRST - 1
    _relay(scene, voter)                                       # still waiting: not fetched
    assert route.call_count == 1 and Emoji.query.count() == 0
    clock.now += 1
    _relay(scene, voter)   # the wait is over: fetched, learned and cleared, though the vote itself is already recorded
    assert route.call_count == 2
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}
    assert not relayed_fetch_waiting('relay.example', scene['peer'].id)
    from app import redis_client
    assert not redis_client.exists(f"emoji-relay-fetch:relay.example:{scene['peer'].id}")


def test_a_fetched_object_that_is_not_the_reaction_counts_as_a_failure(app, scene, http_mock, no_announce, clock):
    from app.activitypub.custom_emoji import relayed_fetch_waiting
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(voter, content=':other:')))
    _relay(scene, voter)
    assert relayed_fetch_waiting('relay.example', scene['peer'].id)


def test_the_backoff_doubles_with_each_failure_up_to_its_cap(app, scene, clock, monkeypatch):
    """The schedule of outbound delivery retries: 1 min, 2, 4, ... and never more than 15360 s."""
    from app import redis_client
    from app.activitypub import custom_emoji
    waits = []
    for _ in range(12):
        custom_emoji._relayed_fetch_failed('relay.example', scene['peer'].id)
        until = float(redis_client.hget(f"emoji-relay-fetch:relay.example:{scene['peer'].id}", 'until'))
        waits.append(round(until - clock.now))
    assert waits == [60, 120, 240, 480, 960, 1920, 3840, 7680, 15360, 15360, 15360, 15360]
    redis_client.hset(f"emoji-relay-fetch:relay.example:{scene['peer'].id}", 'failures', 10 ** 6)   # no overflow, still the cap
    custom_emoji._relayed_fetch_failed('relay.example', scene['peer'].id)
    assert float(redis_client.hget(f"emoji-relay-fetch:relay.example:{scene['peer'].id}", 'until')) - clock.now == 15360


def test_the_backoff_is_per_relay_and_reactors_instance(app, scene, http_mock, no_announce, clock):
    """One relay's made-up ids back off only what that relay passes on from that instance: the same reactor's
    reaction relayed by another community's server is still fetched, and another instance's by the same relay too."""
    from app.activitypub.custom_emoji import relayed_fetch_waiting
    voter = _relayed_voter(scene)
    route = http_mock.get(REACTION_ID).mock(side_effect=[httpx.Response(404),
                                                         httpx.Response(200, json=_origin_copy(voter))])
    _relay(scene, voter)                                                    # relay.example: fails, backs off
    assert relayed_fetch_waiting('relay.example', scene['peer'].id)
    assert not relayed_fetch_waiting('relay.example', scene['other'].id)
    assert not relayed_fetch_waiting('honest.example', scene['peer'].id)
    process_upvote(voter, False, {'id': 'https://honest.example/a/1', 'actor': 'https://honest.example/c/cats',
                                  'object': _relayed_like(scene, voter)}, True)
    assert route.call_count == 2
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}
    assert relayed_fetch_waiting('relay.example', scene['peer'].id)      # still: only the honest pair cleared


@pytest.mark.parametrize('announce', [{}, {'actor': 'not a url'}, {'actor': {'type': 'Group'}}])
def test_an_announce_that_names_no_relay_fetches_nothing(app, scene, http_mock, no_announce, announce):
    voter = _relayed_voter(scene)
    process_upvote(voter, False, {'id': 'https://relay.example/a/1', **announce,
                                  'object': _relayed_like(scene, voter)}, True)
    assert Emoji.query.count() == 0


def test_a_confirmed_image_is_stored_without_committing_the_callers_pending_work(app, scene, http_mock):
    """The image is committed in a session of its own, so whatever the inbox handler has pending is neither
    committed early nor lost: it is still the handler's to commit or roll back."""
    from app.activitypub import custom_emoji
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(voter)))
    voter.title = 'pending, not committed'
    learned = ap_util.learn_relayed_reaction_emoji(_relayed_like(scene, voter), voter, ':blobcat:', RELAY)
    assert learned == {':blobcat:': BLOB}
    db.session.rollback()
    assert _learned(scene['peer']) == {(':blobcat:', BLOB)}                  # stored all the same
    assert db.session.get(type(voter), voter.id).title != 'pending, not committed'   # the caller's work was not


def test_a_failure_storing_the_image_closes_its_session(app, scene, http_mock, monkeypatch):
    voter = _relayed_voter(scene)
    http_mock.get(REACTION_ID).mock(return_value=httpx.Response(200, json=_origin_copy(voter)))
    closed = []

    class Broken:
        def commit(self):
            raise RuntimeError('the database went away')

        def close(self):
            closed.append(True)

    monkeypatch.setattr(ap_util, 'learn_emoji', lambda obj, instance_id, session: {})
    monkeypatch.setattr(ap_util, 'get_task_session', Broken)
    with pytest.raises(RuntimeError):
        ap_util.learn_relayed_reaction_emoji(_relayed_like(scene, voter), voter, ':blobcat:', RELAY)
    assert closed == [True]
