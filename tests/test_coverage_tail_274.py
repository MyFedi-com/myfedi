"""Small answers across `app/models.py`, `app/shared/` and the topic and feed routes: a 404 for an unknown topic or
feed, an upload with no file, publishing a flair, creating a feed from a pasted `/f/` url, the active user counts, and
finding a post by its slug.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.models import Community, File, Post, Site, Topic, User
from tests.factories import (make_community, make_community_member, make_instance, make_local_feed, make_post,
                             make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('finalland')
    author = make_user(api_baseline.instance_local, 'finalauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestAskingForSomethingThatIsNotThere:
    """What a member sees for a topic or feed that is not here. They sign in because `check_anoobis` sends an anonymous
    visitor to the proof-of-work challenge, which would hide the answer.
    """

    @pytest.fixture
    def client(self, env):
        client = env.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(env.author.id)
            session['_fresh'] = True
        return client

    def test_an_unknown_topic_is_a_404(self, env, client):
        """Without the refusal the page would render with no topic and answer 500, which says the instance is broken."""
        db.session.add(Topic(name='Here', machine_name='here'))
        db.session.commit()

        assert client.get('/topic/here').status_code == 200
        assert client.get('/topic/no-such-topic-at-all').status_code == 404

    def test_an_unknown_feed_is_a_404(self, env, client):
        make_local_feed('here', public=True, user=env.author)

        assert client.get('/f/here').status_code == 200
        assert client.get('/f/no-such-feed-at-all').status_code == 404

    def test_a_topic_that_exists_is_a_page(self, env, client):
        """The control: a real path is a page."""
        from app.models import Topic

        topic = Topic(name='A Real Topic', machine_name='a-real-topic', num_communities=0)
        db.session.add(topic)
        db.session.commit()

        response = client.get('/topic/a-real-topic')

        assert response.status_code == 200


class TestAnUploadThatProducedNoUrl:
    """`process_upload` ends with a check that it has a url. That check cannot fire, because every path that gets there
    has set one, so what is tested is the refusal that does.
    """

    def test_an_upload_with_no_file_raises_before_that_guard(self, env):
        """Raised before anything is written."""
        from werkzeug.datastructures import FileStorage

        from app.shared.upload import process_upload

        with pytest.raises(Exception, match='file not uploaded'):
            process_upload(FileStorage(filename='', stream=None), env.author)


class TestPublishingAFlairWithNoId:
    """`comm_flair_ap_format`."""

    def test_a_flair_whose_id_cannot_be_derived_is_not_published(self, env):
        """Peers match a flair by its id, so one published without an id could never be updated or removed."""
        from app.shared.community import comm_flair_ap_format
        from tests.factories import make_community_flair

        flair = make_community_flair(env.community, 'Spoilers')
        flair.ap_id = None
        db.session.commit()

        with patch.object(type(flair), 'get_ap_id', return_value=None):
            assert comm_flair_ap_format(flair) is None

    def test_a_flair_with_a_derivable_id_is_published(self, env):
        from app.shared.community import comm_flair_ap_format
        from tests.factories import make_community_flair

        flair = make_community_flair(env.community, 'Spoilers')
        db.session.commit()

        published = comm_flair_ap_format(flair)

        assert published['type'] == 'CommunityPostTag'
        assert published['preferredUsername'] == 'Spoilers'
        assert published['id']


# The form needs at least one community, one per line. An invalid form would re-render a template that uses
# `form.csrf_token`, which does not exist while WTF_CSRF_ENABLED is False, and fail as a Jinja error.
COMMUNITIES = '!finalland@test.piefed.local'


class TestAFeedUrlSomebodyPasted:
    """The prefix is removed inside `apply_feed_url_rules`, before the rules that would refuse a slash. The create, copy
    and edit forms share it.
    """

    def _signed_in(self, env):
        """A signed-in client and a CSRF token. The token is made in one request context, and its raw value is written
        into the client's session.
        """
        from flask import session as flask_session
        from flask_wtf.csrf import generate_csrf

        client = env.app.test_client()
        env.author.verified = True
        env.author.private_key = '-----BEGIN PRIVATE KEY-----x'
        db.session.commit()
        with env.app.test_request_context():
            token = generate_csrf()
            raw = flask_session['csrf_token']
        with client.session_transaction() as session:
            session['_user_id'] = str(env.author.id)
            session['_fresh'] = True
            session['csrf_token'] = raw
        return client, token

    def test_a_plain_feed_name_is_accepted(self, env):
        from app.models import Feed

        client, token = self._signed_in(env)

        client.post('/feed/new', data={
            'csrf_token': token, 'title': 'Plain Feed', 'url': 'plain_feed',
            'description': '', 'parent_feed_id': 0,
            'communities': COMMUNITIES,
            'public': 'y', 'submit': 'Save'}, follow_redirects=False)

        assert db.session.query(Feed).filter_by(name='plain_feed').count() == 1

    def test_a_pasted_url_has_its_prefix_stripped(self, env):
        """The feed is named for what follows `/f/`."""
        from app.models import Feed

        client, token = self._signed_in(env)

        client.post('/feed/new', data={
            'csrf_token': token, 'title': 'Pasted Feed', 'url': '/f/pasted_feed',
            'description': '', 'parent_feed_id': 0,
            'communities': COMMUNITIES,
            'public': 'y', 'submit': 'Save'}, follow_redirects=False)

        assert db.session.query(Feed).filter_by(name='pasted_feed').count() == 1


class TestTheActiveUserCounts:
    """The counts are published in nodeinfo and shown on the about page. Each method delegates to a counter with its own
    window, so a wrong delegation misreports the instance's size.
    """

    def test_each_reader_delegates_to_its_own_window(self, env):
        from app import local_only

        site = db.session.get(Site, 1)
        with patch.object(local_only, 'active_day', return_value=11), \
                patch.object(local_only, 'active_week', return_value=22), \
                patch.object(local_only, 'active_month', return_value=33), \
                patch.object(local_only, 'active_half_year', return_value=44):
            assert site.active_daily() == 11
            assert site.active_weekly() == 22
            assert site.active_monthly() == 33
            assert site.active_6monthly() == 44

    def test_the_counts_are_real_numbers_without_the_doubles(self, env):
        """The test above replaces the counters, so this one runs their SQL. One account falls inside each window and
        one outside them all, days clear of every edge, so the date of the run does not matter.
        """
        from app.models import utcnow

        site = db.session.get(Site, 1)

        def counts():
            return (site.active_daily(), site.active_weekly(), site.active_monthly(),
                    site.active_6monthly())

        before = counts()
        for name, days in (('seen_today', 0), ('seen_3_days_ago', 3), ('seen_20_days_ago', 20),
                           ('seen_90_days_ago', 90), ('seen_300_days_ago', 300)):
            make_user(env.baseline.instance_local, name, local=True).last_seen = \
                utcnow() - timedelta(days=days)
        db.session.commit()

        assert tuple(after - earlier for after, earlier in zip(counts(), before)) == (1, 2, 3, 4)


class TestTwoSmallPostReaders:
    """`Post.get_by_slug` and `Post.url_domain`."""

    def test_a_post_is_found_by_its_slug(self, env):
        """This is how a friendly url finds its post."""
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/sl/1')
        post.slug = 'a-findable-slug'
        db.session.commit()

        assert Post.get_by_slug('a-findable-slug').id == post.id
        assert Post.get_by_slug('no-such-slug') is None

    def test_a_posts_url_domain_is_its_host(self, env):
        """The scheme and host alone: the path is dropped, and so is a query string that looks like a domain."""
        post = make_post(env.community, env.author, ap_id='https://test.piefed.local/sl/2')
        post.url = 'https://news.example/section/story?utm_source=elsewhere.example'
        db.session.commit()

        assert post.url_domain() == 'https://news.example/'
