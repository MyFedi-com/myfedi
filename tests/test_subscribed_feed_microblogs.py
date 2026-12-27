"""A microblog reaches the subscribed feed through a follow of its author or a booster, not through a subscription to
the community that carries it.

The tests call `app.utils.get_deduped_post_ids`, which the home, topic and feed pages and their RSS share, rather than a
copy of its SQL. `Post.private` marks a microblog; it does not mean followers-only.
"""

import uuid

import pytest
from flask_login import login_user

from app import db
from app.activitypub.objects import record_boost
from app.utils import get_deduped_post_ids
from tests.factories import feed_ids as _feed_ids
from tests.factories import (make_community, make_community_member, make_feed_viewer, make_follow,
                             make_instance, make_instance_block, make_post, make_user, make_user_block)


def subscribed_feed_ids(app, viewer, community):
    """The post ids the subscribed feed shows `viewer` for `community`, called as the home page calls it for that tab.
    """
    return _feed_ids(app, viewer, [community.id], include_following=True)


@pytest.fixture
def subscribed(db_session, redis_double):
    """A local user subscribed to a community that carries an ordinary post and a microblog, both by one remote author.
    Returned as (viewer, community, author, microblog, ordinary).
    """
    remote = make_instance('m.example')
    author = make_user(remote, 'mastodonauthor')
    viewer = make_feed_viewer(None, 'subscriber', local=True)
    community = make_community('aggregator')
    make_community_member(viewer, community)
    microblog = make_post(community, author, 'https://m.example/notes/1', microblog=True)
    ordinary = make_post(community, author, 'https://m.example/notes/2', title='an ordinary post')
    return viewer, community, author, microblog, ordinary


def test_ordinary_post_in_a_subscribed_community_is_in_the_feed(app, subscribed):
    """The control: without it, "not in the feed" could mean that the query returned nothing."""
    viewer, community, _, _, ordinary = subscribed

    assert ordinary.id in subscribed_feed_ids(app, viewer, community)


def test_microblog_is_not_in_the_feed_of_a_subscriber_who_follows_nobody(app, subscribed):
    viewer, community, _, microblog, _ = subscribed

    assert microblog.id not in subscribed_feed_ids(app, viewer, community)


def test_microblog_is_in_the_feed_when_the_viewer_follows_its_author(app, subscribed):
    viewer, community, author, microblog, _ = subscribed
    make_follow(viewer, author)

    assert microblog.id in subscribed_feed_ids(app, viewer, community)


def test_microblog_is_in_the_feed_when_the_viewer_follows_its_booster(app, subscribed):
    """The boost condition must not gain the microblog gate, or every boosted Mastodon post would leave the feed
    (tests/test_feed_boost_visibility.py).
    """
    viewer, community, _, microblog, _ = subscribed
    booster = make_user(make_instance('booster.example'), 'booster')
    make_follow(viewer, booster)
    record_boost(microblog, booster)

    assert microblog.id in subscribed_feed_ids(app, viewer, community)


@pytest.mark.parametrize('block', ['person', 'instance'])
def test_a_blocked_booster_followed_does_not_surface_a_boost(app, subscribed, block):
    """Following someone does not lift a block, and a block of their instance is a block of them."""
    viewer, community, _, microblog, _ = subscribed
    far = make_instance('booster.example')
    booster = make_user(far, 'booster')
    make_follow(viewer, booster)
    record_boost(microblog, booster)
    assert microblog.id in subscribed_feed_ids(app, viewer, community)   # the control
    if block == 'person':
        make_user_block(viewer, booster)
    else:
        make_instance_block(viewer, far)

    assert microblog.id not in subscribed_feed_ids(app, viewer, community)


def test_a_boost_still_surfaces_through_a_second_followed_booster_not_blocked(app, subscribed):
    """A block leaves out the blocked person's boost, not the post."""
    viewer, community, _, microblog, _ = subscribed
    blocked = make_user(make_instance('blocked.example'), 'blockedbooster')
    kept = make_user(make_instance('kept.example'), 'keptbooster')
    for booster in (blocked, kept):
        make_follow(viewer, booster)
        record_boost(microblog, booster)
    make_user_block(viewer, blocked)

    assert microblog.id in subscribed_feed_ids(app, viewer, community)


@pytest.mark.parametrize('block', ['person', 'instance'])
def test_a_blocked_author_followed_is_not_in_the_feed(app, subscribed, block):
    viewer, community, author, microblog, ordinary = subscribed
    make_follow(viewer, author)
    assert microblog.id in subscribed_feed_ids(app, viewer, community)   # the control
    if block == 'person':
        make_user_block(viewer, author)
    else:
        make_instance_block(viewer, author.instance)

    ids = subscribed_feed_ids(app, viewer, community)
    assert microblog.id not in ids and ordinary.id not in ids


def test_a_follow_does_not_open_microblogs_by_other_authors(app, subscribed):
    """Guards against dropping the microblog gate for anyone who follows at least one person."""
    viewer, community, _, microblog, _ = subscribed
    someone_else = make_user(make_instance('elsewhere.example'), 'someoneelse')
    make_follow(viewer, someone_else)
    other_microblog = make_post(community, someone_else, 'https://elsewhere.example/notes/9',
                                microblog=True)

    ids = subscribed_feed_ids(app, viewer, community)

    assert other_microblog.id in ids
    assert microblog.id not in ids


def test_microblog_stays_out_of_a_feed_that_does_not_include_following(app, subscribed):
    """Topic feeds and user feeds leave `include_following` at False."""
    viewer, community, author, microblog, ordinary = subscribed
    make_follow(viewer, author)

    with app.test_request_context('/'):
        login_user(viewer)
        ids = get_deduped_post_ids(uuid.uuid4().hex, [community.id], 'new')

    assert ordinary.id in ids
    assert microblog.id not in ids


def test_subscribed_feed_runs_for_a_viewer_with_no_follows_at_all(app, subscribed):
    """`:local_user_id` is bound only when the follow conditions are added, so using it outside them would raise here.
    """
    viewer, community, _, _, ordinary = subscribed
    assert viewer.num_following == 0

    assert subscribed_feed_ids(app, viewer, community) == [ordinary.id]


class TestTheMicroblogGateBindsToTheWholeCommunityDisjunct:
    """The parentheses around the caller's `community_sql` in get_deduped_post_ids.

    That string can hold a top-level `OR`, and `AND` binds tighter. Without the parentheses the microblog gate would
    apply to the last branch only, and a microblog matching the first branch would get in. The callers happen to
    parenthesise their own `OR`; the string here deliberately does not.
    """

    @pytest.fixture
    def two_communities(self, db_session, redis_double):
        """A public and a private community, each with a microblog and an ordinary post, and the `community_sql` naming
        both.

        The viewer is a member of the private community, so the function's own private-community filter admits both and
        cannot be what decides an assertion here.
        """
        author = make_user(make_instance('m.example'), 'precedenceauthor')
        viewer = make_feed_viewer(None, 'precedenceviewer', local=True)

        public_community = make_community('public-side')
        private_community = make_community('private-side')
        private_community.private = True
        db.session.commit()
        make_community_member(viewer, private_community)

        posts = {
            'public_microblog': make_post(public_community, author,
                                          'https://m.example/notes/10', microblog=True),
            'public_ordinary': make_post(public_community, author,
                                         'https://m.example/notes/11', title='public ordinary'),
            'private_microblog': make_post(private_community, author,
                                           'https://m.example/notes/12', microblog=True),
            'private_ordinary': make_post(private_community, author,
                                          'https://m.example/notes/13', title='private ordinary'),
        }
        community_sql = f'c.private is false OR c.id IN ({private_community.id})'
        return viewer, community_sql, posts

    def feed_ids(self, app, viewer, community_sql):
        """The feed as a caller that supplies `community_sql` asks for it: community_ids is the placeholder [0]."""
        return _feed_ids(app, viewer, [0], community_sql=community_sql)

    def test_the_gate_applies_to_the_or_s_first_branch(self, app, two_communities):
        """The branch that would leak without the parentheses."""
        viewer, community_sql, posts = two_communities

        ids = self.feed_ids(app, viewer, community_sql)

        assert posts['public_microblog'].id not in ids

    def test_the_gate_applies_to_the_or_s_second_branch(self, app, two_communities):
        viewer, community_sql, posts = two_communities

        ids = self.feed_ids(app, viewer, community_sql)

        assert posts['private_microblog'].id not in ids

    def test_both_branches_still_return_their_ordinary_posts(self, app, two_communities):
        """The control: without it, "not in ids" could mean that the `OR` matched nothing."""
        viewer, community_sql, posts = two_communities

        ids = self.feed_ids(app, viewer, community_sql)

        assert posts['public_ordinary'].id in ids
        assert posts['private_ordinary'].id in ids
