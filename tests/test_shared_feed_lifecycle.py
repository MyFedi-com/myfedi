"""Joining, leaving, making and deleting a feed: `join_feed`, `leave_feed`, `make_feed` and `delete_feed` in
app/shared/feed.py, plus the task that announces a deletion.

The factory called make_feed is imported as `make_feed_factory`, to keep it apart from the production function of
that name.
"""
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.constants import SRC_API, SRC_WEB, SUBSCRIPTION_PENDING
from app.models import (Community, CommunityMember, Feed, FeedItem, FeedJoinRequest,
                        FeedMember, Role, User, role_grant)
from app.shared.feed import delete_feed, join_feed, leave_feed, make_feed
from app.utils import feed_membership, joined_communities, menu_subscribed_feeds
from tests.factories import (make_community, make_community_member, make_feed_item,
                             make_feed_join_request, make_feed_member, make_instance,
                             make_local_feed, make_user, web_ctx)
from tests.factories import make_feed as make_feed_factory


def _burn_a_seed():
    """Use up user id 1, which `User.is_admin()` treats as an admin whatever its roles."""
    instance = make_instance('burn.piefed.local')
    burn = make_user(instance, 'burnseat')
    assert burn.id == 1
    return instance


def _seed():
    """A feed with an owner, a local member, and a community that is in no feed yet. These functions pass user, feed
    and community ids side by side, so extra rows keep the four ids apart and a swapped id cannot pass.
    """
    instance = _burn_a_seed()
    owner = make_user(instance, 'feedowner')
    owner.ap_id = owner.ap_domain = None   # a feed's owner is ours: its Delete of the feed is named on its domain
    member = make_user(instance, 'feedmember', local=True)   # who joins is ours: the Follow is named on its domain
    make_community(name='bystandercommunity1')
    make_community(name='bystandercommunity2')
    make_community(name='bystandercommunity3')
    community = make_community(name='infeedcommunity')
    make_feed_factory(instance, name='bystanderfeed')
    make_feed_factory(instance, name='idparitybreaker1')
    make_feed_factory(instance, name='idparitybreaker2')
    make_feed_factory(instance, name='idparitybreaker3')
    feed = make_feed_factory(instance, name='lifecyclefeed')
    feed.user_id = owner.id
    db.session.commit()

    assert len({community.id, feed.id, owner.id, member.id}) == 4
    return SimpleNamespace(instance=instance, owner=owner, member=member,
                           community=community, feed=feed)



def test_leave_feed_only_leaves_communities_the_user_joined_via_the_feed(app, db_session):
    """Leaving a feed leaves only the communities the user joined through it. One community was never joined, one was
    joined through the feed, and one was joined by the user's own choice; only the second is left.
    """
    s = _seed()
    never_joined = s.community
    joined_via_feed = make_community(name='joinedviafeed')
    joined_alone = make_community(name='joinedalone')
    make_feed_member(s.member, s.feed)
    for community in (never_joined, joined_via_feed, joined_alone):
        make_feed_item(s.feed, community)
    via = make_community_member(s.member, joined_via_feed)
    via.joined_via_feed = True
    make_community_member(s.member, joined_alone)  # joined_via_feed defaults False
    # Someone else joined, through the feed, the community our user never did: a lookup without the user id would
    # find this row.
    bystander = make_user(s.instance, 'someoneelseinthefeed')
    bystander_membership = make_community_member(bystander, never_joined)
    bystander_membership.joined_via_feed = True
    s.member.feed_auto_leave = True
    db.session.commit()

    assert CommunityMember.query.filter_by(user_id=s.member.id,
                                           community_id=never_joined.id).first() is None
    assert len({never_joined.id, joined_via_feed.id, joined_alone.id, s.member.id}) == 4

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'), \
                patch('app.shared.community.leave_community') as leave:
            leave_feed(s.feed, SRC_WEB)

    assert leave.call_count == 1
    assert leave.call_args.kwargs['community_id'] == joined_via_feed.id
    # leave_community uses the flag to decide whether to flash, so it must be passed on.
    assert leave.call_args.kwargs['bulk_leave'] is False
    assert leave.call_args.kwargs['src'] == SRC_WEB


def test_leave_feed_deletes_the_join_request_row(app, db_session):
    """A leftover join request reads as "pending", and join_feed would then refuse to let the user back in. The other
    user's request must stay.
    """
    s = _seed()
    bystander = make_user(s.instance, 'otherpending')
    make_feed_member(s.member, s.feed)
    make_feed_join_request(s.member, s.feed)
    make_feed_join_request(bystander, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'):
            leave_feed(s.feed, SRC_WEB)

    assert FeedJoinRequest.query.filter_by(user_id=s.member.id,
                                           feed_id=s.feed.id).count() == 0
    assert FeedJoinRequest.query.filter_by(user_id=bystander.id,
                                           feed_id=s.feed.id).count() == 1
    assert db.session.get(Feed, s.feed.id).subscribed(s.member.id) != SUBSCRIPTION_PENDING



def _api_feed_payload(**overrides):
    """The dict make_feed's API branch reads. Every key is read by index, so a missing one is a KeyError."""
    payload = {'url': 'apifeed', 'title': 'API feed', 'public': True, 'description': '',
               'icon_url': None, 'banner_url': None, 'nsfw': False, 'nsfl': False,
               'communities': '', 'is_instance_feed': False, 'show_child_posts': False,
               'parent_feed_id': None}
    payload.update(overrides)
    return payload


def _web_feed_form(**overrides):
    """What make_feed's web branch reads off the form: only `.data` of each field. Uploads are separate arguments."""
    fields = {'url': 'webfeed', 'title': 'Web feed', 'public': True, 'description': '',
              'nsfw': False, 'nsfl': False, 'communities': '', 'is_instance_feed': False,
              'show_child_posts': False, 'parent_feed_id': None}
    fields.update(overrides)
    return SimpleNamespace(**{k: SimpleNamespace(data=v) for k, v in fields.items()})


def _make_admin(user: User) -> Role:
    """Make `user` a site admin through the built-in Admin role."""
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def test_make_feed_api_arm_refuses_an_instance_feed_from_a_non_admin(app, db_session):
    """The API caller is told no, and nothing is stored: a check after the commit would raise as well."""
    s = _seed()
    assert not s.member.is_admin()

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('priv', 'pub')):
            with pytest.raises(Exception, match='is_instance_feed requires an admin account'):
                make_feed(_api_feed_payload(is_instance_feed=True), SRC_API, auth='Bearer x')

    assert Feed.query.filter_by(name='apifeed').first() is None


def test_make_feed_api_arm_still_honours_is_instance_feed_for_an_admin(app, db_session):
    s = _seed()
    _make_admin(s.member)
    assert s.member.is_admin()

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('priv', 'pub')):
            make_feed(_api_feed_payload(is_instance_feed=True), SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='apifeed').one()
    assert made.is_instance_feed is True
    assert made.user_id == s.member.id


def test_make_feed_web_arm_coerces_an_instance_feed_from_a_non_admin(app, db_session):
    """The form does not offer the field to a non-admin, so a request carrying it is ignored: the feed is made without
    the flag.
    """
    s = _seed()
    assert not s.member.is_admin()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('priv', 'pub')):
            make_feed(_web_feed_form(is_instance_feed=True), SRC_WEB)

    made = Feed.query.filter_by(name='webfeed').one()
    assert made.is_instance_feed is False
    assert made.user_id == s.member.id


def test_make_feed_web_arm_still_honours_is_instance_feed_for_an_admin(app, db_session):
    s = _seed()
    _make_admin(s.member)
    assert s.member.is_admin()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('priv', 'pub')):
            make_feed(_web_feed_form(is_instance_feed=True), SRC_WEB)

    assert Feed.query.filter_by(name='webfeed').one().is_instance_feed is True



def test_leave_all_completes_for_an_account_that_joined_nothing(app, db_session):
    """`user_view` must get the caller's id even though both of the function's loops are empty."""
    from app.api.alpha.utils import community as community_api
    s = _seed()

    with app.test_request_context('/'):
        with patch.object(community_api, 'authorise_api_user', return_value=s.member), \
                patch.object(community_api, 'user_view') as view:
            community_api.post_community_leave_all('Bearer x')

    assert view.call_args.kwargs['user_id'] == s.member.id


def test_leave_all_keeps_the_real_user_id_for_an_account_that_has_a_feed(app, db_session):
    """The id must also survive the feed loop, which takes the value leave_feed returns."""
    from app.api.alpha.utils import community as community_api
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()

    with app.test_request_context('/'):
        with patch.object(community_api, 'authorise_api_user', return_value=s.member), \
                patch.object(community_api, 'user_view') as view, \
                patch('app.shared.feed.authorise_api_user', return_value=s.member.id), \
                patch('app.shared.feed.task_selector'):
            community_api.post_community_leave_all('Bearer x')

    assert view.call_args.kwargs['user_id'] == s.member.id
    assert FeedMember.query.filter_by(user_id=s.member.id, feed_id=s.feed.id).count() == 0


def test_leave_feed_returns_the_user_id_on_the_api_path_like_leave_community(app, db_session):
    """"Leave all" assigns both results to the same name, so the two functions must return the same thing."""
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    community_member_of = make_community(name='leftbyapi')
    make_community_member(s.member, community_member_of)
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member.id), \
                patch('app.shared.feed.task_selector'):
            feed_return = leave_feed(s.feed, SRC_API, auth='Bearer x')

    from app.shared.community import leave_community as production_leave_community
    with app.test_request_context('/'):
        with patch('app.shared.community.authorise_api_user', return_value=s.member.id), \
                patch('app.shared.community.task_selector'):
            community_return = production_leave_community(community_member_of.id, SRC_API,
                                                          auth='Bearer x')

    assert feed_return == s.member.id
    assert community_return == s.member.id


def test_leave_feed_still_returns_nothing_on_the_web_path(app, db_session):
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'):
            assert leave_feed(s.feed, SRC_WEB) is None


def test_leave_feed_busts_the_membership_caches(app, db_session):
    """Asserted as calls, because the tests run with a null cache."""
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'), \
                patch('app.shared.feed.cache.delete_memoized') as bust:
            leave_feed(s.feed, SRC_WEB)

    busted = [call.args[0] for call in bust.call_args_list]
    assert busted == [feed_membership, menu_subscribed_feeds, joined_communities]



def test_delete_feed_aborts_404_for_a_user_who_does_not_own_the_feed(app, db_session):
    """The surviving row is asserted too: a check made after the deletes would still answer 404."""
    from werkzeug.exceptions import NotFound
    s = _seed()
    assert s.feed.user_id == s.owner.id != s.member.id

    with web_ctx(app, s.member):
        with pytest.raises(NotFound):
            delete_feed(s.feed.id, SRC_WEB)

    assert db.session.get(Feed, s.feed.id) is not None


def test_delete_feed_resolves_the_api_caller_through_authorise_api_user(app, db_session):
    """Nobody is logged in, so the id can only come from the token."""
    from werkzeug.exceptions import NotFound
    s = _seed()

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member.id):
            with pytest.raises(NotFound):
                delete_feed(s.feed.id, SRC_API, auth='Bearer x')
    assert db.session.get(Feed, s.feed.id) is not None

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.owner.id):
            delete_feed(s.feed.id, SRC_API, auth='Bearer x')
    assert db.session.get(Feed, s.feed.id) is None


@pytest.mark.parametrize('public, debug, expect_inline, expect_delayed', [
    (True, True, 1, 0),
    (True, False, 0, 1),
    (False, True, 0, 0),
    (False, False, 0, 0),
])
def test_delete_feed_announces_only_for_a_public_feed(app, db_session, public, debug,
                                                      expect_inline, expect_delayed):
    """A private feed is never announced. In debug mode the task runs inline, otherwise it is queued. It gets the
    feed's URL and the recipients, because the rows are gone by the time it runs.
    """
    s = _seed()
    s.feed.public = public
    db.session.commit()

    announce = MagicMock()
    with web_ctx(app, s.owner):
        with patch('app.shared.feed.announce_feed_delete_to_subscribers', announce), \
                patch('app.shared.feed.current_app', new_callable=MagicMock) as current_app_stub:
            current_app_stub.debug = debug
            delete_feed(s.feed.id, SRC_WEB)

    assert announce.call_count == expect_inline
    assert announce.delay.call_count == expect_delayed
    if expect_inline:
        assert announce.call_args.args == (s.owner.id, s.feed.ap_public_url, [])
    if expect_delayed:
        assert announce.delay.call_args.args == (s.owner.id, s.feed.ap_public_url, [])


def test_delete_feed_removes_its_join_requests(app, db_session):
    s = _seed()
    make_feed_join_request(s.member, s.feed)
    db.session.commit()
    feed_id = s.feed.id

    with web_ctx(app, s.owner):
        delete_feed(feed_id, SRC_WEB)

    assert FeedJoinRequest.query.filter_by(feed_id=feed_id).count() == 0
    assert db.session.get(Feed, feed_id) is None


@pytest.mark.parametrize('num_communities', [1, 0])
def test_delete_feed_removes_the_feed_and_its_items(app, db_session, num_communities):
    """The feed's items go whatever its `num_communities` counter says: the ORM removes them with the feed, so a stale
    counter leaves nothing behind.
    """
    s = _seed()
    make_feed_item(s.feed, s.community)
    make_feed_member(s.member, s.feed)
    # A membership of another feed, which a delete without the feed id would take too.
    other_feed = make_local_feed(name='unrelatedfeed', public=True)
    make_feed_member(s.member, other_feed)
    s.feed.num_communities = num_communities
    db.session.commit()
    other_feed_id = other_feed.id

    with web_ctx(app, s.owner):
        delete_feed(s.feed.id, SRC_WEB)

    assert db.session.get(Feed, s.feed.id) is None
    assert FeedItem.query.filter_by(feed_id=s.feed.id).count() == 0
    assert FeedMember.query.filter_by(feed_id=s.feed.id).count() == 0
    assert FeedMember.query.filter_by(feed_id=other_feed_id).count() == 1



def test_leave_feed_accepts_a_feed_id_as_well_as_a_feed(app, db_session):
    """Both forms have the same effect. The counter starts at 7 so that subtracting one differs from setting it to 0.
    """
    s = _seed()
    make_feed_member(s.member, s.feed)
    # Another subscriber of this feed, and this user's subscription to another feed: neither row may be touched.
    other_user = make_user(s.instance, 'anothersubscriber')
    make_feed_member(other_user, s.feed)
    other_feed = make_local_feed(name='unrelatedfeed', public=True)
    make_feed_member(s.member, other_feed)
    s.feed.subscriptions_count = 7
    s.member.feed_auto_leave = False
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'):
            leave_feed(s.feed.id, SRC_WEB)

    assert FeedMember.query.filter_by(user_id=s.member.id, feed_id=s.feed.id).count() == 0
    assert FeedMember.query.filter_by(user_id=other_user.id, feed_id=s.feed.id).count() == 1
    assert FeedMember.query.filter_by(user_id=s.member.id, feed_id=other_feed.id).count() == 1
    assert db.session.get(Feed, s.feed.id).subscriptions_count == 6


def test_leave_feed_fails_on_an_argument_that_is_neither_a_feed_nor_an_int(app, db_session):
    """This is no designed refusal: neither branch sets `feed_id`, so the function fails on an unset name. No caller
    does this. What matters is that nobody loses a membership by it.
    """
    s = _seed()
    make_feed_member(s.member, s.feed)
    before = FeedMember.query.count()
    with web_ctx(app, s.member):
        with pytest.raises(UnboundLocalError):
            leave_feed('lifecyclefeed', SRC_WEB)

    assert before > 0
    assert FeedMember.query.count() == before


def test_leave_feed_refuses_the_owner_on_the_api_path(app, db_session):
    """The message is matched because any failure in the call is an Exception. The surviving row shows that the refusal
    came before the delete.
    """
    s = _seed()
    make_feed_member(s.owner, s.feed, is_owner=True)
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.owner.id):
            with pytest.raises(Exception, match='You cannot leave your own feed'):
                leave_feed(s.feed, SRC_API, auth='Bearer x')

    assert FeedMember.query.filter_by(user_id=s.owner.id, feed_id=s.feed.id).count() == 1


def test_leave_feed_refuses_the_owner_on_the_web_path_without_raising(app, db_session):
    """The warning is flashed and the membership stays."""
    s = _seed()
    make_feed_member(s.owner, s.feed, is_owner=True)
    s.feed.subscriptions_count = 7
    db.session.commit()

    with web_ctx(app, s.owner):
        assert leave_feed(s.feed, SRC_WEB) is None

    assert FeedMember.query.filter_by(user_id=s.owner.id, feed_id=s.feed.id).count() == 1
    assert db.session.get(Feed, s.feed.id).subscriptions_count == 7


def test_leave_feed_never_drives_the_feeds_counter_negative(app, db_session):
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    s.feed.subscriptions_count = 0
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'):
            leave_feed(s.feed, SRC_WEB)

    assert FeedMember.query.filter_by(user_id=s.member.id, feed_id=s.feed.id).count() == 0
    assert db.session.get(Feed, s.feed.id).subscriptions_count == 0


@pytest.mark.parametrize('src', [SRC_API, SRC_WEB])
def test_leave_feed_by_a_non_member_is_an_idempotent_success(app, db_session, src):
    s = _seed()
    s.feed.subscriptions_count = 7
    db.session.commit()
    calls = []

    with web_ctx(app, s.member):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member.id), \
                patch('app.shared.feed.task_selector', side_effect=lambda *a, **k: calls.append(a)):
            result = leave_feed(s.feed, src, auth='Bearer x')

    assert result == (s.member.id if src == SRC_API else None)
    assert calls == []
    assert db.session.get(Feed, s.feed.id).subscriptions_count == 7


@pytest.mark.parametrize('bulk_leave', [True, False])
def test_leave_feed_skips_the_community_sweep_during_a_bulk_leave(app, db_session, bulk_leave):
    """Leave-all handles the community memberships itself. The user did join this community through the feed, so an
    ordinary leave must leave it.
    """
    s = _seed()
    make_feed_member(s.member, s.feed)
    make_feed_item(s.feed, s.community)
    membership = make_community_member(s.member, s.community)
    membership.joined_via_feed = True
    s.member.feed_auto_leave = True
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'), \
                patch('app.shared.community.leave_community') as leave:
            leave_feed(s.feed, SRC_WEB, bulk_leave=bulk_leave)

    assert leave.call_count == (0 if bulk_leave else 1)


def test_leave_feed_does_not_sweep_communities_when_feed_auto_leave_is_off(app, db_session):
    s = _seed()
    make_feed_member(s.member, s.feed)
    make_feed_item(s.feed, s.community)
    membership = make_community_member(s.member, s.community)
    membership.joined_via_feed = True
    s.member.feed_auto_leave = False
    db.session.commit()

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector'), \
                patch('app.shared.community.leave_community') as leave:
            leave_feed(s.feed, SRC_WEB)

    assert leave.call_count == 0


def test_leave_feed_dispatches_the_leave_task_with_both_ids(app, db_session):
    """The name is asserted because it selects the federation task in app/shared/tasks/follows.py, which has the same
    name as this function.
    """
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()
    assert s.member.id != s.feed.id

    with web_ctx(app, s.member):
        with patch('app.shared.feed.task_selector') as task:
            leave_feed(s.feed, SRC_WEB)

    assert task.call_count == 1
    assert task.call_args.args == ('leave_feed',)
    assert task.call_args.kwargs == {'user_id': s.member.id, 'feed_id': s.feed.id}



def test_make_feed_api_arm_writes_every_derived_field(app, db_session):
    """The feed's name is normalised once and every URL uses it. The key pair is patched because generating one is
    slow.
    """
    s = _seed()
    # Not all the same, so a constant or a swap would show.
    payload = _api_feed_payload(url='MixedCase', title='Mixed',
                                description='first line\r\nsecond line',
                                show_child_posts=False, nsfw=True, nsfl=False)

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair',
                      return_value=('the-private-key', 'the-public-key')):
            make_feed(payload, SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='mixedcase').one()
    server = app.config['SERVER_NAME']
    assert made.machine_name == 'mixedcase'
    assert made.title == 'Mixed'
    assert made.user_id == s.member.id
    assert made.private_key == 'the-private-key'
    assert made.public_key == 'the-public-key'
    assert made.show_posts_in_children is False
    assert made.nsfw is True and made.nsfl is False
    # The API branch is given the raw description, so this is the only conversion it gets.
    from app.utils import piefed_markdown_to_lemmy_markdown
    assert made.description == piefed_markdown_to_lemmy_markdown('first line\r\nsecond line')
    assert made.description != 'first line\r\nsecond line'
    assert made.public is True
    assert made.subscriptions_count == 1
    assert made.instance_id == 1
    assert made.ap_domain == server
    assert made.ap_profile_id == f'https://{server}/f/mixedcase'
    assert made.ap_public_url == f'https://{server}/f/mixedcase'
    assert made.ap_followers_url == f'https://{server}/f/mixedcase/followers'
    assert made.ap_following_url == f'https://{server}/f/mixedcase/following'
    assert made.ap_outbox_url == f'https://{server}/f/mixedcase/outbox'


def test_make_feed_gives_the_creator_an_owner_membership(app, db_session):
    """The `is_owner` flag is what stops the creator from leaving their own feed."""
    s = _seed()
    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('a', 'b')):
            make_feed(_api_feed_payload(), SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='apifeed').one()
    membership = FeedMember.query.filter_by(feed_id=made.id, user_id=s.member.id).one()
    assert membership.is_owner is True


@pytest.mark.parametrize('parent_given', [True, False, 'zero'])
def test_make_feed_sets_parent_feed_id_only_when_one_is_given(app, db_session, parent_given):
    s = _seed()
    # 0 means "no parent" and must be stored as None.
    parent = s.feed if parent_given is True else None
    given = parent.id if parent else (0 if parent_given == 'zero' else None)
    payload = _api_feed_payload(parent_feed_id=given)

    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('a', 'b')):
            make_feed(payload, SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='apifeed').one()
    if parent_given is True:
        assert made.parent_feed_id == parent.id != made.id
    else:
        assert made.parent_feed_id is None


@pytest.mark.parametrize('field, url_key, sizes, id_attr', [
    ('icon', 'icon_url', (40, 250), 'icon_id'),
    ('banner', 'banner_url', (878, 1600), 'image_id'),
])
@pytest.mark.parametrize('url_value, is_image, expect_file', [
    (None, False, False),
    (None, True, False),
    ('https://example.test/not-an-image', False, False),
    ('https://example.test/picture.png', True, True),
])
def test_make_feed_stores_an_image_only_when_the_url_is_one(app, db_session, field, url_key,
                                                            sizes, id_attr, url_value,
                                                            is_image, expect_file):
    """`is_image_url` is patched, so each row says which answer it tests. The row with no URL but an answer of True
    checks that a missing URL alone is enough to store nothing. A decoy File takes id 1, and the size arguments are
    what tells the icon from the banner.
    """
    from app.models import File
    s = _seed()
    decoy = File(source_url='https://example.test/decoy.png')
    db.session.add(decoy)
    db.session.commit()

    payload = _api_feed_payload(**{url_key: url_value})
    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('a', 'b')), \
                patch('app.shared.feed.is_image_url', return_value=is_image), \
                patch('app.shared.feed.make_image_sizes') as sizer:
            make_feed(payload, SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='apifeed').one()
    stored_id = getattr(made, id_attr)
    if expect_file:
        stored = db.session.get(File, stored_id)
        assert stored.source_url == url_value
        assert stored.id != decoy.id
        assert sizer.call_args.args == (stored_id, sizes[0], sizes[1], 'feeds', False)
    else:
        assert stored_id is None
        assert sizer.call_count == 0


def test_make_feed_adds_every_community_the_form_resolved(app, db_session):
    """Only the dispatch is tested, so both helpers are patched. The 0 tells `_feed_add_community` that this is not a
    move from another feed.
    """
    s = _seed()
    with app.test_request_context('/'):
        with patch('app.shared.feed.authorise_api_user', return_value=s.member), \
                patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('a', 'b')), \
                patch('app.shared.feed.form_communities_to_ids', return_value={71, 82}) as resolver, \
                patch('app.shared.feed._feed_add_community') as adder:
            make_feed(_api_feed_payload(communities='!a@b\n!c@d'), SRC_API, auth='Bearer x')

    made = Feed.query.filter_by(name='apifeed').one()
    assert resolver.call_args.args == ('!a@b\n!c@d',)
    assert adder.call_count == 2
    assert {call.args for call in adder.call_args_list} == {
        (71, 0, made.id, s.member.id),
        (82, 0, made.id, s.member.id),
    }
    assert len({71, 82, made.id, s.member.id}) == 4


def test_make_feed_web_arm_converts_the_description_exactly_once(app, db_session):
    """The conversion runs twice on the web branch, once on the form's text and once when the feed is made. The second
    pass must change nothing.
    """
    from app.utils import piefed_markdown_to_lemmy_markdown
    s = _seed()
    raw = 'first line\r\nsecond line'
    once = piefed_markdown_to_lemmy_markdown(raw)
    assert once != raw
    assert piefed_markdown_to_lemmy_markdown(once) == once

    with web_ctx(app, s.member):
        with patch('app.shared.feed.RsaKeys.generate_keypair', return_value=('a', 'b')):
            make_feed(_web_feed_form(description=raw), SRC_WEB)

    made = Feed.query.filter_by(name='webfeed').one()
    assert made.description == once
    assert made.description_html is not None



def test_join_feed_aborts_404_when_no_feed_matches(app, db_session):
    from werkzeug.exceptions import NotFound
    s = _seed()
    assert Feed.query.filter_by(name='lifecyclefeed').one().ap_id is not None

    with web_ctx(app, s.member):
        with pytest.raises(NotFound):
            join_feed('lifecyclefeed', s.member.id)


def test_join_feed_subscribes_a_local_user_to_a_local_feed(app, db_session):
    """The counter starts at 7 so that adding one differs from setting it to 1. The cache clears are asserted as calls,
    because the tests run with a null cache.
    """
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    local.subscriptions_count = 7
    s.member.feed_auto_follow = False
    db.session.commit()
    feed_id, member_id = local.id, s.member.id

    with web_ctx(app, s.member):
        with patch('app.shared.feed.cache.delete_memoized') as bust:
            join_feed('localjoinfeed', member_id)

    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1
    assert db.session.get(Feed, feed_id).subscriptions_count == 8
    assert bust.call_count == 3


def test_join_feed_strips_the_actor_it_is_given(app, db_session):
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    s.member.feed_auto_follow = False
    db.session.commit()
    feed_id, member_id = local.id, s.member.id

    with web_ctx(app, s.member):
        join_feed('  localjoinfeed  ', member_id)

    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1


def test_join_feed_does_nothing_twice_for_an_existing_member(app, db_session):
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    local.subscriptions_count = 7
    make_feed_member(s.member, local)
    db.session.commit()
    feed_id, member_id = local.id, s.member.id

    with web_ctx(app, s.member):
        join_feed('localjoinfeed', member_id)

    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1
    assert db.session.get(Feed, feed_id).subscriptions_count == 7


@pytest.mark.parametrize('src, expect_flash', [(SRC_WEB, True), (SRC_API, False)])
def test_join_feed_flashes_only_on_the_web_path(app, db_session, src, expect_flash):
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    s.member.feed_auto_follow = False
    db.session.commit()
    member_id, local_id = s.member.id, local.id

    with web_ctx(app, s.member):
        with patch('app.shared.feed.flash') as flash_stub:
            join_feed('localjoinfeed', member_id, src)

    assert flash_stub.call_count == (1 if expect_flash else 0)
    assert FeedMember.query.filter_by(user_id=member_id, feed_id=local_id).count() == 1


@pytest.mark.parametrize('auto_follow, debug, expect_inline, expect_delayed', [
    (True, True, 2, 0),
    (True, False, 0, 2),
    (False, True, 0, 0),
    (False, False, 0, 0),
])
def test_join_feed_subscribes_to_the_feeds_communities_only_when_asked(
        app, db_session, auto_follow, debug, expect_inline, expect_delayed):
    """The feed has a remote and a local community, because the actor name is built differently for each.
    `do_subscribe` is patched on app.community.subscribe, where join_feed looks it up at call time.
    """
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    remote_community = make_community(name='remotecommunity', host='far.piefed.local')
    # make_community leaves ap_id None whatever host it is given.
    remote_community.ap_id = 'remotecommunity@far.piefed.local'
    local_community = make_community(name='localcommunity')
    assert local_community.ap_id is None
    make_feed_item(local, remote_community)
    make_feed_item(local, local_community)
    # A community in another feed, which must not be joined.
    elsewhere = make_community(name='someoneelsesfeedcommunity')
    make_feed_item(s.feed, elsewhere)
    s.member.feed_auto_follow = auto_follow
    db.session.commit()
    member_id = s.member.id
    expected_actors = {'remotecommunity@far.piefed.local', 'localcommunity@test.piefed.local'}   # its own domain

    subscribe = MagicMock()
    with web_ctx(app, s.member):
        with patch('app.community.subscribe.do_subscribe', subscribe), \
                patch('app.shared.feed.current_app', new_callable=MagicMock) as current_app_stub:
            current_app_stub.debug = debug
            join_feed('localjoinfeed', member_id, SRC_API)

    assert subscribe.call_count == expect_inline
    assert subscribe.delay.call_count == expect_delayed
    calls = subscribe.call_args_list if expect_inline else subscribe.delay.call_args_list
    if calls:
        assert {call.args[0] for call in calls} == expected_actors
        assert {call.args[1] for call in calls} == {member_id}
        assert all(call.kwargs == {'joined_via_feed': True} for call in calls)



def _remote_feed(name='remotefeed', domain='remote.piefed.local', online=True):
    """A remote feed that join_feed can find by its `name@domain` handle, on an instance that is or is not online."""
    instance = make_instance(domain)
    instance.dormant = not online
    feed = make_feed_factory(instance, name=name)
    feed.ap_id = f'{name}@{domain}'
    feed.ap_inbox_url = f'https://{domain}/f/{name}/inbox'
    feed.ap_following_url = f'https://{domain}/f/{name}/following'
    db.session.commit()
    return feed


def test_join_feed_sends_a_signed_follow_for_a_remote_feed(app, db_session):
    """The Follow's id carries the join request's uuid, which is how the peer's answer is matched to it. The key and
    key id are asserted because a Follow signed as someone else is refused.
    """
    s = _seed()
    feed = _remote_feed()
    s.member.private_key = 'the-members-private-key'
    s.member.feed_auto_follow = False
    db.session.commit()
    feed_id, member_id = feed.id, s.member.id

    with app.test_request_context('/'):
        # public_url() reads the app's config, so it needs the context.
        expected_key_id = s.member.public_url() + '#main-key'
        expected_actor = s.member.public_url()
        expected_object = feed.public_url()
        with patch('app.shared.feed.send_post_request') as send, \
                patch('app.shared.feed.get_request') as get:
            get.return_value = SimpleNamespace(json=lambda: {'items': []})
            join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    request_row = FeedJoinRequest.query.filter_by(user_id=member_id, feed_id=feed_id).one()
    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1
    assert send.call_count == 1
    url, activity, private_key, key_id = send.call_args.args
    assert url == 'https://remote.piefed.local/f/remotefeed/inbox'
    assert private_key == 'the-members-private-key'
    assert key_id == expected_key_id
    assert send.call_args.kwargs == {'timeout': 10}
    # The collection comes from the feed's following URL, not its inbox.
    assert get.call_args.args == ('https://remote.piefed.local/f/remotefeed/following',)
    assert activity['type'] == 'Follow'
    assert activity['actor'] == expected_actor
    assert activity['object'] == expected_object
    assert activity['to'] == [expected_object]
    assert activity['id'].endswith(f'/activities/follow/{request_row.uuid}')


def test_join_feed_still_subscribes_when_the_remote_instance_is_offline(app, db_session):
    """Nothing is sent, yet the membership and the join request are stored: the user is subscribed locally to a feed
    that was never told.
    """
    s = _seed()
    feed = _remote_feed(online=False)
    s.member.feed_auto_follow = False
    db.session.commit()
    feed_id, member_id = feed.id, s.member.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request') as send, \
                patch('app.shared.feed.get_request') as get:
            join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert send.call_count == 0
    assert get.call_count == 0
    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1
    assert FeedJoinRequest.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1


@pytest.mark.parametrize('auto_follow', [True, False])
def test_join_feed_imports_the_remote_following_collection(app, db_session, auto_follow):
    """The three entries resolve to a community, to something else, and to nothing; only the community becomes a feed
    item. Outside debug mode the subscription is queued, not run in the request.
    """
    s = _seed()
    feed = _remote_feed()
    s.member.feed_auto_follow = auto_follow
    db.session.commit()
    feed_id, member_id = feed.id, s.member.id
    resolved = make_community(name='fromcollection')
    resolved.ap_id = 'fromcollection@far.piefed.local'
    db.session.commit()
    resolved_id = resolved.id

    subscribe = MagicMock()
    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.get_request') as get, \
                patch('app.community.subscribe.do_subscribe', subscribe), \
                patch('app.shared.feed.find_actor_or_create') as resolver:
            get.return_value = SimpleNamespace(json=lambda: {'items': [
                'https://far.piefed.local/c/fromcollection',
                'https://far.piefed.local/u/notacommunity',
                'https://far.piefed.local/c/missing',
            ]})
            resolver.side_effect = [resolved, s.member, None]
            join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert [call.args[0] for call in resolver.call_args_list] == [
        'https://far.piefed.local/c/fromcollection',
        'https://far.piefed.local/u/notacommunity',
        'https://far.piefed.local/c/missing',
    ]
    assert all(call.kwargs == {'community_only': True} for call in resolver.call_args_list)
    items = FeedItem.query.filter_by(feed_id=feed_id).all()
    assert [item.community_id for item in items] == [resolved_id]
    assert subscribe.call_count == 0
    assert subscribe.delay.call_count == (1 if auto_follow else 0)
    if auto_follow:
        assert subscribe.delay.call_args.args == ('fromcollection@far.piefed.local', member_id)
        assert subscribe.delay.call_args.kwargs == {'joined_via_feed': True}


def test_join_feed_reads_an_ordered_collection_s_ordered_items(app, db_session):
    """An OrderedCollection lists its entries under `orderedItems` rather than `items`."""
    s = _seed()
    feed = _remote_feed()
    s.member.feed_auto_follow = False
    community = make_community('followed', host='remote.piefed.local')
    db.session.commit()
    feed_id, member_id, community_id = feed.id, s.member.id, community.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.find_actor_or_create', return_value=community), \
                patch('app.shared.feed.get_request') as get:
            get.return_value = SimpleNamespace(json=lambda: {'orderedItems': [community.ap_profile_id]})
            join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert FeedItem.query.filter_by(feed_id=feed_id, community_id=community_id).count() == 1
    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1


def test_join_feed_with_no_items_in_the_collection_leaves_no_membership(app, db_session):
    """The membership, the join request and the subscriber count are committed before the collection is read, so a
    failure there must undo them.
    """
    s = _seed()
    feed = _remote_feed()
    s.member.feed_auto_follow = False
    db.session.commit()
    feed_id, member_id = feed.id, s.member.id
    subscriptions_before = feed.subscriptions_count

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.get_request') as get:
            get.return_value = SimpleNamespace(json=lambda: {'type': 'OrderedCollection'})
            with pytest.raises(ValueError):
                join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 0
    assert FeedJoinRequest.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 0
    assert db.session.get(Feed, feed_id).subscriptions_count == subscriptions_before


def test_join_feed_rolls_back_and_re_raises_what_the_remote_call_raised(app, db_session):
    """The caller sees the original exception. An exception class of the test's own shows that it was not replaced."""
    class RemoteExploded(Exception):
        pass

    s = _seed()
    _remote_feed()
    s.member.feed_auto_follow = False
    db.session.commit()
    member_id = s.member.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request'), \
                patch('app.shared.feed.get_request', side_effect=RemoteExploded('boom')):
            with pytest.raises(RemoteExploded, match='boom'):
                join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert FeedMember.query.filter_by(user_id=member_id).count() == 0
    assert FeedJoinRequest.query.filter_by(user_id=member_id).count() == 0


def test_a_join_that_fails_after_the_follow_was_sent_undoes_the_follow(app, db_session):
    """Otherwise the peer would keep treating the user as a follower. The Undo must name the Follow that was sent."""
    s = _seed()
    _remote_feed()
    s.member.feed_auto_follow = False
    db.session.commit()
    member_id = s.member.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request') as follow_send, \
                patch('app.shared.tasks.follows.send_post_request') as undo_send, \
                patch('app.shared.feed.get_request') as get:
            get.return_value = SimpleNamespace(json=lambda: {'type': 'OrderedCollection'})
            with pytest.raises(ValueError):
                join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    follow = follow_send.call_args.args[1]
    assert undo_send.call_count == 1
    inbox, undo = undo_send.call_args.args[:2]
    assert inbox == 'https://remote.piefed.local/f/remotefeed/inbox'
    assert undo['type'] == 'Undo'
    assert undo['object']['id'] == follow['id']
    assert FeedMember.query.filter_by(user_id=member_id).count() == 0
    assert FeedJoinRequest.query.filter_by(user_id=member_id).count() == 0


def test_a_join_whose_follow_was_never_sent_sends_no_undo(app, db_session):
    class RemoteExploded(Exception):
        pass

    s = _seed()
    _remote_feed()
    s.member.feed_auto_follow = False
    db.session.commit()
    member_id = s.member.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.send_post_request', side_effect=RemoteExploded('down')), \
                patch('app.shared.tasks.follows.send_post_request') as undo_send:
            with pytest.raises(RemoteExploded):
                join_feed('remotefeed@remote.piefed.local', member_id, SRC_API)

    assert undo_send.call_count == 0
    assert FeedMember.query.filter_by(user_id=member_id).count() == 0


def test_join_feed_does_not_flash_to_an_api_caller_who_is_already_subscribed(app, db_session):
    s = _seed()
    local = make_local_feed(name='localjoinfeed', public=True)
    make_feed_member(s.member, local)
    db.session.commit()
    member_id, feed_id = s.member.id, local.id

    with app.test_request_context('/'):
        with patch('app.shared.feed.flash') as flash_stub:
            join_feed('localjoinfeed', member_id, SRC_API)

    assert flash_stub.call_count == 0
    assert FeedMember.query.filter_by(user_id=member_id, feed_id=feed_id).count() == 1


@pytest.mark.parametrize('src, bulk_leave, expect_flash', [
    (SRC_WEB, False, 1),
    (SRC_WEB, True, 0),
    (SRC_API, False, 0),
    (SRC_API, True, 0),
])
def test_leave_feed_flashes_only_on_an_ordinary_web_unsubscribe(app, db_session, src,
                                                                bulk_leave, expect_flash):
    """Leave-all would flash once per feed, so a bulk leave says nothing."""
    s = _seed()
    make_feed_member(s.member, s.feed)
    s.member.feed_auto_leave = False
    db.session.commit()
    member_id = s.member.id

    # Only the web rows have a logged-in user, so the API rows show that the token is what is read.
    context = web_ctx(app, s.member) if src == SRC_WEB else app.test_request_context('/')
    with context:
        with patch('app.shared.feed.authorise_api_user', return_value=member_id), \
                patch('app.shared.feed.task_selector'), \
                patch('app.shared.feed.flash') as flash_stub:
            leave_feed(s.feed, src, auth='Bearer x', bulk_leave=bulk_leave)

    assert flash_stub.call_count == expect_flash


def test_delete_feed_gathers_its_recipients_before_deleting_the_rows(app, db_session):
    """Outside debug mode the task runs after the rows are gone, so the inboxes it needs must be collected and passed
    to it.
    """
    s = _seed()
    s.feed.public = True
    remote = make_user(s.instance, 'remotesubscriber', local=False)
    s.instance.inbox = 'https://remote.example/inbox'
    db.session.commit()
    make_feed_member(remote, s.feed)
    feed_id, feed_url = s.feed.id, s.feed.ap_public_url

    announce = MagicMock()
    with web_ctx(app, s.owner):
        with patch('app.shared.feed.announce_feed_delete_to_subscribers', announce), \
                patch('app.shared.feed.instance_banned', return_value=False), \
                patch('app.shared.feed.current_app', new_callable=MagicMock) as stub:
            stub.debug = False
            delete_feed(feed_id, SRC_WEB)

    assert announce.delay.call_args.args == (s.owner.id, feed_url,
                                             ['https://remote.example/inbox'])
    assert db.session.get(Feed, feed_id) is None
    assert FeedMember.query.filter_by(feed_id=feed_id).count() == 0


def test_the_task_still_works_once_the_feed_is_gone(app, db_session):
    """This is the state a real worker finds."""
    from app.shared.feed import announce_feed_delete_to_subscribers

    s = _seed()
    s.owner.ap_public_url = 'https://test.piefed.local/u/feedowner'
    s.owner.private_key = 'ownerprivatekeymaterial'
    s.feed.public = True
    db.session.commit()
    owner_id, feed_url = s.owner.id, s.feed.ap_public_url
    db.session.query(FeedMember).filter_by(feed_id=s.feed.id).delete()
    db.session.delete(s.feed)
    db.session.commit()

    with patch('app.shared.feed.send_post_request') as send:
        announce_feed_delete_to_subscribers(owner_id, feed_url,
                                            ['https://remote.example/inbox'])

    activity = send.call_args.args[1]
    assert activity['type'] == 'Delete'
    assert activity['object']['id'] == feed_url
    assert send.call_args.args[0] == 'https://remote.example/inbox'


def test_the_task_does_nothing_without_recipients(app, db_session):
    """No recipients means no session either."""
    from app.shared.feed import announce_feed_delete_to_subscribers

    s = _seed()

    with patch('app.shared.feed.send_post_request') as send:
        with patch('app.shared.feed.get_task_session') as session:
            announce_feed_delete_to_subscribers(s.owner.id, s.feed.ap_public_url, [])

    assert send.call_count == 0
    assert session.call_count == 0


def test_the_task_does_nothing_if_the_actor_has_gone(app, db_session):
    """The task loads the user itself, so that the private key stays out of the broker; a user deleted in the meantime
    must not break it.
    """
    from app.shared.feed import announce_feed_delete_to_subscribers

    s = _seed()

    with patch('app.shared.feed.send_post_request') as send:
        announce_feed_delete_to_subscribers(999999, s.feed.ap_public_url,
                                            ['https://remote.example/inbox'])

    assert send.call_count == 0
