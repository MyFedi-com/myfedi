"""What the shared post and reply actions do with an id nobody holds. The ones tested here answer 404 instead of failing
on `None`, except vote_for_reply for an API caller, which raises NoResultFound. Some callers resolve the id first, but
the functions in app/shared/post.py and app/shared/reply.py must not depend on that.
"""
import pytest
from flask import g
from werkzeug.exceptions import NotFound

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import Site

MISSING = 999999


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """The two modules under test, with user1 as `current_user` on their SRC_WEB branch."""
    from types import SimpleNamespace

    import app.shared.post as shared_post
    import app.shared.reply as shared_reply

    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    monkeypatch.setattr(shared_post, 'current_user', api_baseline.user1,
                        raising=False)
    monkeypatch.setattr(shared_reply, 'current_user', api_baseline.user1,
                        raising=False)
    return SimpleNamespace(baseline=api_baseline, post=shared_post,
                           reply=shared_reply)


class TestThePostActions:
    def test_vote_for_post(self, env):
        with pytest.raises(NotFound):
            env.post.vote_for_post(MISSING, 'upvote', True, None, SRC_WEB)

    def test_delete_post(self, env):
        with pytest.raises(NotFound):
            env.post.delete_post(MISSING, False, SRC_WEB, None)

    def test_restore_post(self, env):
        with pytest.raises(NotFound):
            env.post.restore_post(MISSING, SRC_WEB, None)

    def test_lock_post(self, env):
        with pytest.raises(NotFound):
            env.post.lock_post(MISSING, True, SRC_WEB, None)

    def test_sticky_post(self, env):
        with pytest.raises(NotFound):
            env.post.sticky_post(MISSING, True, SRC_WEB, None)

    def test_hide_post(self, env):
        with pytest.raises(NotFound):
            env.post.hide_post(MISSING, True, SRC_WEB, None)

    def test_move_post(self, env):
        with pytest.raises(NotFound):
            env.post.move_post(MISSING, env.baseline.community1.id, SRC_WEB, None)

    def test_mod_remove_post(self, env):
        with pytest.raises(NotFound):
            env.post.mod_remove_post(MISSING, 'spam', SRC_WEB, None)

    def test_mod_restore_post(self, env):
        with pytest.raises(NotFound):
            env.post.mod_restore_post(MISSING, 'mistake', SRC_WEB, None)

    def test_vote_for_post_on_the_api_branch(self, env, monkeypatch):
        """The post is resolved before `authorise_api_user` is reached, so the invalid token never matters."""
        with pytest.raises(NotFound):
            env.post.vote_for_post(MISSING, 'upvote', True, None, SRC_API,
                                   'Bearer nonsense')


class TestTheReplyActions:
    """The reply actions, called the same way."""

    def test_lock_post_reply(self, env):
        with pytest.raises(NotFound):
            env.reply.lock_post_reply(MISSING, True, SRC_WEB, None)

    def test_set_collapse_post_reply(self, env):
        with pytest.raises(NotFound):
            env.reply.set_collapse_post_reply(MISSING, True, SRC_WEB, None)

    def test_choose_answer(self, env):
        with pytest.raises(NotFound):
            env.reply.choose_answer(MISSING, SRC_WEB)

    def test_unchoose_answer(self, env):
        with pytest.raises(NotFound):
            env.reply.unchoose_answer(MISSING, SRC_WEB)

    def test_vote_for_reply_on_the_api_branch(self, env):
        """This one uses `.one()`, so it raises NoResultFound rather than NotFound. Asserted to make a change of that
        answer a deliberate one.
        """
        from sqlalchemy.orm.exc import NoResultFound

        with pytest.raises(NoResultFound):
            env.reply.vote_for_reply(MISSING, 'upvote', True, None, SRC_API,
                                     'Bearer nonsense')


class TestARealSubjectStillWorks:
    def test_hiding_a_post_that_exists(self, env):
        from app.models import Post

        post = db.session.get(Post, env.baseline.post1.id)

        env.post.hide_post(post.id, True, SRC_WEB, None)

        assert db.session.execute(
            db.text('SELECT count(*) FROM hidden_posts WHERE hidden_post_id = :id '
                    'AND user_id = :user'),
            {'id': post.id, 'user': env.baseline.user1.id}).scalar() == 1

    def test_collapsing_a_reply_that_exists(self, app, env):
        """`flash()` on the SRC_WEB path needs a request context. The missing-row tests do without one because
        `abort(404)` comes first.
        """
        from app.models import PostReply

        reply = db.session.get(PostReply, env.baseline.reply1.id)
        reply.community.user_id = env.baseline.user1.id
        db.session.commit()

        with app.test_request_context():
            env.reply.set_collapse_post_reply(reply.id, True, SRC_WEB, None)

        db.session.refresh(reply)
        assert reply.collapsible is True


class TestThePropertyForBothFiles:
    """Scans the source of both files, so a new unguarded lookup by id fails here."""

    def test_every_resolved_post_or_reply_is_guarded(self):
        import re
        from pathlib import Path

        bare = re.compile(r'= db\.session\.get\((?:Post|PostReply), '
                          r'(?:post_id|reply_id|post_reply_id)\)\s*$')
        offenders = []
        for name in ('app/shared/post.py', 'app/shared/reply.py'):
            for number, line in enumerate(
                    Path(name).read_text(encoding='utf8').splitlines(), 1):
                if bare.search(line):
                    offenders.append(f'{name}:{number}: {line.strip()}')

        assert offenders == [], (
            'these resolve a post or reply id and do not guard the result: '
            + '; '.join(offenders))
