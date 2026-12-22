"""C2S stage 18 (spec docs/superpowers/specs/2026-12-22-c2s-video-copies-design.md §5): which posts get a copy (V1),
the signed address an owner's read names (V2), what is remembered of a failed copy (V5), and keeping and deleting
copies (V6).

The copy directory is a tmp_path put in VIDEO_COPY_DIR; Redis is `redis_double`'s fakeredis. File ages are set with
`os.utime`, so nothing sleeps."""
import os
import time
from itertools import count
from types import SimpleNamespace

import pytest
from celery import Task as celery_Task
from redis.exceptions import ConnectionError as RedisConnectionError

from app import cli, db
from app.activitypub import reader_media
from app.celery_acting import ACTING_HEADER
from app.constants import POST_TYPE_LINK, POST_TYPE_VIDEO
from app.extensions import celery
from app.models import CronJobLog, Post
from app import video_copy
from app.video_copy import (TEMPORARY_MAX_AGE, address, copies_total, copy_document, copy_path, evict, forget,
                            forget_task, is_copyable, is_dead, is_federated_video, reader_of, remember_dead, scaled,
                            source_of, source_path)
from tests.factories import make_community, make_instance, make_post, make_user

HERE = 'https://test.piefed.local'
MB = 1000 * 1000
DAY = 24 * 3600
_SERIAL = count(1)


@pytest.fixture
def store(app, tmp_path, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path))
    return tmp_path


@pytest.fixture
def world(app, db_session):
    tube = make_instance('tube.example', software='peertube')
    return SimpleNamespace(author=make_user(tube, 'vcauthor'), local=make_user(None, 'vclocal', local=True),
                           reader=make_user(None, 'vcreader', local=True), group=make_community('vcgroup'))


def video(world, url, ap_id='', author=None, **columns) -> Post:
    """A video post of `author` (the remote one unless given) whose url is `url`, with its own id unless `ap_id` is
    given (None: a local post's)."""
    author = author or world.author
    ap_id = f'https://tube.example/p/{next(_SERIAL)}' if ap_id == '' else ap_id
    post = make_post(world.group, author, ap_id, title='a video')
    post.type, post.url, post.instance_id = POST_TYPE_VIDEO, url, author.instance_id
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def peertube(world, **columns) -> Post:
    """A post filed from a PeerTube Video: its url is the object's id, a `videos/watch` page."""
    object_id = f'https://tube.example/videos/watch/{next(_SERIAL)}'
    return video(world, object_id, ap_id=object_id, **columns)


def aged(path, age, size=10):
    path.write_bytes(b'x' * size)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def copy_of(store, post, age=60, size=10, source=None):
    """The post's copy, last played `age` seconds ago, made from `source` (its url unless given)."""
    source_path(store, post.id).write_text(post.url if source is None else source)
    return aged(copy_path(store, post.id), age, size)


# ---------------------------------------------------------------------------------------------------------------- V1


def test_a_video_file_on_another_server_is_copied(world):
    assert is_copyable(video(world, 'https://files.example/v.mp4'))


def test_a_local_members_link_to_another_servers_file_is_copied(world):
    assert is_copyable(video(world, 'https://files.example/v.webm', author=world.local, ap_id=None))


def test_a_fediverse_video_is_copied_though_its_id_is_a_watch_page(world):
    post = peertube(world)
    assert is_federated_video(post) and is_copyable(post)


@pytest.mark.parametrize('url', [
    'https://www.youtube.com/watch?v=x.mp4',         # a video site's page
    'https://tube.example/videos/watch/1',           # a watch page of a post not filed from that Video
    'https://files.example/v.html',                  # no video file
    f'{HERE}/static/media/video/v.mp4',              # our own upload (M5 gives it)
    'ftp://files.example/v.mp4',                     # no http(s)
    '',
    None])
def test_anything_else_is_not(world, url):
    assert not is_copyable(video(world, url))


def test_a_deleted_post_or_one_of_another_type_is_not(world):
    assert not is_copyable(video(world, 'https://files.example/v.mp4', deleted=True))
    assert not is_copyable(video(world, 'https://files.example/v.mp4', type=POST_TYPE_LINK))
    assert not is_copyable(None)


def test_our_own_post_whose_url_is_its_id_is_no_fediverse_video(world):
    post = video(world, f'{HERE}/post/1', ap_id=f'{HERE}/post/1', author=world.local)
    assert not is_federated_video(post) and not is_copyable(post)


# ----------------------------------------------------------------------------------------------------- the address


def test_the_address_names_the_reader_and_checks_out_only_for_them(app):
    url = address(7, 42, HERE)
    prefix, signature = url.rsplit('/', 1)
    reader, expires, mac = signature.split('.')
    assert prefix == f'{HERE}/c2s/video/7' and reader == '42'
    assert reader_of(7, signature) == 42
    assert reader_of(8, signature) is None                                    # another post
    assert reader_of(7, f'43.{expires}.{mac}') is None                        # another reader
    assert reader_of(7, f'42.{int(expires) + 3600}.{mac}') is None            # a later expiry
    assert reader_of(7, f'42.{expires}.' + '0' * 64) is None                  # a guessed signature


def clock(monkeypatch, now):
    """The time app.video_copy sees (only it: the module's own name for `time`)."""
    monkeypatch.setattr(video_copy, 'time', SimpleNamespace(time=lambda: now))


def test_the_address_expires_a_day_after_it_is_given_rounded_up_to_the_hour(app, monkeypatch):
    """G: VIDEO_COPY_ADDRESS_SECONDS (the Owner's day); the hour's rounding gives the reads of an hour one address."""
    hour = 1_800_000_000 - 1_800_000_000 % 3600
    clock(monkeypatch, hour + 1)
    signature = address(7, 42, HERE).rsplit('/', 1)[1]
    assert signature.split('.')[1] == str(hour + 3600 + 86400)
    clock(monkeypatch, hour + 3600)
    assert address(7, 42, HERE).rsplit('/', 1)[1] == signature   # the same address within the hour
    clock(monkeypatch, hour + 3600 + 86400 - 1)
    assert reader_of(7, signature) == 42
    clock(monkeypatch, hour + 3600 + 86400)
    assert reader_of(7, signature) is None   # expired


def test_the_lifetime_is_the_setting(app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_ADDRESS_SECONDS', 7200)
    clock(monkeypatch, 3600 * 1000)
    assert address(7, 42, HERE).rsplit('/', 1)[1].split('.')[1] == str(3600 * 1002)


MAC = 'a' * 64


@pytest.mark.parametrize('signature', [
    '', '42', '42.', f'42.{MAC}', f'x.1900000000.{MAC}', f'042.1900000000.{MAC}', f'42.01900000000.{MAC}',
    f'42.1900000000.{MAC.upper()}', f'42.1900000000.{MAC[1:]}', f'9999999999.1900000000.{MAC}',
    f'42.1900000000.{MAC}\n', f'42.1234567890123.{MAC}', f'42..{MAC}', f'42.0.{MAC}'])
def test_a_malformed_signature_names_nobody(app, signature):
    assert reader_of(7, signature) is None


def test_a_post_id_out_of_range_names_nobody(app):
    signature = address(7, 42, HERE).rsplit('/', 1)[1]
    assert reader_of(0, signature) is None and reader_of(2 ** 31, signature) is None


def test_the_address_depends_on_the_secret_key(app, monkeypatch):
    before = address(7, 42, HERE)
    monkeypatch.setitem(app.config, 'SECRET_KEY', 'another key')
    assert address(7, 42, HERE) != before
    assert reader_of(7, before.rsplit('/', 1)[1]) is None


@pytest.mark.parametrize('width, height, expected', [
    (1920, 1080, (854, 480)), (1080, 1920, (480, 854)), (640, 480, (640, 480)), (480, 270, (480, 270)),
    (1000, 1000, (480, 480)), (3, 1000, (3, 1000))])
def test_dimensions_are_scaled_as_the_transcode_scales_them(width, height, expected):
    assert scaled(width, height, 480) == expected


def test_an_odd_limit_is_scaled_to_the_even_side_below_it():
    assert scaled(1920, 1080, 361) == (640, 360)


# ---------------------------------------------------------------------------------------------------------------- V2


def test_an_owners_read_names_the_copy_beside_the_link(world, store, monkeypatch):
    clock(monkeypatch, 1_800_000_000)   # one hour for both addresses
    post = video(world, 'https://files.example/v.mp4')
    activity = {'object': {'attachment': [{'type': 'Link', 'href': post.url}]}}
    reader_media.for_reader(activity, post, world.reader)
    link, document = activity['object']['attachment']
    assert link == {'type': 'Link', 'href': post.url}
    assert document == {'type': 'Document', 'mediaType': 'video/mp4',
                        'url': address(post.id, world.reader.id, reader_media.reader_base(world.reader))}


def test_the_copy_says_the_objects_length_and_its_own_shape(world, store):
    post = peertube(world)
    activity = {'object': {'duration': 'PT61S', 'width': 1280, 'height': 720}}
    reader_media.for_reader(activity, post, world.reader)
    document, = activity['object']['attachment']
    assert (document['duration'], document['width'], document['height']) == ('PT61S', 854, 480)


@pytest.mark.parametrize('said', [{'duration': '', 'width': 0, 'height': 720}, {'duration': 61, 'width': True},
                                  {'width': 1280}])
def test_what_the_object_did_not_say_plainly_is_left_out(world, store, said):
    document = copy_document(peertube(world), world.reader, HERE, said)
    assert set(document) == {'type', 'mediaType', 'url'}


def test_no_copy_is_named_while_the_feature_is_off(world, app, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', None)
    activity = {'object': {}}
    reader_media.for_reader(activity, video(world, 'https://files.example/v.mp4'), world.reader)
    assert 'attachment' not in activity['object']


def test_no_copy_for_a_post_that_is_not_v1_or_a_comment(world, store):
    post = video(world, 'https://www.youtube.com/watch?v=x')
    activity = {'object': {}}
    reader_media.for_reader(activity, post, world.reader)
    assert 'attachment' not in activity['object']
    assert copy_document(post, world.reader, HERE, {}) is None


def test_another_servers_document_gives_way_to_the_copy_named_once(world, store):
    post = video(world, 'https://files.example/v.mp4')
    activity = {'object': {'attachment': [{'type': 'Document', 'mediaType': 'video/mp4', 'url': post.url}]}}
    reader_media.for_reader(activity, post, world.reader)
    assert activity['object']['attachment'] == [copy_document(post, world.reader,
                                                              reader_media.reader_base(world.reader), {})]


# ---------------------------------------------------------------------------------------------------------------- V5


def test_a_failed_copy_is_remembered_for_an_hour(store, redis_double):
    assert not is_dead(5)
    remember_dead(5)
    assert is_dead(5) and 3590 < redis_double.ttl('video_copy:dead:5') <= 3600


def test_a_store_that_cannot_answer_remembers_nothing_and_says_alive(store, monkeypatch, caplog):
    class Down:
        def __getattr__(self, name):
            def refuse(*args, **kwargs):
                raise RedisConnectionError('down')
            return refuse
    monkeypatch.setattr('app.redis_client', Down())
    remember_dead(5)
    assert not is_dead(5)
    assert 'could not remember post 5 as failed: ConnectionError' in caplog.text
    forget(5)   # nothing to clear, and no error


# ---------------------------------------------------------------------------------------------------------------- V6


def test_a_copy_unplayed_for_a_week_is_deleted(world, store):
    stale, fresh = (copy_of(store, video(world, f'https://files.example/{n}.mp4'), age)
                    for n, age in ((1, 7 * DAY + 60), (2, 7 * DAY - 60)))
    assert evict() == 10
    assert not source_path(store, int(stale.stem)).exists() and source_path(store, int(fresh.stem)).exists()
    assert not stale.exists() and fresh.exists()


def test_the_least_recently_played_go_first_until_the_copies_are_at_90_percent(world, store, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 1000)
    paths = [copy_of(store, video(world, f'https://files.example/{n}.mp4'), 1000 - n, size=100)
             for n in range(11)]   # 1100 bytes, the first the least recently played
    assert evict() == 200
    assert [path.exists() for path in paths] == [False, False] + [True] * 9


def test_at_the_cap_nothing_goes(world, store, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 1000)
    paths = [copy_of(store, video(world, f'https://files.example/{n}.mp4'), n, size=100) for n in range(10)]
    assert evict() == 0 and all(path.exists() for path in paths)


def test_room_for_a_copy_about_to_be_made_counts_it(world, store, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_CAP_BYTES', 1000)
    paths = [copy_of(store, video(world, f'https://files.example/{n}.mp4'), 100 - n, size=100)
             for n in range(8)]   # 800 bytes, and 300 to come
    assert evict(reserve=300) == 200   # to 600 + 300 = 900, 90% of the cap
    assert [path.exists() for path in paths] == [False, False] + [True] * 6


def test_the_copy_of_a_post_gone_or_no_longer_v1_is_deleted(world, store):
    kept = copy_of(store, video(world, 'https://files.example/a.mp4'))
    deleted = copy_of(store, video(world, 'https://files.example/b.mp4', deleted=True))
    gone = aged(store / '999999.mp4', 60)
    evict()
    assert kept.exists() and not deleted.exists() and not gone.exists()


def test_a_copy_not_made_from_the_posts_url_as_it_is_now_is_deleted(world, store):
    """A: an edit the commit hook missed, or a copy whose source is not known."""
    other = copy_of(store, video(world, 'https://files.example/a.mp4'), source='https://files.example/old.mp4')
    unknown = video(world, 'https://files.example/b.mp4')
    unknown_copy = aged(copy_path(store, unknown.id), 60)
    undecodable = copy_of(store, video(world, 'https://files.example/c.mp4'))
    source_path(store, int(undecodable.stem)).write_bytes(b'\xff\xfe')
    assert evict() == 30
    assert not other.exists() and not unknown_copy.exists() and not undecodable.exists()
    assert sorted(path.name for path in store.iterdir()) == []
    assert source_of(store, unknown.id) is None


def test_a_source_without_its_copy_goes_once_it_is_stale(world, store):
    """Until then its copy may be being renamed into place, the source first."""
    stale, fresh = aged(store / '5.src', TEMPORARY_MAX_AGE + 60), aged(store / '6.src', TEMPORARY_MAX_AGE - 60)
    beside = copy_of(store, video(world, 'https://files.example/a.mp4'), age=TEMPORARY_MAX_AGE + 60)
    stamp = time.time() - TEMPORARY_MAX_AGE - 60
    os.utime(source_path(store, int(beside.stem)), (stamp, stamp))
    (store / '7.src').mkdir()
    others = [aged(store / name, 30 * DAY) for name in ('05.src', 'a.src')]
    assert evict() == 0
    assert not stale.exists() and fresh.exists() and beside.exists() and source_path(store, int(beside.stem)).exists()
    assert (store / '7.src').is_dir() and all(path.exists() for path in others)


def test_only_copies_and_temporary_files_are_looked_at(world, store):
    stale_tmp, fresh_tmp = store / ('.tmp-' + 'a' * 32), store / ('.tmp-' + 'b' * 32)
    aged(stale_tmp, TEMPORARY_MAX_AGE + 60, size=7)
    aged(fresh_tmp, 3601, size=5)   # a copy may take longer than the onion cache's hour
    others = [aged(store / name, 30 * DAY) for name in ('notes.txt', '01.mp4', '1.webm', 'a.mp4')]
    (store / '12.mp4').mkdir()
    os.symlink(store / 'notes.txt', store / '13.mp4')
    assert evict() == 7
    assert not stale_tmp.exists() and fresh_tmp.exists() and all(path.exists() for path in others)
    assert (store / '12.mp4').is_dir() and (store / '13.mp4').is_symlink()
    assert copies_total(store) == 0


def test_a_file_removed_meanwhile_is_skipped(world, store, monkeypatch):
    copy = copy_of(store, video(world, 'https://files.example/a.mp4'), 60)
    real_scandir = os.scandir

    def scandir(path):
        entries = list(real_scandir(path))
        copy.unlink()
        return iter(entries)
    monkeypatch.setattr(video_copy.os, 'scandir', scandir)
    assert evict() == 0


def test_an_entry_deleted_between_the_scan_and_the_unlink_is_counted_freed(world, store, app, monkeypatch):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_KEEP_DAYS', 0)
    copy = copy_of(store, video(world, 'https://files.example/a.mp4'), 60)
    real_unlink = os.unlink

    def unlink(path):
        real_unlink(path)
        if path == str(copy):
            raise FileNotFoundError(path)
    monkeypatch.setattr(video_copy.os, 'unlink', unlink)
    assert evict() == 10 and not copy.exists()


def test_eviction_does_nothing_when_off_or_when_the_directory_is_absent(app, tmp_path, monkeypatch, redis_double):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', None)
    assert evict() == 0
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', str(tmp_path / 'absent'))
    assert evict() == 0 and copies_total(tmp_path / 'absent') is None
    assert not (tmp_path / 'absent').exists()   # never created


def test_the_daily_command_evicts_and_logs_its_run(world, store, app):
    stale = copy_of(store, video(world, 'https://files.example/a.mp4'), 8 * DAY)
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    result = app.test_cli_runner().invoke(args=['evict_video_copies'])
    assert result.exit_code == 0, result.output
    assert not stale.exists()
    assert CronJobLog.query.filter_by(name='evict_video_copies').one()


# ----------------------------------------------------------------------------------------- deleted or edited posts


@pytest.fixture
def queued(monkeypatch):
    """The posts whose `forget_task` a commit queued, instead of running it: in a worker it runs after the commit,
    and inline it would run inside it."""
    calls = []

    def apply_async(args, headers):
        assert headers == {ACTING_HEADER: None}   # named, so no lookup in the committed session
        calls.append(args[0])
    monkeypatch.setattr(forget_task, 'apply_async', apply_async)
    return calls


@pytest.mark.parametrize('change', [
    lambda post: setattr(post, 'deleted', True),
    lambda post: setattr(post, 'url', 'https://files.example/other.mp4'),
    lambda post: setattr(post, 'type', POST_TYPE_LINK)])
def test_a_deleted_post_or_one_whose_video_changed_loses_its_copy_once_it_commits(world, store, redis_double, queued,
                                                                                  change):
    post = video(world, 'https://files.example/v.mp4')
    copy = copy_of(store, post)
    queued.clear()   # making the post a video is a change too
    remember_dead(post.id)
    change(post)
    db.session.flush()
    assert queued == []   # not before the commit
    db.session.commit()
    assert queued == [post.id] and copy.exists()   # queued where the copies are kept
    forget_task(post.id)
    assert not copy.exists() and not source_path(store, post.id).exists() and not is_dead(post.id)


def test_a_purged_posts_copy_goes(world, store, queued):
    post = video(world, 'https://files.example/v.mp4')
    copy = copy_of(store, post)
    queued.clear()   # making the post a video is a change too
    post_id = post.id
    db.session.delete(post)
    db.session.commit()
    assert queued == [post_id]
    forget_task(post_id)
    assert not copy.exists() and not source_path(store, post_id).exists()


@pytest.mark.parametrize('change', [
    lambda post: setattr(post, 'title', 'renamed'),
    lambda post: setattr(post, 'edited_at', post.posted_at)])   # every Update sets it, PeerTube's of its likes too
def test_another_change_keeps_the_copy(world, store, queued, change):
    post = video(world, 'https://files.example/v.mp4')
    copy = copy_of(store, post)
    queued.clear()   # making the post a video is a change too
    change(post)
    db.session.commit()
    assert queued == [] and copy.exists()


def test_a_rolled_back_change_keeps_the_copy(world, store, queued):
    post = video(world, 'https://files.example/v.mp4')
    queued.clear()   # making the post a video is a change too
    post.deleted = True
    db.session.flush()
    db.session.rollback()
    db.session.commit()
    assert queued == []


def test_only_the_outermost_commit_queues_and_a_savepoints_rollback_keeps_the_outer_change(world, store, queued):
    post, other = video(world, 'https://files.example/v.mp4'), video(world, 'https://files.example/w.mp4')
    queued.clear()   # making the post a video is a change too
    post.deleted = True
    db.session.flush()
    with db.session.begin_nested():
        other.url = 'https://files.example/x.mp4'
    assert queued == []   # the savepoint's release
    savepoint = db.session.begin_nested()
    other.deleted = True
    db.session.flush()
    savepoint.rollback()
    db.session.commit()
    assert queued == sorted([post.id, other.id])


def test_only_a_post_that_is_or_was_a_video_queues_anything(world, store, queued):
    link = video(world, 'https://files.example/v.mp4', type=POST_TYPE_LINK)
    queued.clear()   # its making, from a type never loaded
    link.url = 'https://files.example/other.mp4'
    db.session.commit()
    assert link.type == POST_TYPE_LINK   # loaded
    db.session.delete(link)
    db.session.commit()
    assert queued == []
    was = video(world, 'https://files.example/w.mp4')
    queued.clear()   # making the post a video is a change too
    was.type = POST_TYPE_LINK
    db.session.commit()
    assert queued == [was.id]


def test_a_deleted_post_whose_type_was_never_loaded_may_have_been_a_video(world, store, queued):
    post = video(world, 'https://files.example/v.mp4', type=POST_TYPE_LINK)
    post_id = post.id
    queued.clear()
    db.session.delete(post)
    db.session.expire(post, ['type'])
    db.session.commit()
    assert queued == [post_id]


def test_nothing_is_queued_while_the_feature_is_off(world, app, tmp_path, monkeypatch, redis_double, queued):
    monkeypatch.setitem(app.config, 'VIDEO_COPY_DIR', None)
    post = video(world, 'https://files.example/v.mp4')
    copy = aged(tmp_path / f'{post.id}.mp4', 60)
    post.deleted = True
    db.session.commit()
    assert queued == []
    forget_task(post.id)
    assert copy.exists()


def test_a_change_outside_the_app_queues_nothing(world, store, monkeypatch, queued):
    post = video(world, 'https://files.example/v.mp4')
    queued.clear()   # making the post a video is a change too
    monkeypatch.setattr(video_copy, 'has_app_context', lambda: False)
    post.deleted = True
    db.session.commit()
    assert queued == []   # eviction deletes it: its post is no longer V1


def test_the_task_goes_to_the_copies_queue(app):
    assert forget_task.name == 'app.video_copy.forget_task'
    assert celery.conf.CELERY_ROUTES[forget_task.name] == {'queue': 'video_copies'}


def test_a_named_domain_is_not_looked_up(app, monkeypatch):
    """app.celery_acting: a caller that names the queuing domain (as the commit's queuing must) gets no lookup."""
    def lookup():
        raise AssertionError('looked up')
    monkeypatch.setattr('app.celery_acting._queuing_domain_id', lookup)
    sent = []
    monkeypatch.setattr(celery_Task, 'apply_async', lambda self, *args, **options: sent.append(options['headers']))
    forget_task.apply_async((5,), headers={ACTING_HEADER: None})
    assert sent == [{ACTING_HEADER: None}]


def test_a_copy_still_made_from_the_posts_url_is_kept_by_the_task(world, store, redis_double):
    """The task reads the post afresh: a change undone before it ran leaves a copy that is still right."""
    post = video(world, 'https://files.example/v.mp4')
    copy = copy_of(store, post)
    remember_dead(post.id)
    forget_task(post.id)
    assert copy.exists() and source_path(store, post.id).exists() and not is_dead(post.id)


def test_a_copy_that_cannot_be_deleted_is_logged(world, store, monkeypatch, caplog):
    post = video(world, 'https://files.example/v.mp4', deleted=True)
    def unlink(self, missing_ok=False):
        raise PermissionError('locked')
    monkeypatch.setattr(video_copy.pathlib.Path, 'unlink', unlink)
    forget_task(post.id)
    assert f'could not delete the copy of post {post.id}: PermissionError' in caplog.text


def test_a_deletion_that_cannot_be_queued_is_logged_and_the_commit_stands(world, store, monkeypatch, caplog):
    def down(args, headers):
        raise ConnectionRefusedError('broker down')
    monkeypatch.setattr(forget_task, 'apply_async', down)
    post = video(world, 'https://files.example/v.mp4')
    post.deleted = True
    db.session.commit()
    assert db.session.get(Post, post.id).deleted
    assert f"could not queue the deletion of post {post.id}'s copy: ConnectionRefusedError" in caplog.text
