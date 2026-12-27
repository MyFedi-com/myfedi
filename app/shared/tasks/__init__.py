"""Queuing the tasks of this package by name.

This module imports none of the modules that define them, because those import it, and nearly everything else: Celery
finds a task by the name it is registered under. `app` imports every module TASKS names (at its foot), so every process
has those tasks registered.
"""
from flask import current_app

from app.extensions import celery

# the key a caller gives -> the module here and the function in it
TASKS = {
    'join_community': 'follows.join_community',
    'leave_community': 'follows.leave_community',
    'leave_feed': 'follows.leave_feed',
    'vote_for_post': 'likes.vote_for_post',
    'vote_for_reply': 'likes.vote_for_reply',
    'make_reply': 'notes.make_reply',
    'edit_reply': 'notes.edit_reply',
    'delete_reply': 'deletes.delete_reply',
    'restore_reply': 'deletes.restore_reply',
    'report_reply': 'flags.report_reply',
    'make_post': 'pages.make_post',
    'edit_post': 'pages.edit_post',
    'delete_post': 'deletes.delete_post',
    'restore_post': 'deletes.restore_post',
    'report_post': 'flags.report_post',
    'report_chat': 'flags.report_chat',
    'report_person': 'flags.report_person',
    'lock_post': 'locks.lock_post',
    'unlock_post': 'locks.unlock_post',
    'sticky_post': 'adds.sticky_post',
    'unsticky_post': 'removes.unsticky_post',
    'lock_post_reply': 'locks.lock_post_reply',
    'unlock_post_reply': 'locks.unlock_post_reply',
    'edit_community': 'groups.edit_community',
    'update_person': 'people.update_person',
    'verify_links': 'people.verify_links',
    'delete_community': 'deletes.delete_community',
    'restore_community': 'deletes.restore_community',
    'delete_posts_with_blocked_images': 'deletes.delete_posts_with_blocked_images',
    'check_application': 'users.check_user_application',
    'ban_from_community': 'blocks.ban_from_community',
    'unban_from_community': 'blocks.unban_from_community',
    'ban_from_site': 'blocks.ban_from_site',
    'unban_from_site': 'blocks.unban_from_site',
    'add_mod': 'adds.add_mod',
    'remove_mod': 'removes.remove_mod',
    'delete_pm': 'deletes.delete_pm',
    'restore_pm': 'deletes.restore_pm',
    'vote_for_poll': 'likes.vote_for_poll',
    'choose_answer': 'notes.choose_answer',
    'unchoose_answer': 'notes.unchoose_answer',
    'move_post': 'pages.move_post',
    'follow_user': 'follows.follow_user',
    'unfollow_user': 'follows.unfollow_user',
    'probe_media': 'media.probe_media',
    'make_renditions': 'media.make_renditions',
    'make_hls': 'media.make_hls',
    'backfill_hls': 'media.backfill_hls',
    'delete_all_hls': 'media.delete_all_hls',
    'video_thumbnail': 'media.video_thumbnail',
}


def task_selector(task_key, send_async=True, **kwargs):
    task = celery.tasks[f'{__name__}.{TASKS[task_key]}']

    if current_app.debug:
        send_async = False

    if send_async:
        task.delay(send_async=send_async, **kwargs)
    else:
        return task(send_async=send_async, **kwargs)
