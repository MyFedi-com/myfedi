"""Who counts as a reply for a community's counters: whatever creating a reply adds, deleting it takes away.

`new_reply` counts a bot's reply only against its author, not in the post's or the community's reply counts. The
author's own delete (`delete_reply`) and a Delete arriving from the author's server (`delete_post_or_comment`) must keep
the same rule, or a community's count drifts, below zero where bots are busy. tests/test_ap_moderation.py holds the
federated path's other tests.
"""
import pytest
from flask import g

from app import db
from app.constants import SRC_WEB
from app.models import Community, Post, PostReply, Site, User, utcnow
from app.shared.new_content import new_reply
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_user)

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
AUTHOR = 'https://remote.test/u/replier'


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """A remote author with a post in a community, with every reply counter at zero."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('counted')
    author = make_user(api_baseline.instance_remote, 'replier')
    author.ap_id = 'replier@remote.test'
    author.ap_profile_id = AUTHOR
    author.ap_public_url = AUTHOR
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://remote.test/p/counted')
    post.reply_count = 0
    post.reply_count_cross_posted = 0
    community.post_reply_count = 0
    author.post_reply_count = 0
    db.session.commit()
    return SimpleNamespace(community=community, author=author, post=post,
                           baseline=api_baseline)


def counters(env):
    """The post's, the community's and the author's reply counts, reread from the database."""
    for row in (env.post, env.community, env.author):
        db.session.refresh(row)
    return (env.post.reply_count, env.community.post_reply_count,
            env.author.post_reply_count)


def a_reply_through_new(env, body='a reply'):
    """A reply made through `new_reply`, which sets the counters."""
    request_json = {'id': 'https://remote.test/c/1', 'type': 'Create',
                    'to': [PUBLIC],
                    'object': {'id': f'https://remote.test/r/{abs(hash(body)) % 99999}',
                               'type': 'Note', 'attributedTo': AUTHOR,
                               'to': [PUBLIC], 'inReplyTo': env.post.ap_id,
                               'content': f'<p>{body}</p>'}}
    return new_reply(env.author, env.post, in_reply_to=None, body=body,
                         body_html=f'<p>{body}</p>', notify_author=False,
                         language_id=None, distinguished=False, answer=None,
                         request_json=request_json)


class TestWhatCreatingAReplyCounts:
    """What `new_reply` adds for a human and for a bot."""

    def test_a_human_reply_counts_everywhere(self, env):
        a_reply_through_new(env)

        assert counters(env) == (1, 1, 1)

    def test_a_bot_reply_counts_only_against_its_author(self, env):
        env.author.bot = True
        db.session.commit()

        a_reply_through_new(env)

        assert counters(env) == (0, 0, 1)

    def test_two_bot_replies_still_count_only_against_their_author(self, env):
        env.author.bot = True
        db.session.commit()

        a_reply_through_new(env, body='one')
        a_reply_through_new(env, body='two')

        assert counters(env) == (0, 0, 2)


class TestTheAuthorDeletingTheirOwn:
    """`delete_reply`, the local path."""

    def delete(self, env, reply, monkeypatch):
        import app.shared.reply as shared_reply

        monkeypatch.setattr(shared_reply, 'current_user', env.author,
                            raising=False)
        shared_reply.delete_reply(reply.id, src=SRC_WEB, auth=None)

    def test_a_human_reply_gives_back_what_it_took(self, env, monkeypatch):
        reply = a_reply_through_new(env)
        assert counters(env) == (1, 1, 1)

        self.delete(env, reply, monkeypatch)

        assert counters(env) == (0, 0, 0)

    def test_a_bot_reply_gives_back_only_its_author_count(self, env, monkeypatch):
        env.author.bot = True
        db.session.commit()
        reply = a_reply_through_new(env)
        assert counters(env) == (0, 0, 1)

        self.delete(env, reply, monkeypatch)

        assert counters(env) == (0, 0, 0)


class TestTheDeleteThatArrivesFromThePeer:
    """`delete_post_or_comment` and `restore_post_or_comment`, the federated path."""

    def delete(self, env, reply):
        from app.activitypub.util import delete_post_or_comment

        delete_post_or_comment(env.author, reply, False,
                               {'id': 'https://remote.test/activities/delete/1'}, '')

    def restore(self, env, reply):
        from app.activitypub.util import restore_post_or_comment

        restore_post_or_comment(env.author, reply, False,
                                {'id': 'https://remote.test/activities/undo/1'}, '')

    def test_a_human_reply_gives_back_what_it_took(self, env):
        reply = a_reply_through_new(env)
        assert counters(env) == (1, 1, 1)

        self.delete(env, reply)

        assert counters(env) == (0, 0, 0)

    def test_a_bot_reply_gives_back_only_its_author_count(self, env):
        env.author.bot = True
        db.session.commit()
        reply = a_reply_through_new(env)
        assert counters(env) == (0, 0, 1)

        self.delete(env, reply)

        assert counters(env) == (0, 0, 0)

    def test_three_bot_replies_deleted_leave_the_community_at_zero(self, env):
        """One reply too many taken off per delete would show here as a negative count."""
        env.author.bot = True
        db.session.commit()
        replies = [a_reply_through_new(env, body=f'bot {index}')
                   for index in range(3)]
        assert counters(env) == (0, 0, 3)

        for reply in replies:
            self.delete(env, reply)

        assert counters(env) == (0, 0, 0)

    def test_a_bot_reply_round_trips(self, env):
        env.author.bot = True
        db.session.commit()
        reply = a_reply_through_new(env)

        self.delete(env, reply)
        self.restore(env, reply)

        assert counters(env) == (0, 0, 1)

    def test_a_human_reply_round_trips(self, env):
        reply = a_reply_through_new(env)

        self.delete(env, reply)
        self.restore(env, reply)

        assert counters(env) == (1, 1, 1)


class TestTheCrossPostedFloor:
    """The federated delete floors `reply_count_cross_posted` at zero instead of matching what was added: `new_reply`
    recomputes that count from the cross-post set and never increments it.
    """

    def test_it_does_not_go_below_zero(self, env):
        reply = make_post_reply(env.post, env.author)
        env.post.reply_count = 1
        env.post.reply_count_cross_posted = 0
        db.session.commit()

        from app.activitypub.util import delete_post_or_comment

        delete_post_or_comment(env.author, reply, False,
                               {'id': 'https://remote.test/activities/delete/2'}, '')

        db.session.refresh(env.post)
        assert env.post.reply_count_cross_posted == 0

    def test_a_non_zero_value_still_comes_down(self, env):
        reply = make_post_reply(env.post, env.author)
        env.post.reply_count = 4
        env.post.reply_count_cross_posted = 9
        db.session.commit()

        from app.activitypub.util import delete_post_or_comment

        delete_post_or_comment(env.author, reply, False,
                               {'id': 'https://remote.test/activities/delete/3'}, '')

        db.session.refresh(env.post)
        assert env.post.reply_count_cross_posted == 8
