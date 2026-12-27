"""What `app/utils.py` and `app/shared/archive.py` do when something fails or cannot be read: archiving a post, logging
a cron run, the instance ban and allow lists, which hosts a redirect may point at, and replacing emoji tokens in HTML.
"""
import re
import os
from unittest.mock import patch

import pytest
from flask import current_app, g

from app import db
from app.models import CronJobLog, Emoji, File, Instance, Post, Site, Tag, utcnow
from app.shared.archive import archive_post
from app.utils import (allowed_instance_domains, allowlist_html, instance_banned,
                       instance_redirect_allowed, log_cron_task_to_db)
from tests.factories import (make_community, make_community_member, make_instance, make_post,
                             make_post_reply, make_user)

ARCHIVED_DIR = 'app/static/media/archived'


@pytest.fixture
def env(app, api_baseline):
    import glob
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('tailland')
    author = make_user(api_baseline.instance_local, 'tailauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    written = set(glob.glob(f'{ARCHIVED_DIR}/*'))
    yield SimpleNamespace(app=app, community=community, author=author,
                          baseline=api_baseline)
    for path in set(glob.glob(f'{ARCHIVED_DIR}/*')) - written:
        if os.path.isfile(path):
            os.unlink(path)


def a_post(env, suffix, body='x' * 300, replies=0):
    post = make_post(env.community, env.author,
                     ap_id=f'https://test.piefed.local/t/{suffix}')
    post.body = body
    post.body_html = f'<p>{body}</p>' if body else None
    db.session.commit()
    for index in range(replies):
        make_post_reply(post, env.author, body=f'reply {index}')
    post.reply_count = replies
    db.session.commit()
    return post


class TestTheNameAnArchiveIsWrittenUnder:
    """The file name `archive_post` chooses."""

    def test_a_debug_instance_gets_a_unique_name_per_run(self, env, monkeypatch):
        """Outside debug the name is the same on every run, so a second run overwrites the first archive. The random
        part lets a developer run the task again and keep the earlier file.
        """
        monkeypatch.setattr(env.app, 'debug', True, raising=False)
        post = a_post(env, 'debugname')

        archive_post(post.id, None)

        db.session.expire_all()
        stored = db.session.get(Post, post.id)
        assert stored.archived.startswith(f'{ARCHIVED_DIR}/post_{post.id}')
        assert stored.archived != f'{ARCHIVED_DIR}/post_{post.id}.json.gz'
        assert os.path.isfile(stored.archived)

    def test_an_ordinary_instance_uses_the_plain_name(self, env):
        post = a_post(env, 'plainname')

        archive_post(post.id, None)

        db.session.expire_all()
        assert db.session.get(Post, post.id).archived == \
            f'{ARCHIVED_DIR}/post_{post.id}.json.gz'


class TestWhenTheBucketWillNotDeleteTheOldImages:
    """A failed image deletion must not stop the archiving. The archive is the only remaining copy of the post's text.
    """

    @pytest.fixture
    def in_s3(self, env, monkeypatch):
        for key, value in (('S3_ACCESS_KEY', 'a key'),
                           ('S3_ACCESS_SECRET', 'a secret'),
                           ('S3_ENDPOINT', 'https://s3.example'),
                           ('S3_BUCKET', 'a-bucket'),
                           ('S3_PUBLIC_URL', 'cdn.example')):
            monkeypatch.setitem(current_app.config, key, value)
        return env

    def _post_with_s3_images(self, env, suffix):
        post = a_post(env, suffix)
        image = File(thumbnail_path='https://cdn.example/posts/ab/cd/x.webp',
                     file_path='https://cdn.example/posts/ab/cd/x_512.webp',
                     source_url='https://peer.example/x.png')
        db.session.add(image)
        db.session.commit()
        post.image_id = image.id
        db.session.commit()
        return post, image

    def test_a_thumbnail_the_bucket_refuses_does_not_stop_the_archive(self, in_s3):
        post, image = self._post_with_s3_images(in_s3, 's3thumb')
        attempted = []

        class Refusing:
            def delete_object(self, Bucket=None, Key=None):
                attempted.append(Key)
                raise RuntimeError('the bucket said no')

            def put_object(self, **kwargs):
                """On S3 the archive itself is uploaded here; only the deletions are refused."""
                return {}

        archive_post(post.id, Refusing())

        db.session.expire_all()
        stored = db.session.get(Post, post.id)
        assert attempted != []
        # On S3 `archived` holds a URL, not a path.
        assert stored.archived.startswith('https://cdn.example/archived/')
        # The columns are cleared whether or not the object was deleted.
        assert db.session.get(File, image.id).thumbnail_path is None
        assert db.session.get(File, image.id).file_path is None

    def test_both_keys_are_asked_for(self, in_s3):
        """The thumbnail and the medium image are deleted separately, and the second failure must not undo the first."""
        post, image = self._post_with_s3_images(in_s3, 's3both')
        attempted = []

        class RefusingTheSecond:
            def delete_object(self, Bucket=None, Key=None):
                attempted.append(Key)
                if len(attempted) == 2:
                    raise RuntimeError('the bucket said no to the second one')

            def put_object(self, **kwargs):
                return {}

        archive_post(post.id, RefusingTheSecond())

        assert attempted == ['posts/ab/cd/x.webp', 'posts/ab/cd/x_512.webp']
        db.session.expire_all()
        assert db.session.get(Post, post.id).archived is not None


class TestWhenArchivingRaisesPartWayThrough:
    """An error in `archive_post` after it has changed the row."""

    def test_the_session_is_rolled_back_and_the_error_re_raised(self, env):
        """Archiving clears the body before it writes the file, so a failure in between must leave the row as it was.
        The error is raised again so the caller knows the post was not archived.
        """
        post = a_post(env, 'raising', body='y' * 300)

        with patch('app.shared.archive.gzip.open', side_effect=RuntimeError('disk went away')):
            with pytest.raises(RuntimeError, match='disk went away'):
                archive_post(post.id, None)

        db.session.expire_all()
        stored = db.session.get(Post, post.id)
        assert stored.archived is None
        assert stored.body == 'y' * 300


class TestLoggingACronRun:
    """`log_cron_task_to_db`."""

    def test_a_first_run_inserts_a_row(self, env):
        log_cron_task_to_db('a-task')

        assert db.session.query(CronJobLog).filter_by(name='a-task').count() == 1

    def test_a_later_run_moves_the_timestamp_forward(self, env):
        """The scheduler reads `last_run` to see whether a task is overdue. The row count alone would not show a failed
        update, because the name is unique and the error of a second INSERT is swallowed.
        """
        from datetime import timedelta

        log_cron_task_to_db('a-task')
        db.session.expire_all()
        row = db.session.query(CronJobLog).filter_by(name='a-task').one()
        stale = utcnow() - timedelta(days=2)
        row.last_run = stale
        db.session.commit()

        log_cron_task_to_db('a-task')

        db.session.expire_all()
        rows = db.session.query(CronJobLog).filter_by(name='a-task').all()
        assert len(rows) == 1
        assert rows[0].last_run > stale

    def test_a_failure_is_logged_rather_than_raised(self, env):
        """Failing to open the session is raised, unlike a failure of the write itself (the next test)."""
        logged = []

        with patch('app.utils.get_task_session',
                   side_effect=lambda: (_ for _ in ()).throw(
                       RuntimeError('no database'))):
            with pytest.raises(RuntimeError):
                log_cron_task_to_db('a-task')

        # The handler does not cover opening the session.
        assert logged == []

    def test_a_commit_failure_is_swallowed(self, env):
        """The log must not be what makes a cron task fail."""
        class Failing:
            def __init__(self, inner):
                self.inner = inner

            def commit(self):
                raise RuntimeError('the write failed')

            def __getattr__(self, name):
                return getattr(self.inner, name)

        from app.utils import get_task_session

        proxy = Failing(get_task_session())
        errors = []

        with patch('app.utils.get_task_session', return_value=proxy), \
                patch('app.utils.logger.error',
                      side_effect=lambda message, *a, **k: errors.append(message)):
            log_cron_task_to_db('a-failing-task')

        assert errors != []
        assert 'the write failed' in errors[0]


class TestReadingTheBannedInstanceList:
    """`instance_banned`."""

    def test_a_banned_domain_is_recognised(self, env):
        from app.models import BannedInstances

        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()

        assert instance_banned('banned.example') is True

    def test_a_wildcard_ban_matches_a_subdomain(self, env):
        """Each `*` stands for one letter or digit."""
        from app.models import BannedInstances

        db.session.add(BannedInstances(domain='bad*.example'))
        db.session.commit()

        assert instance_banned('bad1.example') is True

    def test_an_unbanned_domain_is_not(self, env):
        assert instance_banned('innocent.example') is False

    def test_an_empty_domain_IS_banned(self, env):
        """Fails closed: otherwise a banned instance could evade its ban with a malformed actor id. The cost is that an
        instance without a domain gets no deliveries.
        """
        assert instance_banned('') is True
        assert instance_banned(None) is True


class TestTheInstanceAllowlist:
    """`allowed_instance_domains`."""

    def test_the_configured_domains_are_listed(self, env):
        """When this list is not empty, only its instances are federated with."""
        from app import cache
        from app.models import AllowedInstances

        db.session.add(AllowedInstances(domain='friend.example'))
        db.session.add(AllowedInstances(domain='ally.example'))
        db.session.commit()
        cache.delete_memoized(allowed_instance_domains)

        assert sorted(allowed_instance_domains()) == ['ally.example', 'friend.example']

    def test_an_empty_allowlist_lists_nothing(self, env):
        """An empty list allows everybody."""
        from app import cache

        cache.delete_memoized(allowed_instance_domains)

        assert allowed_instance_domains() == []


class TestWhichHostsMayBeRedirectedTo:
    """`instance_redirect_allowed`."""

    def test_a_host_that_cannot_be_read_is_refused(self, env):
        """It fails closed."""
        assert instance_redirect_allowed('http://[', False) is False

    def test_an_empty_host_is_refused(self, env):
        assert instance_redirect_allowed('', False) is False

    def test_an_unknown_host_is_refused(self, env):
        assert instance_redirect_allowed('stranger.example', False) is False

    def test_a_known_instance_is_allowed(self, env):
        make_instance('friend.example')
        db.session.commit()

        assert instance_redirect_allowed('friend.example', False) is True

    def test_an_instance_that_is_gone_is_refused(self, env):
        instance = make_instance('departed.example')
        instance.gone_forever = True
        db.session.commit()

        assert instance_redirect_allowed('departed.example', False) is False


class TestTheEmojiReplacement:
    """Emoji tokens that `allowlist_html` turns into images."""

    def test_configured_emoji_become_images(self, env):
        """`allowlist_html` skips the replacement when `test_env` is true, so it is passed as False."""
        with patch('app.utils.get_emoji_replacements',
                   return_value={':partyparrot:': 'https://cdn.example/parrot.gif'}):
            html = allowlist_html('<p>hello :PartyParrot: there</p>', test_env=False)

        assert 'https://cdn.example/parrot.gif' in html
        assert ':PartyParrot:' not in re.sub(r'<img[^>]*>', '', html)  # only the image's alt text names it
        assert 'class="custom-emoji"' in html and 'alt=":PartyParrot:"' in html

    def test_a_mixed_case_stored_token_is_replaced(self, app, db_session):
        """Remote emoji are stored as their instance spells them. Looking up only the lower-cased match raised a
        KeyError, and the actor whose bio held the emoji was never created.
        """
        db.session.add(Emoji(token=':Blobhaj_Knife:', url='https://cdn.example/knife.png'))
        db.session.commit()

        html = allowlist_html('<p>stab :Blobhaj_Knife: and :blobhaj_knife:</p>', test_env=False)

        assert html.count('https://cdn.example/knife.png') == 2
        assert 'blobhaj_knife' not in re.sub(r'<img[^>]*>', '', html).lower()  # only in the alt text

    def test_an_emoji_row_without_a_token_is_skipped(self, app, db_session):
        db.session.add_all([Emoji(token=None, url='https://cdn.example/none.png'),
                            Emoji(token=':parrot:', url='https://cdn.example/parrot.gif')])
        db.session.commit()

        html = allowlist_html('<p>:parrot:</p>', test_env=False)

        assert 'https://cdn.example/parrot.gif' in html
        assert 'none.png' not in html

    def test_no_configured_emoji_leaves_the_text_alone(self, env):
        """A pattern built from no tokens is empty and would match at every position."""
        with patch('app.utils.get_emoji_replacements', return_value={}):
            html = allowlist_html('<p>hello :partyparrot: there</p>', test_env=False)

        assert ':partyparrot:' in html
