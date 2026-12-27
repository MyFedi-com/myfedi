"""`flask publish-scheduled-posts` (app/cli.py), which publishes a scheduled post when its time comes: once, or once per
occurrence of a repeating schedule (a post with uploaded media only once). Whether the author may post is checked again
each time, because they may have been banned since they scheduled it.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import cli, db
from app.constants import POST_STATUS_PUBLISHED, POST_STATUS_SCHEDULED, POST_TYPE_IMAGE, POST_TYPE_POLL
from app.models import Community, CommunityMember, File, ModLog, Poll, Post, PostVote, utcnow
from tests.factories import (make_community, make_community_ban, make_community_member,
                             make_instance, make_poll, make_user)


@pytest.fixture
def scheduled(app, db_session, monkeypatch):
    """A verified local author and a post of theirs whose scheduled time has passed."""
    from types import SimpleNamespace

    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)  # takes user id 1, which counts as an admin
    author = make_user(instance, 'author', local=True, with_keys=True)
    author.verified = True
    community = make_community('general')
    db.session.commit()
    make_community_member(author, community)
    post = Post(user_id=author.id, community_id=community.id, instance_id=instance.id,
                title='scheduled', body='', type=1, status=POST_STATUS_SCHEDULED,
                timezone='UTC', scheduled_for=utcnow() - timedelta(hours=1),
                posted_at=utcnow(), created_at=utcnow())
    db.session.add(post)
    db.session.commit()
    monkeypatch.setattr('app.cli.task_selector', lambda *a, **k: None)
    monkeypatch.setattr('app.cli.notify_about_post', lambda *a, **k: None)
    cli.register(app)  # pyfedi.py registers the commands; the test app has none
    return SimpleNamespace(author=author, community=community, post=post)


def _publish(app):
    result = app.test_cli_runner().invoke(args=['publish-scheduled-posts'])
    assert result.exception is None, result.exception


def test_a_one_shot_post_by_an_author_who_may_post_is_published(app, scheduled):
    """The control."""
    _publish(app)

    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_PUBLISHED


@pytest.mark.parametrize('repeat', [None, 'daily'])
def test_publishing_a_scheduled_post_bumps_the_communitys_last_active(app, scheduled, repeat):
    """last_active is the community feed's ETag, so left alone it would tell a feed reader that nothing changed."""
    scheduled.post.repeat = repeat
    scheduled.community.last_active = utcnow() - timedelta(days=3)
    db.session.commit()
    before = scheduled.community.last_active

    _publish(app)

    db.session.expire_all()
    assert Post.query.filter_by(status=POST_STATUS_PUBLISHED).count() == 1
    assert db.session.get(Community, scheduled.community.id).last_active > before + timedelta(days=2)


def test_a_one_shot_post_by_an_author_banned_since_is_not_published(app, scheduled):
    make_community_ban(scheduled.author, scheduled.community)

    _publish(app)

    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_SCHEDULED


def test_a_repeating_post_skips_a_refused_occurrence_and_keeps_its_schedule(app, scheduled):
    scheduled.post.repeat = 'daily'
    db.session.commit()
    due = scheduled.post.scheduled_for
    make_community_ban(scheduled.author, scheduled.community)

    _publish(app)

    assert Post.query.count() == 1
    assert db.session.get(Post, scheduled.post.id).scheduled_for == due + timedelta(days=1)


def test_a_repeating_post_by_an_author_who_may_post_publishes_a_copy(app, scheduled):
    """The repeating control."""
    scheduled.post.repeat = 'daily'
    db.session.commit()

    _publish(app)

    assert Post.query.filter_by(status=POST_STATUS_PUBLISHED).count() == 1


def test_a_repeating_media_post_is_published_once_and_never_copied(app, scheduled, caplog):
    """Copies would share the original's media file, so purging any one of them would remove it from all."""
    post = scheduled.post
    post.repeat = 'daily'
    post.url = 'https://test.piefed.local/static/media/posts/ab/cd/abcdefghijklmno.mp4'
    post.extensions = {'media': {'status': 'ready', 'uuid': '5b0c1a7e-0000-4000-8000-000000000000',
                                 'mime': 'video/mp4', 'bytes': 10}}
    db.session.commit()

    with caplog.at_level('INFO'):
        _publish(app)

    assert Post.query.count() == 1
    published = db.session.get(Post, post.id)
    assert published.status == POST_STATUS_PUBLISHED and published.scheduled_for is None
    assert f'Scheduled post {post.id} has uploaded media: published once, not repeated' in caplog.text


def test_a_scheduled_sticky_post_is_featured_when_it_is_published(app, scheduled, monkeypatch):
    """add_post leaves the sticky of an unpublished post to the publisher."""
    sent = []
    monkeypatch.setattr('app.shared.post.task_selector', lambda key, **kw: sent.append((key, kw)))
    CommunityMember.query.filter_by(user_id=scheduled.author.id).one().is_moderator = True
    scheduled.post.sticky = True
    db.session.commit()

    _publish(app)

    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_PUBLISHED
    assert sent == [('sticky_post', {'user_id': scheduled.author.id, 'post_id': scheduled.post.id})]
    assert ModLog.query.filter_by(action='featured_post').count() == 1


@pytest.mark.parametrize('blank', [None, ''])
def test_a_post_whose_author_never_chose_a_timezone_is_published_in_utc(app, scheduled, blank):
    """An empty string, which an API client may send, is no timezone either."""
    scheduled.post.timezone = blank
    scheduled.author.timezone = None
    db.session.commit()

    _publish(app)

    post = db.session.get(Post, scheduled.post.id)
    assert post.status == POST_STATUS_PUBLISHED and post.timezone == 'UTC'


def _freeze(monkeypatch, moment):
    """Stop app.cli's clock at `moment` (naive UTC), for both its naive and its aware reading."""
    def frozen(naive=True):
        return moment if naive else moment.replace(tzinfo=ZoneInfo('UTC'))
    monkeypatch.setattr('app.cli.utcnow', frozen)


def test_a_post_not_yet_due_stays_scheduled(app, scheduled):
    """Publishing early federates a post that cannot be called back."""
    due = utcnow() + timedelta(hours=1)
    scheduled.post.scheduled_for = due
    db.session.commit()

    _publish(app)

    post = db.session.get(Post, scheduled.post.id)
    assert post.status == POST_STATUS_SCHEDULED and post.scheduled_for == due


@pytest.mark.parametrize('now, published', [
    (datetime(2027, 1, 15, 14, 30), False),  # 09:30 in New York
    (datetime(2027, 1, 15, 14, 59, 59), False),
    (datetime(2027, 1, 15, 15, 0), True),  # 10:00 EST, due on the dot
    (datetime(2027, 1, 15, 15, 1), True),
])
def test_a_post_scheduled_in_another_timezone_is_due_at_that_zones_wall_clock(app, scheduled, monkeypatch, now,
                                                                              published):
    """scheduled_for is the author's wall-clock time. Read as UTC, this post would go out five hours early."""
    scheduled.post.timezone = 'America/New_York'
    scheduled.post.scheduled_for = datetime(2027, 1, 15, 10, 0)
    db.session.commit()
    _freeze(monkeypatch, now)

    _publish(app)

    post = db.session.get(Post, scheduled.post.id)
    assert (post.status == POST_STATUS_PUBLISHED) is published
    if published:
        assert post.scheduled_for is None and post.posted_at == now


def test_a_post_in_a_zone_ahead_of_utc_is_due_before_utc_reaches_its_wall_clock(app, scheduled, monkeypatch):
    """10:00 in Tokyo is 01:00 UTC."""
    scheduled.post.timezone = 'Asia/Tokyo'
    scheduled.post.scheduled_for = datetime(2027, 1, 15, 10, 0)
    db.session.commit()

    _freeze(monkeypatch, datetime(2027, 1, 15, 0, 59))
    _publish(app)
    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_SCHEDULED

    _freeze(monkeypatch, datetime(2027, 1, 15, 1, 0))
    _publish(app)
    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_PUBLISHED


@pytest.mark.parametrize('repeat, step', [('daily', timedelta(days=1)), ('weekly', timedelta(days=7)),
                                          ('monthly', timedelta(days=31))])
def test_a_repeating_post_publishes_a_fresh_copy_and_moves_to_its_next_occurrence(app, scheduled, monkeypatch,
                                                                                  repeat, step):
    """The copy has its own ap_id, counters at zero and the author's upvote; the template stays scheduled. January has
    31 days, hence the monthly step.
    """
    queued = []
    monkeypatch.setattr('app.cli.task_selector', lambda key, **kw: queued.append((key, kw)))
    template = scheduled.post
    template.repeat = repeat
    template.scheduled_for = datetime(2027, 1, 15, 10, 0)
    template.up_votes, template.reports, template.ip = 7, 2, '203.0.113.9'
    db.session.commit()
    _freeze(monkeypatch, datetime(2027, 1, 15, 10, 5))

    _publish(app)

    db.session.expire_all()
    template = db.session.get(Post, scheduled.post.id)
    assert template.status == POST_STATUS_SCHEDULED
    assert template.scheduled_for == datetime(2027, 1, 15, 10, 0) + step
    copy = Post.query.filter(Post.id != template.id).one()
    assert copy.status == POST_STATUS_PUBLISHED and copy.scheduled_for is None
    assert copy.ap_id and copy.ap_id != template.ap_id
    assert (copy.up_votes, copy.reports, copy.ip) == (0, 0, None)
    assert copy.posted_at == datetime(2027, 1, 15, 10, 5)
    assert PostVote.query.filter_by(post_id=copy.id, user_id=scheduled.author.id, effect=1).count() == 1
    assert queued == [('make_post', {'post_id': copy.id})]


@pytest.mark.parametrize('source_url, expected_prefix', [
    ('https://images.example/cat.png', 'https://images.example/cat.png?uid='),
    ('https://images.example/cat.png?uid=0123', 'https://images.example/cat.png?uid='),
])
def test_a_repeating_image_post_gets_a_fresh_image_url_each_occurrence(app, scheduled, source_url, expected_prefix):
    """With the same image url, the copy would be taken for a crosspost of the one before."""
    image = File(source_url=source_url)
    db.session.add(image)
    db.session.commit()
    scheduled.post.repeat = 'daily'
    scheduled.post.type = POST_TYPE_IMAGE
    scheduled.post.image_id = image.id
    db.session.commit()

    _publish(app)

    url = db.session.get(File, image.id).source_url
    assert url.startswith(expected_prefix) and url.count('?uid=') == 1
    assert url != source_url and len(url) == len(expected_prefix) + 32


def test_a_scheduled_poll_keeps_the_duration_its_author_chose(app, scheduled, monkeypatch):
    """A poll's end is stored when it is written, so publishing must move it on: here a one-hour poll published a day
    later.
    """
    _freeze(monkeypatch, datetime(2027, 1, 16, 9, 0))
    post = scheduled.post
    post.type = POST_TYPE_POLL
    post.created_at = datetime(2027, 1, 15, 9, 0)
    post.scheduled_for = datetime(2027, 1, 16, 9, 0)
    db.session.commit()
    make_poll(post, end_poll=datetime(2027, 1, 15, 10, 0))

    _publish(app)

    db.session.expire_all()
    assert db.session.get(Post, post.id).status == POST_STATUS_PUBLISHED
    assert db.session.get(Poll, post.id).end_poll == datetime(2027, 1, 16, 10, 0)


def test_a_scheduled_poll_with_no_end_is_published_and_stays_open_ended(app, scheduled):
    scheduled.post.type = POST_TYPE_POLL
    db.session.commit()
    make_poll(scheduled.post, end_poll=None)

    _publish(app)

    db.session.expire_all()
    assert db.session.get(Post, scheduled.post.id).status == POST_STATUS_PUBLISHED
    assert db.session.get(Poll, scheduled.post.id).end_poll is None


def test_one_post_that_fails_to_publish_does_not_stop_the_others_or_the_minute(app, scheduled, monkeypatch, caplog):
    """The publisher runs inside send-queue's minute, whose other jobs must still run."""
    second = Post(user_id=scheduled.author.id, community_id=scheduled.community.id,
                  instance_id=scheduled.author.instance_id, title='second', body='', type=1,
                  status=POST_STATUS_SCHEDULED, timezone='UTC', scheduled_for=utcnow() - timedelta(minutes=5),
                  posted_at=utcnow(), created_at=utcnow())
    db.session.add(second)
    db.session.commit()
    first_id = scheduled.post.id

    def notify(post):
        if post.id == first_id:
            raise RuntimeError('notification store unavailable')
    monkeypatch.setattr('app.cli.notify_about_post', notify)
    later = []
    monkeypatch.setattr('app.cli.sleep', lambda seconds: None)
    monkeypatch.setattr('app.cli.dispatch_due_messages', lambda: later.append('messages'))

    with caplog.at_level('ERROR'):
        result = app.test_cli_runner().invoke(args=['send-queue'])

    assert result.exception is None, result.exception
    assert db.session.get(Post, second.id).status == POST_STATUS_PUBLISHED
    assert later == ['messages']
    assert f'publish_scheduled_posts: post {first_id}: RuntimeError' in caplog.text
