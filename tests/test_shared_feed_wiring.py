"""What sits beneath making, editing and deleting a feed in app/shared/feed.py: adding a community to a feed and
removing one, reading the communities box of the form, and the two tasks that announce changes to remote
subscribers.

The factory called make_feed is imported as `make_feed_factory`, to keep it apart from the production function of
that name.
"""
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from flask_login import login_user

from app import db
from app.models import Community, CommunityJoinRequest, CommunityMember, Feed, FeedItem, Instance, User
from app.shared.feed import (_feed_add_community, _feed_remove_community,
                             announce_feed_add_remove_to_subscribers,
                             announce_feed_delete_to_subscribers,
                             remote_subscriber_inboxes,
                             existing_communities, form_communities_to_ids)
from tests.factories import (make_community, make_community_join_request,
                             make_community_member, make_feed_item,
                             make_feed_member, make_instance, make_user, web_ctx)
from tests.factories import make_feed as make_feed_factory


def _burn_a_seed():
    """Use up user id 1, which `User.is_admin()` treats as an admin whatever its roles."""
    instance = make_instance('burn.piefed.local')
    burn = make_user(instance, 'burnseat')
    assert burn.id == 1
    return instance


def _seed():
    """Two feeds, two communities, a feed owner and an acting user. These functions take several ids side by side, so
    extra feed rows keep the feed, community and user ids apart and a swapped id cannot pass.
    """
    instance = _burn_a_seed()
    owner = make_user(instance, 'feedowner')
    owner.ap_id = owner.ap_domain = None   # a feed's owner is ours: its Delete of the feed is named on its domain
    actor = make_user(instance, 'feedactor')
    bystander_community = make_community(name='bystander')
    community = make_community(name='wiring')
    bystander_feed = make_feed_factory(instance, name='bystanderfeed')
    make_feed_factory(instance, name='idparitybreaker1')
    make_feed_factory(instance, name='idparitybreaker2')
    feed = make_feed_factory(instance, name='wiringfeed')
    feed.user_id = owner.id
    feed.ap_id = feed.ap_domain = None   # a feed we announce for is ours: its activities are named on its domain
    db.session.commit()

    assert len({community.id, feed.id, actor.id, bystander_feed.id}) == 4
    return SimpleNamespace(instance=instance, owner=owner, actor=actor,
                           community=community,
                           bystander_community=bystander_community,
                           feed=feed, bystander_feed=bystander_feed)


def test_feed_add_community_uses_its_user_id_parameter_not_the_request_global(app, db_session):
    """Nobody is signed in, so the subscriber can only come from the parameter. `joined_via_feed` is asserted because
    `_feed_remove_community` later uses it to decide whether the user leaves the community again.
    """
    s = _seed()
    with app.test_request_context('/'):
        with patch('app.community.subscribe.do_subscribe') as subscribe:
            _feed_add_community(s.community.id, 0, s.feed.id, s.actor.id)

    assert subscribe.call_count == 1
    assert subscribe.call_args.args[1] == s.actor.id
    assert subscribe.call_args.kwargs['joined_via_feed'] is True
    assert s.actor.id != s.community.id and s.actor.id != s.feed.id


def test_announce_add_remove_honours_feed_auto_follow_for_local_members(app, db_session):
    """Two local members who differ only in the preference: one is subscribed and one is not."""
    s = _seed()
    optout = make_user(s.instance, 'optout', local=True)
    optout.feed_auto_follow = False
    optin = make_user(s.instance, 'optin', local=True)
    optin.feed_auto_follow = True
    db.session.commit()
    make_feed_member(optout, s.feed)
    make_feed_member(optin, s.feed)

    with patch('app.community.subscribe.do_subscribe') as subscribe:
        announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    subscribed = {c.args[1] for c in subscribe.call_args_list}
    assert subscribed == {optin.id}
    assert [c.kwargs['joined_via_feed'] for c in subscribe.call_args_list] == [True]


def test_announce_add_remove_reads_through_its_own_task_session(app, db_session):
    """A celery worker does not own the request's db.session, so every lookup must go through the task's own session.
    """
    from sqlalchemy.orm import Session

    s = _seed()
    member = make_user(s.instance, 'member', local=True)
    db.session.commit()
    make_feed_member(member, s.feed)
    task_session = Session(bind=db.engine)
    real_get = task_session.get
    looked_up = []

    def spy_get(model, ident, **kwargs):
        looked_up.append(model)
        return real_get(model, ident, **kwargs)

    task_session.get = spy_get
    with patch('app.shared.feed.get_task_session', return_value=task_session), \
            patch('app.community.subscribe.do_subscribe'):
        announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert {Feed, Community, User} <= set(looked_up)


def test_feed_add_community_route_acts_only_as_the_signed_in_user(app, db_session):
    """The route takes the user from the login and ignores `user_id` in the form, so naming the victim and the victim's
    feed does not help.
    """
    from app.feed.routes import feed_add_community
    from werkzeug.exceptions import NotFound

    s = _seed()
    attacker = make_user(s.instance, 'attacker', local=True)
    db.session.commit()
    form = {'user_id': s.owner.id, 'new_feed_id': s.feed.id,
            'current_feed_id': 0, 'community_id': s.community.id}

    with app.test_request_context('/', method='POST', data=form):
        login_user(attacker)
        with patch('app.community.subscribe.do_subscribe') as subscribe:
            with pytest.raises(NotFound):
                feed_add_community.__wrapped__()

    assert subscribe.call_count == 0


def test_feed_add_community_route_refuses_a_source_feed_the_user_does_not_own(app, db_session):
    """The signed-in user owns the target feed, so only the check on the source feed can refuse."""
    from app.feed.routes import feed_add_community
    from werkzeug.exceptions import NotFound

    s = _seed()
    victim_item = make_feed_item(s.bystander_feed, s.community)
    s.bystander_feed.num_communities = 1
    db.session.commit()
    assert s.feed.user_id == s.owner.id
    assert s.bystander_feed.user_id != s.owner.id
    form = {'user_id': s.owner.id, 'new_feed_id': s.feed.id,
            'current_feed_id': s.bystander_feed.id, 'community_id': s.community.id}

    with app.test_request_context('/', method='POST', data=form):
        login_user(s.owner)
        with pytest.raises(NotFound):
            feed_add_community.__wrapped__()

    assert db.session.get(FeedItem, victim_item.id) is not None
    assert s.bystander_feed.num_communities == 1


@pytest.mark.parametrize('raw, expected_lookup', [
    ('plain', '!plain@test.piefed.local'),
    ('!withbang', '!withbang@test.piefed.local'),
    ('withhost@remote.example', '!withhost@remote.example'),
    ('!both@remote.example', '!both@remote.example'),
])
def test_form_communities_to_ids_normalises_each_input_shape(app, db_session, raw, expected_lookup):
    """A missing '!' and a missing host are each filled in on their own; the four rows are the four combinations."""
    s = _seed()
    with patch('app.shared.feed.search_for_community', return_value=s.community) as search:
        with app.test_request_context('/'):
            result = form_communities_to_ids(raw)

    assert search.call_args.args[0] == expected_lookup
    assert result == {s.community.id}


def test_form_communities_to_ids_skips_names_that_resolve_to_nothing(app, db_session):
    """One name in the same input does resolve, so the result is not empty merely because nothing was looked up."""
    s = _seed()
    lookups = {'!found@test.piefed.local': s.community, '!missing@test.piefed.local': None}
    with patch('app.shared.feed.search_for_community', side_effect=lambda x: lookups[x]):
        with app.test_request_context('/'):
            result = form_communities_to_ids('found\nmissing')

    assert result == {s.community.id}


def test_feed_auto_leave_defaults_off_in_the_model_and_the_settings_form(app, db_session):
    from app.user.forms import SettingsForm

    s = _seed()
    fresh = make_user(s.instance, 'fresh', local=True)
    db.session.commit()
    db.session.refresh(fresh)

    assert fresh.feed_auto_leave is False
    assert SettingsForm.feed_auto_leave.kwargs['default'] is False


@pytest.mark.parametrize('raw', ['', '\n', 'found\n\n'])
def test_form_communities_to_ids_searches_for_no_blank_line(app, db_session, raw):
    """A blank line would otherwise be searched for as '!@<this server>'."""
    s = _seed()
    lookups = {'!found@test.piefed.local': s.community}
    with patch('app.shared.feed.search_for_community', side_effect=lambda x: lookups[x]) as search:
        with app.test_request_context('/'):
            result = form_communities_to_ids(raw)

    assert [c.args[0] for c in search.call_args_list] == (['!found@test.piefed.local'] if 'found' in raw else [])
    assert result == ({s.community.id} if 'found' in raw else set())


def test_form_communities_to_ids_reads_every_line_and_returns_a_set(app, db_session):
    s = _seed()
    lookups = {'!a@test.piefed.local': s.community,
               '!b@test.piefed.local': s.bystander_community}
    with patch('app.shared.feed.search_for_community', side_effect=lambda x: lookups[x]):
        with app.test_request_context('/'):
            result = form_communities_to_ids('a\nb')

    assert result == {s.community.id, s.bystander_community.id}
    assert s.community.id != s.bystander_community.id


def test_existing_communities_returns_the_feed_s_community_ids(app, db_session):
    """The second feed's community is in no other feed, so reading every feed's items would change the answer."""
    s = _seed()
    decoy_community = make_community(name='decoy')
    assert decoy_community.id not in {s.community.id, s.bystander_community.id}
    make_feed_item(s.feed, s.community)
    make_feed_item(s.feed, s.bystander_community)
    make_feed_item(s.bystander_feed, decoy_community)

    result = set(existing_communities(s.feed.id))

    assert result == {s.community.id, s.bystander_community.id}
    assert s.feed.id != s.bystander_feed.id


def test_announce_add_remove_builds_an_announce_wrapping_the_action(app, db_session):
    """The feed itself signs the Announce, not the member it is sent to, so the two keys and profile ids are first
    shown to differ.
    """
    s = _seed()
    s.feed.ap_following_url = 'https://test.piefed.local/f/wiringfeed/following'
    s.feed.private_key = 'feedprivatekeymaterial'
    remote = make_user(s.instance, 'remotemember', local=False)
    remote.private_key = 'memberprivatekeymaterial'
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)

    assert s.feed.private_key is not None and remote.private_key is not None
    assert s.feed.private_key != remote.private_key
    assert s.feed.ap_profile_id is not None and remote.ap_profile_id is not None
    assert s.feed.ap_profile_id != remote.ap_profile_id

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_add_remove_to_subscribers('Remove', s.feed.id, s.community.id)

    assert send.call_count == 1
    activity = send.call_args.args[1]
    assert activity['type'] == 'Announce'
    assert activity['object']['type'] == 'Remove'
    assert activity['object']['object']['id'] == s.community.ap_public_url
    assert activity['object']['target']['id'] == s.feed.ap_following_url
    assert send.call_args.args[2] == s.feed.private_key
    assert send.call_args.args[3] == s.feed.ap_profile_id + '#main-key'


def test_announce_add_remove_skips_the_feed_owner(app, db_session):
    """The owner is made remote and put on another instance than the other member, so the inbox shows which of the two
    was sent to; one send alone would not.
    """
    s = _seed()
    owner_instance = s.instance
    owner_instance.inbox = 'https://ownerinstance.example/inbox'
    s.owner.ap_id = 'feedowner@remote.example'

    other_instance = make_instance('otherinstance.example')
    other_instance.inbox = 'https://otherinstance.example/inbox'
    other = make_user(other_instance, 'otherremote', local=False)
    db.session.commit()

    make_feed_member(s.owner, s.feed)
    make_feed_member(other, s.feed)
    assert s.feed.user_id == s.owner.id
    assert owner_instance.id != other_instance.id
    assert owner_instance.inbox != other_instance.inbox

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert send.call_count == 1
    assert send.call_args.args[0] == other_instance.inbox


@pytest.mark.parametrize('inbox, online, banned, expect_send', [
    ('https://remote.example/inbox', True, False, 1),
    (None, True, False, 0),
    ('https://remote.example/inbox', False, False, 0),
    ('https://remote.example/inbox', True, True, 0),
])
def test_announce_add_remove_delivery_guard_isolates_each_operand(
        app, db_session, inbox, online, banned, expect_send):
    """One row delivers, and each other row fails exactly one condition."""
    s = _seed()
    remote = make_user(s.instance, 'remotemember', local=False)
    db.session.commit()
    make_feed_member(remote, s.feed)
    s.instance.inbox = inbox
    db.session.commit()

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=banned):
            with patch.object(type(s.instance), 'online', return_value=online):
                announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert send.call_count == expect_send


def test_announce_add_remove_rolls_back_and_re_raises_on_failure(app, db_session):
    s = _seed()
    remote = make_user(s.instance, 'remotemember', local=False)
    s.instance.inbox = 'https://test.piefed.local/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)
    # Stop this patcher alone: patch.stopall() would also stop respx's block on outbound HTTP for the rest of the
    # run. The session is a real one with two spied methods, because the task finds the members through it.
    from sqlalchemy.orm import Session
    task_session = Session(bind=db.engine)
    task_session.rollback = MagicMock(wraps=task_session.rollback)
    task_session.close = MagicMock(wraps=task_session.close)
    _task_session_patcher = patch('app.shared.feed.get_task_session', return_value=task_session)
    _task_session_patcher.start()

    try:
        with patch('app.shared.feed.instance_banned', return_value=False):
            with patch('app.shared.feed.send_post_request', side_effect=RuntimeError('boom')):
                with pytest.raises(RuntimeError):
                    announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)
    finally:
        _task_session_patcher.stop()

    assert task_session.rollback.call_count == 1
    assert task_session.close.call_count == 1


def test_announce_add_remove_closes_the_task_session_on_success(app, db_session):
    """The session is closed either way, but rolled back only on a failure."""
    s = _seed()
    # Stop this patcher alone: patch.stopall() would also stop respx's block on outbound HTTP for the rest of the
    # run.
    _task_session_patcher = patch('app.shared.feed.get_task_session')
    fake_session = _task_session_patcher.start()
    fake_session.return_value.get.side_effect = lambda model, ident: s.feed if model is Feed else s.community

    try:
        announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)
    finally:
        _task_session_patcher.stop()

    assert fake_session.return_value.rollback.call_count == 0
    assert fake_session.return_value.close.call_count == 1


def test_announce_delete_builds_a_delete_naming_the_feed_and_actor(app, db_session):
    """The feed's owner sends and signs the Delete, while the feed itself sends an Announce. The two keys and profile
    ids are first shown to differ.
    """
    s = _seed()
    s.owner.ap_public_url = 'https://test.piefed.local/u/feedowner'
    s.owner.private_key = 'ownerprivatekeymaterial'
    s.feed.private_key = 'feedprivatekeymaterial'
    remote = make_user(s.instance, 'remotemember', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)

    assert s.owner.private_key is not None and s.feed.private_key is not None
    assert s.owner.private_key != s.feed.private_key
    assert s.owner.ap_profile_id is not None and s.feed.ap_profile_id is not None
    assert s.owner.ap_profile_id != s.feed.ap_profile_id

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url,
                                                remote_subscriber_inboxes(s.feed))

    activity = send.call_args.args[1]
    assert activity['type'] == 'Delete'
    assert activity['actor'] == s.owner.ap_public_url
    assert activity['object']['type'] == 'Feed'
    assert activity['object']['id'] == s.feed.ap_public_url
    assert send.call_args.args[2] == s.owner.private_key
    assert send.call_args.args[3] == s.owner.ap_profile_id + '#main-key'


def test_announce_delete_skips_the_feed_owner(app, db_session):
    """The two members are on different instances, so the inbox shows which of them was sent to."""
    s = _seed()
    owner_instance = s.instance
    owner_instance.inbox = 'https://ownerinstance.example/inbox'
    s.owner.ap_id = 'feedowner@remote.example'

    other_instance = make_instance('deleteotherinstance.example')
    other_instance.inbox = 'https://deleteotherinstance.example/inbox'
    other = make_user(other_instance, 'otherremote', local=False)
    db.session.commit()

    make_feed_member(s.owner, s.feed)
    make_feed_member(other, s.feed)
    assert s.feed.user_id == s.owner.id
    assert owner_instance.id != other_instance.id
    assert owner_instance.inbox != other_instance.inbox

    with patch('app.shared.feed.instance_banned', return_value=False):
        inboxes = remote_subscriber_inboxes(s.feed)
    # The owner was made remote only to show that they are skipped as the owner, not as a local member. The task
    # itself needs a local sender.
    s.owner.ap_id = None
    db.session.commit()
    with patch('app.shared.feed.send_post_request') as send:
        announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url, inboxes)

    assert send.call_count == 1
    assert send.call_args.args[0] == other_instance.inbox


def test_announce_delete_skips_local_members_without_subscribing_them(app, db_session):
    """Unlike the announcement of an added community, a deletion never subscribes a local member. The two members are
    on different instances, so the inbox shows which of them was sent to.
    """
    s = _seed()
    local_instance = make_instance('deletelocalmember.example')
    local_instance.inbox = 'https://deletelocalmember.example/inbox'
    local_member = make_user(local_instance, 'localmember', local=True)

    remote_instance = make_instance('deleteremotemember.example')
    remote_instance.inbox = 'https://deleteremotemember.example/inbox'
    remote = make_user(remote_instance, 'remotemember', local=False)
    db.session.commit()

    make_feed_member(local_member, s.feed)
    make_feed_member(remote, s.feed)
    assert local_instance.id != remote_instance.id
    assert local_instance.inbox != remote_instance.inbox

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.community.subscribe.do_subscribe') as subscribe:
            with patch('app.shared.feed.instance_banned', return_value=False):
                announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url,
                                                remote_subscriber_inboxes(s.feed))

    assert send.call_count == 1
    assert send.call_args.args[0] == remote_instance.inbox
    assert subscribe.call_count == 0


@pytest.mark.parametrize('inbox, online, banned, expect_send', [
    ('https://remote.example/inbox', True, False, 1),
    (None, True, False, 0),
    ('https://remote.example/inbox', False, False, 0),
    ('https://remote.example/inbox', True, True, 0),
])
def test_announce_delete_delivery_guard_isolates_each_operand(
        app, db_session, inbox, online, banned, expect_send):
    s = _seed()
    remote = make_user(s.instance, 'remotemember', local=False)
    db.session.commit()
    make_feed_member(remote, s.feed)
    s.instance.inbox = inbox
    db.session.commit()

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=banned):
            with patch.object(type(s.instance), 'online', return_value=online):
                announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url,
                                                remote_subscriber_inboxes(s.feed))

    assert send.call_count == expect_send


def test_announce_delete_rolls_back_and_re_raises_on_failure(app, db_session):
    """The session is replaced by a fake, so its lookups must return real rows: a MagicMock in their place would not
    carry the task as far as the send.
    """
    s = _seed()
    remote = make_user(s.instance, 'remotemember', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)

    # Stop this patcher alone: patch.stopall() would also stop respx's block on outbound HTTP for the rest of the
    # run.
    _task_session_patcher = patch('app.shared.feed.get_task_session')
    fake_session = _task_session_patcher.start()

    def fake_query(model):
        query = MagicMock()
        if model is User:
            query.get.return_value = remote
        elif model is Instance:
            query.get.return_value = s.instance
        return query

    def fake_get(model, ident, *args, **kwargs):
        """What `session.get` returns for each model the task loads."""
        if model is User:
            return s.owner if ident == s.owner.id else remote
        if model is Instance:
            return s.instance
        return MagicMock()

    fake_session.return_value.query.side_effect = fake_query
    fake_session.return_value.get.side_effect = fake_get

    try:
        with patch('app.shared.feed.instance_banned', return_value=False):
            with patch('app.shared.feed.send_post_request', side_effect=RuntimeError('boom')):
                with pytest.raises(RuntimeError):
                    announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url,
                                                remote_subscriber_inboxes(s.feed))
    finally:
        _task_session_patcher.stop()

    assert fake_session.return_value.rollback.call_count == 1
    assert fake_session.return_value.close.call_count == 1


def test_feed_add_community_moving_from_another_feed_deletes_the_old_item(app, db_session):
    """A non-zero `current_feed_id` means a move. The new item is looked up by both its ids, and both counters are
    checked, so a row or a count on the wrong feed would show.
    """
    s = _seed()
    old_item = make_feed_item(s.bystander_feed, s.community)
    s.bystander_feed.num_communities = 1
    s.feed.num_communities = 0
    db.session.commit()
    assert s.bystander_feed.id != s.feed.id
    assert s.community.id != s.feed.id

    with patch('app.community.subscribe.do_subscribe'):
        _feed_add_community(s.community.id, s.bystander_feed.id, s.feed.id, s.actor.id)

    assert db.session.get(FeedItem, old_item.id) is None
    new_item = db.session.query(FeedItem).filter_by(
        feed_id=s.feed.id, community_id=s.community.id).first()
    assert new_item is not None
    assert new_item.id != old_item.id
    assert s.bystander_feed.num_communities == 0
    assert s.feed.num_communities == 1


@pytest.mark.parametrize('public, expected_actions', [
    (True, ['Remove', 'Add']),
    (False, []),
])
def test_feed_add_community_announces_only_for_public_feeds(app, db_session, public, expected_actions):
    """A move, so both the "Remove" and the "Add" announcement are tried in one call. DEBUG is forced on to make the
    calls inline. It is set through app.config because `debug` is a property without a deleter, which `patch.object`
    cannot restore.
    """
    s = _seed()
    make_feed_item(s.bystander_feed, s.community)
    s.bystander_feed.num_communities = 1
    s.bystander_feed.public = public
    s.feed.public = public
    db.session.commit()

    with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce:
        with patch('app.community.subscribe.do_subscribe'):
            with patch.dict(app.config, {'DEBUG': True}):
                _feed_add_community(s.community.id, s.bystander_feed.id, s.feed.id, s.actor.id)

    assert [c.args[0] for c in announce.call_args_list] == expected_actions


def test_feed_add_community_dispatches_the_announce_asynchronously_when_not_debugging(app, db_session):
    """A move, so both announcements are queued in one call. DEBUG is set through app.config for the reason given in
    the test above.
    """
    s = _seed()
    make_feed_item(s.bystander_feed, s.community)
    s.bystander_feed.num_communities = 1
    s.bystander_feed.public = True
    s.feed.public = True
    db.session.commit()

    with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce:
        with patch('app.community.subscribe.do_subscribe'):
            with patch.dict(app.config, {'DEBUG': False}):
                _feed_add_community(s.community.id, s.bystander_feed.id, s.feed.id, s.actor.id)

    assert announce.call_count == 0
    assert [c.args[0] for c in announce.delay.call_args_list] == ['Remove', 'Add']
    assert announce.delay.call_args_list[0].args == ('Remove', s.bystander_feed.id, s.community.id)
    assert announce.delay.call_args_list[1].args == ('Add', s.feed.id, s.community.id)


@pytest.mark.parametrize('already_member, auto_follow, expect_subscribe', [
    (False, True, 1),
    (True, True, 0),
    (False, False, 0),
])
def test_feed_add_community_subscribe_guard_isolates_both_operands(
        app, db_session, already_member, auto_follow, expect_subscribe):
    """One row subscribes, and each other row fails exactly one condition. There is no request context, so the
    preference is read from the user passed in.
    """
    s = _seed()
    if already_member:
        make_community_member(s.actor, s.community)
    s.actor.feed_auto_follow = auto_follow
    db.session.commit()

    with patch('app.community.subscribe.do_subscribe') as subscribe:
        _feed_add_community(s.community.id, 0, s.feed.id, s.actor.id)

    assert subscribe.call_count == expect_subscribe


def test_feed_add_community_subscribes_via_ap_id_when_the_community_has_one(app, db_session):
    """A remote community is named by its ap_id, a local one by `name@domain`."""
    s = _seed()
    s.community.ap_id = 'wiring@remote.example'
    s.bystander_community.ap_id = None
    db.session.commit()

    with patch('app.community.subscribe.do_subscribe') as subscribe:
        _feed_add_community(s.community.id, 0, s.feed.id, s.actor.id)
        first = subscribe.call_args.args[0]
        _feed_add_community(s.bystander_community.id, 0, s.feed.id, s.actor.id)
        second = subscribe.call_args.args[0]

    assert first == 'wiring@remote.example'
    assert second == f'{s.bystander_community.name}@test.piefed.local'
    assert first != second


def test_feed_remove_community_deletes_the_item_and_decrements_the_count(app, db_session):
    s = _seed()
    doomed = make_feed_item(s.feed, s.community)
    survivor = make_feed_item(s.bystander_feed, s.bystander_community)
    s.feed.num_communities = 1
    db.session.commit()

    _feed_remove_community(s.community.id, s.feed.id)

    assert db.session.get(FeedItem, doomed.id) is None
    assert db.session.get(FeedItem, survivor.id) is not None
    assert s.feed.num_communities == 0


@pytest.mark.parametrize('local, auto_leave, joined_via_feed, expect_removed', [
    (True, True, True, True),
    (False, True, True, False),
    (True, False, True, False),
    (True, True, False, False),
    (True, True, None, False),
])
def test_feed_remove_community_member_guard_isolates_every_isolatable_operand(
        app, db_session, local, auto_leave, joined_via_feed, expect_removed):
    """Each row but the first fails one condition. The last two show that False and None ("not recorded") are treated
    alike.
    """
    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=local)
    member.feed_auto_leave = auto_leave
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = joined_via_feed
    db.session.commit()

    with patch('app.shared.feed.community_membership', return_value=0):
        _feed_remove_community(s.community.id, s.feed.id)

    remaining = db.session.query(CommunityMember).filter_by(
        user_id=member.id, community_id=s.community.id).first()
    assert (remaining is None) is expect_removed


def test_feed_remove_community_never_unsubscribes_a_community_owner(app, db_session):
    """A plain member of the same community is removed, so the owner is not kept merely because nothing ran."""
    from app.constants import SUBSCRIPTION_OWNER

    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    owner_member = make_user(s.instance, 'commowner', local=True)
    plain_member = make_user(s.instance, 'plainmember', local=True)
    owner_member.feed_auto_leave = plain_member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    for u in (owner_member, plain_member):
        cm = make_community_member(u, s.community)
        cm.joined_via_feed = True
    db.session.commit()

    def membership(user, community):
        return SUBSCRIPTION_OWNER if user.id == owner_member.id else 0

    with patch('app.shared.feed.community_membership', side_effect=membership):
        _feed_remove_community(s.community.id, s.feed.id)

    still = {cm.user_id for cm in db.session.query(CommunityMember).filter_by(
        community_id=s.community.id).all()}
    assert still == {owner_member.id}


def test_feed_remove_community_sends_an_undo_follow_for_a_remote_community(app, db_session):
    """The Undo goes to the community's own inbox and is signed by the member. `ap_profile_id` is set as well as
    `ap_id`, because is_local() reads it and the factory gives it a local host.
    """
    s = _seed()
    s.community.ap_id = 'wiring@remote.example'
    s.community.ap_profile_id = 'https://remote.example/c/wiring'
    s.community.ap_public_url = 'https://remote.example/c/wiring'
    s.community.ap_inbox_url = 'https://remote.example/inbox'
    s.instance.gone_forever = False
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=True, with_keys=True)
    member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = True
    db.session.commit()

    assert s.community.ap_inbox_url != s.community.ap_public_url
    assert member.private_key is not None and member.public_key is not None
    assert member.private_key != member.public_key
    assert member.public_url() != s.community.public_url()

    with patch('app.shared.feed.community_membership', return_value=0):
        with patch('app.shared.feed.send_post_request') as send:
            _feed_remove_community(s.community.id, s.feed.id)

    assert send.call_count == 1
    undo = send.call_args.args[1]
    assert undo['type'] == 'Undo'
    assert undo['object']['type'] == 'Follow'
    assert undo['object']['object'] == s.community.public_url()
    assert send.call_args.args[0] == s.community.ap_inbox_url
    assert send.call_args.args[2] == member.private_key
    assert send.call_args.args[3] == member.public_url() + '#main-key'


def test_feed_remove_community_reuses_the_join_request_uuid(app, db_session):
    """The peer knows the Follow by the join request's uuid, so the Undo must name it. The uuid is read before the
    call, which deletes that row.
    """
    s = _seed()
    s.community.ap_id = 'wiring@remote.example'
    s.community.ap_profile_id = 'https://remote.example/c/wiring'
    s.community.ap_public_url = 'https://remote.example/c/wiring'
    s.community.ap_inbox_url = 'https://remote.example/inbox'
    s.instance.gone_forever = False
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=True, with_keys=True)
    member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = True
    db.session.commit()
    jr = make_community_join_request(member, s.community)
    expected_uuid = str(jr.uuid)

    with patch('app.shared.feed.community_membership', return_value=0):
        with patch('app.utils.gibberish', return_value='NOTTHEUUID'):
            with patch('app.shared.feed.send_post_request') as send:
                _feed_remove_community(s.community.id, s.feed.id)

    undo = send.call_args.args[1]
    assert undo['object']['id'].endswith(expected_uuid)
    assert 'NOTTHEUUID' not in undo['object']['id']


def test_feed_remove_community_generates_a_follow_id_with_no_stored_join_request(app, db_session):
    s = _seed()
    s.community.ap_id = 'wiring@remote.example'
    s.community.ap_profile_id = 'https://remote.example/c/wiring'
    s.community.ap_public_url = 'https://remote.example/c/wiring'
    s.community.ap_inbox_url = 'https://remote.example/inbox'
    s.instance.gone_forever = False
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=True, with_keys=True)
    member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = True
    db.session.commit()
    assert db.session.query(CommunityJoinRequest).filter_by(
        user_id=member.id, community_id=s.community.id).first() is None

    with patch('app.shared.feed.community_membership', return_value=0):
        with patch('app.utils.gibberish', return_value='GENERATEDID'):   # where activity_id reads it
            with patch('app.shared.feed.send_post_request') as send:
                _feed_remove_community(s.community.id, s.feed.id)

    undo = send.call_args.args[1]
    assert undo['object']['id'].endswith('GENERATEDID')


def test_feed_remove_community_skips_delivery_to_a_dead_instance(app, db_session):
    """Only the delivery is skipped: the membership still goes. `ap_profile_id` is set because is_local() reads it."""
    s = _seed()
    s.community.ap_id = 'wiring@remote.example'
    s.community.ap_profile_id = 'https://remote.example/c/wiring'
    s.community.ap_public_url = 'https://remote.example/c/wiring'
    s.instance.gone_forever = True
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=True)
    member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = True
    db.session.commit()

    with patch('app.shared.feed.community_membership', return_value=0):
        with patch('app.shared.feed.send_post_request') as send:
            _feed_remove_community(s.community.id, s.feed.id)

    assert send.call_count == 0
    assert db.session.query(CommunityMember).filter_by(
        user_id=member.id, community_id=s.community.id).first() is None


def test_feed_remove_community_removes_membership_without_federating_for_a_local_community(app, db_session):
    s = _seed()
    s.community.ap_id = None
    s.community.subscriptions_count = 1
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    member = make_user(s.instance, 'member', local=True)
    member.feed_auto_leave = True  # opted in; the default is off
    db.session.commit()
    cm = make_community_member(member, s.community)
    cm.joined_via_feed = True
    db.session.commit()

    with patch('app.shared.feed.community_membership', return_value=0):
        with patch('app.shared.feed.send_post_request') as send:
            _feed_remove_community(s.community.id, s.feed.id)

    assert send.call_count == 0
    assert s.community.subscriptions_count == 0
    assert db.session.query(CommunityMember).filter_by(
        user_id=member.id, community_id=s.community.id).first() is None


@pytest.mark.parametrize('public, expected_calls', [(True, 1), (False, 0)])
def test_feed_remove_community_announces_only_for_a_public_feed(app, db_session, public, expected_calls):
    """DEBUG is forced on so that the call is inline."""
    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    s.feed.public = public
    db.session.commit()

    with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce:
        with patch.dict(app.config, {'DEBUG': True}):
            _feed_remove_community(s.community.id, s.feed.id)

    assert announce.call_count == expected_calls
    if expected_calls:
        assert announce.call_args.args == ('Remove', s.feed.id, s.community.id)


def test_feed_remove_community_dispatches_the_announce_asynchronously_when_not_debugging(app, db_session):
    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    s.feed.public = True
    db.session.commit()

    with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce:
        with patch.dict(app.config, {'DEBUG': False}):
            _feed_remove_community(s.community.id, s.feed.id)

    assert announce.delay.call_count == 1
    assert announce.call_count == 0


def test_announce_add_remove_does_not_deliver_to_an_opted_out_local_member(app, db_session):
    """A local member is handled by the subscription step alone, whatever they chose there. The instance is given an
    inbox because without one nothing would be sent anyway.
    """
    s = _seed()
    optout = make_user(s.instance, 'optoutlocal', local=True)
    optout.feed_auto_follow = False
    s.instance.inbox = 'https://optout.piefed.local/inbox'
    db.session.commit()
    make_feed_member(optout, s.feed)
    assert optout.is_local() is True
    assert optout.id != s.feed.user_id

    with patch('app.community.subscribe.do_subscribe') as subscribe:
        with patch('app.shared.feed.send_post_request') as send:
            with patch('app.shared.feed.instance_banned', return_value=False):
                announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert subscribe.call_count == 0
    assert send.call_count == 0



def test_announce_add_remove_names_the_feed_at_both_levels_and_carries_two_ids(app, db_session):
    """The Announce and the action inside it both name the feed as their actor, and each has an id of its own."""
    s = _seed()
    s.feed.ap_following_url = 'https://test.piefed.local/f/wiringfeed/following'
    s.feed.private_key = 'feedprivatekeymaterial'
    remote = make_user(s.instance, 'remotemember', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)

    assert s.feed.ap_public_url and s.community.ap_public_url
    assert s.feed.ap_public_url != s.community.ap_public_url

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    activity = send.call_args.args[1]
    assert activity['actor'] == s.feed.ap_public_url
    assert activity['object']['actor'] == s.feed.ap_public_url
    assert '/activities/announce/' in activity['id']
    assert '/activities/feedadd/' in activity['object']['id']
    assert activity['id'] != activity['object']['id']


@pytest.mark.parametrize('community_has_ap_id', [True, False])
def test_announce_add_remove_subscribes_a_local_member_through_the_right_actor(
        app, db_session, community_has_ap_id):
    s = _seed()
    s.community.ap_id = 'wiring@far.piefed.local' if community_has_ap_id else None
    local_member = make_user(s.instance, 'localmember', local=True)
    local_member.feed_auto_follow = True
    db.session.commit()
    make_feed_member(local_member, s.feed)
    assert s.community.name != 'wiring@far.piefed.local'

    with patch('app.community.subscribe.do_subscribe') as subscribe:
        with patch('app.shared.feed.send_post_request'):
            announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert subscribe.call_count == 1
    expected = 'wiring@far.piefed.local' if community_has_ap_id else f'{s.community.name}@test.piefed.local'
    assert subscribe.call_args.args[0] == expected


def test_announce_add_remove_delivers_only_to_this_feeds_members(app, db_session):
    """A remote member of another feed is there to catch a lookup of every feed's members."""
    s = _seed()
    s.feed.private_key = 'feedprivatekeymaterial'
    ours = make_user(s.instance, 'ourmember', local=False)
    theirs = make_user(s.instance, 'theirmember', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(ours, s.feed)
    make_feed_member(theirs, s.bystander_feed)

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_add_remove_to_subscribers('Add', s.feed.id, s.community.id)

    assert send.call_count == 1


def test_announce_delete_delivers_only_to_this_feeds_members(app, db_session):
    s = _seed()
    s.owner.private_key = 'ownerprivatekeymaterial'
    ours = make_user(s.instance, 'ourmember', local=False)
    theirs = make_user(s.instance, 'theirmember', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(ours, s.feed)
    make_feed_member(theirs, s.bystander_feed)

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.instance_banned', return_value=False):
            announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url,
                                                remote_subscriber_inboxes(s.feed))

    assert send.call_count == 1


def test_feed_add_community_subscribe_probe_is_scoped_to_this_user_and_community(app, db_session):
    """Another member of the same community, and this user's membership of another community: neither means that this
    user is already in this one.
    """
    s = _seed()
    other_user = make_user(s.instance, 'someoneelse')
    make_community_member(other_user, s.community)
    make_community_member(s.actor, s.bystander_community)
    s.actor.feed_auto_follow = True
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.community.subscribe.do_subscribe') as subscribe:
            _feed_add_community(s.community.id, 0, s.feed.id, s.actor.id)

    assert subscribe.call_count == 1
    assert subscribe.call_args.args[1] == s.actor.id


def test_feed_add_community_announces_with_both_ids_on_each_arm(app, db_session):
    s = _seed()
    make_feed_item(s.bystander_feed, s.community)
    s.bystander_feed.public = True
    s.bystander_feed.num_communities = 1
    s.feed.public = True
    db.session.commit()
    assert len({s.feed.id, s.bystander_feed.id, s.community.id}) == 3

    with app.test_request_context('/'):
        with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce, \
                patch('app.shared.feed.current_app', new_callable=MagicMock) as current_app_stub:
            current_app_stub.debug = True
            _feed_add_community(s.community.id, s.bystander_feed.id, s.feed.id, s.actor.id)

    assert [call.args for call in announce.call_args_list] == [
        ('Remove', s.bystander_feed.id, s.community.id),
        ('Add', s.feed.id, s.community.id),
    ]

    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.shared.feed.announce_feed_add_remove_to_subscribers') as announce, \
                patch('app.shared.feed.current_app', new_callable=MagicMock) as current_app_stub:
            current_app_stub.debug = False
            _feed_remove_community(s.community.id, s.feed.id)

    assert announce.delay.call_args.args == ('Remove', s.feed.id, s.community.id)


def test_feed_remove_community_only_sweeps_members_of_that_community(app, db_session):
    """A member of another community meets every other condition for removal."""
    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    # Only a local user's membership is removed.
    sweeper = make_user(s.instance, 'localsweeper', local=True)
    sweeper.feed_auto_leave = True
    swept = make_community_member(sweeper, s.community)
    swept.joined_via_feed = True
    bystander_user = make_user(s.instance, 'elsewheremember', local=True)
    bystander_user.feed_auto_leave = True
    spared = make_community_member(bystander_user, s.bystander_community)
    spared.joined_via_feed = True
    s.community.subscriptions_count = 5
    db.session.commit()

    _feed_remove_community(s.community.id, s.feed.id)

    assert CommunityMember.query.filter_by(user_id=sweeper.id,
                                           community_id=s.community.id).count() == 0
    assert CommunityMember.query.filter_by(user_id=bystander_user.id,
                                           community_id=s.bystander_community.id).count() == 1
    # The counter is what catches a sweep over every community's members: the delete itself names the community, so
    # the bystander's row would survive, but this count would drop twice.
    assert db.session.get(Community, s.community.id).subscriptions_count == 4


def test_feed_remove_community_unsubscribes_only_the_member_it_is_processing(app, db_session):
    """A remote member of the same community keeps both rows. The swept user's join request must go too, or they would
    be left "pending".
    """
    s = _seed()
    make_feed_item(s.feed, s.community)
    s.feed.num_communities = 1
    sweeper = make_user(s.instance, 'localsweeper', local=True)
    sweeper.feed_auto_leave = True
    swept = make_community_member(sweeper, s.community)
    swept.joined_via_feed = True
    make_community_join_request(sweeper, s.community)
    remote_member = make_user(s.instance, 'remoteholdout', local=False)
    spared = make_community_member(remote_member, s.community)
    spared.joined_via_feed = True
    make_community_join_request(remote_member, s.community)
    db.session.commit()

    _feed_remove_community(s.community.id, s.feed.id)

    assert CommunityMember.query.filter_by(user_id=sweeper.id,
                                           community_id=s.community.id).count() == 0
    assert CommunityJoinRequest.query.filter_by(user_id=sweeper.id,
                                                community_id=s.community.id).count() == 0
    assert CommunityMember.query.filter_by(user_id=remote_member.id,
                                           community_id=s.community.id).count() == 1
    assert CommunityJoinRequest.query.filter_by(user_id=remote_member.id,
                                                community_id=s.community.id).count() == 1


def test_feed_remove_community_undo_carries_an_id_of_its_own(app, db_session):
    s = _seed()
    remote_instance = make_instance('undo.piefed.local')
    remote_community = make_community(name='undocommunity', host='undo.piefed.local')
    remote_community.ap_id = 'undocommunity@undo.piefed.local'
    remote_community.ap_inbox_url = 'https://undo.piefed.local/c/undocommunity/inbox'
    remote_community.instance_id = remote_instance.id
    make_feed_item(s.feed, remote_community)
    s.feed.num_communities = 1
    sweeper = make_user(s.instance, 'localsweeper', local=True)
    sweeper.feed_auto_leave = True
    sweeper.private_key = 'actorprivatekeymaterial'
    member = make_community_member(sweeper, remote_community)
    member.joined_via_feed = True
    db.session.commit()

    with patch('app.shared.feed.send_post_request') as send:
        _feed_remove_community(remote_community.id, s.feed.id)

    assert send.call_count == 1
    undo = send.call_args.args[1]
    assert undo['type'] == 'Undo'
    assert '/activities/undo/' in undo['id']
    assert '/activities/follow/' in undo['object']['id']
    assert undo['id'] != undo['object']['id']


@pytest.mark.parametrize('raw, expected_lookup', [
    ('  spaced  ', '!spaced@test.piefed.local'),
    ('trailing@remote.example \nsecond@remote.example', '!trailing@remote.example'),
])
def test_form_communities_to_ids_strips_whitespace_at_both_sites(app, db_session, raw,
                                                                 expected_lookup):
    """The first row covers the whole input. The second needs its space on a line that is not the last, because
    trimming the whole input would hide it at the end.
    """
    s = _seed()
    with patch('app.shared.feed.search_for_community', return_value=s.community) as search:
        with app.test_request_context('/'):
            form_communities_to_ids(raw)

    assert search.call_args_list[0].args[0] == expected_lookup
