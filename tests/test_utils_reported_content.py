"""`reported_posts` and `reported_post_replies` in app/utils.py: which reported posts and comments a user may see.
Someone holding `administer all communities` instance-wide sees every report. Others see those of the communities they
moderate and of the domains they hold that permission on.
"""
import pytest
from flask import g

from app import db
from app.models import Community, CommunityMember, Post, PostReply, Site, utcnow
from app.utils import reported_post_replies, reported_posts
from tests.factories import limit_role


@pytest.fixture
def env(app, api_baseline):
    """A user with no community (`moderator`), an administrator, and two communities to report things in."""
    from types import SimpleNamespace

    g.admin_ids = [api_baseline.user1.id]
    g.site = db.session.get(Site, 1)
    db.session.commit()
    return SimpleNamespace(baseline=api_baseline,
                           admin=api_baseline.user1,
                           moderator=api_baseline.user4,
                           community=db.session.get(Community,
                                                    api_baseline.community1.id),
                           other=db.session.get(Community,
                                                api_baseline.community2.id))


def moderates(user, community):
    db.session.add(CommunityMember(user_id=user.id, community_id=community.id,
                                   is_moderator=True, is_owner=False))
    db.session.commit()


def a_reported_post(env, community, reports=1):
    post = Post(user_id=env.baseline.user2.id, community_id=community.id,
                title='a reported post', type=0, posted_at=utcnow(),
                last_active=utcnow(), deleted=False, status=1, from_bot=False,
                nsfw=False, nsfl=False, sticky=False, indexable=True,
                microblog=False, reports=reports)
    db.session.add(post)
    db.session.commit()
    return post


def a_reported_reply(env, community, reports=1):
    reply = PostReply(user_id=env.baseline.user2.id,
                      post_id=env.baseline.post1.id, community_id=community.id,
                      body='a reported reply', body_html='<p>x</p>',
                      posted_at=utcnow(), deleted=False, reports=reports)
    db.session.add(reply)
    db.session.commit()
    return reply


class TestAModeratorOfNothing:
    """An empty list of communities must give an empty answer, not an invalid `IN ()` query."""

    def test_posts(self, env):
        assert reported_posts(env.moderator.id) == []

    def test_replies(self, env):
        assert reported_post_replies(env.moderator.id) == []

    def test_replies_even_when_some_exist_elsewhere(self, env):
        a_reported_reply(env, env.community)

        assert reported_post_replies(env.moderator.id) == []


class TestNoUser:
    """Nobody is asking, so nothing is listed."""

    def test_posts(self, env):
        assert reported_posts(None) == []

    def test_replies(self, env):
        assert reported_post_replies(None) == []

    def test_a_missing_user_claiming_admin_is_still_answered_first(self, env):
        """Reported content must exist, or the answer would be empty even without the guard for a missing user."""
        a_reported_post(env, env.community)
        a_reported_reply(env, env.community)

        assert reported_post_replies(None) == []
        assert reported_posts(None) == []


class TestAModeratorOfOneCommunity:
    """Only the reports in the communities they moderate are listed."""

    def test_a_reported_post_in_their_community(self, env):
        moderates(env.moderator, env.community)
        post = a_reported_post(env, env.community)

        assert reported_posts(env.moderator.id) == [post.id]

    def test_a_reported_reply_in_their_community(self, env):
        moderates(env.moderator, env.community)
        reply = a_reported_reply(env, env.community)

        assert reported_post_replies(env.moderator.id) == [reply.id]

    def test_a_report_in_a_community_they_do_not_moderate(self, env):
        moderates(env.moderator, env.community)
        a_reported_post(env, env.other)
        a_reported_reply(env, env.other)

        assert reported_posts(env.moderator.id) == []
        assert reported_post_replies(env.moderator.id) == []

    def test_unreported_content_is_not_listed(self, env):
        moderates(env.moderator, env.community)
        a_reported_post(env, env.community, reports=0)
        a_reported_reply(env, env.community, reports=0)

        assert reported_posts(env.moderator.id) == []
        assert reported_post_replies(env.moderator.id) == []

    def test_two_communities_are_both_included(self, env):
        """More than one id, since a single one could pass even if the list were bound to the query wrongly."""
        moderates(env.moderator, env.community)
        moderates(env.moderator, env.other)
        first = a_reported_reply(env, env.community)
        second = a_reported_reply(env, env.other)

        assert sorted(reported_post_replies(env.moderator.id)) == \
            sorted([first.id, second.id])


class TestAnAdmin:
    """Reports in every community are listed, or those of one domain for a holder scoped to it."""

    def test_every_reported_post(self, env):
        first = a_reported_post(env, env.community)
        second = a_reported_post(env, env.other)

        assert sorted(reported_posts(env.admin.id)) == \
            sorted([first.id, second.id])

    def test_every_reported_reply(self, env):
        first = a_reported_reply(env, env.community)
        second = a_reported_reply(env, env.other)

        assert sorted(reported_post_replies(env.admin.id)) == \
            sorted([first.id, second.id])

    def test_a_holder_scoped_to_a_domain_sees_that_domains_reports(self, env):
        """The permission held on one domain reaches the reports in that domain's communities, and no others."""
        from app.models import Role, RolePermission, SiteDomain, role_grant
        from app.storefront import clear_domain_cache
        domain = SiteDomain(domain='x.reported.example', scheme='https', federates=True)
        db.session.add(domain)
        db.session.commit()
        clear_domain_cache()
        env.community.site_domain_id = domain.id
        role = Role(name='Domain admins')
        db.session.add(role)
        db.session.commit()
        db.session.add(RolePermission(role_id=role.id, permission='administer all communities'))
        db.session.commit()
        limit_role(role, domain)
        db.session.execute(role_grant.insert().values(user_id=env.moderator.id, role_id=role.id))
        db.session.commit()
        mine, theirs = a_reported_post(env, env.community), a_reported_post(env, env.other)
        mine_reply, theirs_reply = a_reported_reply(env, env.community), a_reported_reply(env, env.other)
        try:
            assert reported_posts(env.moderator.id) == [mine.id]
            assert reported_post_replies(env.moderator.id) == [mine_reply.id]
        finally:
            clear_domain_cache()
        assert theirs.id and theirs_reply.id


class TestTheTwoAgree:
    """One question for two content types: the two functions must take the same arguments and answer alike."""

    def test_the_same_shape_of_arguments(self):
        import inspect

        posts = inspect.signature(reported_posts).parameters
        replies = inspect.signature(reported_post_replies).parameters

        assert list(posts) == list(replies)

    def test_both_answer_empty_for_a_moderator_of_nothing(self, env):
        assert reported_posts(env.moderator.id) == \
            reported_post_replies(env.moderator.id) == []

    def test_both_see_their_own_communitys_reports(self, env):
        moderates(env.moderator, env.community)
        post = a_reported_post(env, env.community)
        reply = a_reported_reply(env, env.community)

        assert reported_posts(env.moderator.id) == [post.id]
        assert reported_post_replies(env.moderator.id) == [reply.id]
