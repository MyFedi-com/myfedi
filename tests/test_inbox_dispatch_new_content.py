"""`process_new_content`, reached through the inbox dispatcher: a Create or Update of a post, or of a reply when the
object has `inReplyTo`. Covers who may edit, a Create and an Update arriving in the wrong order, refusals and the Delete
sent back for them, and announcing to followers.

The functions that write content (`create_post`, `update_post_from_activity` and the reply versions) are doubled; what
they return decides the path taken.
"""
from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, utcnow
from tests.factories import (inbox_activity, make_community, make_community_member, make_post,
                             make_post_reply, make_user, seed_community_owner, make_site)
from tests.test_inbox_dispatch_lock_delete import record_moderation
from tests.test_inbox_dispatch_preamble import dispatch


def seed_content_pair(host='peer.example'):
    """Returns (instance, community, author). The author has `ap_domain` because the permission check treats a remote
    user without one as banned.
    """
    make_site()
    instance = seed_community_owner(host)
    community = make_community(host=host)
    author = make_user(instance, 'author')
    author.ap_fetched_at = utcnow()
    author.ap_domain = host
    db.session.commit()
    return instance, community, author


def content_object(ap_id, *, object_type='Page', in_reply_to=None, **extra):
    """The inner content object. With `in_reply_to` it is a reply, without it a post."""
    obj = {'type': object_type, 'id': ap_id}
    if in_reply_to is not None:
        obj['inReplyTo'] = in_reply_to
    obj.update(extra)
    return obj


def direct_activity(author, obj, *, activity_type='Create'):
    """A Create or Update sent straight to the inbox. The delegates receive a copy of the whole activity, so the content
    is at `args[2]['object']`; `args[2]['id']` is the activity's own id.
    """
    return inbox_activity(author, activity_type=activity_type, object=obj)


def announced_activity(community, author, obj, *, activity_type='Create'):
    """The same content wrapped in an Announce by the community. The dispatcher takes the community from the Announce's
    actor, so it must be a stored row and `_double_the_gate` is not needed. The delegates receive a copy of the inner
    activity, so the content is at `args[2]['object']` here too.
    """
    inner = {'id': f'{author.ap_profile_id}/activities/inner',
             'type': activity_type,
             'actor': author.ap_profile_id,
             'object': obj}
    return inbox_activity(community, activity_type='Announce', object=inner)


def _double_the_gate(monkeypatch, community):
    """Make a direct activity belong to `community` and pass the domain check, so that it reaches `process_new_content`.
    """
    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: community)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)


def test_a_direct_create_reads_the_object_and_passes_announced_false(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'create_post',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or None)
    record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert kwargs['announce_id'] is None
    assert args[2]['object']['id'] == 'https://peer.example/post/1'


def test_an_announced_create_reads_the_nested_object_and_carries_an_announce_id(
        app, db_session, monkeypatch):
    """`announce_id` is the outer activity's id, and only an Announce has one."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_fetched_at = utcnow()
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)

    calls = []
    monkeypatch.setattr(activitypub_routes, 'create_post',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or None)
    record_moderation(monkeypatch, 'proactively_delete_content')

    activity = announced_activity(community, author, content_object('https://peer.example/post/1'))
    dispatch(activity)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert kwargs['announce_id'] == activity['id']
    assert args[2]['object']['id'] == 'https://peer.example/post/1'


def test_a_missing_community_falls_back_to_the_microblogging_community(app, db_session, monkeypatch):
    """`process_chat` is doubled to decline: a post without a community is offered to it as a message first."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    microblog = make_community(name='microblog', host='peer.example')
    db.session.commit()

    monkeypatch.setattr(activitypub_routes, 'find_community', lambda request_json, author=None: None)
    monkeypatch.setattr(activitypub_routes, 'ensure_domains_match', lambda activity: True)
    monkeypatch.setattr(activitypub_routes, 'process_chat', lambda *a, **k: False)
    monkeypatch.setattr(activitypub_routes, 'find_microblogging_community', lambda domain=None: microblog)

    seen = {}

    def fake_can_create_post(user, content):
        seen['community_id'] = content.id
        return False

    monkeypatch.setattr(activitypub_routes, 'can_create_post', fake_can_create_post)
    record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    assert seen['community_id'] == microblog.id


def test_a_create_for_an_existing_post_is_refused_as_processed_after_update(
        app, db_session, monkeypatch):
    """The post exists because its Update was processed first. The sender is the author, so the refusal is about order
    and not permission.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(direct_activity(author, content_object(post.ap_id)))

    assert calls['update_post_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Create processed after Update'


def test_an_update_by_the_posts_author_updates_and_announces(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(author, content_object(post.ap_id), activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    assert len(calls['announce_activity_to_followers']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_announced_update_does_not_re_announce(app, db_session, monkeypatch):
    """Announcing it again would send the activity back to the instance it came from."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_fetched_at = utcnow()
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    dispatch(announced_activity(community, author, content_object(post.ap_id),
                                activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    assert calls['announce_activity_to_followers'] == []


def test_an_update_by_an_unrelated_user_is_denied(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    outsider = make_user(instance, 'outsider')
    outsider.ap_fetched_at = utcnow()
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(direct_activity(outsider, content_object(post.ap_id), activity_type='Update'))

    assert calls['update_post_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Edit attempt denied'


def test_an_update_by_a_community_moderator_is_permitted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    mod = make_user(instance, 'mod')
    mod.ap_fetched_at = utcnow()
    mod.ap_domain = instance.domain
    make_community_member(mod, community, is_moderator=True)
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(mod, content_object(post.ap_id), activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_update_by_an_instance_admin_is_permitted(app, db_session, monkeypatch):
    """The role is on the community's instance. `User.is_instance_admin()` is a different check, on the user's own
    instance.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    admin = make_user(instance, 'admin')
    admin.ap_fetched_at = utcnow()
    admin.ap_domain = instance.domain
    from app.models import InstanceRole
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=admin.id, role='admin'))
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(direct_activity(admin, content_object(post.ap_id), activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def _permit_and_return(monkeypatch, post_or_none):
    """Allow the post and make `create_post` return `post_or_none`; None means it refused the post."""
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)
    monkeypatch.setattr(activitypub_routes, 'create_post',
                        lambda *args, **kwargs: post_or_none)


def _seed_created_post(community, author):
    """The post that `create_post` is doubled to return. Its `ap_id` must differ from the dispatched one, or the lookup
    finds it and the existing-post path runs instead.
    """
    return make_post(community, author, 'https://peer.example/post/created')


def test_a_create_that_succeeds_logs_success_and_announces(app, db_session, monkeypatch):
    """The over-long activity id must reach followers whole, although it is shortened for our own database: a shortened
    id cannot be fetched, and two ids with the same start would become one.

    The id is made longer, not replaced, so that it stays unique: the inbox remembers ids in Redis for a while to drop
    duplicates.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    created = _seed_created_post(community, author)
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return(monkeypatch, created)
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    activity = direct_activity(author, content_object('https://peer.example/post/new'))
    activity['id'] = activity['id'] + '-' + ('y' * 150)
    long_activity_id = activity['id']

    dispatch(activity)

    assert calls['update_post_from_activity'] == []
    assert len(calls['announce_activity_to_followers']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'

    args, kwargs = calls['announce_activity_to_followers'][0]
    assert len(long_activity_id) > 100
    assert args[2]['id'] == long_activity_id


def test_a_permitted_editor_who_cannot_post_is_logged(app, db_session, monkeypatch):
    """The author may edit the post, but no longer has permission to post in the community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    post = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: False)
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(author, content_object(post.ap_id), activity_type='Update'))

    assert calls['update_post_from_activity'] == []
    assert calls['announce_activity_to_followers'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.activity_type == 'Update'
    assert log.exception_message == 'User cannot create post in Community'


def test_an_update_that_lost_a_race_to_a_create_is_applied_afterwards(app, db_session, monkeypatch):
    """The Update found no post and created one, so it must still be applied to it."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    created = _seed_created_post(community, author)
    created.edited_at = None
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return(monkeypatch, created)
    calls = record_moderation(monkeypatch, 'update_post_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(author, content_object('https://peer.example/post/new'),
                             activity_type='Update'))

    assert len(calls['update_post_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_update_on_an_already_edited_post_is_not_re_applied(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    created = _seed_created_post(community, author)
    created.edited_at = utcnow()
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return(monkeypatch, created)
    calls = record_moderation(monkeypatch, 'update_post_from_activity')

    dispatch(direct_activity(author, content_object('https://peer.example/post/new'),
                             activity_type='Update'))

    assert calls['update_post_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_refused_post_is_deleted_remotely_and_logged(app, db_session, monkeypatch):
    """The Delete tells the author's instance that the post was not accepted."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    _double_the_gate(monkeypatch, community)
    _permit_and_return(monkeypatch, None)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    assert len(calls['proactively_delete_content']) == 1
    args, kwargs = calls['proactively_delete_content'][0]
    assert args[1] == 'https://peer.example/post/1'
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Post creation refused'


def test_a_refused_post_in_a_remote_community_is_not_deleted(app, db_session, monkeypatch):
    """A remote community's own instance answers for its content. Setting `ap_id` is what makes the community remote."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_id = 'https://peer.example/c/microblogs'
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return(monkeypatch, None)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    assert calls['proactively_delete_content'] == []


def test_a_type_error_from_create_post_is_logged_and_returned(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)

    def boom(*args, **kwargs):
        raise TypeError('malformed')

    monkeypatch.setattr(activitypub_routes, 'create_post', boom)

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'TypeError. See log file.'


def test_a_user_who_cannot_post_is_refused_and_their_content_deleted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: False)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/post/1')))

    assert len(calls['proactively_delete_content']) == 1
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'User cannot create post in Community'


def _seed_reply(community, author, ap_id='https://peer.example/comment/1'):
    """Returns (parent, reply). `process_new_content` finds the reply by `ap_id`, which `make_post_reply` does not set.
    """
    parent = make_post(community, author, 'https://peer.example/post/1')
    reply = make_post_reply(parent, author)
    reply.ap_id = ap_id
    db.session.commit()
    return parent, reply


def test_a_create_for_an_existing_reply_is_refused_as_processed_after_update(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(author, content_object(reply.ap_id, in_reply_to=parent.ap_id)))

    assert calls['update_post_reply_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'Create processed after Update'


def test_an_update_by_the_replys_author_updates_and_announces(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(author, content_object(reply.ap_id, in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert len(calls['update_post_reply_from_activity']) == 1
    assert len(calls['announce_activity_to_followers']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_permitted_editor_who_cannot_reply_is_logged(app, db_session, monkeypatch):
    """The author may edit the reply, but no longer has permission to reply in the community."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: False)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(author, content_object(reply.ap_id, in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert calls['update_post_reply_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.activity_type == 'Update'
    assert log.exception_message == 'User cannot create reply in Community'


def test_an_instance_admin_can_edit_a_reply(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    admin = make_user(instance, 'admin')
    admin.ap_fetched_at = utcnow()
    from app.models import InstanceRole
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=admin.id, role='admin'))
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(admin, content_object(reply.ap_id, in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert len(calls['update_post_reply_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_update_by_a_reply_community_moderator_is_permitted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    mod = make_user(instance, 'mod')
    mod.ap_fetched_at = utcnow()
    make_community_member(mod, community, is_moderator=True)
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(mod, content_object(reply.ap_id, in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert len(calls['update_post_reply_from_activity']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_an_unrelated_user_cannot_edit_a_reply(app, db_session, monkeypatch):
    """`can_create_post_reply` is doubled to allow, so the refusal can only come from the check of who may edit."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    outsider = make_user(instance, 'outsider')
    outsider.ap_fetched_at = utcnow()
    parent, reply = _seed_reply(community, author)
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(outsider, content_object(reply.ap_id, in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert calls['update_post_reply_from_activity'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Edit attempt denied'


def _permit_and_return_reply(monkeypatch, reply_or_none):
    """Allow the reply and make `create_post_reply` return `reply_or_none`; None means it refused the reply."""
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)
    monkeypatch.setattr(activitypub_routes, 'create_post_reply',
                        lambda *args, **kwargs: reply_or_none)


def test_a_new_reply_that_succeeds_logs_success_and_announces(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author, ap_id='https://peer.example/comment/existing')
    _double_the_gate(monkeypatch, community)
    _permit_and_return_reply(monkeypatch, reply)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity',
                              'announce_activity_to_followers')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    assert calls['update_post_reply_from_activity'] == []
    assert len(calls['announce_activity_to_followers']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_reply_update_that_lost_a_race_is_applied_afterwards(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author, ap_id='https://peer.example/comment/existing')
    reply.edited_at = None
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return_reply(monkeypatch, reply)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert len(calls['update_post_reply_from_activity']) == 1


def test_a_reply_update_on_an_already_edited_reply_is_not_re_applied(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent, reply = _seed_reply(community, author, ap_id='https://peer.example/comment/existing')
    reply.edited_at = utcnow()
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return_reply(monkeypatch, reply)
    calls = record_moderation(monkeypatch, 'update_post_reply_from_activity')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id),
                             activity_type='Update'))

    assert calls['update_post_reply_from_activity'] == []


def test_a_refused_reply_is_deleted_remotely_and_logged(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    _permit_and_return_reply(monkeypatch, None)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    assert len(calls['proactively_delete_content']) == 1
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Reply creation refused'


def test_a_type_error_from_create_post_reply_is_logged(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: True)

    def boom(*args, **kwargs):
        raise TypeError('malformed')

    monkeypatch.setattr(activitypub_routes, 'create_post_reply', boom)

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    log = ActivityPubLog.query.one()
    assert log.exception_message == 'TypeError. See log file.'


def test_a_user_who_cannot_reply_is_refused_and_their_content_deleted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    parent = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: False)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    assert len(calls['proactively_delete_content']) == 1
    log = ActivityPubLog.query.one()
    assert log.exception_message == 'User cannot create reply in Community'


def test_a_refused_reply_in_a_remote_community_is_logged_without_a_delete(app, db_session, monkeypatch):
    """Only the server that hosts the community may tell others to drop the reply."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_id = f'{community.name}@peer.example'
    parent = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    assert not community.is_local()
    _double_the_gate(monkeypatch, community)
    _permit_and_return_reply(monkeypatch, None)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    assert calls['proactively_delete_content'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Reply creation refused'


def test_a_user_who_cannot_reply_in_a_remote_community_is_refused_without_a_delete(
        app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_id = f'{community.name}@peer.example'
    parent = make_post(community, author, 'https://peer.example/post/1')
    db.session.commit()
    assert not community.is_local()
    _double_the_gate(monkeypatch, community)
    monkeypatch.setattr(activitypub_routes, 'can_create_post_reply', lambda user, content: False)
    calls = record_moderation(monkeypatch, 'proactively_delete_content')

    dispatch(direct_activity(author, content_object('https://peer.example/comment/new',
                                                    in_reply_to=parent.ap_id)))

    assert calls['proactively_delete_content'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'User cannot create reply in Community'


def test_the_id_truncation_leaves_the_callers_activity_untouched(app, db_session, monkeypatch):
    """The id is shortened to fit the `ap_create_id` column, but only in a copy. An announced activity is used because
    its inner dict is still held by this test, so a write into it would show. `shorten_string(s, 100)` keeps 97
    characters and adds an ellipsis.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, author = seed_content_pair()
    community.ap_fetched_at = utcnow()
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'can_create_post', lambda user, content: True)
    calls = []
    monkeypatch.setattr(activitypub_routes, 'create_post',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or None)
    record_moderation(monkeypatch, 'proactively_delete_content')

    long_id = f'{author.ap_profile_id}/activities/' + ('x' * 150)
    activity = announced_activity(community, author, content_object('https://peer.example/post/1'))
    activity['object']['id'] = long_id
    original_length = len(activity['object']['id'])

    dispatch(activity)

    assert original_length > 100
    assert len(activity['object']['id']) == original_length
    assert activity['object']['id'] == long_id

    args, kwargs = calls[0]
    assert args[2]['id'] == long_id[:97] + '…'
    assert len(args[2]['id']) == 98
