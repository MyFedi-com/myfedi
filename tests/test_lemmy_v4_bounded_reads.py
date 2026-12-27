"""Lemmy 1.0's merged lists (the modlog and the notifications) read a bounded number of rows, however deep the cursor
or large the limit. A caller could otherwise make every merged list read thousands of rows by naming a deep page. The
cursor is the last entry answered, so each list needs at most `limit + 1` rows.
"""
from datetime import timedelta

import pytest
from sqlalchemy.orm import Query

from app import db
from app.api.alpha.utils import misc
from app.constants import NOTIF_COMMUNITY
from app.lemmy.v4.paging import keyset_cursor as paging_cursor
from app.models import ModLog, Notification, utcnow
from app.utils import set_setting
from tests.factories import make_community, make_post, make_user
from tests.lemmy_v4_client import call, refused

MODLOG = 'PagedResponse<ModlogView>'
NOTIFICATIONS = 'PagedResponse<NotificationView>'


@pytest.fixture
def logged(lemmy_v4):
    """Five public site bans, a minute apart, of five people."""
    set_setting('public_modlog', True)
    now = utcnow()
    for n in range(5):
        target = make_user(None, f'lemmyfourbanned{n}', local=True)
        db.session.add(ModLog(user_id=1, type='mod', action='ban_user', public=True, target_user_id=target.id,
                              reason=f'r{n}', created_at=now - timedelta(minutes=n)))
    db.session.commit()
    return lemmy_v4


def _walk(world, path, model, limit):
    """Every page of a list, following its cursors to the end."""
    seen, cursor = [], None
    for _ in range(10):
        body = call(world, 'get', path, {'limit': limit, **({'page_cursor': cursor} if cursor else {})}, model)
        seen.append(body['items'])
        cursor = body.get('next_page')
        if cursor is None:
            return seen
    raise AssertionError('the cursor never ended')


def test_a_deep_modlog_cursor_reads_no_more_than_a_page(logged, monkeypatch):
    asked = []
    real = misc.get_modlog
    monkeypatch.setattr('app.lemmy.v4.moderation.get_modlog', lambda auth, data: asked.append(data) or real(auth, data))
    assert refused(logged, 'get', '/modlog', {'limit': '50', 'page_cursor': '100000'}) == \
        'couldnt_parse_pagination_token'
    call(logged, 'get', '/modlog', {'limit': '50'}, MODLOG)
    assert asked and all(int(data['limit']) <= 51 and int(data.get('page', 1)) == 1 for data in asked)
    assert 'before' not in asked[0]


def test_the_modlog_pages_by_its_last_entry(logged):
    pages = _walk(logged, '/modlog', MODLOG, 2)
    reasons = [entry['modlog']['reason'] for page in pages for entry in page]
    assert [len(page) for page in pages] == [2, 2, 1] and reasons == ['r0', 'r1', 'r2', 'r3', 'r4']


def test_alpha_s_modlog_takes_no_limit_above_its_page_length(logged, app, monkeypatch):
    monkeypatch.setitem(app.config, 'PAGE_LENGTH', 2)
    with app.test_request_context('/api/alpha/modlog'):
        assert len(misc.get_modlog(None, {'limit': 10 ** 9})['banned']) == 2
        for wrong in ({'limit': 0}, {'page': 0}):
            with pytest.raises(Exception, match='invalid_request'):
                misc.get_modlog(None, wrong)


@pytest.fixture
def notified(lemmy_v4):
    """Five notifications of new posts, a minute apart."""
    person, community = lemmy_v4['person'], make_community('lemmyfourbounded')
    now = utcnow()
    for n in range(5):
        post = make_post(community, person, ap_id=f'https://test.piefed.local/post/fourbounded{n}')
        db.session.add(Notification(title=f'n{n}', url='/', user_id=person.id, author_id=person.id,
                                    notif_type=NOTIF_COMMUNITY, subtype='new_post_in_followed_community',
                                    targets={'post_id': post.id, 'community_id': community.id},
                                    created_at=now - timedelta(minutes=n)))
    db.session.commit()
    return lemmy_v4


def test_a_deep_notification_cursor_is_no_page(notified):
    assert refused(notified, 'get', '/account/notification/list', {'limit': '50', 'page_cursor': '100000'}) == \
        'couldnt_parse_pagination_token'


def test_the_notifications_page_by_their_last_entry_reading_a_page_each(notified, monkeypatch):
    limits = []
    original = Query.limit
    monkeypatch.setattr(Query, 'limit', lambda self, n: limits.append(n) or original(self, n))
    pages = _walk(notified, '/account/notification/list', NOTIFICATIONS, 2)
    assert [len(page) for page in pages] == [2, 2, 1]
    items = [item['notification'] for page in pages for item in page]
    assert len({item['id'] for item in items}) == 5
    assert [item['published_at'] for item in items] == sorted((item['published_at'] for item in items), reverse=True)
    assert limits and max(limits) <= 3


def test_a_modlog_cursor_names_a_position_and_tells_nothing_of_hidden_entries(logged):
    """If the cursor were an entry's id that the server looks up, a hidden entry's id would answer differently from an
    id nobody holds. It is a position in time instead, so nothing is looked up by it, and no page shows a hidden entry.
    """
    hidden = ModLog(user_id=1, type='mod', action='ban_user', public=False, target_user_id=1, reason='secret',
                    created_at=utcnow() - timedelta(minutes=2, seconds=30))
    db.session.add(hidden)
    db.session.commit()
    nobody = hidden.id + 1000
    answers = [logged['client'].get('/api/v4/modlog', query_string={'page_cursor': str(cursor)}, headers={})
               for cursor in (hidden.id, nobody)]
    assert [(answer.status_code, answer.get_json()) for answer in answers] == \
        [(400, {'error': 'couldnt_parse_pagination_token'})] * 2
    at_hidden = paging_cursor(hidden.created_at, hidden.id)
    at_nobody = paging_cursor(hidden.created_at, nobody)
    assert call(logged, 'get', '/modlog', {'page_cursor': at_hidden}, MODLOG, headers={}) == \
        call(logged, 'get', '/modlog', {'page_cursor': at_nobody}, MODLOG, headers={})
    reasons = [entry['modlog']['reason'] for page in _walk({**logged, 'headers': {}}, '/modlog', MODLOG, 1)
               for entry in page]
    assert reasons == ['r0', 'r1', 'r2', 'r3', 'r4']


def test_a_cursor_past_any_time_is_refused(logged):
    assert refused(logged, 'get', '/modlog', {'page_cursor': f'{10 ** 20}_1'}) == 'couldnt_parse_pagination_token'
