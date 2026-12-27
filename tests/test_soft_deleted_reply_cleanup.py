"""`delete_old_soft_deleted_content` and a soft-deleted reply that still has replies under it, which stays as the
thread's placeholder.

Such a reply is cleaned up once and not every night: it is taken only while it still holds something to remove
(`KEPT_REPLY_WORK`: an image, a report, a reminder, a mod-log link). It lets go of its image, and the File goes too
unless another post or reply uses it. A round that removed replies is followed by another, so a thread whose
replies are all deleted and old enough goes in one night.

The task has its own connection (`get_task_session`), so rows are committed before it runs and read again by id after
`db.session.expire_all()`.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import db
from app.models import File, ModLog, PostReply, Reminder, Report, utcnow
from app.shared.tasks import maintenance
from app.shared.tasks.maintenance import delete_old_soft_deleted_content
from tests.factories import make_community, make_file, make_instance, make_post, make_post_reply, make_user

OLD = timedelta(days=8)


@pytest.fixture
def world(db_session):
    instance = make_instance('peer.example')
    user = make_user(instance, 'reader', local=True)
    community = make_community()
    post = make_post(community, user, 'https://peer.example/p/1')
    return user, post


@pytest.fixture
def cleaned(monkeypatch):
    """The ids `delete_dependencies` runs for, in order, and the Files `delete_from_disk` is asked about."""
    seen = {'replies': [], 'files': []}
    real = PostReply.delete_dependencies

    def recording(self, cache_urls=None):
        seen['replies'].append(self.id)
        return real(self, cache_urls)

    monkeypatch.setattr(PostReply, 'delete_dependencies', recording)
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **k: seen['files'].append(self.id))
    return seen


def _reply(post, user, parent=None, deleted=True, age=OLD):
    reply = make_post_reply(post, user)
    reply.deleted = deleted
    reply.posted_at = utcnow() - age
    if parent is not None:
        reply.parent_id = parent.id
        reply.depth = (parent.depth or 0) + 1
    db.session.commit()
    return reply


def _exists(model, row_id):
    db.session.expire_all()
    return db.session.query(model).filter_by(id=row_id).first() is not None


def test_a_kept_reply_is_cleaned_up_once_and_then_left_alone(world, cleaned):
    user, post = world
    parent = _reply(post, user)
    _reply(post, user, parent=parent, deleted=False)
    db.session.add(Report(suspect_post_reply_id=parent.id, reasons='spam'))
    db.session.commit()
    parent_id = parent.id

    delete_old_soft_deleted_content()

    assert cleaned['replies'] == [parent_id]
    assert _exists(PostReply, parent_id)
    assert db.session.query(Report).filter_by(suspect_post_reply_id=parent_id).count() == 0

    cleaned['replies'].clear()
    delete_old_soft_deleted_content()

    assert cleaned['replies'] == []


def test_a_kept_reply_with_nothing_to_remove_is_not_taken_at_all(world, cleaned):
    user, post = world
    parent = _reply(post, user)
    _reply(post, user, parent=parent, deleted=False)

    delete_old_soft_deleted_content()

    assert cleaned['replies'] == []
    assert _exists(PostReply, parent.id)


@pytest.mark.parametrize('work', ['reminder', 'mod_log'])
def test_a_kept_reply_is_taken_while_a_reminder_or_mod_log_names_it(world, cleaned, work):
    user, post = world
    parent = _reply(post, user)
    _reply(post, user, parent=parent, deleted=False)
    if work == 'reminder':
        db.session.add(Reminder(reminder_type=2, reminder_destination=parent.id, user_id=user.id))
    else:
        db.session.add(ModLog(reply_id=parent.id, action='delete_post_reply'))
    db.session.commit()
    parent_id = parent.id

    delete_old_soft_deleted_content()

    assert cleaned['replies'] == [parent_id]
    db.session.expire_all()
    assert db.session.query(Reminder).filter_by(reminder_type=2, reminder_destination=parent_id).count() == 0
    assert db.session.query(ModLog).filter_by(reply_id=parent_id).count() == 0
    cleaned['replies'].clear()
    delete_old_soft_deleted_content()
    assert cleaned['replies'] == []


def test_a_reminder_of_another_kind_does_not_keep_a_reply_coming_back(world, cleaned):
    user, post = world
    parent = _reply(post, user)
    _reply(post, user, parent=parent, deleted=False)
    db.session.add(Reminder(reminder_type=1, reminder_destination=parent.id, user_id=user.id))   # type 1 is a post's
    db.session.commit()

    delete_old_soft_deleted_content()

    assert cleaned['replies'] == []


def test_a_kept_reply_lets_go_of_its_image_and_the_file_goes(world, cleaned):
    user, post = world
    image = make_file(file_path='/static/kept.png')
    parent = _reply(post, user)
    parent.image_id = image.id
    db.session.commit()
    _reply(post, user, parent=parent, deleted=False)
    parent_id, image_id = parent.id, image.id

    delete_old_soft_deleted_content()

    assert cleaned['files'] == [image_id]
    db.session.expire_all()
    assert db.session.get(PostReply, parent_id).image_id is None
    assert not _exists(File, image_id)
    cleaned['replies'].clear()
    delete_old_soft_deleted_content()
    assert cleaned['replies'] == [] and cleaned['files'] == [image_id]


@pytest.mark.parametrize('other', ['reply', 'post'])
def test_a_kept_replys_image_another_record_uses_keeps_its_file_row(world, cleaned, other):
    user, post = world
    image = make_file(file_path='/static/shared.png')
    parent = _reply(post, user)
    parent.image_id = image.id
    if other == 'reply':
        sharer = make_post_reply(post, user)
        sharer.image_id = image.id
    else:
        post.image_id = image.id
    db.session.commit()
    _reply(post, user, parent=parent, deleted=False)
    parent_id, image_id = parent.id, image.id

    delete_old_soft_deleted_content()

    db.session.expire_all()
    assert db.session.get(PostReply, parent_id).image_id is None
    assert _exists(File, image_id)


def test_drop_kept_reply_image_copes_with_a_file_row_already_gone(world):
    """The File row can go some other way between the select and the cleanup. The reply still lets go of the id."""
    reply = SimpleNamespace(image_id=987654)
    maintenance.drop_kept_reply_image(db.session, reply)
    assert reply.image_id is None


def test_drop_kept_reply_image_leaves_a_reply_without_an_image_alone(world):
    user, post = world
    reply = _reply(post, user)
    maintenance.drop_kept_reply_image(db.session, reply)
    assert reply.image_id is None


def test_a_deleted_thread_goes_in_one_night_a_level_a_round(world, cleaned):
    user, post = world
    top = _reply(post, user)
    middle = _reply(post, user, parent=top)
    bottom = _reply(post, user, parent=middle)
    ids = [bottom.id, middle.id, top.id]

    delete_old_soft_deleted_content()

    assert cleaned['replies'] == ids
    assert not any(_exists(PostReply, reply_id) for reply_id in ids)


def test_a_parent_whose_child_is_too_recent_to_go_stays(world, cleaned):
    user, post = world
    parent = _reply(post, user)
    child = _reply(post, user, parent=parent, age=timedelta(days=2))

    delete_old_soft_deleted_content()

    assert _exists(PostReply, parent.id) and _exists(PostReply, child.id)
