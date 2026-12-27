"""Model methods that nothing in the app calls, so a query in one could break unnoticed, with `PostReply.has_replies`
beside its uncalled twin; methods that must stay removed; and a scan for model code that reads an attribute its class
does not have.
"""
import pytest
from flask import g

from app import db
from app.models import Community, Feed, Post, PostReply, Site, User, utcnow


@pytest.fixture
def env(app, api_baseline):
    """The API baseline with its first post and reply, loaded in this session."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    db.session.commit()
    return SimpleNamespace(baseline=api_baseline,
                           post=db.session.get(Post, api_baseline.post1.id),
                           reply=db.session.get(PostReply, api_baseline.reply1.id))


def a_reply(env, parent=None, deleted=False, body='a child'):
    """A reply on the baseline post, under `parent` when one is given."""
    reply = PostReply(user_id=env.baseline.user2.id, post_id=env.post.id,
                      community_id=env.post.community_id, body=body,
                      body_html=f'<p>{body}</p>', posted_at=utcnow(),
                      deleted=deleted,
                      parent_id=parent.id if parent is not None else None)
    db.session.add(reply)
    db.session.commit()
    return reply


class TestChildReplies:
    """`PostReply.child_replies`."""

    def test_a_reply_with_no_children(self, env):
        assert env.reply.child_replies() == []

    def test_one_child(self, env):
        child = a_reply(env, parent=env.reply)

        assert [reply.id for reply in env.reply.child_replies()] == [child.id]

    def test_several_children(self, env):
        children = [a_reply(env, parent=env.reply, body=f'child {n}')
                    for n in range(3)]

        assert sorted(reply.id for reply in env.reply.child_replies()) == \
            sorted(child.id for child in children)

    def test_only_direct_children(self, env):
        """It goes by `parent_id`, not `root_id`."""
        child = a_reply(env, parent=env.reply)
        a_reply(env, parent=child, body='a grandchild')

        assert [reply.id for reply in env.reply.child_replies()] == [child.id]

    def test_a_deleted_child_is_included(self, env):
        """Unlike `has_replies`, which leaves deleted ones out unless asked."""
        child = a_reply(env, parent=env.reply, deleted=True)

        assert [reply.id for reply in env.reply.child_replies()] == [child.id]

    def test_another_replys_children_are_not_included(self, env):
        other = a_reply(env, body='a sibling')
        a_reply(env, parent=other, body='the siblings child')

        assert env.reply.child_replies() == []


class TestHasReplies:
    """`PostReply.has_replies`, the near twin of `child_replies`."""

    def test_no_replies(self, env):
        assert env.reply.has_replies() is False

    def test_one_reply(self, env):
        a_reply(env, parent=env.reply)

        assert env.reply.has_replies() is True

    def test_a_deleted_reply_does_not_count(self, env):
        a_reply(env, parent=env.reply, deleted=True)

        assert env.reply.has_replies() is False

    def test_a_deleted_reply_counts_when_asked_for(self, env):
        a_reply(env, parent=env.reply, deleted=True)

        assert env.reply.has_replies(include_deleted=True) is True


class TestTheDeletedExpiryMethods:
    """`User` has no `expires` column, so methods that read one could never have run."""

    @pytest.mark.parametrize('name', ['expires_soon', 'is_expired',
                                      'expired_ages_ago'])
    def test_it_is_gone(self, name):
        assert not hasattr(User, name), (
            f'User.{name} is back. It read `self.expires`, which is not a column '
            'on this model; if it has been restored it needs one.')

    def test_the_model_still_has_no_expires_column(self):
        """If the column is ever added, whoever adds it can decide what the three methods should mean."""
        assert 'expires' not in {column.name for column in User.__table__.columns}


class TestTheUncalledMethodsThatDoWork:
    """Methods whose queries could break without anybody noticing."""

    def test_post_reply_count_recalculate_counts_live_replies(self, env):
        """Asserted on the column after a refresh: a recount stored under a name that is no column would only set a
        Python attribute, and reading that back would prove nothing.
        """
        a_reply(env)
        a_reply(env, deleted=True)
        env.post.reply_count = 99
        db.session.commit()

        env.post.post_reply_count_recalculate()
        db.session.commit()
        db.session.refresh(env.post)

        # api_baseline's own reply1 is on this post as well
        assert env.post.reply_count == 2
        assert not hasattr(env.post, 'post_reply_count') or \
            'post_reply_count' not in {c.name for c in env.post.__table__.columns}

    def test_a_communitys_followers_from_a_domain(self, env):
        from tests.factories import (make_community, make_community_member,
                                     make_instance, make_user)

        community = make_community('followed')
        instance = make_instance('followers.test')
        member = make_user(instance, 'somebody')
        db.session.commit()
        make_community_member(member, community)

        assert community.has_followers_from_domain('followers.test') is True
        assert community.has_followers_from_domain('nobody.test') is False

    def test_a_banned_member_does_not_count_as_a_follower(self, env):
        from app.models import CommunityMember
        from tests.factories import (make_community, make_community_member,
                                     make_instance, make_user)

        community = make_community('followed2')
        instance = make_instance('banned.test')
        member = make_user(instance, 'banished')
        db.session.commit()
        membership = make_community_member(member, community)
        membership.is_banned = True
        db.session.commit()

        assert community.has_followers_from_domain('banned.test') is False

    def test_a_feeds_banned_member_does_not_count_as_a_follower(self, env):
        from tests.factories import (make_feed, make_feed_member, make_instance,
                                     make_user)

        instance = make_instance('bannedfollower.test')
        member = make_user(instance, 'bannedfollower')
        feed = make_feed(env.baseline.instance_local, 'bannedfollowerfeed')
        db.session.commit()
        membership = make_feed_member(member, feed)
        membership.is_banned = True
        db.session.commit()

        assert feed.has_followers_from_domain('bannedfollower.test') is False

    def test_a_feeds_followers_from_a_domain(self, env):
        from tests.factories import (make_feed, make_feed_member, make_instance,
                                     make_user)

        instance = make_instance('feedfollowers.test')
        member = make_user(instance, 'feedfan')
        feed = make_feed(env.baseline.instance_local, 'followedfeed')
        db.session.commit()
        make_feed_member(member, feed)

        assert feed.has_followers_from_domain('feedfollowers.test') is True
        assert feed.has_followers_from_domain('nobody.test') is False


class TestAPropertyForTheWholeSweep:
    """A method nothing calls is never run, so a wrong attribute name in it stays hidden. The scan reads every
    `self.<name>` in a model class and every `<Model>.<name>` in app/models.py and asks the real class for it. It uses
    `hasattr`, not the parsed class body, because an attribute may come from a `backref` or a mixin.
    """

    def test_no_model_code_reads_an_attribute_the_class_does_not_have(self, app):
        import ast
        from pathlib import Path

        from app import models

        source = Path('app/models.py').read_text(encoding='utf8')
        tree = ast.parse(source)
        classes = {name: obj for name, obj in vars(models).items()
                   if isinstance(obj, type)}

        offenders = []
        for klass in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            runtime = classes.get(klass.name)
            for node in ast.walk(klass):
                if not isinstance(node, ast.Attribute):
                    continue
                if not isinstance(node.value, ast.Name):
                    continue
                if node.value.id == 'self':
                    owner, label = runtime, f'self.{node.attr}'
                else:
                    owner, label = classes.get(node.value.id), \
                        f'{node.value.id}.{node.attr}'
                if owner is None:
                    continue
                if not hasattr(owner, node.attr):
                    offenders.append(f'{klass.name}: {label} (line {node.lineno})')

        assert offenders == [], (
            'these read an attribute the class does not have: '
            + ', '.join(sorted(set(offenders))))


class TestTheFeedsQueriesThatCouldNotRun:
    """`Feed.following_instances`: the servers that members of a feed are on."""

    def a_feed_with_a_member(self, env, domain='feedinstances.test',
                             dormant=False, banned=False):
        """A feed with one member on `domain`, and that member's instance."""
        from tests.factories import (make_feed, make_feed_member, make_instance,
                                     make_user)

        instance = make_instance(domain)
        instance.dormant = dormant
        member = make_user(instance, f'member_{domain.replace(".", "_")}')
        feed = make_feed(env.baseline.instance_local, f'feed_{domain.split(".")[0]}')
        db.session.commit()
        membership = make_feed_member(member, feed)
        membership.is_banned = banned
        db.session.commit()
        return feed, instance

    def test_following_instances_finds_a_members_instance(self, env):
        feed, instance = self.a_feed_with_a_member(env)

        assert instance.id in [found.id for found in feed.following_instances()]

    def test_following_instances_skips_a_dormant_instance(self, env):
        feed, instance = self.a_feed_with_a_member(env, domain='dormant.test',
                                                  dormant=True)

        assert feed.following_instances() == []

    def test_following_instances_includes_a_dormant_one_when_asked(self, env):
        feed, instance = self.a_feed_with_a_member(env, domain='dormant2.test',
                                                  dormant=True)

        assert instance.id in [found.id for found in
                               feed.following_instances(include_dormant=True)]

    def test_following_instances_skips_a_banned_member(self, env):
        feed, instance = self.a_feed_with_a_member(env, domain='bannedfeed.test',
                                                  banned=True)

        assert feed.following_instances() == []

    def test_following_instances_excludes_this_instance(self, env):
        """A feed's local members are not somewhere to federate to."""
        from tests.factories import make_feed, make_feed_member, make_user

        local_member = make_user(env.baseline.instance_local, 'localfeedfan',
                                 local=True)
        feed = make_feed(env.baseline.instance_local, 'localonlyfeed')
        db.session.commit()
        make_feed_member(local_member, feed)
        db.session.commit()

        assert [found.id for found in feed.following_instances()] == []

    def test_another_feeds_members_are_not_included(self, env):
        feed, instance = self.a_feed_with_a_member(env, domain='mine.test')
        other, other_instance = self.a_feed_with_a_member(env, domain='theirs.test')

        found = [row.id for row in feed.following_instances()]

        assert instance.id in found
        assert other_instance.id not in found
