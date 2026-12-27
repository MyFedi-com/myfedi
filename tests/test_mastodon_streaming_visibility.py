"""An event reaches a viewer exactly when the REST read would show it to them. For each stream in STREAMS and each reason
in HIDES, the stream's answer is compared with the REST timeline's, asked in the same test.
"""
import json
from datetime import datetime, timedelta
from itertools import count

import pytest

from app import db
from app.chat import membership
from app.constants import NOTIF_FOLLOW, NOTIF_MENTION, POST_STATUS_SCHEDULED, VISIBILITY_FOLLOWERS
from app.mastodon import ids
from app.mastodon.streaming import render
from app.mastodon.streaming.channels import Subscription
from app.mastodon.streaming.render import CLOSE, Denied, Renderer, Viewer
from app.models import Notification, OAuthToken, Tag, UserMute, utcnow
from app.oauth_server import tokens
from tests.factories import make_chat_message, make_community, make_community_block, make_community_member, \
    make_conversation, make_follow, make_instance, make_instance_block, make_post, make_post_reply, make_user, \
    make_user_block

HOST = 'test.piefed.local'
START = datetime(2030, 1, 1, 12, 0, 0)
_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    """A viewer who follows a friend and has joined a community, with the renderer under test and the viewer as it
    authenticated them.
    """
    registered, _secret = tokens.register_app('Elk', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'stviewer', local=True)
    friend = make_user(None, 'stfriend', local=True)
    for person in (me, friend):
        person.microblog_feed = 'all'
    make_follow(me, friend)
    community = make_community('stplace')
    community.show_all = True
    make_community_member(me, community)
    db.session.commit()
    raw, _refresh = tokens.issue_token(registered, me, 'read')
    renderer = Renderer(app)
    return {'me': me, 'friend': friend, 'community': community, 'token': raw, 'app': registered,
            'renderer': renderer, 'viewer': renderer.authenticate(HOST, raw), 'client': app.test_client()}


def _post(world, author=None, **columns):
    """A post by the friend, with a tag of its own so that the tag timelines can find it."""
    post = make_post(world['community'], author or world['friend'], ap_id=f'https://piefed.example/st/{next(_SERIAL)}',
                     title='A post')
    post.posted_at = START
    post.tags.append(Tag(name=f'sttag{next(_SERIAL)}', display_as='x'))
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def _tag(post) -> str:
    return post.tags[0].name


# Each stream, and the REST read it must agree with.
STREAMS = {
    'user': lambda world, post: (Subscription('user'), '/api/v1/timelines/home', {}),
    'public': lambda world, post: (Subscription('public'), '/api/v1/timelines/public', {}),
    'public:local': lambda world, post: (Subscription('public:local'), '/api/v1/timelines/public', {'local': 'true'}),
    'public:remote': lambda world, post: (Subscription('public:remote'), '/api/v1/timelines/public',
                                          {'remote': 'true'}),
    'public:media': lambda world, post: (Subscription('public:media'), '/api/v1/timelines/public',
                                         {'only_media': 'true'}),
    'hashtag': lambda world, post: (Subscription('hashtag', _tag(post)), f'/api/v1/timelines/tag/{_tag(post)}', {}),
    'hashtag:local': lambda world, post: (Subscription('hashtag:local', _tag(post)),
                                          f'/api/v1/timelines/tag/{_tag(post)}', {'local': 'true'}),
    'list': lambda world, post: (Subscription('list', str(world['community'].id)),
                                 f"/api/v1/timelines/list/{world['community'].id}", {}),
}


def _hide_nothing(world, post):
    pass


def _deleted(world, post):
    post.deleted = True


def _unpublished(world, post):
    post.status = POST_STATUS_SCHEDULED


def _author_blocked(world, post):
    make_user_block(world['me'], world['friend'])


def _author_muted(world, post):
    db.session.add(UserMute(muter_id=world['me'].id, muted_id=world['friend'].id, notifications=False))


def _community_blocked(world, post):
    make_community_block(world['me'], world['community'])


def _instance_blocked(world, post):
    remote = make_instance('stfar.example')
    post.instance_id = remote.id
    post.author.instance_id = remote.id
    make_instance_block(world['me'], remote)


def _followers_only_of_a_stranger(world, post):
    stranger = make_user(None, 'ststranger', local=True)
    post.user_id = stranger.id
    post.visibility = VISIBILITY_FOLLOWERS


def _site_hidden(world, post):
    post.site_hidden_at = utcnow()   # PeerTube's blacklist (app.shared.site_hidden)


HIDES = {'nothing': _hide_nothing, 'deleted': _deleted, 'unpublished': _unpublished, 'site hidden': _site_hidden,
         'author blocked': _author_blocked, 'author muted': _author_muted, 'community blocked': _community_blocked,
         'instance blocked': _instance_blocked, 'followers only': _followers_only_of_a_stranger}


def _rest_lists(world, path, query, post) -> bool:
    """Whether the REST timeline lists the post."""
    response = world['client'].get(path, query_string=query, headers={'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 200, response.get_data(as_text=True)
    return ids.status_id(post) in [status['id'] for status in response.get_json()]


def _streamed(world, post, subscription) -> bool:
    """Whether the renderer sends the post on the subscription."""
    [outcome] = world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id},
                                         [(world['viewer'], (subscription,))])
    return bool(outcome)


@pytest.mark.parametrize('hide', sorted(HIDES))
@pytest.mark.parametrize('stream', sorted(STREAMS))
def test_a_status_is_streamed_exactly_when_its_rest_timeline_lists_it(world, stream, hide):
    post = _post(world)
    HIDES[hide](world, post)
    db.session.commit()
    subscription, path, query = STREAMS[stream](world, post)
    listed = _rest_lists(world, path, query, post)
    assert _streamed(world, post, subscription) is listed
    # Blocking an instance does not hide a local community's post from the local stream.
    shown_anyway = {('public:local', 'instance blocked')}
    if hide in ('deleted', 'unpublished', 'site hidden', 'author blocked', 'author muted', 'instance blocked', 'followers only') \
            and (stream, hide) not in shown_anyway:
        assert listed is False   # so the comparison above is not of two empty answers
    if hide == 'nothing' and stream not in ('public:remote', 'public:media'):
        assert listed is True


def test_the_streamed_status_is_the_rest_status(world):
    post = _post(world)
    [outcome] = world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id},
                                         [(world['viewer'], (Subscription('public'), Subscription('user')))])
    rest = world['client'].get(f'/api/v1/statuses/{ids.status_id(post)}',
                               headers={'Authorization': f"Bearer {world['token']}"}).get_json()
    assert [(message.stream, message.event) for message in outcome] == [(['public'], 'update'), (['user'], 'update')]
    assert outcome[0].status_id == ids.status_id(post)
    assert json.loads(outcome[0].payload) == rest


def test_an_edit_is_a_status_update_and_a_comment_reaches_home(world):
    post = _post(world)
    reply = make_post_reply(post, world['friend'])
    viewer, home = world['viewer'], (Subscription('user'),)
    [edited] = world['renderer'].render({'event': 'edit', 'kind': 'post', 'id': post.id}, [(viewer, home)])
    [commented] = world['renderer'].render({'event': 'status', 'kind': 'reply', 'id': reply.id}, [(viewer, home)])
    assert [message.event for message in edited] == ['status.update']
    assert [message.event for message in commented] == ['update']


def test_a_site_hidden_post_and_its_comments_never_reach_any_stream(world):
    """Nobody gets it on any stream, created or edited, nor a comment on it. Shown again, it streams as before."""
    post = _post(world)
    reply = make_post_reply(post, world['friend'])
    post.site_hidden_at = utcnow()
    db.session.commit()
    every = tuple(STREAMS[name](world, post)[0] for name in sorted(STREAMS))
    for event in ({'event': 'status', 'kind': 'post', 'id': post.id}, {'event': 'edit', 'kind': 'post', 'id': post.id},
                  {'event': 'status', 'kind': 'reply', 'id': reply.id}):
        assert world['renderer'].render(event, [(world['viewer'], every)]) == [[]]
    post.site_hidden_at = None
    db.session.commit()
    [shown] = world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id}, [(world['viewer'], every)])
    assert shown


def test_a_status_not_found_or_unknown_or_only_for_other_streams_sends_nothing(world):
    post, viewer = _post(world), world['viewer']
    renderer = world['renderer']
    assert renderer.render({'event': 'status', 'kind': 'post', 'id': 2 ** 40}, [(viewer, (Subscription('user'),))]) \
        == [[]]
    assert renderer.render({'event': 'status', 'kind': 'post', 'id': post.id},
                           [(viewer, (Subscription('direct'), Subscription('user:notification')))]) == [[]]
    assert renderer.render({'event': 'nonsense'}, [(viewer, (Subscription('user'),))]) == [[]]


def test_a_list_not_joined_lists_nothing(world):
    other = make_community('stother')
    post = make_post(other, world['friend'], ap_id='https://piefed.example/st/other')
    assert world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id},
                                    [(world['viewer'], (Subscription('list', str(other.id)),))]) == [[]]


def _notification(world, notif_type=NOTIF_FOLLOW, author=None):
    row = Notification(user_id=world['me'].id, author_id=(author or world['friend']).id, notif_type=notif_type,
                       title='x', url='/x', targets={})
    db.session.add(row)
    db.session.commit()
    return row


def _notified(world, row, viewer=None, streams=('user', 'user:notification')):
    [outcome] = world['renderer'].render({'event': 'notification', 'user_id': row.user_id, 'id': row.id},
                                         [(viewer or world['viewer'], tuple(Subscription(name) for name in streams))])
    return outcome


def _rest_notified(world, row) -> bool:
    response = world['client'].get('/api/v1/notifications', headers={'Authorization': f"Bearer {world['token']}"})
    return str(row.id) in [item['id'] for item in response.get_json()]


def test_a_notification_reaches_both_user_streams_as_the_list_shows_it(world):
    row = _notification(world)
    outcome = _notified(world, row)
    assert _rest_notified(world, row) is True
    assert [(message.stream, message.event) for message in outcome] == \
        [(['user'], 'notification'), (['user:notification'], 'notification')]


@pytest.mark.parametrize('why', ['muted with notifications', 'mention of an unreadable status', 'someone else'])
def test_a_notification_the_list_leaves_out_is_not_streamed(world, why):
    row = _notification(world)
    if why == 'muted with notifications':
        db.session.add(UserMute(muter_id=world['me'].id, muted_id=world['friend'].id, notifications=True))
    elif why == 'mention of an unreadable status':
        post = _post(world, deleted=True)
        row.notif_type, row.subtype, row.targets = NOTIF_MENTION, 'post_mention', {'post_id': post.id}
    else:
        row.user_id = world['friend'].id
    db.session.commit()
    assert _notified(world, row) == []
    if why != 'someone else':
        assert _rest_notified(world, row) is False


def test_a_notification_needs_the_notifications_scope_and_its_stream(world):
    row = _notification(world)
    statuses_only, _r = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    viewer = world['renderer'].authenticate(HOST, statuses_only)
    assert _notified(world, row, viewer=viewer) == []
    assert _notified(world, row, streams=('public',)) == []
    row_gone = {'event': 'notification', 'user_id': world['me'].id, 'id': 2 ** 31 + 5}
    assert world['renderer'].render(row_gone, [(world['viewer'], (Subscription('user'),))]) == [[]]


def test_a_chat_message_is_a_conversation_to_its_members_as_the_list_shows_it(world, app):
    conversation = make_conversation(world['friend'], world['me'])
    message = make_chat_message(world['friend'], world['me'], 'https://piefed.example/chat/st1')
    message.conversation_id = conversation.id
    db.session.commit()
    direct = (Subscription('direct'),)
    [outcome] = world['renderer'].render({'event': 'chat', 'id': message.id}, [(world['viewer'], direct)])
    rest = world['client'].get('/api/v1/conversations', headers={'Authorization': f"Bearer {world['token']}"})
    assert [(item.stream, item.event) for item in outcome] == [(['direct'], 'conversation')]
    assert json.loads(outcome[0].payload) == rest.get_json()[0]
    stranger = make_user(None, 'stchatstranger', local=True)
    raw, _r = tokens.issue_token(world['app'], stranger, 'read')
    outsider = world['renderer'].authenticate(HOST, raw)
    assert world['renderer'].render({'event': 'chat', 'id': message.id}, [(outsider, direct)]) == [[]]
    assert world['renderer'].render({'event': 'chat', 'id': message.id},
                                    [(world['viewer'], (Subscription('user'),))]) == [[]]


def test_a_hidden_conversation_is_not_streamed(world):
    conversation = make_conversation(world['friend'], world['me'])
    message = make_chat_message(world['friend'], world['me'], 'https://piefed.example/chat/st2')
    message.conversation_id = conversation.id
    db.session.commit()
    membership.update_member(conversation.id, world['me'].id, hidden=True)
    assert world['renderer'].render({'event': 'chat', 'id': message.id},
                                    [(world['viewer'], (Subscription('direct'),))]) == [[]]


@pytest.mark.parametrize('why', ['revoked', 'banned', 'unverified', 'password changed'])
def test_a_token_no_longer_usable_closes_the_connection(world, why):
    post = _post(world)
    me = world['me']
    if why == 'revoked':
        tokens.revoke(db.session.get(OAuthToken, world['viewer'].token_id))
    elif why == 'banned':
        me.banned = True
    elif why == 'unverified':
        me.verified = False
    else:
        me.password_updated_at = utcnow() + timedelta(seconds=5)
    db.session.commit()
    assert world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id},
                                    [(world['viewer'], (Subscription('public'),))]) == [CLOSE]
    assert world['renderer'].still_usable([world['viewer']]) == [False]
    with pytest.raises(Denied):
        world['renderer'].admit(world['viewer'], Subscription('public'))


def test_one_viewer_with_two_connections_is_asked_once(world, monkeypatch):
    """The visibility check runs once and its answer serves both."""
    post, asked = _post(world), []
    original = Renderer._for

    def counted(self, *args):
        asked.append(args)
        return original(self, *args)
    monkeypatch.setattr(Renderer, '_for', counted)
    target = (world['viewer'], (Subscription('public'),))
    assert len(world['renderer'].render({'event': 'status', 'kind': 'post', 'id': post.id}, [target, target])) == 2
    assert len(asked) == 1


def test_authentication(world, app, monkeypatch):
    renderer = world['renderer']
    for raw in ('nonsense', ''):
        with pytest.raises(Denied) as refused:
            renderer.authenticate(HOST, raw)
        assert (refused.value.status, refused.value.message) == \
            (401, 'Invalid access token' if raw else 'Missing access token')
    with pytest.raises(Denied) as refused:
        renderer.authenticate('unknown.example', world['token'])
    assert refused.value.status == 421
    world['me'].banned = True
    db.session.commit()
    with pytest.raises(Denied):
        renderer.authenticate(HOST, world['token'])


def test_an_onion_domain_is_not_served(world, monkeypatch):
    class Onion:
        is_onion = True
    monkeypatch.setattr(render, 'domain_for_host', lambda host: Onion())
    with pytest.raises(Denied) as refused:
        world['renderer'].authenticate('x.onion', None)
    assert refused.value.status == 404


def test_every_stream_needs_a_persons_token(world):
    """Mastodon's rule. It also stops anyone from holding connections that count towards no person, since the process's
    capacity is shared out per person and per address.
    """
    renderer = world['renderer']
    for raw, refusal in ((None, 'Missing access token'),
                         (tokens.issue_token(world['app'], None, 'read')[0],
                          'This method requires an authenticated user')):
        with pytest.raises(Denied) as refused:
            renderer.authenticate(HOST, raw)
        assert (refused.value.status, refused.value.message) == (401, refusal)


@pytest.mark.parametrize('stream, scope, refusal', [
    ('public', 'write', 'Access token does not have the required scopes'),
    ('user:notification', 'read:statuses', 'Access token does not have the required scopes'),
    ('list', 'read:statuses', 'Access token does not have the required scopes'),
    ('list', 'read', 'Not authorized to stream this list'),
])
def test_what_a_stream_asks(world, stream, scope, refusal):
    renderer = world['renderer']
    viewer = renderer.authenticate(HOST, tokens.issue_token(world['app'], world['me'], scope)[0])
    subscription = Subscription(stream, '999999' if stream == 'list' else None)
    with pytest.raises(Denied) as refused:
        renderer.admit(viewer, subscription)
    assert (refused.value.status, refused.value.message) == (401, refusal)


def test_what_a_stream_admits(world):
    renderer, viewer = world['renderer'], world['viewer']
    for subscription in (Subscription('user'), Subscription('direct'), Subscription('hashtag', 'x'),
                         Subscription('public'), Subscription('list', str(world['community'].id))):
        renderer.admit(viewer, subscription)
