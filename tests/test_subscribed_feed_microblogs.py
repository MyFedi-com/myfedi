"""A microblog reaches the subscribed feed as any post does: through a subscription to the community that carries it, or
through a follow of its author or a booster.

The tests call `app.utils.get_deduped_post_ids`, which the home, topic and feed pages and their RSS share, rather than a
copy of its SQL.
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


@pytest.fixture
def unjoined_microblog(subscribed):
    """A microblog by the same author in a community the viewer has not joined, so only a follow can bring it in."""
    author = subscribed[2]
    return make_post(make_community('unjoined'), author, 'https://m.example/notes/3', microblog=True)


def test_a_microblog_in_a_community_not_joined_is_not_in_the_feed(app, subscribed, unjoined_microblog):
    viewer, community, _, _, _ = subscribed

    assert unjoined_microblog.id not in subscribed_feed_ids(app, viewer, community)


def test_ordinary_post_in_a_subscribed_community_is_in_the_feed(app, subscribed):
    """The control: without it, "not in the feed" could mean that the query returned nothing."""
    viewer, community, _, _, ordinary = subscribed

    assert ordinary.id in subscribed_feed_ids(app, viewer, community)


@pytest.mark.parametrize('stored_private', [False, True])
def test_microblog_is_in_the_feed_of_a_subscriber_who_follows_nobody(app, subscribed, stored_private):
    """`stored_private`: rows from before `Post.private` went out of use."""
    viewer, community, _, microblog, _ = subscribed
    microblog.private = stored_private
    db.session.commit()

    assert microblog.id in subscribed_feed_ids(app, viewer, community)


def test_microblog_is_in_the_feed_when_the_viewer_follows_its_author(app, subscribed, unjoined_microblog):
    viewer, community, author, _, _ = subscribed
    make_follow(viewer, author)

    assert unjoined_microblog.id in subscribed_feed_ids(app, viewer, community)


def test_microblog_is_in_the_feed_when_the_viewer_follows_its_booster(app, subscribed, unjoined_microblog):
    viewer, community, _, _, _ = subscribed
    booster = make_user(make_instance('booster.example'), 'booster')
    make_follow(viewer, booster)
    record_boost(unjoined_microblog, booster)

    assert unjoined_microblog.id in subscribed_feed_ids(app, viewer, community)


@pytest.mark.parametrize('block', ['person', 'instance'])
def test_a_blocked_booster_followed_does_not_surface_a_boost(app, subscribed, unjoined_microblog, block):
    """Following someone does not lift a block, and a block of their instance is a block of them."""
    viewer, community, _, _, _ = subscribed
    far = make_instance('booster.example')
    booster = make_user(far, 'booster')
    make_follow(viewer, booster)
    record_boost(unjoined_microblog, booster)
    assert unjoined_microblog.id in subscribed_feed_ids(app, viewer, community)   # the control
    if block == 'person':
        make_user_block(viewer, booster)
    else:
        make_instance_block(viewer, far)

    assert unjoined_microblog.id not in subscribed_feed_ids(app, viewer, community)


def test_a_boost_still_surfaces_through_a_second_followed_booster_not_blocked(app, subscribed, unjoined_microblog):
    """A block leaves out the blocked person's boost, not the post."""
    viewer, community, _, _, _ = subscribed
    blocked = make_user(make_instance('blocked.example'), 'blockedbooster')
    kept = make_user(make_instance('kept.example'), 'keptbooster')
    for booster in (blocked, kept):
        make_follow(viewer, booster)
        record_boost(unjoined_microblog, booster)
    make_user_block(viewer, blocked)

    assert unjoined_microblog.id in subscribed_feed_ids(app, viewer, community)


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


def test_a_follow_does_not_open_microblogs_by_other_authors(app, subscribed, unjoined_microblog):
    viewer, community, _, _, _ = subscribed
    followed = make_user(make_instance('elsewhere.example'), 'someoneelse')
    make_follow(viewer, followed)
    theirs = make_post(unjoined_microblog.community, followed, 'https://elsewhere.example/notes/9', microblog=True)

    ids = subscribed_feed_ids(app, viewer, community)

    assert theirs.id in ids
    assert unjoined_microblog.id not in ids


def test_a_feed_that_does_not_include_following_lists_its_communities_microblogs_only(app, subscribed,
                                                                                     unjoined_microblog):
    """Topic feeds and user feeds leave `include_following` at False."""
    viewer, community, author, microblog, ordinary = subscribed
    make_follow(viewer, author)

    with app.test_request_context('/'):
        login_user(viewer)
        ids = get_deduped_post_ids(uuid.uuid4().hex, [community.id], 'new')

    assert sorted(ids) == sorted([microblog.id, ordinary.id])


def test_subscribed_feed_runs_for_a_viewer_with_no_follows_at_all(app, subscribed):
    """`:local_user_id` is bound only when the follow conditions are added, so using it outside them would raise here.
    """
    viewer, community, _, microblog, ordinary = subscribed
    assert viewer.num_following == 0

    assert sorted(subscribed_feed_ids(app, viewer, community)) == sorted([microblog.id, ordinary.id])


class TestVisibilityBindsToTheWholeCommunityDisjunct:
    """The parentheses around the caller's `community_sql` in get_deduped_post_ids.

    That string can hold a top-level `OR`, and `AND` binds tighter. Without the parentheses the visibility rule would
    apply to the last branch only, and an unlisted post matching the first branch would get in. The callers happen to
    parenthesise their own `OR`; the string here deliberately does not.
    """

    @pytest.fixture
    def two_communities(self, db_session, redis_double):
        """A public and a private community, each with an unlisted post and a microblog, and the `community_sql` naming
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

        posts = {}
        for side, community in (('public', public_community), ('private', private_community)):
            posts[f'{side}_unlisted'] = make_post(community, author, f'https://m.example/{side}/1', title='unlisted')
            posts[f'{side}_unlisted'].visibility = 'unlisted'
            posts[f'{side}_microblog'] = make_post(community, author, f'https://m.example/{side}/2', microblog=True)
        db.session.commit()
        return viewer, f'c.private is false OR c.id IN ({private_community.id})', posts

    def test_each_branch_of_the_or_lists_its_public_posts_only(self, app, two_communities):
        """As a caller that supplies `community_sql` asks for it: community_ids is the placeholder [0]."""
        viewer, community_sql, posts = two_communities

        ids = _feed_ids(app, viewer, [0], community_sql=community_sql)

        assert sorted(ids) == sorted([posts['public_microblog'].id, posts['private_microblog'].id])
