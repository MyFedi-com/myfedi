"""Small answers from the rows in `app/models.py` that routes and templates ask for: who is an instance admin, who is
notified, what a membership or a follow is, which posts are cross-posts, what reversing a vote does, and what a deletion
takes with it.
"""
import os
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.constants import (NOTIF_COMMUNITY, NOTIF_FEED, NOTIF_USER, POST_TYPE_VIDEO,
                           SUBSCRIPTION_NONMEMBER, SUBSCRIPTION_OWNER, SUBSCRIPTION_PENDING)
from app.models import (Community, CommunityJoinRequest, File, InstanceRole,
                        NotificationSubscription, Post, PostReply, PostVote, PostReplyVote,
                        RssFeed, Site, User)
from tests.factories import (make_community, make_community_member, make_feed,
                             make_feed_member, make_instance, make_post, make_post_reply,
                             make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('modelland')
    author = make_user(api_baseline.instance_local, 'modelauthor', local=True)
    reader = make_user(api_baseline.instance_local, 'modelreader', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    from types import SimpleNamespace
    return SimpleNamespace(app=app, community=community, author=author, reader=reader,
                           baseline=api_baseline)


class TestWhoCountsAsAnInstanceAdmin:
    """`Community.is_instance_admin` and `User.is_instance_admin` are separate copies of one lookup, and permission
    checks read both.
    """

    def test_an_admin_of_the_communitys_instance_is_recognised(self, env):
        role = InstanceRole(instance_id=env.community.instance_id, user_id=env.author.id,
                            role='admin')
        db.session.add(role)
        db.session.commit()

        assert env.community.is_instance_admin(env.author) is True

    def test_a_non_admin_of_that_instance_is_not(self, env):
        assert env.community.is_instance_admin(env.reader) is False

    def test_another_role_on_that_instance_is_not_admin(self, env):
        """The table holds other roles too."""
        db.session.add(InstanceRole(instance_id=env.community.instance_id,
                                    user_id=env.author.id, role='moderator'))
        db.session.commit()

        assert env.community.is_instance_admin(env.author) is False

    def test_another_role_on_the_accounts_instance_is_not_admin_either(self, env):
        """The other copy: `Community.is_instance_admin` asks about the community's home instance, this one about the
        account's own.
        """
        db.session.add(InstanceRole(instance_id=env.author.instance_id,
                                    user_id=env.author.id, role='moderator'))
        db.session.commit()

        assert env.author.is_instance_admin() is False

    def test_a_community_with_no_instance_has_no_instance_admins(self, env):
        """No role row can have an empty instance, so nobody is its admin."""
        env.community.instance_id = None
        db.session.commit()

        assert env.community.is_instance_admin(env.author) is False

    def test_an_account_with_no_instance_is_not_an_instance_admin(self, env):
        env.author.instance_id = None
        db.session.commit()

        assert env.author.is_instance_admin() is False

    def test_an_account_with_the_admin_role_is_one(self, env):
        db.session.add(InstanceRole(instance_id=env.author.instance_id,
                                    user_id=env.author.id, role='admin'))
        db.session.commit()

        assert env.author.is_instance_admin() is True


class TestWhoIsNotifiedAboutWhat:
    """Three separate queries on one table, each with its own `type`. The wrong constant would send one kind of
    notification to subscribers of another.
    """

    def _subscribe(self, user, entity_id, notif_type):
        db.session.add(NotificationSubscription(name='a subscription', user_id=user.id,
                                                entity_id=entity_id, type=notif_type))
        db.session.commit()

    def test_a_communitys_subscribers_are_listed(self, env):
        self._subscribe(env.reader, env.community.id, NOTIF_COMMUNITY)

        assert env.community.notification_subscribers() == [env.reader.id]

    def test_a_community_nobody_subscribed_to_lists_nobody(self, env):
        assert env.community.notification_subscribers() == []

    def test_a_subscription_of_another_type_on_the_same_id_is_not_listed(self, env):
        """Ids are per table, so an account can have the same id as this community."""
        self._subscribe(env.reader, env.community.id, NOTIF_USER)

        assert env.community.notification_subscribers() == []

    def test_an_accounts_subscribers_are_listed(self, env):
        self._subscribe(env.reader, env.author.id, NOTIF_USER)

        assert env.author.notification_subscribers() == [env.reader.id]

    def test_an_account_reads_its_own_type_only(self, env):
        self._subscribe(env.reader, env.author.id, NOTIF_COMMUNITY)

        assert env.author.notification_subscribers() == []

    def test_a_feeds_subscribers_are_listed(self, env):
        feed = make_feed(env.baseline.instance_local, 'modelfeed')
        db.session.commit()
        self._subscribe(env.reader, feed.id, NOTIF_FEED)

        assert feed.notification_subscribers() == [env.reader.id]

    def test_a_feed_reads_its_own_type_only(self, env):
        feed = make_feed(env.baseline.instance_local, 'modelfeed')
        db.session.commit()
        self._subscribe(env.reader, feed.id, NOTIF_USER)

        assert feed.notification_subscribers() == []


class TestWhatAMembershipIs:
    """`Community.subscribed`, whose answer decides what the join button says."""

    def test_no_community_is_not_a_membership(self, env):
        """A post being previewed has no community id."""
        assert env.author.subscribed(None) is False

    def test_a_pending_join_request_is_pending(self, env):
        """The button then says the request is pending, instead of inviting a second one."""
        other = make_community('privateland')
        db.session.commit()
        db.session.add(CommunityJoinRequest(user_id=env.author.id, community_id=other.id))
        db.session.commit()

        assert env.author.subscribed(other.id) == SUBSCRIPTION_PENDING

    def test_no_membership_and_no_request_is_nonmember(self, env):
        other = make_community('elsewhereland')
        db.session.commit()

        assert env.author.subscribed(other.id) == SUBSCRIPTION_NONMEMBER

    def test_a_membership_wins_over_a_request(self, env):
        """The request is only what remains of how they joined."""
        db.session.add(CommunityJoinRequest(user_id=env.author.id,
                                           community_id=env.community.id))
        db.session.commit()

        assert env.author.subscribed(env.community.id) != SUBSCRIPTION_PENDING

    def test_no_user_is_not_a_feed_membership(self, env):
        """An anonymous visitor has no id."""
        feed = make_feed(env.baseline.instance_local, 'modelfeed')
        db.session.commit()

        assert feed.subscribed(None) is False

    def test_a_feed_owner_is_reported_as_the_owner(self, env):
        feed = make_feed(env.baseline.instance_local, 'modelfeed')
        db.session.commit()
        member = make_feed_member(env.author, feed)
        member.is_owner = True
        db.session.commit()

        assert feed.subscribed(env.author.id) == SUBSCRIPTION_OWNER


class TestWhoFollowsWhom:
    """The Follow button reads these answers."""

    def _follow(self, follower, followed, accepted):
        from app.models import UserFollower

        db.session.add(UserFollower(local_user_id=follower.id, remote_user_id=followed.id,
                                    is_inward=False, is_accepted=accepted))
        db.session.commit()

    def test_an_accepted_follow_is_following(self, env):
        self._follow(env.author, env.reader, True)

        assert env.author.is_following(env.reader) == 'following'

    def test_an_unanswered_follow_is_pending(self, env):
        self._follow(env.author, env.reader, None)

        assert env.author.is_following(env.reader) == 'pending'

    def test_a_refused_follow_is_refused(self, env):
        """False is the other side's refusal; an unanswered follow is None."""
        self._follow(env.author, env.reader, False)

        assert env.author.is_following(env.reader) == 'refused'

    def test_no_follow_row_is_no(self, env):
        assert env.author.is_following(env.reader) == 'no'

    def test_an_inward_follow_does_not_count(self, env):
        """An inward row is the other account following this one."""
        from app.models import UserFollower

        db.session.add(UserFollower(local_user_id=env.author.id, remote_user_id=env.reader.id,
                                    is_inward=True, is_accepted=True))
        db.session.commit()

        assert env.author.is_following(env.reader) == 'no'


class TestMarkingAPostAsRead:
    """`User.mark_post_as_read` and `User.has_read_post`."""

    def test_a_post_is_marked_read_once(self, env):
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/m/1')
        db.session.commit()

        env.author.mark_post_as_read(post)
        db.session.commit()

        assert env.author.has_read_post(post) is True

    def test_marking_it_again_does_not_add_a_second_row(self, env):
        """The pair is the table's primary key, so a second row on the next page view would raise."""
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/m/2')
        db.session.commit()

        env.author.mark_post_as_read(post)
        db.session.commit()
        env.author.mark_post_as_read(post)
        db.session.commit()

        assert env.author.read_post.filter_by(id=post.id).count() == 1

    def test_an_unread_post_is_not_reported_as_read(self, env):
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/m/3')
        db.session.commit()

        assert env.author.has_read_post(post) is False


class TestWhetherACommunityThemeMayBeApplied:
    """`User.community_theme_allowed`."""

    def test_the_answer_is_delegated_with_both_ids(self, env):
        """The method only passes two ids on, so their order is what can go wrong."""
        seen = []

        with patch('app.models.get_community_theme_allowed',
                   side_effect=lambda community_id, user_id: seen.append(
                       (community_id, user_id)) or True):
            assert env.author.community_theme_allowed(env.community.id) is True

        assert seen == [(env.community.id, env.author.id)]


class TestWhichPostsCountAsCrossPosts:
    """`Post.calculate_cross_posts`, which links posts that share a url."""

    def _post(self, env, url, community=None, number=0):
        post = make_post(community or env.community, env.author,
                         ap_id=f'https://test.piefed.local/x/{number}')
        post.url = url
        db.session.commit()
        return post

    def test_posts_sharing_a_url_find_each_other(self, env):
        first = self._post(env, 'https://news.example/story/1', number=1)
        first.calculate_cross_posts()
        db.session.commit()
        second = self._post(env, 'https://news.example/story/1', number=2)

        second.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, first.id).cross_posts == [second.id]
        assert db.session.get(Post, second.id).cross_posts == [first.id]

    def test_one_community_is_exempt_by_name(self, env):
        """That community's daily game posts share a url on purpose, so linking them would tie every day's thread
        together.
        """
        exempt = make_community('dailygames')
        exempt.ap_profile_id = 'https://lemmy.zip/c/dailygames'
        db.session.commit()
        first = self._post(env, 'https://travle.earth/usa', number=3)
        first.calculate_cross_posts()
        db.session.commit()
        second = self._post(env, 'https://travle.earth/usa', community=exempt, number=4)

        second.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, second.id).cross_posts is None
        assert db.session.get(Post, first.id).cross_posts is None

    def test_a_bare_domain_is_not_a_cross_post(self, env):
        """Two posts linking to the same site are not the same story."""
        first = self._post(env, 'https://news.example', number=5)
        first.calculate_cross_posts()
        db.session.commit()
        second = self._post(env, 'https://news.example', number=6)

        second.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, second.id).cross_posts is None

    def test_a_post_already_at_the_limit_is_not_appended_to(self, env):
        """The list sits on the row and is read on every render, so it must not grow without end."""
        existing = self._post(env, 'https://news.example/story/2', number=7)
        existing.cross_posts = list(range(900, 909))  # nine is the limit
        db.session.commit()
        newcomer = self._post(env, 'https://news.example/story/2', number=8)

        newcomer.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, existing.id).cross_posts == list(range(900, 909))
        # The newcomer's own list is set outright. The limit only decides whether the other post names it back.
        assert db.session.get(Post, newcomer.id).cross_posts == [existing.id]


class TestReversingAVoteThatDidNothing:
    """`reversal`, sent by the API as 0, turns into the direction of the stored vote. Old rows with an effect of 0 have
    no direction.
    """

    @pytest.fixture
    def voted(self, env):
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/v/1')
        db.session.commit()
        reply = make_post_reply(post, env.author, body='a reply')
        db.session.commit()
        env.post = post
        env.reply = reply
        return env

    def test_reversing_a_zero_effect_post_vote_does_nothing(self, voted):
        db.session.add(PostVote(user_id=voted.reader.id, post_id=voted.post.id,
                               author_id=voted.author.id, effect=0))
        db.session.commit()
        before = voted.post.score

        assert voted.post.vote(voted.reader, 'reversal', None) is None
        db.session.expire_all()
        assert db.session.get(Post, voted.post.id).score == before

    def test_reversing_a_zero_effect_reply_vote_does_nothing(self, voted):
        db.session.add(PostReplyVote(user_id=voted.reader.id, post_reply_id=voted.reply.id,
                                    author_id=voted.author.id, effect=0))
        db.session.commit()

        assert voted.reply.vote(voted.reader, 'reversal', None) is None

    def test_reversing_a_vote_that_is_not_there_does_nothing(self, voted):
        """On both posts and replies."""
        assert voted.post.vote(voted.reader, 'reversal', None) is None
        assert voted.reply.vote(voted.reader, 'reversal', None) is None

    def test_a_direction_that_is_none_of_the_three_is_refused(self, voted):
        """Falling through would cast a downvote that the caller's permission checks never saw."""
        with pytest.raises(ValueError, match='unresolvable vote direction'):
            voted.reply.vote(voted.reader, 'sideways', None)

    def test_the_reversal_spelling_with_no_vote_row_reaches_neither(self, voted):
        """Without a vote row, `reversal` must return early instead of reaching the ValueError."""
        assert voted.reply.vote(voted.reader, 'reversal', None) is None


class TestAFileThatVanishesMidDelete:
    """Another worker can remove a file between the check that it exists and the unlink, for example when two posts
    share a thumbnail. That must not abort the deletion.
    """

    def _file(self, tmp_path, **columns):
        row = File(**columns)
        db.session.add(row)
        db.session.commit()
        return row

    def test_a_thumbnail_removed_by_somebody_else_is_not_an_error(self, env, tmp_path):
        path = tmp_path / 'thumb.png'
        path.write_bytes(b'bytes')
        row = self._file(tmp_path, thumbnail_path=str(path))

        with patch('app.models.os.unlink',
                   side_effect=FileNotFoundError('another worker got there first')):
            row.delete_from_disk()

        # Deleting the row is the caller's business: this shows that the call returned.
        assert db.session.get(File, row.id) is not None

    def test_an_archived_post_whose_file_vanished_is_still_deleted(self, env, tmp_path):
        """`Post.archived` is the file holding an archived post's replies."""
        archive = tmp_path / 'archive.json.gz'
        archive.write_bytes(b'{}')
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/a/1')
        post.archived = str(archive)
        db.session.commit()
        post_id = post.id

        with patch('app.models.os.unlink',
                   side_effect=FileNotFoundError('already gone')):
            post.delete_dependencies()
            db.session.delete(post)
            db.session.commit()

        assert db.session.get(Post, post_id) is None


class TestWhatACommunityDeleteTakesWithIt:
    """`Community.delete_dependencies`."""

    def test_the_communitys_rss_feeds_go_with_it(self, env):
        """A feed left behind would keep fetching and posting into a community that is gone. The model's cascade would
        delete it as well.
        """
        feed = RssFeed(community_id=env.community.id, url='https://news.example/rss',
                       title='A feed')
        db.session.add(feed)
        db.session.commit()
        feed_id = feed.id

        env.community.delete_dependencies()
        db.session.delete(env.community)
        db.session.commit()

        assert db.session.get(RssFeed, feed_id) is None
