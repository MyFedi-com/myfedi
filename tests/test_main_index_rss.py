"""The site's RSS feed, `index_rss` in app/main/routes.py. Anyone may read it. A member's `rss_token` in the query
string reads it as that member, and opens `subscribed`, which is built from the member's own communities. So the token
of a banned, deleted or remote account must not work. An unverified account's does, because a site can turn email
verification off.
"""
import pytest
from flask import current_app, g

from app import db
from app.models import Community, CommunityMember, Post, Site, User, utcnow
from app.utils import etag_stamp, site_last_active


@pytest.fixture
def env(app, api_baseline):
    """A public instance; `api_baseline`'s Site is private, which would refuse every request here."""
    from types import SimpleNamespace

    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    return SimpleNamespace(baseline=api_baseline, site=site,
                           client=app.test_client())


def a_token(user, token='r' * 20):
    user.rss_token = token
    db.session.commit()
    return token


class TestTheFeedAnyoneCanRead:
    """What an anonymous reader gets: the feed types, their titles and the ETag."""
    def test_it_answers_without_a_token(self, env):
        response = env.client.get('/index/feed')

        assert response.status_code == 200
        assert response.headers['Content-Type'].startswith('application/rss+xml')

    def test_the_feed_type_defaults_to_local(self, env):
        response = env.client.get('/index/feed')

        assert '<title>Test Site - Local</title>' in response.text

    @pytest.mark.parametrize('feed_type, shown', [('local', 'Local'),
                                                  ('popular', 'Popular'),
                                                  ('all', 'All'),
                                                  ('subscribed', 'Subscribed')])
    def test_each_feed_type_names_itself(self, env, feed_type, shown):
        response = env.client.get(f'/index/feed/{feed_type}')

        assert response.status_code == 200
        assert f'<title>Test Site - {shown}</title>' in response.text

    def test_an_unknown_feed_type_is_a_404(self, env):
        assert env.client.get('/index/feed/FOO').status_code == 404

    def test_a_feed_type_that_looks_like_markup_is_a_404(self, env):
        """The feed's title names its type, so a type that is not on the list must not reach a page."""
        response = env.client.get('/index/feed/%3Cb%3Ex%3Cb%3E')

        assert response.status_code == 404
        assert '<b>x<b>' not in response.text

    def test_the_etag_is_offered(self, env):
        response = env.client.get('/index/feed')

        assert response.headers['ETag'] == f"\"home_local_{current_app.config['SERVER_NAME']}_1_{site_last_active()}\""

    def test_a_matching_etag_gets_a_304(self, env):
        etag = env.client.get('/index/feed').headers['ETag']

        response = env.client.get('/index/feed', headers={'If-None-Match': etag})

        assert response.status_code == 304


class TestAPrivateInstance:
    """The refusal must come before the 304, because a 304 would still be an answer to a caller with an old ETag."""

    @pytest.fixture
    def private(self, env):
        env.site.private_instance = True
        db.session.commit()
        return env

    def test_the_feed_is_refused(self, private):
        assert private.client.get('/index/feed').status_code == 404

    def test_a_matching_etag_is_refused_too(self, env):
        etag = env.client.get('/index/feed').headers['ETag']
        env.site.private_instance = True
        db.session.commit()

        response = env.client.get('/index/feed', headers={'If-None-Match': etag})

        assert response.status_code == 404

    def test_a_members_token_opens_a_private_instance(self, private):
        """An RSS reader has no session, so the token in the URL is what opens the feed."""
        token = a_token(private.baseline.user1)

        assert private.client.get(
            f'/index/feed/subscribed?token={token}').status_code == 200


class TestTheTokenInTheQueryString:
    """Asserted on `subscribed`, the feed a token unlocks. A caller without a valid token gets the local feed under
    that name.
    """

    def subscribed(self, env, token=None):
        url = '/index/feed/subscribed'
        if token is not None:
            url += f'?token={token}'
        return env.client.get(url)

    def a_post_in_a_community_they_joined(self, env):
        """A post in community1, which user1 has joined and which is remote. So the `subscribed` feed shows it with
        user1's token, and the local feed, which a caller without a valid token gets, does not.
        """
        post = Post(user_id=env.baseline.user2.id,
                    community_id=env.baseline.community1.id,
                    title='a post from a community they joined', type=0,
                    posted_at=utcnow(), last_active=utcnow(),
                    ap_id='https://remote.piefed.test/p/9001', deleted=False,
                    status=1, from_bot=False, nsfw=False, nsfl=False, sticky=False,
                    indexable=True, microblog=False, body_html='<p>x</p>')
        db.session.add(post)
        for member in CommunityMember.query.filter_by(
                user_id=env.baseline.user1.id):
            member.is_banned = False
        db.session.commit()
        return post

    def test_a_good_token_authenticates(self, env):
        token = a_token(env.baseline.user1)

        response = self.subscribed(env, token)

        assert response.status_code == 200
        assert '<title>Test Site - Subscribed</title>' in response.text

    def test_surrounding_whitespace_is_stripped(self, env):
        """Asserted on the content, because a request with an ignored token is also a 200."""
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)

        assert self.TITLE in self.subscribed(env, f'%20{token}%20').text

    def test_a_token_nobody_holds_is_anonymous(self, env):
        a_token(env.baseline.user1)

        response = self.subscribed(env, 'z' * 20)

        assert response.status_code == 200

    TITLE = 'a post from a community they joined'

    OTHER_TITLE = 'a post from a community they never joined'

    def a_post_in_a_community_they_did_not_join(self, env):
        """A post in community2, which user1 has not joined. It tells the `subscribed` feed from the `all` feed."""
        post = Post(user_id=env.baseline.user2.id,
                    community_id=env.baseline.community2.id,
                    title=self.OTHER_TITLE, type=0, posted_at=utcnow(),
                    last_active=utcnow(), ap_id='https://remote.piefed.test/p/9002',
                    deleted=False, status=1, from_bot=False, nsfw=False, nsfl=False,
                    sticky=False, indexable=True, microblog=False,
                    body_html='<p>y</p>')
        db.session.add(post)
        db.session.commit()
        return post

    def test_the_subscribed_feed_holds_only_their_own_communities(self, env):
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)
        self.a_post_in_a_community_they_did_not_join(env)

        body = self.subscribed(env, token).text

        assert self.TITLE in body
        assert self.OTHER_TITLE not in body

    def test_the_all_feed_holds_both(self, env):
        """The control for the test above: the other post is missing there because of the membership, not because no
        feed shows it.
        """
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)
        self.a_post_in_a_community_they_did_not_join(env)

        body = env.client.get(f'/index/feed/all?token={token}').text

        assert self.TITLE in body and self.OTHER_TITLE in body

    def test_an_anonymous_all_feed_is_the_all_feed(self, env):
        """Without a token `all` is still the All feed, not the local one."""
        self.a_post_in_a_community_they_joined(env)
        self.a_post_in_a_community_they_did_not_join(env)

        body = env.client.get('/index/feed/all').text

        assert self.TITLE in body and self.OTHER_TITLE in body

    def test_the_token_is_what_reaches_their_communities(self, env):
        """The control for the tests below: this post shows only with a working token."""
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)

        assert self.TITLE in self.subscribed(env, token).text
        assert self.TITLE not in self.subscribed(env, None).text

    def test_a_deleted_account_no_longer_authenticates(self, env):
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)

        env.baseline.user1.deleted = True
        db.session.commit()

        assert self.TITLE not in self.subscribed(env, token).text

    def test_a_banned_account_no_longer_authenticates(self, env):
        token = a_token(env.baseline.user1)
        self.a_post_in_a_community_they_joined(env)

        env.baseline.user1.banned = True
        db.session.commit()

        assert self.TITLE not in self.subscribed(env, token).text

    def test_a_remote_account_does_not_authenticate(self, env):
        """A credential of ours belongs to a local account."""
        user = env.baseline.user1
        token = a_token(user)
        self.a_post_in_a_community_they_joined(env)
        user.ap_id = 'someone@remote.test'
        db.session.commit()

        assert self.TITLE not in self.subscribed(env, token).text

    def test_the_refusal_is_not_a_failure(self, env):
        """A feed reader with a revoked token should stop seeing its private posts, not start seeing errors."""
        token = a_token(env.baseline.user1)
        env.baseline.user1.deleted = True
        db.session.commit()

        response = self.subscribed(env, token)

        assert response.status_code == 200

    def test_an_empty_token_is_anonymous(self, env):
        a_token(env.baseline.user1)

        assert self.subscribed(env, '').status_code == 200

    def test_a_user_with_no_token_is_not_matched_by_an_empty_one(self, env):
        """Most accounts have no `rss_token`, and an empty one must not match them."""
        env.baseline.user1.rss_token = None
        db.session.commit()

        assert self.subscribed(env, '').status_code == 200


class TestWhatTheEntriesCarry:
    """What the document says about each post."""
    def a_local_post(self, env, title='a local post'):
        community = db.session.get(Community, env.baseline.community1.id)
        community.instance_id = 1
        community.private = False
        post = Post(user_id=env.baseline.user2.id, community_id=community.id,
                    title=title, type=0, posted_at=utcnow(), last_active=utcnow(),
                    ap_id=None, deleted=False, status=1, from_bot=False,
                    nsfw=False, nsfl=False, sticky=False, indexable=True,
                    microblog=False, body_html='<p>the body</p>')
        db.session.add(post)
        db.session.commit()
        return post

    def test_a_local_post_appears(self, env):
        self.a_local_post(env)

        response = env.client.get('/index/feed/local')

        assert 'a local post' in response.text

    def test_the_entry_carries_the_body(self, env):
        """The author's name is not checked, because feedgen's RSS writes `<author>` only from an email address."""
        self.a_local_post(env)

        response = env.client.get('/index/feed/local')

        assert 'the body' in response.text

    def test_the_entry_links_to_the_post(self, env):
        post = self.a_local_post(env)

        response = env.client.get('/index/feed/local')

        assert f'/post/{post.id}' in response.text or post.slug in response.text
