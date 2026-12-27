"""The lines that make a cross-post mutual, the profile fields of an author who is not in the session, the format an
avatar is stored in, and downvotes from a peer that are refused.
"""
from io import BytesIO
from unittest.mock import patch

import pytest
from flask import current_app, g

from app import db
from app.models import Community, File, Post, PostReply, Site, User, UserExtraField
from tests.factories import (make_community, make_community_member, make_instance, make_post,
                             make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('lastlines')
    author = make_user(api_baseline.instance_local, 'lastlinesauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestACrossPostAppendedToAnExistingList:
    """What `Post.calculate_cross_posts` writes on the other post."""

    def test_a_post_below_the_limit_gains_the_newcomer(self, env):
        """This is what makes a cross-post mutual: the list is rendered as "also posted in". The refusal at the limit is
        in tests/test_coverage_tail_265.py.
        """
        first = make_post(env.community, env.author, ap_id='https://test.piefed.local/xp/1')
        first.url = 'https://news.example/shared-story'
        first.cross_posts = [9001]
        db.session.commit()
        second = make_post(env.community, env.author, ap_id='https://test.piefed.local/xp/2')
        second.url = 'https://news.example/shared-story'
        db.session.commit()

        second.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, first.id).cross_posts == [9001, second.id]

    def test_a_post_with_no_list_yet_is_given_one(self, env):
        """The column starts NULL, so the first cross-post has to create the list."""
        first = make_post(env.community, env.author, ap_id='https://test.piefed.local/xp/3')
        first.url = 'https://news.example/another-story'
        first.cross_posts = None
        db.session.commit()
        second = make_post(env.community, env.author, ap_id='https://test.piefed.local/xp/4')
        second.url = 'https://news.example/another-story'
        db.session.commit()

        second.calculate_cross_posts()
        db.session.commit()

        db.session.expire_all()
        assert db.session.get(Post, first.id).cross_posts == [second.id]


class TestAnActorThatIsNotInASession:
    """An archived thread is rendered from temporary `User` objects that are in no session. `extra_fields` is a dynamic
    relationship, which such an object reads as empty without raising, so `user_view` must read the fields from the
    attached row.
    """

    def test_extra_fields_are_read_for_a_temporary_author(self, env):
        """The temporary author carries the real id and little else."""
        from app.api.alpha.views import user_view

        env.author.extra_fields.append(UserExtraField(label='Pronouns', text='they/them'))
        db.session.commit()
        ghost = User()
        ghost.id = env.author.id
        ghost.user_name = env.author.user_name
        ghost.title = env.author.title
        ghost.created = env.author.created
        ghost.instance_id = env.author.instance_id
        ghost.ap_profile_id = env.author.ap_profile_id

        view = user_view(ghost, variant=1)

        assert [field['label'] for field in view['extra_fields']] == ['Pronouns']

    def test_extra_fields_are_read_for_an_attached_user(self, env):
        from app.api.alpha.views import user_view

        env.author.extra_fields.append(UserExtraField(label='Pronouns', text='they/them'))
        db.session.commit()

        view = user_view(env.author, variant=1)

        assert [field['label'] for field in view['extra_fields']] == ['Pronouns']

    def test_an_account_with_no_extra_fields_publishes_an_empty_list(self, env):
        """The key is always there, so a client need not test for it."""
        from app.api.alpha.views import user_view

        view = user_view(env.author, variant=1)

        assert view['extra_fields'] == []


class TestAnIconFormatWithNoRule:
    """The format `make_image_sizes_async` keeps or chooses for an avatar."""

    def _run(self, env, filename, content, content_type='image/png'):
        """Resize one stored image, with the fetch answered from `content`, and remove what was written to disk."""
        import os

        import httpx

        from app.shared.post_images import make_image_sizes_async

        image = File(source_url=f'https://peer.example/{filename}')
        db.session.add(image)
        db.session.commit()
        with patch('app.shared.post_images.get_request',
                   return_value=httpx.Response(200, content=content,
                                               headers={'content-type': content_type})):
            make_image_sizes_async(image.id, 40, 250, 'users', False)
        db.session.expire_all()
        stored = db.session.get(File, image.id)
        for path in (stored.file_path, stored.thumbnail_path):
            if path and not path.startswith('http') and os.path.exists(path):
                os.unlink(path)
        return stored

    def _png_bytes(self):
        from PIL import Image as PILImage

        buffer = BytesIO()
        PILImage.new('RGB', (400, 300), (10, 120, 200)).save(buffer, format='PNG')
        return buffer.getvalue()

    def test_an_extension_with_no_rule_is_written_as_png(self, env):
        """Avatars and community images keep their format instead of being converted. PNG is the fallback because it is
        lossless.
        """
        # The extension comes from the response's content type, not from the url, and TIFF is a type with no rule.
        stored = self._run(env, 'avatar.tiff', self._png_bytes(),
                           content_type='image/tiff')

        assert stored.file_path is not None
        assert stored.file_path.endswith('.png')
        assert stored.thumbnail_path.endswith('.png')

    def test_a_png_stays_a_png(self, env):
        """Without this, the test above would pass if everything became PNG."""
        stored = self._run(env, 'avatar.png', self._png_bytes())

        assert stored.file_path.endswith('.png')

    def test_a_webp_is_preserved(self, env):
        """Another format that is kept."""
        from PIL import Image as PILImage

        buffer = BytesIO()
        PILImage.new('RGB', (400, 300), (10, 120, 200)).save(buffer, format='WEBP')
        stored = self._run(env, 'avatar.webp', buffer.getvalue(),
                           content_type='image/webp')

        assert stored.file_path.endswith('.webp')


class TestADownvoteThisInstanceWillNotApply:
    """`process_downvote` ignores a Dislike it may not apply. The score decides what every reader sees first, so nothing
    may move it by going around the community's settings or the vote quota.
    """

    @pytest.fixture
    def voted(self, env):
        voter = make_user(env.baseline.instance_remote, 'downvoter')
        voter.ap_profile_id = 'https://remote.piefed.test/u/downvoter'
        db.session.commit()
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/dv/1')
        db.session.commit()
        env.voter = voter
        env.post = post
        return env

    def _dislike(self, voted, monkeypatch):
        from app.activitypub import routes as ap_routes

        logged = []
        monkeypatch.setattr(ap_routes, 'log_incoming_ap',
                            lambda id, t, r, saved, message=None, session=None:
                            logged.append((r, message)))
        ap_routes.process_downvote(voted.voter, False,
                                   {'id': 'https://remote.piefed.test/activities/dislike/1',
                                    'type': 'Dislike',
                                    'object': voted.post.ap_id}, False)
        return logged

    def test_a_community_that_forbids_downvotes_is_refused(self, voted, monkeypatch):
        """The reason is logged, so the vote does not vanish in silence."""
        voted.community.downvote_accept_mode = 4  # nobody
        db.session.commit()
        before = voted.post.down_votes

        logged = self._dislike(voted, monkeypatch)

        db.session.expire_all()
        assert db.session.get(Post, voted.post.id).down_votes == before
        assert logged[-1][1] == 'Cannot downvote this'

    def test_a_voter_over_the_daily_quota_is_refused(self, voted, monkeypatch):
        """The quota stops one account from burying a community's posts. This check is separate from the one above, with
        the same message.
        """
        # The count must be below the quota, so -1 refuses the first vote.
        monkeypatch.setitem(current_app.config, 'VOTE_QUOTA', -1)
        before = voted.post.down_votes

        logged = self._dislike(voted, monkeypatch)

        db.session.expire_all()
        assert db.session.get(Post, voted.post.id).down_votes == before
        assert logged[-1][1] == 'Cannot downvote this'

    def test_an_allowed_downvote_moves_the_score(self, voted, monkeypatch):
        """The control for the two refusals."""
        logged = self._dislike(voted, monkeypatch)

        db.session.expire_all()
        assert db.session.get(Post, voted.post.id).down_votes == 1
        assert logged[-1][1] is None

