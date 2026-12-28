"""A video's views. PeerTube's `POST videos/{id}/views` counts a signed-in viewer once in a window, after they have
watched as long as PeerTube asks. The count is the video's `views`, its `-views` sort and the server's local views.
Nobody signed out, and no author of their own video, is counted, and the key that marks a counted window names nobody.
Also the player settings, which take only the value that already holds, and the count's migration.
"""
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, inspect, text

from app import cache, db
from app.constants import POST_TYPE_VIDEO
from app.models import Post, utcnow
from app.oauth_server import tokens
from app.shared import views
from app.shared.media import with_media
from tests import peertube_app_contract as contract
from tests.factories import make_community, make_post, make_user
from tests.schema_history import load_revision


@pytest.fixture
def world(app, api_baseline):
    _forget_windows()   # the test Redis outlives a test, and ids start again at 1 in each
    person, author = make_user(None, 'ptviews', local=True), make_user(None, 'ptviewsauthor', local=True)
    other = make_user(None, 'ptviewsother', local=True)
    community = make_community('ptviews')
    community.show_all = True
    db.session.commit()
    local, _secret = tokens.local_client()
    tokens_of = {user.id: tokens.issue_token(local, user, tokens.LOCAL_CLIENT_SCOPE)[0]
                 for user in (person, author, other)}
    yield {'person': person, 'author': author, 'other': other, 'community': community, 'client': app.test_client(),
            'server': app.config['SERVER_URL'],
            'headers': {user_id: {'Authorization': f'Bearer {token}'} for user_id, token in tokens_of.items()}}
    _forget_windows()


def _video(world, duration=60, title='Counted video', when=None):
    post = make_post(world['community'], world['author'], ap_id=f"{world['server']}/post/ptv{uuid.uuid4().hex[:8]}",
                     title=title)
    post.type = POST_TYPE_VIDEO
    post.url = f"{world['server']}/static/media/posts/ab/cd/abcd{uuid.uuid4().hex[:11]}.mp4"
    if when is not None:
        post.posted_at = when
    with_media(post, status='ready', uuid=str(uuid.uuid4()), mime='video/mp4', bytes=1, duration_s=duration,
               width=640, height=360, fps=30, codec='h264')
    db.session.commit()
    return post


def _watch(world, post, who, seconds=None, **extra):
    """Report `seconds` watched by `who`, or by a signed-out viewer for None."""
    body = {'currentTime': seconds, **extra} if seconds is not None else None
    headers = world['headers'][who.id] if who is not None else None
    return world['client'].post(f'/api/v1/videos/{post.id}/views', headers=headers, json=body)


def _views(post):
    db.session.expire_all()
    return db.session.get(Post, post.id).view_count


def _forget_windows():
    """Let every viewer be counted again."""
    for key in views.redis_keys():
        views.app_redis().delete(key)


def test_a_viewer_is_counted_once_in_a_window_after_watching_long_enough(world):
    post = _video(world)
    assert _watch(world, post, world['person'], 3).status_code == 204
    assert _views(post) == 0   # not yet watched as long as PeerTube asks
    assert _watch(world, post, world['person'], views.COUNT_AFTER).status_code == 204
    assert _views(post) == 1
    for seconds in (20, 30, 40):
        _watch(world, post, world['person'], seconds)
    assert _views(post) == 1   # the same viewer, the same window
    _watch(world, post, world['other'], 15)
    assert _views(post) == 2
    _forget_windows()   # the window over
    _watch(world, post, world['person'], 50)
    assert _views(post) == 3


def test_a_video_shorter_than_the_wait_counts_once_watched_through(world):
    post = _video(world, duration=4)
    _watch(world, post, world['person'], 3)
    assert _views(post) == 0
    _watch(world, post, world['person'], 4)
    assert _views(post) == 1


def test_a_video_of_no_known_length_counts_after_the_wait(world):
    post = _video(world, duration=0)
    _watch(world, post, world['person'], views.COUNT_AFTER - 1)
    assert _views(post) == 0
    _watch(world, post, world['person'], views.COUNT_AFTER)
    assert _views(post) == 1


def test_nobody_signed_out_and_no_author_of_their_own_is_counted(world):
    post = _video(world)
    for _ in range(5):
        assert _watch(world, post, None, 30).status_code == 204
    assert _watch(world, post, world['author'], 30).status_code == 204
    assert _views(post) == 0
    assert views.redis_keys() == []   # a signed-out viewer writes nothing


def test_a_view_answers_alike_whether_it_was_counted(world):
    post = _video(world)
    answers = [_watch(world, post, world['person'], seconds) for seconds in (3, 30, 40)]
    assert {(answer.status_code, answer.get_data()) for answer in answers} == {(204, b'')}


def test_the_window_names_nobody(world):
    """What the window keeps is a keyed digest: neither the person nor the video is in it."""
    post = _video(world)
    _watch(world, post, world['person'], 30)
    keys = views.redis_keys()
    assert len(keys) == 1
    key = keys[0].decode() if isinstance(keys[0], bytes) else keys[0]
    digest = key.removeprefix(views.KEY_PREFIX)
    assert key.startswith(views.KEY_PREFIX) and len(digest) == 64 and int(digest, 16) >= 0   # sha-256, hex
    assert views.window_key(post.id, world['other'].id) != key   # another viewer's differs
    ttl = views.app_redis().ttl(keys[0])
    assert 0 < ttl <= views.WINDOW


@pytest.mark.parametrize('seconds', [-1, 'soon', 1.5, True, 10 ** 12])
def test_a_current_time_peertube_would_not_take_is_refused(world, seconds):
    post = _video(world)
    response = _watch(world, post, world['person'], seconds)
    assert response.status_code == 400 and response.get_json()['status'] == 400
    assert _views(post) == 0


def test_a_view_without_a_time_is_taken_and_not_counted(world):
    post = _video(world)
    assert _watch(world, post, world['person']).status_code == 204
    assert _views(post) == 0


def test_a_video_the_viewer_may_not_see_is_not_found_and_not_counted(world):
    post = _video(world)
    post.site_hidden_at = utcnow()
    db.session.commit()
    assert _watch(world, post, world['person'], 30).status_code == 404
    assert _views(post) == 0


def test_the_count_is_the_videos_views_its_sort_and_the_servers(world):
    quiet = _video(world, title='Quiet', when=utcnow() - timedelta(hours=1))
    watched = _video(world, title='Watched', when=utcnow() - timedelta(hours=2))
    _watch(world, watched, world['person'], 30)
    _watch(world, watched, world['other'], 30)
    one = world['client'].get(f'/api/v1/videos/{watched.id}').get_json()
    assert one['views'] == 2 and contract.problems(one, 'VideoDetails') == []
    listed = world['client'].get('/api/v1/videos', query_string={'sort': '-views'}).get_json()['data']
    assert [video['id'] for video in listed][:2] == [watched.id, quiet.id]
    cache.clear()
    assert world['client'].get('/api/v1/server/stats').get_json()['totalLocalVideoViews'] == 2


def test_two_viewers_at_once_are_both_counted(world):
    """The count is one UPDATE that adds one, not a read and a write, so no view is lost to another. The second view is
    committed on a connection of its own just before the first one's UPDATE runs, which is too late for a read.
    """
    post = _video(world)
    post_id = post.id
    others = []

    def another_view(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE post ') and not others:
            others.append(statement)
            with db.engine.begin() as connection:
                connection.execute(text('UPDATE post SET view_count = view_count + 1 WHERE id = :id'), {'id': post_id})

    event.listen(db.engine, 'before_cursor_execute', another_view)
    try:
        _watch(world, post, world['person'], 30)
    finally:
        event.remove(db.engine, 'before_cursor_execute', another_view)

    assert len(others) == 1
    assert _views(post) == 2


def test_a_videos_player_settings_take_what_already_holds(world):
    post = _video(world)
    path = f'/api/v1/player-settings/videos/{post.id}'
    owner = world['headers'][world['author'].id]
    assert world['client'].get(path).get_json() == {'theme': 'channel-default'}
    kept = world['client'].put(path, headers=owner, json={'theme': 'channel-default'})
    assert kept.status_code == 200 and kept.get_json() == {'theme': 'channel-default'}
    refused = world['client'].put(path, headers=owner, json={'theme': 'galaxy'})
    assert refused.status_code == 400 and 'theme' in refused.get_json()['detail']
    assert world['client'].put(path, headers=owner, json={'theme': 'neon'}).status_code == 400
    assert world['client'].put(path, headers=owner, json={}).status_code == 400
    assert world['client'].put(path, headers=world['headers'][world['person'].id],
                               json={'theme': 'channel-default'}).status_code == 403
    assert world['client'].put(path, json={'theme': 'channel-default'}).status_code == 401
    assert world['client'].put('/api/v1/player-settings/videos/999999', headers=owner,
                               json={'theme': 'channel-default'}).status_code == 404


def test_a_channels_player_settings_take_what_already_holds(world):
    path = '/api/v1/player-settings/video-channels/ptviews'
    with patch('app.peertube.player.can_moderate', return_value=True):
        kept = world['client'].put(path, headers=world['headers'][world['author'].id],
                                   json={'theme': 'instance-default'})
        assert kept.status_code == 200 and kept.get_json() == {'theme': 'instance-default'}
        assert world['client'].put(path, headers=world['headers'][world['author'].id],
                                   json={'theme': 'lucide'}).status_code == 400
    with patch('app.peertube.player.can_moderate', return_value=False):
        assert world['client'].put(path, headers=world['headers'][world['person'].id],
                                   json={'theme': 'instance-default'}).status_code == 403
    assert world['client'].put('/api/v1/player-settings/video-channels/nochannel',
                               headers=world['headers'][world['person'].id],
                               json={'theme': 'instance-default'}).status_code == 404


def test_the_migration_chains_and_reverses(app, api_baseline):
    migration = load_revision('*_post_view_count.py')
    assert migration.down_revision == 'f3b7d9a1c5e8'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'view_count' not in {c['name'] for c in inspect(connection).get_columns('post')}
            migration.upgrade()
            assert 'view_count' in {c['name'] for c in inspect(connection).get_columns('post')}
        connection.commit()
    community, author = make_community('ptviewsmig'), make_user(None, 'ptviewsmig', local=True)
    post = make_post(community, author, ap_id='https://piefed.example/post/ptviewsmig')
    db.session.commit()
    assert _views(post) == 0
