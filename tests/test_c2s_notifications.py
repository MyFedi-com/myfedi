"""The C2S notifications read, stage 5 (spec docs/superpowers/specs/2026-12-19-c2s-notifications-read-design.md §5):
the owner reads their replies, mentions and new followers as ordinary activities, newest first, read-only."""
from itertools import count

import pytest

from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.activitypub.util import create_activity_of
from app.constants import NOTIF_BAN, NOTIF_COMMUNITY, NOTIF_FOLLOW, NOTIF_FOLLOW_REQUEST, NOTIF_MENTION, \
    NOTIF_MESSAGE, NOTIF_POST, NOTIF_REPLY, NOTIF_USER, VISIBILITY_FOLLOWERS
from app.models import Notification, Site
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'notifyme', local=True, with_keys=True)
    other = make_user(None, 'notifyother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    community = make_community('notifycommunity')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read:notifications')
    return {'me': me, 'other': other, 'community': community, 'app': registered, 'token': access,
            'client': app.test_client()}


def _notifications(user, query='') -> str:
    return f'/u/{user.user_name}/notifications{query}'


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _page(world, query='?page=true') -> dict:
    response = _get(world, _notifications(world['me'], query), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _all(world) -> list[dict]:
    seen, query = [], '?page=true'
    notifications = f"{world['me'].public_url()}/notifications"
    while True:
        page = _page(world, query)
        seen += page['orderedItems']
        if 'next' not in page:
            return seen
        query = page['next'].replace(notifications, '')


def _post(world, **columns):
    post = make_post(world['community'], world['me'], ap_id=f'https://test.piefed.local/post/nn{next(_SERIAL)}')
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def _comment(world, post=None, author=None):
    comment = make_post_reply(post or _post(world), author or world['other'])
    comment.ap_id = f'https://test.piefed.local/comment/nn{next(_SERIAL)}'
    db.session.commit()
    return comment


def _notify(world, kind, subtype='', author=None, read=False, **targets):
    notification = Notification(title='t', url='/x', user_id=world['me'].id, author_id=(author or world['other']).id,
                                notif_type=kind, subtype=subtype, targets=targets, read=read)
    db.session.add(notification)
    db.session.commit()
    return notification


def _created(obj) -> str:
    return create_activity_of(obj)['id']


# ------------------------------------------------------------------------------------------------- N1 and N2


def test_the_collection_names_its_first_page_and_is_private(world):
    response = _get(world, _notifications(world['me']), world['token'])
    assert response.status_code == 200 and response.mimetype == AS
    document = response.get_json()
    notifications = f"{world['me'].public_url()}/notifications"
    assert document['type'] == 'OrderedCollection' and document['id'] == notifications
    assert document['first'] == f'{notifications}?page=true' and 'totalItems' not in document
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert 'Authorization' in response.headers['Vary']
    terms = document['@context'][-1]
    assert terms['notifications']['@id'] == 'c2s:notifications' and terms['unread']['@type'] == 'xsd:boolean'
    assert terms['c2s'].endswith('/ns#')


def test_a_browser_is_sent_to_the_persons_page(world):
    response = _get(world, _notifications(world['me']), world['token'], accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_the_person_document_links_the_collection_and_lists_it_in_streams(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    notifications = f"{document['id']}/notifications"
    assert document['notifications'] == notifications and document['streams'][0] == notifications
    assert any(isinstance(part, dict) and 'notifications' in part for part in document['@context'])


def test_pages_run_newest_first_by_a_cursor(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    comments = [_comment(world) for _ in range(3)]
    for comment in comments:
        _notify(world, NOTIF_POST, post_id=comment.post_id, comment_id=comment.id)
    notifications = f"{world['me'].public_url()}/notifications"
    first = _page(world)
    assert first['type'] == 'OrderedCollectionPage' and first['partOf'] == notifications
    assert first['id'] == f'{notifications}?page=true'
    assert [item['id'] for item in first['orderedItems']] == [_created(comments[2]), _created(comments[1])]
    assert first['next'].startswith(f'{notifications}?page=true&max_id=')
    second = _page(world, first['next'].replace(notifications, ''))
    assert second['id'] == first['next']
    assert [item['id'] for item in second['orderedItems']] == [_created(comments[0])]
    assert 'next' not in second


def test_every_page_size_reads_each_one_once(world, monkeypatch):
    comments = [_comment(world) for _ in range(4)]
    for comment in comments:
        _notify(world, NOTIF_POST, post_id=comment.post_id, comment_id=comment.id)
    expected = sorted(_created(comment) for comment in comments)
    for size in (1, 2, 3, 4, 50):
        monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', size)
        seen = [item['id'] for item in _all(world)]
        assert sorted(seen) == expected and len(seen) == len(expected), size


def test_a_cursor_that_is_no_notification_id_is_the_first_page(world):
    comment = _comment(world)
    _notify(world, NOTIF_POST, post_id=comment.post_id, comment_id=comment.id)
    for cursor in ('nonsense', '-1', '0', '', '1%0A', '99999999999'):   # %0A: a trailing newline
        page = _page(world, f'?page=true&max_id={cursor}')
        assert [item['id'] for item in page['orderedItems']] == [_created(comment)]
        assert page['id'] == f"{world['me'].public_url()}/notifications?page=true"


def test_a_page_of_hidden_rows_still_leads_on(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 1)
    comment = _comment(world)
    _notify(world, NOTIF_POST, post_id=comment.post_id, comment_id=comment.id)
    gone = _comment(world)
    _notify(world, NOTIF_POST, post_id=gone.post_id, comment_id=gone.id)
    gone.deleted = True
    db.session.commit()
    first = _page(world)
    assert first['orderedItems'] == [] and 'next' in first
    assert [item['id'] for item in _all(world)] == [_created(comment)]


# --------------------------------------------------------------------------------------------------- N3 and N4


def test_replies_mentions_and_followers_are_listed_as_activities(world):
    post = _post(world)
    on_post = _comment(world, post)
    reply = _comment(world, post)
    mentioning_post = make_post(world['community'], world['other'], ap_id='https://test.piefed.local/post/nnm')
    mentioning_comment = _comment(world, post)
    db.session.commit()
    _notify(world, NOTIF_POST, post_id=post.id, comment_id=on_post.id)
    _notify(world, NOTIF_REPLY, post_id=post.id, comment_id=reply.id)
    _notify(world, NOTIF_MENTION, 'post_mention', post_id=mentioning_post.id)
    _notify(world, NOTIF_MENTION, 'comment_mention', comment_id=mentioning_comment.id)
    follow = _notify(world, NOTIF_FOLLOW)
    request = _notify(world, NOTIF_FOLLOW_REQUEST)
    items = _all(world)
    me, other = world['me'].public_url(), world['other'].public_url()
    notifications = f'{me}/notifications'
    assert items[0]['actor'] == {'type': 'Person', 'id': other, 'preferredUsername': world['other'].user_name}
    assert items[0] == {'id': f'{notifications}#{request.id}', 'type': 'Follow', 'actor': items[0]['actor'], 'object': me,
                        'published': items[0]['published'], 'unread': True, 'notificationKind': 'follow_request',
                        'notification': f'{notifications}#{request.id}'}   # stage 8 R1, stage 24 W1
    assert items[1]['id'] == f'{notifications}#{follow.id}' and items[1]['type'] == 'Follow'
    assert [item['id'] for item in items[2:]] == [_created(mentioning_comment), _created(mentioning_post),
                                                  _created(reply), _created(on_post)]
    assert all(item['type'] == 'Create' and item['unread'] is True for item in items[2:])


def test_a_follower_is_named_as_a_posts_author_is(world):
    world['other'].title = 'Other Person'
    db.session.commit()
    _notify(world, NOTIF_FOLLOW)
    actor = _all(world)[0]['actor']
    assert actor['id'] == world['other'].public_url() and actor['name'] == 'Other Person'


def test_a_read_one_has_no_unread_mark(world):
    comment = _comment(world)
    _notify(world, NOTIF_POST, read=True, post_id=comment.post_id, comment_id=comment.id)
    _notify(world, NOTIF_FOLLOW, read=True)
    assert [('unread' in item) for item in _all(world)] == [False, False]


def test_reading_marks_nothing_read(world):
    _notify(world, NOTIF_FOLLOW)
    _all(world)
    assert Notification.query.filter_by(user_id=world['me'].id).one().read is False


def test_a_comment_that_both_replies_and_mentions_is_one_item(world):
    comment = _comment(world)
    _notify(world, NOTIF_REPLY, post_id=comment.post_id, comment_id=comment.id)
    _notify(world, NOTIF_MENTION, 'comment_mention', comment_id=comment.id)
    assert [item['id'] for item in _all(world)] == [_created(comment)]


def test_only_the_owners_own_and_only_what_they_may_still_read(world):
    stranger = make_user(None, 'notifystranger', local=True)
    kept = _comment(world)
    _notify(world, NOTIF_POST, post_id=kept.post_id, comment_id=kept.id)
    theirs = Notification(title='t', url='/x', user_id=stranger.id, author_id=world['other'].id,
                          notif_type=NOTIF_FOLLOW, targets={})
    db.session.add(theirs)
    hidden = _post(world, visibility=VISIBILITY_FOLLOWERS)
    hidden.user_id = world['other'].id
    db.session.commit()
    _notify(world, NOTIF_MENTION, 'post_mention', post_id=hidden.id)   # followers-only, and I follow no one
    gone_author = make_user(None, 'notifygone', local=True)
    _notify(world, NOTIF_FOLLOW, author=gone_author)
    gone_author.deleted = True
    db.session.commit()
    assert [item['id'] for item in _all(world)] == [_created(kept)]


# --------------------------------------------------------------------------------------------------- N5 and N6


def test_no_token_or_one_that_does_not_check_out_is_401(world):
    for token in (None, 'nonsense'):
        response = _get(world, _notifications(world['me'], '?page=true'), token)
        assert response.status_code == 401
        assert response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'


def test_another_persons_token_or_an_apps_is_403(world):
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:notifications')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:notifications')
    for token in (theirs, apps):
        assert _get(world, _notifications(world['me'], '?page=true'), token).status_code == 403


def test_the_owners_token_without_the_scope_is_403_with_it(world):
    reader, _refresh = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    response = _get(world, _notifications(world['me']), reader)
    assert response.status_code == 403 and 'read:notifications' in response.headers['WWW-Authenticate']


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    assert 'activitypub.user_notifications' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    _notify(world, NOTIF_FOLLOW)
    assert [item['type'] for item in _all(world)] == ['Follow']
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:notifications')
    for token in (theirs, None):
        response = _get(world, _notifications(world['me']), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


def test_secure_modes_minimal_person_document_names_notifications(world):
    assert 'notifications' in MINIMAL_ACTOR_FIELDS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['notifications'] == f"{document['id']}/notifications" and 'streams' not in document
