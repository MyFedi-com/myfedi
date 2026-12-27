"""`User` helpers in `app/models.py`: which files `delete_dependencies` removes with an account and which it keeps
because somebody else uses them, the registration row, the attitude score, and how an account names itself
(`lemmy_link`, `followers_url`, `instance_domain` and others).
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import (File, Post, PostReply, Site, User, UserRegistration, user_file,
                        utcnow)
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_post_reply_vote,
                             make_post_vote, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('deleteland')
    author = make_user(api_baseline.instance_local, 'leaving', local=True)
    other = make_user(api_baseline.instance_local, 'staying', local=True)
    db.session.commit()
    make_community_member(author, community)
    return SimpleNamespace(app=app, community=community, author=author, other=other,
                           baseline=api_baseline)


@pytest.fixture
def no_disk(monkeypatch):
    """Record which files would be deleted, without touching the disk or the CDN."""
    deleted = []
    monkeypatch.setattr(File, 'delete_from_disk',
                        lambda self, *args, **kwargs: deleted.append(self.source_url))
    return deleted


def an_upload(env, user, url):
    """A File the account uploaded, linked through the `user_file` table."""
    row = File(source_url=url)
    db.session.add(row)
    db.session.commit()
    db.session.execute(user_file.insert().values(user_id=user.id, file_id=row.id))
    db.session.commit()
    return row


class TestWhichFilesSurviveAnAccountDeletion:
    """The files `User.delete_dependencies` deletes, and those it keeps because another row uses them."""

    def test_an_image_only_this_account_uploaded_is_deleted(self, env, no_disk):
        """The control: nothing else refers to the image."""
        upload = an_upload(env, env.author, 'https://test.piefed.local/mine.png')

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == [upload.source_url]

    def test_an_image_another_account_uses_as_an_avatar_is_kept(self, env, no_disk):
        """Deleting it would blank the other profile, and `avatar_id` is a foreign key, so it would also abort the whole
        deletion half way.
        """
        shared = an_upload(env, env.author, 'https://test.piefed.local/shared.png')
        env.other.avatar_id = shared.id
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == []

    def test_an_image_another_account_uses_as_a_cover_is_kept_too(self, env, no_disk):
        """A separate column from the avatar."""
        shared = an_upload(env, env.author, 'https://test.piefed.local/shared.png')
        env.other.cover_id = shared.id
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == []

    def test_an_image_another_account_uploaded_too_is_kept(self, env, no_disk):
        """The other account may still show it in a post."""
        shared = an_upload(env, env.author, 'https://test.piefed.local/shared.png')
        db.session.execute(user_file.insert().values(user_id=env.other.id,
                                                    file_id=shared.id))
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == []

    def test_an_association_cannot_outlive_its_file(self, env, no_disk):
        """`user_file.file_id` is a foreign key, so the cleanup never meets an association without a File."""
        upload = an_upload(env, env.author, 'https://test.piefed.local/gone.png')
        file_id = upload.id
        db.session.execute(
            db.text('DELETE FROM user_file WHERE file_id = :id'), {'id': file_id})
        db.session.delete(upload)
        db.session.commit()

        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            db.session.execute(user_file.insert().values(user_id=env.author.id,
                                                        file_id=file_id))
            db.session.commit()
        db.session.rollback()

    def test_a_profile_image_with_no_upload_row_is_still_reference_counted(self, env,
                                                                          no_disk):
        """A profile image with no `user_file` row takes a different path from an upload, with its own check for other
        users.
        """
        shared = File(source_url='https://test.piefed.local/profile-only.png')
        db.session.add(shared)
        db.session.commit()
        env.author.avatar_id = shared.id
        env.other.avatar_id = shared.id
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == []

    def test_a_profile_image_somebody_else_uploaded_is_kept(self, env, no_disk):
        """The file belongs to the other account's upload, not to this profile."""
        shared = File(source_url='https://test.piefed.local/theirs.png')
        db.session.add(shared)
        db.session.commit()
        db.session.execute(user_file.insert().values(user_id=env.other.id,
                                                    file_id=shared.id))
        env.author.avatar_id = shared.id
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert no_disk == []

    def test_the_accounts_own_avatar_is_unlinked_first(self, env, no_disk):
        """The account's own references are cleared before the uploads are checked, or its avatar would count as a use
        of itself.
        """
        avatar = an_upload(env, env.author, 'https://test.piefed.local/avatar.png')
        env.author.avatar_id = avatar.id
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert avatar.source_url in no_disk


class TestAPendingApplication:
    """What an account's deletion does to its registration request."""

    def test_a_registration_awaiting_review_is_removed_with_the_account(self, env):
        """Otherwise the admin's queue would list an account that no longer exists."""
        db.session.add(UserRegistration(user_id=env.author.id, answer='because',
                                        status=0))
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert UserRegistration.query.filter_by(user_id=env.author.id).count() == 0

    def test_an_approved_registration_is_left_alone(self, env):
        """It records a decision an admin made."""
        db.session.add(UserRegistration(user_id=env.author.id, answer='because',
                                        status=1, approved_at=utcnow()))
        db.session.commit()

        env.author.delete_dependencies()
        db.session.commit()

        assert UserRegistration.query.filter_by(user_id=env.author.id).count() == 1


class TestAnAccountsAttitude:
    """`recalculate_attitude` is upvotes minus downvotes over the total. Under ten votes it is None, because so few say
    nothing about the account.
    """

    @pytest.fixture
    def seeded(self, env):
        post = make_post(env.community, env.other,
                         ap_id='https://test.piefed.local/a/1')
        db.session.commit()
        env.post = post
        env.replies = []
        for n in range(12):
            reply = make_post_reply(post, env.other, body=f'reply {n}')
            db.session.commit()
            env.replies.append(reply)
        return env

    def test_an_account_with_too_few_votes_has_no_attitude(self, seeded):
        for reply in seeded.replies[:9]:
            make_post_reply_vote(seeded.author, reply, -1.0)
        db.session.commit()

        seeded.author.recalculate_attitude()
        db.session.commit()

        assert seeded.author.attitude is None

    def test_an_account_that_only_downvotes_scores_minus_one(self, seeded):
        for reply in seeded.replies[:10]:
            make_post_reply_vote(seeded.author, reply, -1.0)
        db.session.commit()

        seeded.author.recalculate_attitude()
        db.session.commit()

        assert seeded.author.attitude == pytest.approx(-1.0)

    def test_an_account_that_only_upvotes_scores_one(self, seeded):
        for reply in seeded.replies[:10]:
            make_post_reply_vote(seeded.author, reply, 1.0)
        db.session.commit()

        seeded.author.recalculate_attitude()
        db.session.commit()

        assert seeded.author.attitude == pytest.approx(1.0)

    def test_an_even_split_scores_zero(self, seeded):
        for reply in seeded.replies[:6]:
            make_post_reply_vote(seeded.author, reply, 1.0)
        for reply in seeded.replies[6:12]:
            make_post_reply_vote(seeded.author, reply, -1.0)
        db.session.commit()

        seeded.author.recalculate_attitude()
        db.session.commit()

        assert seeded.author.attitude == pytest.approx(0.0)

    def test_votes_on_posts_count_as_well_as_on_replies(self, seeded):
        """Post votes and reply votes are counted by separate queries."""
        posts = [make_post(seeded.community, seeded.other,
                           ap_id=f'https://test.piefed.local/a/{n + 2}')
                 for n in range(10)]
        db.session.commit()
        for post in posts:
            make_post_vote(seeded.author, post, 1.0)
        db.session.commit()

        seeded.author.recalculate_attitude()
        db.session.commit()

        assert seeded.author.attitude == pytest.approx(1.0)


class TestHowAnAccountNamesItself:
    """The handles and urls a `User` gives for itself, local and remote."""

    def test_a_local_account_is_named_with_this_instances_domain(self, env):
        """A local account has no `ap_id` to read the host from."""
        assert env.author.lemmy_link() == \
            f"{env.author.user_name}@{env.app.config['SERVER_NAME']}"

    def test_a_remote_accounts_handle_is_lower_cased(self, env):
        """The handle is the lookup key for a mention."""
        peer = make_instance('handle.example')
        remote = make_user(peer, 'Somebody')
        remote.ap_id = 'Somebody@Handle.Example'
        db.session.commit()

        assert remote.lemmy_link() == 'somebody@handle.example'

    def test_a_remote_accounts_link_keeps_its_case(self, env):
        """This is the form shown to readers, so it is not lower-cased as `lemmy_link()` is."""
        peer = make_instance('handle.example')
        remote = make_user(peer, 'Somebody')
        remote.ap_id = 'Somebody@Handle.Example'
        db.session.commit()

        assert remote.link() == 'Somebody@Handle.Example'
        assert env.author.link() == env.author.user_name

    def test_a_followers_url_falls_back_to_the_public_url(self, env):
        """`ap_followers_url` is optional in an actor document."""
        env.author.ap_followers_url = None
        db.session.commit()

        assert env.author.followers_url() == env.author.public_url() + '/followers'

    def test_a_recorded_followers_url_is_used_as_given(self, env):
        """A peer may put the collection anywhere."""
        env.author.ap_followers_url = 'https://peer.example/u/leaving/subscribers'
        db.session.commit()

        assert env.author.followers_url() == \
            'https://peer.example/u/leaving/subscribers'

    def test_a_local_account_reports_this_instances_domain(self, env):
        env.author.ap_domain = None
        db.session.commit()

        assert env.author.instance_domain() == env.app.config['SERVER_NAME']

    def test_a_remote_account_with_no_recorded_domain_uses_its_instance_row(self, env):
        peer = make_instance('domain.example')
        remote = make_user(peer, 'faraway')
        remote.ap_id = 'faraway@domain.example'
        remote.ap_profile_id = 'https://domain.example/u/faraway'
        remote.ap_domain = None
        db.session.commit()

        assert remote.instance_domain() == 'domain.example'

    def test_a_recorded_domain_wins_over_both(self, env):
        peer = make_instance('domain.example')
        remote = make_user(peer, 'faraway')
        remote.ap_id = 'faraway@domain.example'
        remote.ap_domain = 'vanity.example'
        db.session.commit()

        assert remote.instance_domain() == 'vanity.example'

    @pytest.mark.parametrize('email,expected', [
        ('someone@example.com', 'example.com'),
        ('someone@mail.example.com', 'mail.example.com'),
    ])
    def test_the_email_domain_is_the_part_after_the_at(self, env, email, expected):
        env.author.email = email
        db.session.commit()

        assert env.author.email_domain() == expected
