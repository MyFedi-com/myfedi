"""A status's other reads and actions: several at once, who favourited it (shown to the community's moderators and to
staff who moderate every community, as the web's voting activity is) and who boosted it, its history, its quotes, its
translation through the web's translator, pins and mutes, and quote revocation and quote policy, which PieFed has no
form of.
"""
import re
from datetime import datetime
from itertools import count
from unittest.mock import patch

import pytest

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.mastodon import ids
from app.models import PostBoost, PostReplyVote, PostVote
from app.oauth_server import tokens
from tests.factories import make_community, make_community_member, make_post, make_post_reply, make_user

_SERIAL = count()


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'extrame', local=True)
    author = make_user(None, 'extraauthor', local=True)
    community = make_community('extras')
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/x{next(_SERIAL)}', title='A title')
    reply = make_post_reply(post, author)
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'author': author, 'community': community, 'post': post, 'reply': reply, 'app': registered,
            'token': access, 'client': app.test_client()}


def _call(world, method, path, token=True, **kwargs):
    headers = {'Authorization': f"Bearer {world['token']}"} if token else {}
    return getattr(world['client'], method)(path, headers=headers, **kwargs)


def _ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _path(row, rest=''):
    return f'/api/v1/statuses/{ids.status_id(row)}{rest}'


def test_several_statuses_by_id(world):
    hidden = make_post(world['community'], world['author'], ap_id='https://test.piefed.local/post/xhidden')
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    wanted = [ids.status_id(world['reply']), ids.status_id(hidden), 'junk', ids.status_id(world['post']),
              ids.status_id(world['post'])]
    listed = _ok(_call(world, 'get', '/api/v1/statuses', query_string={'id[]': wanted}))
    assert [status['id'] for status in listed] == [ids.status_id(world['reply']), ids.status_id(world['post'])]
    assert _ok(_call(world, 'get', '/api/v1/statuses', token=False, query_string={'id': wanted[0]}))


@pytest.mark.parametrize('which', ['post', 'reply'])
def test_who_favourited_is_shown_to_the_moderators_alone(world, which):
    row = world[which]
    voters = [make_user(None, f'voter{which}{n}', local=True) for n in range(3)]
    for n, voter in enumerate(voters):
        effect = -1 if n == 2 else 1
        if which == 'post':
            db.session.add(PostVote(user_id=voter.id, author_id=row.user_id, post_id=row.id, effect=effect,
                                    created_at=datetime(2026, 1, 1, 0, n)))
        else:
            db.session.add(PostReplyVote(user_id=voter.id, author_id=row.user_id, post_reply_id=row.id,
                                         effect=effect, created_at=datetime(2026, 1, 1, 0, n)))
    db.session.commit()
    assert _call(world, 'get', _path(row, '/favourited_by')).status_code == 403
    make_community_member(world['me'], world['community'], is_moderator=True)
    other = world['post'] if which == 'reply' else world['reply']
    assert _ok(_call(world, 'get', _path(other, '/favourited_by'))) == []
    response = _call(world, 'get', _path(row, '/favourited_by'), query_string={'limit': 1})
    assert [account['id'] for account in _ok(response)] == [str(voters[1].id)]
    older = re.search(r'max_id=(\d+)>; rel="next"', response.headers['Link']).group(1)
    rest = _ok(_call(world, 'get', _path(row, '/favourited_by'), query_string={'max_id': older}))
    assert [account['id'] for account in rest] == [str(voters[0].id)]
    assert _call(world, 'get', '/api/v1/statuses/12345/favourited_by').status_code == 404


def test_who_boosted_is_listed_to_whoever_may_read_the_post(world):
    booster, gone = make_user(None, 'booster', local=True), make_user(None, 'goneboost', local=True)
    gone.deleted = True
    db.session.add_all([PostBoost(user_id=booster.id, post_id=world['post'].id),
                        PostBoost(user_id=gone.id, post_id=world['post'].id)])
    db.session.commit()
    boosters = _ok(_call(world, 'get', _path(world['post'], '/reblogged_by'), token=False))
    assert [account['id'] for account in boosters] == [str(booster.id)]
    assert _ok(_call(world, 'get', _path(world['reply'], '/reblogged_by'))) == []
    assert _call(world, 'get', '/api/v1/statuses/12345/reblogged_by').status_code == 404


def test_the_history_is_the_one_version_there_is(world):
    post = world['post']
    post.edited_at = datetime(2026, 2, 2, 2, 2, 2)
    db.session.commit()
    [version] = _ok(_call(world, 'get', _path(post, '/history')))
    assert version['created_at'] == '2026-02-02T02:02:02.000Z' and 'A title' in version['content']
    assert version['account']['id'] == str(world['author'].id) and version['emojis'] == []
    [unedited] = _ok(_call(world, 'get', _path(world['reply'], '/history')))
    assert unedited['created_at'] == _ok(_call(world, 'get', _path(world['reply'])))['created_at']
    assert _call(world, 'get', '/api/v1/statuses/12345/history').status_code == 404


def test_the_quotes_of_a_status_are_those_the_viewer_may_read(world):
    quoted = world['post']
    quoting = make_post(world['community'], world['author'], ap_id='https://test.piefed.local/post/xquote1')
    hidden = make_post(world['community'], world['author'], ap_id='https://test.piefed.local/post/xquote2')
    comment = make_post_reply(quoting, world['author'])
    for row in (quoting, hidden, comment):
        row.quote_ap_id = quoted.profile_id()
    hidden.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    response = _call(world, 'get', _path(quoted, '/quotes'))
    assert sorted(status['id'] for status in _ok(response)) == sorted([ids.status_id(quoting),
                                                                         ids.status_id(comment)])
    assert 'rel="next"' in response.headers['Link']
    assert _ok(_call(world, 'get', _path(world['reply'], '/quotes'))) == []
    assert _call(world, 'get', '/api/v1/statuses/12345/quotes').status_code == 404


def test_pinning_is_refused_unless_its_moderators_pinned_it(world):
    post, reply = world['post'], world['reply']
    assert _call(world, 'post', _path(post, '/pin')).status_code == 422
    assert _call(world, 'post', _path(reply, '/pin')).status_code == 422
    assert _ok(_call(world, 'post', _path(post, '/unpin')))['pinned'] is False
    assert _ok(_call(world, 'post', _path(reply, '/unpin')))['id'] == ids.status_id(reply)
    post.sticky = True
    db.session.commit()
    assert _ok(_call(world, 'post', _path(post, '/pin')))['pinned'] is True
    assert _call(world, 'post', _path(post, '/unpin')).status_code == 422
    for action in ('pin', 'unpin'):
        assert _call(world, 'post', f'/api/v1/statuses/12345/{action}').status_code == 404


def test_quote_revocation_and_quote_policy_are_refused_and_a_conversation_is_muted(world):
    post = world['post']
    assert _ok(_call(world, 'post', _path(post, '/mute')))['muted'] is True   # see tests/test_thread_mute.py
    assert _ok(_call(world, 'post', _path(post, '/unmute')))['muted'] is False
    assert _call(world, 'post', _path(post, f'/quotes/{ids.status_id(world["reply"])}/revoke')).status_code == 422
    assert _call(world, 'put', _path(post, '/interaction_policy'), json={'quote_approval_policy': 'nobody'}) \
        .status_code == 422
    for rest in ('/mute', '/unmute', '/quotes/1/revoke'):
        assert _call(world, 'post', f'/api/v1/statuses/12345{rest}').status_code == 404
    assert _call(world, 'put', '/api/v1/statuses/12345/interaction_policy').status_code == 404


def test_translation_without_a_translator_is_unavailable(world, app, monkeypatch):
    monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', '')
    response = _call(world, 'post', _path(world['post'], '/translate'))
    assert response.status_code == 503 and 'not configured' in response.get_json()['error']


def test_a_post_is_translated_by_the_webs_translator(world, app, monkeypatch):
    monkeypatch.setitem(app.config, 'TRANSLATE_ENDPOINT', 'http://translate.example')
    with patch('app.post.routes.libretranslate_string', side_effect=lambda text, source, target: f'[{target}]{text}'):
        translation = _ok(_call(world, 'post', _path(world['post'], '/translate'), json={'lang': 'de'}))
        assert translation['language'] == 'de' and translation['provider'] == 'LibreTranslate'
        assert translation['content'].startswith('<p><strong>[de]A title</strong></p>')
        reply = _ok(_call(world, 'post', _path(world['reply'], '/translate'), data={'lang': 'fr'}))
        assert reply['content'].startswith('[fr]') and reply['detected_source_language'] in ('', 'en')
        default = _ok(_call(world, 'post', _path(world['reply'], '/translate')))
        assert default['language']
    with patch('app.post.routes.libretranslate_string', return_value='<p>Hallo</p>'), \
            patch('app.post.routes._translate_source', return_value='en'):
        assert _ok(_call(world, 'post', _path(world['post'], '/translate')))['detected_source_language'] == 'en'
    with patch('app.post.routes.libretranslate_string', return_value=''):
        assert _call(world, 'post', _path(world['post'], '/translate')).status_code == 503
    world['post'].visibility = VISIBILITY_FOLLOWERS
    world['post'].user_id = world['me'].id
    db.session.commit()
    assert _call(world, 'post', _path(world['post'], '/translate')).status_code == 403
    assert _call(world, 'post', '/api/v1/statuses/12345/translate').status_code == 404


def test_one_pins_ones_own_open_posts_to_ones_profile(world, monkeypatch):
    """Pinned to the profile, listed by `pinned=true`, at most PINS_MAX, and federated on each change."""
    from unittest.mock import patch
    from app.models import ProfilePin
    from app.profiles import PINS_MAX
    mine = []
    for number in range(PINS_MAX + 1):
        post = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/mine{number}{next(_SERIAL)}')
        mine.append(post)
    with patch('app.mastodon.status_extras.federate_profile') as federated:
        for post in mine[:PINS_MAX]:
            assert _ok(_call(world, 'post', _path(post, '/pin')))['id'] == ids.status_id(post)
        assert _ok(_call(world, 'post', _path(mine[0], '/pin')))['id'] == ids.status_id(mine[0])   # again: unchanged
        assert _call(world, 'post', _path(mine[PINS_MAX], '/pin')).status_code == 422   # past the cap
        listed = _ok(_call(world, 'get', f"/api/v1/accounts/{world['me'].id}/statuses?pinned=true"))
        assert [status['id'] for status in listed] == [ids.status_id(post) for post in mine[:PINS_MAX]]
        _ok(_call(world, 'post', _path(mine[1], '/unpin')))
        assert ProfilePin.query.filter_by(user_id=world['me'].id).count() == PINS_MAX - 1
    assert federated.call_count == PINS_MAX + 1   # each pin, and the unpin


def test_an_account_that_may_not_post_cannot_pin(world):
    """The web route's checks. An unverified account is refused by the API's sign-in already, and one banned from
    posting is refused here.
    """
    mine = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/banned{next(_SERIAL)}')
    world['me'].ban_posts = True
    db.session.commit()
    assert _call(world, 'post', _path(mine, '/pin')).status_code == 422
    world['me'].ban_posts, world['me'].verified = False, False
    db.session.commit()
    assert _call(world, 'post', _path(mine, '/pin')).status_code == 401


def test_a_status_says_it_is_pinned_to_the_viewers_profile(world):
    """`pinned` is the viewer's own pin as well as a community's. Another person's profile pin is not the viewer's."""
    from app.models import ProfilePin
    mine = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/pin{next(_SERIAL)}')
    with patch('app.mastodon.status_extras.federate_profile'):
        assert _ok(_call(world, 'post', _path(mine, '/pin')))['pinned'] is True
        assert _ok(_call(world, 'get', _path(mine)))['pinned'] is True
        assert _ok(_call(world, 'post', _path(mine, '/unpin')))['pinned'] is False
    assert _ok(_call(world, 'get', _path(mine)))['pinned'] is False
    db.session.add(ProfilePin(user_id=world['author'].id, post_id=world['post'].id, position=0))
    db.session.commit()
    assert _ok(_call(world, 'get', _path(world['post'])))['pinned'] is False
