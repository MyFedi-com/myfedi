"""Resolving the id in a peer's activity to a row here, in `app/activitypub/util.py`: `find_reply_parent` for what a
reply answers, and `find_liked_object` for what a vote is about.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import cache, db
from app.activitypub.util import (find_liked_object, find_reply_parent,
                                  _find_liked_object_id)
from app.models import Post, PostReply, Site
from tests.factories import (make_community, make_community_member, make_post,
                             make_post_reply, make_user)


@pytest.fixture
def real_cache(app, monkeypatch):
    """A working cache for `_find_liked_object_id`, which is memoized; the test config's NullCache would never hit."""
    from cachelib import SimpleCache

    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    return cache


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('replyland')
    author = make_user(api_baseline.instance_local, 'replyauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://peer.example/post/1')
    db.session.commit()
    reply = make_post_reply(post, author, body='the parent reply')
    reply.ap_id = 'https://peer.example/comment/1'
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author, post=post,
                           reply=reply, baseline=api_baseline)


class TestWhatAnIncomingReplyRepliesTo:
    """The answer is `(post_id, parent_comment_id, root_id)`. A `comment` or `post` in the URL only picks which lookup
    runs first: the fallback tries both, so removing a hint would change no answer.
    """

    def test_a_comment_url_resolves_to_the_comment_and_its_post(self, env):
        post_id, parent_id, root_id = find_reply_parent(env.reply.ap_id)

        assert post_id == env.post.id
        assert parent_id == env.reply.id
        assert root_id == env.reply.root_id

    def test_a_reply_to_a_nested_comment_carries_the_thread_root(self, env):
        """A nested comment is used because a top-level comment's `root_id` is NULL, which a helper that dropped the
        value would also give.
        """
        nested = make_post_reply(env.post, env.author, body='a nested reply')
        nested.ap_id = 'https://peer.example/comment/2'
        nested.parent_id = env.reply.id
        nested.root_id = env.reply.id
        db.session.commit()

        post_id, parent_id, root_id = find_reply_parent(nested.ap_id)

        assert post_id == env.post.id
        assert parent_id == nested.id
        assert root_id == env.reply.id

    def test_the_fallback_carries_the_thread_root_too(self, env):
        """The url holds no `comment`, so the fallback resolves it, with its own copy of the assignment."""
        nested = make_post_reply(env.post, env.author, body='a nested reply')
        nested.ap_id = 'https://peer.example/objects/3'
        nested.parent_id = env.reply.id
        nested.root_id = env.reply.id
        db.session.commit()

        post_id, parent_id, root_id = find_reply_parent(nested.ap_id)

        assert post_id == env.post.id
        assert parent_id == nested.id
        assert root_id == env.reply.id

    def test_a_post_url_resolves_to_the_post_with_no_parent(self, env):
        post_id, parent_id, root_id = find_reply_parent(env.post.ap_id)

        assert post_id == env.post.id
        assert parent_id is None
        assert root_id is None

    def test_a_comment_url_the_hint_cannot_resolve_falls_back(self, env):
        """NodeBB's comment URLs contain `/post/`, so the hint points at the wrong table."""
        env.reply.ap_id = 'https://nodebb.example/post/1/2'
        db.session.commit()

        post_id, parent_id, root_id = find_reply_parent(env.reply.ap_id)

        assert parent_id == env.reply.id
        assert post_id == env.post.id

    def test_a_url_with_no_hint_at_all_is_tried_both_ways(self, env):
        env.post.ap_id = 'https://peer.example/x/1'
        db.session.commit()

        post_id, parent_id, _root = find_reply_parent('https://peer.example/x/1')

        assert post_id == env.post.id
        assert parent_id is None

    def test_a_url_naming_nothing_resolves_to_nothing(self, env):
        """An ordinary event: a reply whose parent never reached this instance."""
        assert find_reply_parent('https://peer.example/comment/nothing') == \
            (None, None, None)


class TestWhatAVoteIsAVoteOn:
    """`find_liked_object`: which post or reply an activity's object id names."""

    def test_a_comment_id_resolves_to_the_comment(self, env, real_cache):
        assert find_liked_object(env.reply.ap_id).id == env.reply.id

    def test_a_post_id_resolves_to_the_post(self, env, real_cache):
        assert find_liked_object(env.post.ap_id).id == env.post.id

    def test_a_post_id_that_looks_like_neither_is_still_found(self, env, real_cache):
        env.post.ap_id = 'https://peer.example/objects/1'
        db.session.commit()
        cache.delete_memoized(_find_liked_object_id)

        assert find_liked_object('https://peer.example/objects/1').id == env.post.id

    def test_a_comment_whose_url_has_no_hint_is_found_by_the_second_lookup(self, env,
                                                                          real_cache):
        """For peers with a flat URL scheme."""
        env.reply.ap_id = 'https://peer.example/objects/2'
        db.session.commit()
        cache.delete_memoized(_find_liked_object_id)

        found = find_liked_object('https://peer.example/objects/2')

        assert isinstance(found, PostReply)
        assert found.id == env.reply.id

    def test_an_id_that_is_not_a_string_is_refused(self, env, real_cache):
        """An Undo's inner object id is whatever the peer sent."""
        assert find_liked_object(None) is None
        assert find_liked_object({'id': 'https://peer.example/post/1'}) is None
        assert find_liked_object(42) is None

    def test_an_archived_post_cannot_be_voted_on(self, env, real_cache):
        """The archiving happens after the id was cached, so the cached path has to check too."""
        find_liked_object(env.post.ap_id)  # fill the cache

        env.post.archived = True
        db.session.commit()

        assert find_liked_object(env.post.ap_id) is None

    def test_an_archived_post_is_refused_on_the_uncached_path_too(self, env, real_cache):
        """Either check alone would refuse it; the one inside `_find_liked_object_id` also avoids caching the id."""
        env.post.archived = True
        db.session.commit()
        cache.delete_memoized(_find_liked_object_id)

        assert find_liked_object(env.post.ap_id) is None

    def test_an_archived_comment_is_still_found(self, env, real_cache):
        """Only `Post` has `archived`, so a vote on a comment is still recorded."""
        env.reply.ap_id = 'https://peer.example/comment/1'
        db.session.commit()

        assert find_liked_object(env.reply.ap_id).id == env.reply.id

    def test_an_id_nobody_holds_resolves_to_nothing(self, env, real_cache):
        assert find_liked_object('https://peer.example/comment/nothing') is None

    def test_the_lookup_is_cached_by_id_and_type(self, env, real_cache):
        """The cache holds an `(id, type)` tuple, not a model, which redis could not serialise. Deleting the row behind
        it proves the cache is read: the id still comes back, and the object does not.
        """
        assert _find_liked_object_id(env.post.ap_id) == (env.post.id, 'Post')

        post_id = env.post.id
        db.session.query(PostReply).filter_by(post_id=post_id).delete()
        db.session.query(Post).filter_by(id=post_id).delete()
        db.session.commit()

        assert _find_liked_object_id(env.post.ap_id) == (post_id, 'Post')
        assert find_liked_object(env.post.ap_id) is None
