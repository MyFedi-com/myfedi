"""The inbox dispatcher's Lock and Delete arms, and `record_moderation`, which other dispatcher tests import.

A Lock closes a post, or a comment and every reply under it. The Deletes here name a feed, content or a private
message. The object is a bare id (Lemmy) or a dict (kbin); only a dict of type Feed is a feed's deletion.
"""

from sqlalchemy import event, inspect as sa_inspect
from sqlalchemy.orm import Session

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import ActivityPubLog, ChatMessage, Conversation, Feed, FeedItem, FeedJoinRequest, \
    FeedMember, InstanceRole, utcnow
from tests.factories import inbox_activity, make_community, make_community_member, make_feed, \
    make_feed_item, make_feed_join_request, make_feed_member, make_instance, make_post, \
    make_post_reply, make_site, make_user, seed_community_owner
from tests.test_inbox_dispatch_preamble import dispatch


def record_moderation(monkeypatch, *names):
    """Double each named function in routes and return a dict of name to its recorded (args, kwargs) calls. They are
    patched there because routes imports them by name. A double returns what RECORDED_RETURNS gives for its name, else
    None.

    A recorded database object belongs to a session that is closed by the time a test looks, so read its id with
    `sa_inspect(obj).identity[0]`, not `obj.id`.
    """
    calls = {name: [] for name in names}
    for name in names:
        monkeypatch.setattr(
            activitypub_routes, name,
            lambda *args, _n=name, **kwargs: (calls[_n].append((args, kwargs)), RECORDED_RETURNS.get(_n))[1])
    return calls


# the inbox announces a delete or a restore only when these say they did it; the answers of the other delegates are not
# read
RECORDED_RETURNS = {'delete_post_or_comment': True, 'restore_post_or_comment': True}


def test_record_moderation_gives_each_patched_name_its_own_call_list(monkeypatch):
    calls = record_moderation(monkeypatch, 'add_to_modlog', 'delete_post_or_comment')

    activitypub_routes.add_to_modlog('lock_post', actor=1, target_user=2)
    activitypub_routes.delete_post_or_comment(3, 4)

    assert calls == {
        'add_to_modlog': [(('lock_post',), {'actor': 1, 'target_user': 2})],
        'delete_post_or_comment': [((3, 4), {})],
    }


def test_make_feed_item_and_make_feed_member_build_expected_rows(app, db_session):
    seed_community_owner('owner.example')  # make_community() needs an instance and a user with id 1
    instance = make_instance('peer.example')
    feed = make_feed(instance, local=True)
    community = make_community()
    user = make_user(instance, 'alice')

    item = make_feed_item(feed, community)
    member = make_feed_member(user, feed)
    owner_member = make_feed_member(user, feed, is_owner=True)

    assert isinstance(item, FeedItem)
    assert item.feed_id == feed.id
    assert item.community_id == community.id

    assert isinstance(member, FeedMember)
    assert member.feed_id == feed.id
    assert member.user_id == user.id
    assert member.is_owner is False

    assert owner_member.is_owner is True


def _seed_lockable_comment(instance_domain='peer.example'):
    """A comment (`parent_reply`) with one reply under it. Returns (mod, community, post, parent_reply, child_reply,
    author). `mod` has no role yet; the test grants one. The subtree is found by `path`, which holds the ids from the
    root down to the reply itself.
    """
    instance = seed_community_owner(instance_domain)  # instance id 1 + local owner user id 1
    community = make_community(host=instance_domain)
    author = make_user(instance, 'commenter')
    post = make_post(community, author, ap_id=f'https://{instance_domain}/post/1')

    parent_reply = make_post_reply(post, author)
    parent_reply.ap_id = f'https://{instance_domain}/comment/{parent_reply.id}'
    parent_reply.path = [0, parent_reply.id]
    db.session.commit()

    child_reply = make_post_reply(post, author)
    child_reply.path = [0, parent_reply.id, child_reply.id]
    db.session.commit()

    mod = make_user(instance, 'moduser')
    mod.ap_fetched_at = utcnow()
    db.session.commit()

    return mod, community, post, parent_reply, child_reply, author


def test_a_moderator_can_lock_a_comment(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, parent_reply, child_reply, author = _seed_lockable_comment()
    make_community_member(mod, community, is_moderator=True)

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=parent_reply.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert parent_reply.replies_enabled is False
    assert child_reply.replies_enabled is False

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post_reply',)
    assert sa_inspect(kwargs['actor']).identity[0] == mod.id
    assert sa_inspect(kwargs['target_user']).identity[0] == author.id
    assert kwargs['reason'] == 'breaking the rules'
    assert sa_inspect(kwargs['community']).identity[0] == community.id
    assert sa_inspect(kwargs['reply']).identity[0] == parent_reply.id
    assert kwargs['link'] == f'post/{post.id}#comment_{parent_reply.id}'

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_a_non_moderator_locking_a_comment_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, parent_reply, child_reply, author = _seed_lockable_comment()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=parent_reply.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert parent_reply.replies_enabled is True
    assert child_reply.replies_enabled is True
    assert len(calls['add_to_modlog']) == 0

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Lock: Does not have permission'


def _seed_lockable_post(instance_domain='peer.example', ap_id=None):
    """A post and a would-be moderator. Returns (mod, community, post, author). `mod` has no role yet: make them a
    moderator, or an admin with an InstanceRole on the community's own instance. An `ap_id` without '/post/' or
    '/comment/' tests the lookup that tries both tables.
    """
    instance = seed_community_owner(instance_domain)  # instance id 1 + local owner user id 1
    community = make_community(host=instance_domain)
    author = make_user(instance, 'postauthor')
    post = make_post(community, author, ap_id=ap_id or f'https://{instance_domain}/post/1')

    mod = make_user(instance, 'moduser')
    mod.ap_fetched_at = utcnow()
    db.session.commit()

    return mod, community, post, author


def test_a_moderator_can_lock_a_post(app, db_session, monkeypatch):
    """Either role is enough. This one is a moderator only, and the next test's an instance admin only."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, author = _seed_lockable_post()
    make_community_member(mod, community, is_moderator=True)

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=post.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert post.comments_enabled is False

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post',)
    assert sa_inspect(kwargs['actor']).identity[0] == mod.id
    assert sa_inspect(kwargs['target_user']).identity[0] == author.id
    assert kwargs['reason'] == 'breaking the rules'
    assert sa_inspect(kwargs['community']).identity[0] == community.id
    assert sa_inspect(kwargs['post']).identity[0] == post.id
    assert kwargs['link'] == f'post/{post.id}'

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message is None


def test_an_instance_admin_can_lock_a_post(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, author = _seed_lockable_post()
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=mod.id, role='admin'))
    db.session.commit()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=post.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert post.comments_enabled is False
    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post',)

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_non_moderator_locking_a_post_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, author = _seed_lockable_post()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=post.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert post.comments_enabled is True
    assert len(calls['add_to_modlog']) == 0

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Lock: Does not have permission'


def test_lock_of_unknown_object_is_reported_not_found(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, author = _seed_lockable_post()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri='https://peer.example/things/does-not-exist',
                              summary='breaking the rules')

    dispatch(activity)

    assert len(calls['add_to_modlog']) == 0
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Lock: post not found'


def test_lock_fallback_tries_post_before_post_reply(app, db_session, monkeypatch):
    """The URL does not say what it names, so a post is tried first. A reply with the same `ap_id` proves the order."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    ambiguous_ap_id = 'https://peer.example/things/1'
    mod, community, post, author = _seed_lockable_post(ap_id=ambiguous_ap_id)
    make_community_member(mod, community, is_moderator=True)

    reply = make_post_reply(post, author)
    reply.ap_id = ambiguous_ap_id
    db.session.commit()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=ambiguous_ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert post.comments_enabled is False
    assert reply.replies_enabled is True

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post',)

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_lock_fallback_second_half_resolves_a_reply_when_no_post_matches(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, parent_reply, child_reply, author = _seed_lockable_comment()
    fallback_ap_id = 'https://peer.example/things/2'
    parent_reply.ap_id = fallback_ap_id
    db.session.commit()
    make_community_member(mod, community, is_moderator=True)

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=fallback_ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert parent_reply.replies_enabled is False
    assert child_reply.replies_enabled is False

    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post_reply',)

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def test_a_nodebb_reply_whose_url_contains_post_can_be_locked(app, db_session, monkeypatch):
    """NodeBB's replies have '/post/' in their ids, so a miss among the posts must go on to the replies."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    mod, community, post, parent_reply, child_reply, author = _seed_lockable_comment()
    nodebb_ap_id = 'https://peer.example/post/99'
    parent_reply.ap_id = nodebb_ap_id
    db.session.commit()
    make_community_member(mod, community, is_moderator=True)

    activity = inbox_activity(mod, activity_type='Lock', object_uri=nodebb_ap_id)

    dispatch(activity)

    db.session.expire_all()
    assert parent_reply.replies_enabled is False
    assert child_reply.replies_enabled is False
    assert ActivityPubLog.query.one().result == 'success'


def test_a_delete_naming_an_unknown_feed_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    instance = make_instance('peer.example')
    user = make_user(instance, 'alice')
    user.ap_fetched_at = utcnow()
    db.session.commit()

    missing_feed_id = 'https://peer.example/f/does-not-exist'
    activity = inbox_activity(user, activity_type='Delete',
                              object={'type': 'Feed', 'id': missing_feed_id})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == f'Delete: cannot find {missing_feed_id}'


def test_a_delete_from_an_unresolvable_actor_is_refused(app, db_session, monkeypatch):
    """The arm looks the sender up a second time. A stub that finds them once and then not is the only way to make the
    second lookup fail alone.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)

    instance = make_instance('peer.example')
    user = make_user(instance, 'alice')
    user.ap_fetched_at = utcnow()
    feed = make_feed(instance)
    feed.user_id = user.id
    db.session.commit()

    call_count = [0]

    def _resolves_once_then_vanishes(*args, **kwargs):
        call_count[0] += 1
        return user if call_count[0] == 1 else None

    monkeypatch.setattr(activitypub_routes, 'find_actor_or_create_cached',
                        _resolves_once_then_vanishes)

    activity = inbox_activity(user, activity_type='Delete',
                              object={'type': 'Feed', 'id': feed.ap_public_url})

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Delete rejected, could not find the sender.'


def test_an_instance_admin_can_lock_a_comment(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    calls = record_moderation(monkeypatch, 'add_to_modlog')

    mod, community, post, parent_reply, child_reply, author = _seed_lockable_comment()
    db.session.add(InstanceRole(instance_id=community.instance_id, user_id=mod.id, role='admin'))
    db.session.commit()

    activity = inbox_activity(mod, activity_type='Lock',
                              object_uri=parent_reply.ap_id, summary='breaking the rules')

    dispatch(activity)

    db.session.expire_all()
    assert parent_reply.replies_enabled is False
    assert child_reply.replies_enabled is False
    assert len(calls['add_to_modlog']) == 1
    args, kwargs = calls['add_to_modlog'][0]
    assert args == ('lock_post_reply',)

    log = ActivityPubLog.query.one()
    assert log.result == 'success'


def _seed_feed_with_owner(host='peer.example'):
    """An instance, a user on it and the feed they own. Communities can be added afterwards for the feed's items."""
    instance = seed_community_owner(host)
    sender = make_user(instance, 'feedowner')
    sender.ap_fetched_at = utcnow()
    feed = make_feed(instance)
    feed.user_id = sender.id
    db.session.commit()
    return instance, sender, feed


def test_a_delete_of_a_feed_removes_items_members_and_join_requests(app, db_session, monkeypatch):
    """One commit for the whole feed and one for the log row, so a failure part-way cannot leave the feed half deleted.
    A feed's deletion must also not go on to the lookup of content.
    """
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, sender, feed = _seed_feed_with_owner()

    community_a = make_community(name='community-a', host='peer.example')
    community_b = make_community(name='community-b', host='peer.example')
    make_feed_item(feed, community_a)
    make_feed_item(feed, community_b)

    member_1 = make_user(instance, 'member1')
    member_2 = make_user(instance, 'member2')
    make_feed_member(member_1, feed)
    make_feed_member(member_2, feed)

    joiner = make_user(instance, 'joiner')
    make_feed_join_request(joiner, feed)

    feed_id = feed.id
    feed_url = feed.ap_public_url

    find_liked_calls = []
    monkeypatch.setattr(activitypub_routes, 'find_liked_object',
                        lambda *a, **k: find_liked_calls.append((a, k)))

    activity = inbox_activity(sender, activity_type='Delete',
                              object={'type': 'Feed', 'id': feed_url})

    commits = []
    record_commit = commits.append
    event.listen(Session, 'after_commit', record_commit)
    try:
        dispatch(activity)
    finally:
        event.remove(Session, 'after_commit', record_commit)

    assert len(commits) == 2

    db.session.expire_all()
    assert FeedItem.query.filter_by(feed_id=feed_id).count() == 0
    assert FeedMember.query.filter_by(feed_id=feed_id).count() == 0
    assert FeedJoinRequest.query.filter_by(feed_id=feed_id).count() == 0
    assert Feed.query.filter_by(id=feed_id).first() is None
    assert find_liked_calls == []

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == f'Delete: Feed {feed_url} deleted'


def test_a_delete_of_a_feed_by_a_non_owner_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    owner = make_user(instance, 'owner')
    sender = make_user(instance, 'notowner')
    sender.ap_fetched_at = utcnow()
    feed = make_feed(instance)
    feed.user_id = owner.id
    db.session.commit()

    activity = inbox_activity(sender, activity_type='Delete',
                              object={'type': 'Feed', 'id': feed.ap_public_url})

    dispatch(activity)

    assert db.session.get(Feed, feed.id) is not None

    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Delete rejected, request came from non-owner.'


def _seed_deletable_post(host='peer.example', ap_id_suffix='1'):
    """Returns (instance, community, sender, author, post). The sender is not the author: `delete_post_or_comment`
    decides who may delete, so the arm must pass it the sender unchanged.
    """
    instance = seed_community_owner(host)
    community = make_community(host=host)
    author = make_user(instance, 'author')
    sender = make_user(instance, 'sender')
    sender.ap_fetched_at = utcnow()
    db.session.commit()
    post = make_post(community, author, ap_id=f'https://{host}/post/{ap_id_suffix}')
    return instance, community, sender, author, post


def test_delete_of_a_bare_string_object_extracts_ap_id_and_deletes_the_content(
        app, db_session, monkeypatch):
    """The arm logs nothing itself for deleted content."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, sender, author, post = _seed_deletable_post()

    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')

    activity = inbox_activity(sender, activity_type='Delete',
                              object_uri=post.ap_id, summary='rule violation')

    dispatch(activity)

    assert len(calls['delete_post_or_comment']) == 1
    args, kwargs = calls['delete_post_or_comment'][0]
    assert kwargs == {}
    user_arg, to_delete_arg, store_ap_json_arg, request_json_arg, reason_arg = args
    assert sa_inspect(user_arg).identity[0] == sender.id
    assert sa_inspect(to_delete_arg).identity[0] == post.id
    assert store_ap_json_arg is True
    assert request_json_arg is activity
    assert reason_arg == 'rule violation'

    assert len(calls['announce_activity_to_followers']) == 1
    a_args, a_kwargs = calls['announce_activity_to_followers'][0]
    assert a_kwargs == {}
    community_arg, announce_user_arg, announce_request_arg = a_args
    assert sa_inspect(community_arg).identity[0] == community.id
    assert sa_inspect(announce_user_arg).identity[0] == sender.id
    assert announce_request_arg is activity

    assert ActivityPubLog.query.count() == 0


def test_delete_of_a_dict_object_with_id_is_ignored_when_already_deleted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, sender, author, post = _seed_deletable_post(ap_id_suffix='99')
    post.deleted = True
    db.session.commit()

    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')

    activity = inbox_activity(sender, activity_type='Delete',
                              object={'id': post.ap_id, 'type': 'Note'})

    dispatch(activity)

    assert calls['delete_post_or_comment'] == []
    assert calls['announce_activity_to_followers'] == []

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Activity about local content which is already deleted'


def _seed_announcing_community(host='announcer.example'):
    """A Community that can announce, and its instance."""
    make_site()
    instance = make_instance(host)
    make_user(instance, 'community_owner')
    community = make_community(host=host)
    community.ap_fetched_at = utcnow()
    db.session.commit()
    return instance, community


def test_delete_announced_does_not_reannounce(app, db_session, monkeypatch):
    """An announced Delete already reached the community's followers. The delegate still receives the outer activity."""
    instance, community = _seed_announcing_community()
    author = make_user(instance, 'author')
    inner_sender = make_user(instance, 'inner_sender')
    inner_sender.ap_fetched_at = utcnow()
    db.session.commit()
    post = make_post(community, author, ap_id=f'https://{community.ap_domain}/post/1')

    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')

    inner_delete = {
        'id': f'https://{community.ap_domain}/activities/delete-1',
        'type': 'Delete',
        'actor': inner_sender.ap_profile_id,
        'object': post.ap_id,
        'summary': 'rule violation',
    }
    activity = inbox_activity(community, activity_type='Announce', object=inner_delete)

    dispatch(activity)

    assert len(calls['delete_post_or_comment']) == 1
    args, kwargs = calls['delete_post_or_comment'][0]
    user_arg, to_delete_arg, store_ap_json_arg, request_json_arg, reason_arg = args
    assert sa_inspect(user_arg).identity[0] == inner_sender.id
    assert sa_inspect(to_delete_arg).identity[0] == post.id
    assert request_json_arg is activity
    assert reason_arg == 'rule violation'

    assert len(calls['announce_activity_to_followers']) == 0


def test_delete_of_a_chat_message_marks_it_read_and_deleted(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    sender.ap_fetched_at = utcnow()
    recipient = make_user(None, 'recipient', local=True)
    conversation = Conversation(user_id=sender.id)
    db.session.add(conversation)
    db.session.commit()

    ap_id = 'https://peer.example/private-message/1'
    message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id,
                          conversation_id=conversation.id, body='hi', ap_id=ap_id,
                          read=False, deleted=False)
    db.session.add(message)
    db.session.commit()

    activity = inbox_activity(sender, activity_type='Delete', object_uri=ap_id)

    dispatch(activity)

    updated = ChatMessage.query.filter_by(ap_id=ap_id).one()
    assert updated.read is True
    assert updated.deleted is True

    log = ActivityPubLog.query.one()
    assert log.result == 'success'
    assert log.exception_message == f'Delete: PM {ap_id} deleted'


def test_delete_of_an_unmatched_ap_id_is_logged_as_ignored(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance = make_instance('peer.example')
    sender = make_user(instance, 'sender')
    sender.ap_fetched_at = utcnow()
    db.session.commit()

    activity = inbox_activity(sender, activity_type='Delete',
                              object_uri='https://peer.example/objects/does-not-exist')

    dispatch(activity)

    log = ActivityPubLog.query.one()
    assert log.result == 'ignored'
    assert log.exception_message == 'Delete: cannot find https://peer.example/objects/does-not-exist'


def test_an_announced_delete_of_an_unmatched_ap_id_is_logged_as_ignored(app, db_session, monkeypatch):
    """An Mbin magazine announces an account's Delete of itself, and Deletes of content never sent here."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community = _seed_announcing_community()
    sender = make_user(instance, 'sender')
    sender.ap_fetched_at = utcnow()
    db.session.commit()
    inner = inbox_activity(sender, activity_type='Delete', object_uri=sender.ap_profile_id)
    activity = inbox_activity(community, activity_type='Announce', object=inner)

    dispatch(activity)

    assert [(row.result, row.exception_message) for row in ActivityPubLog.query.all()] == [
        ('ignored', f'Delete: cannot find {sender.ap_profile_id}')]


def test_delete_of_a_dict_object_with_no_type_key_takes_the_kbin_path(app, db_session, monkeypatch):
    """Only a feed's deletion needs the type; any other dict is handled by its id."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, sender, author, post = _seed_deletable_post()

    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')

    activity = inbox_activity(sender, activity_type='Delete', object={'id': post.ap_id})

    dispatch(activity)

    assert len(calls['delete_post_or_comment']) == 1
    args, _kwargs = calls['delete_post_or_comment'][0]
    assert sa_inspect(args[1]).identity[0] == post.id


def test_delete_of_a_dict_object_with_no_id_is_refused(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    instance, community, sender, author, post = _seed_deletable_post()

    calls = record_moderation(monkeypatch, 'delete_post_or_comment', 'announce_activity_to_followers')

    activity = inbox_activity(sender, activity_type='Delete', object={'summary': 'no id here'})

    dispatch(activity)

    assert calls['delete_post_or_comment'] == []
    log = ActivityPubLog.query.one()
    assert log.result == 'failure'
    assert log.exception_message == 'Delete object has no id'

