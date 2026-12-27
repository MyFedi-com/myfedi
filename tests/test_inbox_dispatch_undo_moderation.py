"""The inbox dispatcher's Undo of a Lock (a post or a comment is opened again) and of a Block with a target (a site ban
or a community ban is lifted). The Undo of a Block without a target is in test_inbox_dispatch_block.py.
"""
import logging

from sqlalchemy import inspect as sa_inspect

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, InstanceRole, User, utcnow
from tests.factories import (inbox_activity, make_community, make_community_member,
                             make_instance, make_post, make_post_reply, make_site,
                             make_user, seed_community_owner)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def undo_lock_activity(actor, target_ap_id, **outer):
    """An Undo wrapping a Lock of `target_ap_id`."""
    return inbox_activity(actor, activity_type='Undo',
                          object={'type': 'Lock', 'object': target_ap_id}, **outer)


def _seed_lockable_post(host='peer.example'):
    """A locked post and a moderator of its community. Returns (instance, mod, community, author, post)."""
    instance = seed_community_owner(host)
    mod = make_user(instance, 'mod')
    community = make_community(host=host)
    make_community_member(mod, community, is_moderator=True)
    author = make_user(instance, 'author')
    post = make_post(community, author, f'https://{host}/post/1')
    post.comments_enabled = False
    db.session.commit()
    return instance, mod, community, author, post


def test_a_successful_post_unlock_logs_success_and_nothing_else(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    record_moderation(monkeypatch, 'add_to_modlog')
    post_id = post.id

    dispatch(undo_lock_activity(mod, post.ap_id))

    db.session.expire_all()
    assert db.session.get(type(post), post_id).comments_enabled is True

    logs = ActivityPubLog.query.all()
    assert len(logs) == 1
    assert logs[0].result == 'success'


def test_an_unlock_records_the_reason_carried_on_the_inner_lock(app, db_session, monkeypatch):
    instance, mod, community, author, post = _seed_lockable_post()
    calls = record_moderation(monkeypatch, 'add_to_modlog')
    activity = undo_lock_activity(mod, post.ap_id)
    activity['object']['summary'] = 'discussion has cooled down'

    dispatch(activity)

    args, kwargs = calls['add_to_modlog'][0]
    assert kwargs['reason'] == 'discussion has cooled down'


def test_an_unlock_of_something_that_exists_nowhere_logs_not_found(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()

    dispatch(undo_lock_activity(mod, 'https://peer.example/post/404'))

    logs = ActivityPubLog.query.all()
    assert len(logs) == 1
    assert logs[0].result == 'failure'
    assert logs[0].exception_message == 'Unlock: post not found'


def test_the_comment_url_branch_selects_a_reply_directly(app, db_session, monkeypatch):
    """A post with the same `ap_id` would be found first if '/comment/' in the URL were ignored."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    decoy = make_post(community, author, 'https://peer.example/comment/1')
    decoy.comments_enabled = False
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/comment/1'
    reply.replies_enabled = False
    db.session.commit()
    decoy_id, reply_id = decoy.id, reply.id

    record_moderation(monkeypatch, 'add_to_modlog')

    dispatch(undo_lock_activity(mod, 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).replies_enabled is True
    assert db.session.get(type(decoy), decoy_id).comments_enabled is False


def test_a_nodebb_reply_whose_url_contains_post_still_falls_back_to_the_reply(
        app, db_session, monkeypatch):
    """NodeBB's replies have '/post/' in their ids, so a miss among the posts must go on to the replies."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/post/999'
    reply.replies_enabled = False
    db.session.commit()
    reply_id = reply.id

    dispatch(undo_lock_activity(mod, reply.ap_id))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).replies_enabled is True

    logs = ActivityPubLog.query.all()
    assert len(logs) == 1
    assert logs[0].result == 'success'


def test_unlocking_a_comment_records_the_reply_author_and_community(app, db_session, monkeypatch):
    """The reply's author is not the post's, so the modlog must name the right one."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    replier = make_user(instance, 'replier')
    reply = make_post_reply(post, replier)
    reply.ap_id = 'https://peer.example/comment/1'
    reply.replies_enabled = False
    db.session.commit()
    reply_id = reply.id

    calls = record_moderation(monkeypatch, 'add_to_modlog')

    dispatch(undo_lock_activity(mod, 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).replies_enabled is True

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args[0] == 'unlock_post_reply'
    assert sa_inspect(kwargs['target_user']).identity[0] == replier.id
    assert sa_inspect(kwargs['community']).identity[0] == community.id
    assert sa_inspect(kwargs['reply']).identity[0] == reply_id


def test_unlocking_a_comment_re_enables_the_descendant_subtree(app, db_session, monkeypatch):
    """Descendants are found by `path`, which holds the ids from the root reply down to the reply itself."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    parent_reply = make_post_reply(post, author)
    parent_reply.ap_id = 'https://peer.example/comment/1'
    parent_reply.path = [0, parent_reply.id]
    parent_reply.replies_enabled = False
    db.session.commit()

    child_reply = make_post_reply(post, author)
    child_reply.path = [0, parent_reply.id, child_reply.id]
    child_reply.replies_enabled = False
    db.session.commit()
    parent_id, child_id = parent_reply.id, child_reply.id

    dispatch(undo_lock_activity(mod, 'https://peer.example/comment/1'))

    db.session.expire_all()
    assert db.session.get(type(parent_reply), parent_id).replies_enabled is True
    assert db.session.get(type(child_reply), child_id).replies_enabled is True

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_unlocking_without_permission_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    outsider = make_user(instance, 'outsider')
    post_id = post.id

    dispatch(undo_lock_activity(outsider, post.ap_id))

    db.session.expire_all()
    assert db.session.get(type(post), post_id).comments_enabled is False
    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert logs[0].result == 'failure'
    assert logs[0].exception_message == 'Unlock: Does not have permission'


def test_unlocking_a_comment_without_permission_logs_failure(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/comment/1'
    reply.replies_enabled = False
    db.session.commit()
    reply_id = reply.id
    outsider = make_user(instance, 'outsider')

    dispatch(undo_lock_activity(outsider, reply.ap_id))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).replies_enabled is False
    logs = ActivityPubLog.query.order_by(ActivityPubLog.id).all()
    assert logs[0].result == 'failure'
    assert logs[0].exception_message == 'Unlock: Does not have permission'


def test_undo_lock_of_a_url_shaped_like_neither_post_nor_comment_falls_back_to_a_post(
        app, db_session, monkeypatch):
    """A Mastodon status URL says neither '/post/' nor '/comment/', so posts are tried first and then replies."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    post.ap_id = 'https://peer.example/statuses/1'
    db.session.commit()
    post_id = post.id

    dispatch(undo_lock_activity(mod, post.ap_id))

    db.session.expire_all()
    assert db.session.get(type(post), post_id).comments_enabled is True
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_undo_lock_of_a_url_shaped_like_neither_post_nor_comment_falls_back_to_a_reply(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, mod, community, author, post = _seed_lockable_post()
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/statuses/2'
    reply.replies_enabled = False
    db.session.commit()
    reply_id = reply.id

    dispatch(undo_lock_activity(mod, reply.ap_id))

    db.session.expire_all()
    assert db.session.get(type(reply), reply_id).replies_enabled is True
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def undo_block_activity(actor, blocked_ap_id, target, **outer):
    """An Undo by `actor` of their Block. `target`, a site's or a community's address, belongs to the inner Block."""
    return inbox_activity(actor, activity_type='Undo',
                          object={'type': 'Block', 'object': blocked_ap_id,
                                  'target': target}, **outer)


def _seed_site_unban(host='peer.example', grant_admin=True):
    """An instance, its admin and a banned remote user of the same instance: the only combination that reaches the
    ordinary site unban.
    """
    instance = make_instance(host)
    unblocker = make_user(instance, 'admin')
    unblocker.ap_fetched_at = utcnow()
    if grant_admin:
        db.session.add(InstanceRole(instance_id=instance.id, user_id=unblocker.id, role='admin'))
    victim = make_user(instance, 'victim')
    victim.banned = True
    victim.banned_until = utcnow()
    db.session.commit()
    return instance, unblocker, victim


def test_site_unban_clears_banned_and_the_expiry(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, unblocker, victim = _seed_site_unban()
    victim_id = victim.id

    dispatch(undo_block_activity(unblocker, victim.ap_profile_id, f'https://{instance.domain}'))

    db.session.expire_all()
    fresh = db.session.get(User, victim_id)
    assert fresh.banned is False
    assert fresh.banned_until is None
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_site_unban_by_a_non_admin_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, unblocker, victim = _seed_site_unban(grant_admin=False)
    victim_id = victim.id

    dispatch(undo_block_activity(unblocker, victim.ap_profile_id, f'https://{instance.domain}'))

    db.session.expire_all()
    assert db.session.get(User, victim_id).banned is True
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Does not have permission'


def test_site_unban_of_an_unknown_user_is_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, unblocker, victim = _seed_site_unban()

    dispatch(undo_block_activity(unblocker, 'https://peer.example/u/ghost',
                                 f'https://{instance.domain}'))

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Does not exist here'


def test_site_unban_of_a_local_user_delegates_to_unban_user(app, db_session, monkeypatch, caplog):
    """`unban_user` is doubled, so the user staying banned shows that the arm lifts nothing itself."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, unblocker, _ = _seed_site_unban()
    victim = make_user(None, 'victim2', local=True)
    victim.ap_profile_id = f"{app.config['SERVER_URL']}/u/victim2".lower()
    victim.banned = True
    db.session.commit()
    victim_id = victim.id

    calls = record_moderation(monkeypatch, 'unban_user')

    dispatch(undo_block_activity(unblocker, victim.ap_profile_id, f'https://{instance.domain}'))

    assert len(calls['unban_user']) == 1
    db.session.expire_all()
    assert db.session.get(User, victim_id).banned is True
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Remote Admin in unbanning one of our users from their site'
    assert log.activity_json
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]  # nothing for an admin to act on: no error mail


def test_site_unban_of_a_user_on_a_third_instance_is_only_monitored(app, db_session, monkeypatch, caplog):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, unblocker, _ = _seed_site_unban()
    other = make_instance('third.example')
    victim = make_user(other, 'victim3')
    victim.banned = True
    db.session.commit()
    victim_id = victim.id

    calls = record_moderation(monkeypatch, 'unban_user')

    dispatch(undo_block_activity(unblocker, victim.ap_profile_id, f'https://{instance.domain}'))

    assert calls['unban_user'] == []
    db.session.expire_all()
    assert db.session.get(User, victim_id).banned is True
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Remote Admin is unbanning a user of a different instance from their site'
    assert log.activity_json
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]  # nothing for an admin to act on: no error mail


def test_community_unban_delegates_to_unban_user(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    mod = make_user(instance, 'mod')
    community = make_community(host='peer.example')
    make_community_member(mod, community, is_moderator=True)
    victim = make_user(instance, 'victim')
    victim.banned = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'unban_user')

    dispatch(undo_block_activity(mod, victim.ap_profile_id, community.ap_profile_id))

    assert len(calls['unban_user']) == 1
    args, kwargs = calls['unban_user'][0]
    assert sa_inspect(args[2]).identity[0] == community.id
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_unban_without_permission_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    outsider = make_user(instance, 'outsider')
    community = make_community(host='peer.example')
    victim = make_user(instance, 'victim')
    victim.banned = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'unban_user')

    dispatch(undo_block_activity(outsider, victim.ap_profile_id, community.ap_profile_id))

    assert calls['unban_user'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Does not have permission'


def test_community_unban_by_an_instance_admin_who_is_not_a_moderator_succeeds(app, db_session, monkeypatch):
    """The role is on the community's home instance."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = seed_community_owner('peer.example')
    admin = make_user(instance, 'admin')
    community = make_community(host='peer.example')
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=admin.id, role='admin'))
    victim = make_user(instance, 'victim')
    victim.banned = True
    db.session.commit()
    assert community.is_instance_admin(admin) is True
    assert community.is_moderator(admin) is False

    calls = record_moderation(monkeypatch, 'unban_user')

    dispatch(undo_block_activity(admin, victim.ap_profile_id, community.ap_profile_id))

    assert len(calls['unban_user']) == 1
    args, kwargs = calls['unban_user'][0]
    assert sa_inspect(args[2]).identity[0] == community.id
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_community_unban_of_an_unfound_community_is_ignored(app, db_session, monkeypatch):
    """The lookup is doubled for this one URL only: the sender must still be found, and a real lookup of the target
    would fetch it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    mod = make_user(instance, 'mod')
    mod.ap_fetched_at = utcnow()
    victim = make_user(instance, 'victim')
    victim.banned = True
    db.session.commit()

    unfound_target = 'https://peer.example/c/gone/moderators'
    real_find_actor_or_create_cached = activitypub_routes.find_actor_or_create_cached

    def scoped_find_actor_or_create_cached(actor, *args, **kwargs):
        actor_id = actor['id'] if isinstance(actor, dict) else actor
        if actor_id == unfound_target:
            return None
        return real_find_actor_or_create_cached(actor, *args, **kwargs)

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached',
                        scoped_find_actor_or_create_cached)

    dispatch(undo_block_activity(mod, victim.ap_profile_id, unfound_target))

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Blocked or unfound community'


def test_undo_block_when_announced_empties_both_cc_lists(app, db_session, monkeypatch):
    """Both can be very long lists of instances, which must not reach the stored log. The dispatcher changes the dict it
    was given, so the lists are read back from it.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    make_site()
    instance = seed_community_owner('announcer.example')
    community = make_community(host='announcer.example')
    community.ap_fetched_at = utcnow()
    unblocker = make_user(instance, 'admin')
    unblocker.ap_fetched_at = utcnow()
    db.session.add(InstanceRole(instance_id=instance.id, user_id=unblocker.id, role='admin'))
    victim = make_user(instance, 'victim')
    victim.banned = True
    victim.banned_until = utcnow()
    db.session.commit()

    inner_undo = undo_block_activity(unblocker, victim.ap_profile_id,
                                     f'https://{instance.domain}')
    inner_undo['cc'] = ['https://peer.example/a/very/long/list/of/instances']
    inner_undo['object']['cc'] = ['https://peer.example/another/long/list']

    activity = inbox_activity(community, activity_type='Announce', object=inner_undo)

    dispatch(activity)

    assert inner_undo['cc'] == []
    assert inner_undo['object']['cc'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'success'
