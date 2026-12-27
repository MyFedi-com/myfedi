"""The counters left behind when `site_ban_remove_data` and `community_ban_remove_data` delete a banned account's
content: a wrong `child_count` or a stale `cross_posts` shows readers replies and posts that are gone, without raising.
What content each one deletes is covered in tests/test_ap_moderation.py.
Also `find_instance_id` when two workers insert the same new peer.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.activitypub.util import (community_ban_remove_data, find_instance_id,
                                  site_ban_remove_data)
from app.models import Community, Instance, Post, PostReply, Site
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_site, make_user,
                             seed_community_owner)

PEER = 'peer.example'


@pytest.fixture
def scene(app, db_session, monkeypatch):
    """A banned author and a moderator in a local community. Deleting files is switched off: these tests are about
    counters.
    """
    from app.models import File

    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *args, **kwargs: None)
    make_site()
    instance = seed_community_owner(PEER)
    community = make_community('countland', host='test.piefed.local')
    author = make_user(instance, 'banned_author', local=True)
    moderator = make_user(instance, 'the_moderator', local=True)
    make_community_member(author, community)
    make_community_member(moderator, community, is_moderator=True)
    db.session.commit()
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(app=app, instance=instance, community=community,
                           author=author, moderator=moderator)


def a_thread(scene, author, depth_author=None):
    """A post with a top-level reply and a nested reply under it. `path` is the chain of reply ids from the root down,
    which the child_count update reads.
    """
    post = make_post(scene.community, scene.moderator,
                     ap_id='https://test.piefed.local/p/1')
    db.session.commit()
    parent = make_post_reply(post, scene.moderator, body='the parent')
    db.session.commit()
    parent.path = [parent.id]
    child = make_post_reply(post, depth_author or author, body='the child')
    db.session.commit()
    child.parent_id = parent.id
    child.root_id = parent.id
    child.path = [parent.id, child.id]
    parent.child_count = 1
    post.reply_count = 2
    scene.community.post_reply_count = 2
    db.session.commit()
    return SimpleNamespace(post=post, parent=parent, child=child)


class TestTheCountersAfterASiteBan:
    """The counters `site_ban_remove_data` must bring down as it removes an account's content."""

    def test_an_ancestors_child_count_comes_down(self, scene):
        """Every ancestor is updated, not only the direct parent."""
        thread = a_thread(scene, scene.author)

        site_ban_remove_data(scene.moderator.id, scene.author)

        db.session.expire_all()
        assert db.session.get(PostReply, thread.parent.id).child_count == 0
        # The deleted reply's own id is left out of the update, or its count would be -1.
        assert db.session.get(PostReply, thread.child.id).child_count == 0

    def test_a_top_level_reply_touches_no_ancestor(self, scene):
        """An empty `IN` list would be a syntax error in PostgreSQL."""
        post = make_post(scene.community, scene.moderator,
                         ap_id='https://test.piefed.local/p/2')
        db.session.commit()
        reply = make_post_reply(post, scene.author, body='top level')
        db.session.commit()
        reply.path = [reply.id]
        post.reply_count = 1
        db.session.commit()

        site_ban_remove_data(scene.moderator.id, scene.author)

        db.session.expire_all()
        assert db.session.get(Post, post.id).reply_count == 0

    def test_the_posts_reply_count_comes_down_for_a_human(self, scene):
        """A person's replies count towards the total readers see. The next test shows that a bot's do not."""
        thread = a_thread(scene, scene.author)

        site_ban_remove_data(scene.moderator.id, scene.author)

        db.session.expire_all()
        assert db.session.get(Post, thread.post.id).reply_count == 1

    def test_a_bots_replies_do_not_move_the_posts_count(self, scene):
        thread = a_thread(scene, scene.author)
        scene.author.bot = True
        db.session.commit()

        site_ban_remove_data(scene.moderator.id, scene.author)

        db.session.expire_all()
        assert db.session.get(Post, thread.post.id).reply_count == 2

    def test_a_deleted_link_post_is_taken_out_of_its_cross_posts(self, scene):
        """The other copies of the link hold this post's id, and would keep showing a cross-post that is gone."""
        post = make_post(scene.community, scene.author,
                         ap_id='https://test.piefed.local/p/3')
        post.url = 'https://news.example/story'
        post.cross_posts = [999]
        db.session.commit()
        calls = []

        with patch.object(Post, 'calculate_cross_posts',
                          side_effect=lambda *args, **kwargs: calls.append(kwargs)):
            site_ban_remove_data(scene.moderator.id, scene.author)

        assert calls == [{'delete_only': True}]

    def test_a_post_with_no_link_is_not_recalculated(self, scene):
        """A post without a link, or never cross-posted, needs no recalculation, which costs a query."""
        post = make_post(scene.community, scene.author,
                         ap_id='https://test.piefed.local/p/4')
        post.url = None
        post.cross_posts = None
        db.session.commit()
        calls = []

        with patch.object(Post, 'calculate_cross_posts',
                          side_effect=lambda *args, **kwargs: calls.append(kwargs)):
            site_ban_remove_data(scene.moderator.id, scene.author)

        assert calls == []

    def test_the_accounts_own_totals_are_zeroed(self, scene):
        """A site ban removes everything the account wrote, so the totals are set to zero, not counted down."""
        a_thread(scene, scene.author)
        scene.author.post_count = 5
        scene.author.post_reply_count = 9
        db.session.commit()

        site_ban_remove_data(scene.moderator.id, scene.author)

        db.session.expire_all()
        refreshed = db.session.get(type(scene.author), scene.author.id)
        assert refreshed.post_count == 0
        assert refreshed.post_reply_count == 0


class TestTheCountersAfterACommunityBan:
    """As for a site ban, but in one community. The account's own totals are decremented, because its content elsewhere
    stays.
    """

    def test_an_ancestors_child_count_comes_down(self, scene):
        thread = a_thread(scene, scene.author)

        community_ban_remove_data(scene.moderator.id, scene.community.id, scene.author)

        db.session.expire_all()
        assert db.session.get(PostReply, thread.parent.id).child_count == 0
        assert db.session.get(PostReply, thread.child.id).child_count == 0

    def test_the_accounts_totals_are_decremented_not_zeroed(self, scene):
        a_thread(scene, scene.author)
        make_post(scene.community, scene.author,
                         ap_id='https://test.piefed.local/p/5')
        db.session.commit()
        scene.author.post_count = 5
        scene.author.post_reply_count = 9
        db.session.commit()

        community_ban_remove_data(scene.moderator.id, scene.community.id, scene.author)

        db.session.expire_all()
        refreshed = db.session.get(type(scene.author), scene.author.id)
        assert refreshed.post_count == 4
        assert refreshed.post_reply_count == 8

    def test_a_deleted_link_post_is_taken_out_of_its_cross_posts(self, scene):
        post = make_post(scene.community, scene.author,
                         ap_id='https://test.piefed.local/p/6')
        post.url = 'https://news.example/story'
        post.cross_posts = [999]
        db.session.commit()
        calls = []

        with patch.object(Post, 'calculate_cross_posts',
                          side_effect=lambda *args, **kwargs: calls.append(kwargs)):
            community_ban_remove_data(scene.moderator.id, scene.community.id,
                                      scene.author)

        assert calls == [{'delete_only': True}]

    def test_content_in_another_community_is_left_alone(self, scene):
        """The control: the function is scoped to one community, not to the account."""
        elsewhere = make_community('otherland', host='test.piefed.local')
        db.session.commit()
        make_community_member(scene.author, elsewhere)
        other_post = make_post(elsewhere, scene.author,
                               ap_id='https://test.piefed.local/p/7')
        db.session.commit()

        community_ban_remove_data(scene.moderator.id, scene.community.id, scene.author)

        db.session.expire_all()
        assert db.session.get(Post, other_post.id).deleted is False


class TestTwoWorkersMeetingANewPeer:
    """`find_instance_id` for a domain, including two workers inserting it at once."""

    def test_a_new_domain_is_inserted_and_returned(self, scene):
        instance_id = find_instance_id('brandnew.example')

        assert db.session.get(Instance, instance_id).domain == 'brandnew.example'

    def test_a_known_domain_is_not_inserted_twice(self, scene):
        first = find_instance_id(PEER)
        second = find_instance_id(PEER)

        assert first == second

    def test_a_race_between_two_workers_resolves_to_the_existing_row(self, scene):
        """`Instance.domain` is unique, so the slower worker's INSERT fails. It must answer with the other worker's id,
        or its activity is lost.
        """
        from sqlalchemy.exc import IntegrityError

        real_commit = db.session.commit
        state = {'raised': False}

        def the_other_worker_got_there_first():
            """Stand in for the other worker: its row appears just before this session's commit fails on the unique
            index.
            """
            if state['raised']:
                return real_commit()
            state['raised'] = True
            db.session.rollback()
            make_instance('racy.example')
            real_commit()
            raise IntegrityError('insert', {}, Exception('duplicate key'))

        with patch.object(db.session, 'commit',
                          side_effect=the_other_worker_got_there_first):
            answered = find_instance_id('racy.example')

        assert state['raised'] is True
        winner = db.session.query(Instance).filter_by(domain='racy.example').one()
        assert answered == winner.id
