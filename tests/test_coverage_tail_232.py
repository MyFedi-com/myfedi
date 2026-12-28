"""Parts of app/main/routes.py: /find_voters, an admin's tool that reports the accounts whose recent downvotes are
identical; what the front page shows by default: its filter, its length and its fragment view; and the warning
/communities gives an unverified account.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import Site
from tests.conftest import forget_login
from tests.factories import (grant_permission, make_community, make_community_member,
                             make_post, make_post_vote, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline,
                           anonymous=app.test_client())


def signed_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


class TestTheVoteRingFinder:

    @pytest.fixture
    def seeded(self, env):
        admin = make_user(env.baseline.instance_local, 'voteadmin', local=True)
        admin.verified = True
        admin.private_key = 'x'
        grant_permission(admin, 'change instance settings')
        community = make_community('votingland')
        author = make_user(env.baseline.instance_local, 'voteauthor', local=True)
        make_community_member(author, community)
        db.session.commit()
        posts = [make_post(community, author, ap_id=f'https://test.piefed.local/v/{n}',
                           title=f'post {n}') for n in range(12)]
        db.session.commit()
        env.admin = admin
        env.client = signed_in_client(env.app, admin)
        env.posts = posts
        env.community = community
        return env

    def downvoter(self, env, name, posts):
        user = make_user(env.baseline.instance_local, name, local=True)
        db.session.commit()
        for post in posts:
            make_post_vote(user, post, -1.0)
        return user

    def test_two_accounts_downvoting_the_same_posts_are_reported_together(self, seeded):
        """Eleven shared downvotes are over the threshold of ten. An admin acts on the answer, so it must name both."""
        first = self.downvoter(seeded, 'ringmember1', seeded.posts[:11])
        second = self.downvoter(seeded, 'ringmember2', seeded.posts[:11])

        body = seeded.client.get('/find_voters').get_data(as_text=True)

        assert str(first.id) in body
        assert str(second.id) in body

    def test_accounts_downvoting_different_posts_are_not_reported(self, seeded):
        """Both are over the threshold. Only the overlap is missing."""
        lonely = self.downvoter(seeded, 'lonelyvoter', seeded.posts[:11])
        other = self.downvoter(seeded, 'othervoter', seeded.posts[1:12])

        body = seeded.client.get('/find_voters').get_data(as_text=True)

        assert str(lonely.id) not in body
        assert str(other.id) not in body

    def test_an_account_with_ten_downvotes_is_below_the_threshold(self, seeded):
        first = self.downvoter(seeded, 'tenvoter1', seeded.posts[:10])
        second = self.downvoter(seeded, 'tenvoter2', seeded.posts[:10])

        below = seeded.client.get('/find_voters').get_data(as_text=True)

        make_post_vote(first, seeded.posts[10], -1.0)
        make_post_vote(second, seeded.posts[10], -1.0)

        above = seeded.client.get('/find_voters').get_data(as_text=True)

        assert str(first.id) not in below
        assert str(first.id) in above
        assert str(second.id) in above

    def test_upvotes_are_not_counted(self, seeded):
        """Two people who upvote the same posts like the same things. They are not a ring."""
        first = make_user(seeded.baseline.instance_local, 'fanclub1', local=True)
        second = make_user(seeded.baseline.instance_local, 'fanclub2', local=True)
        db.session.commit()
        for post in seeded.posts[:11]:
            make_post_vote(first, post, 1.0)
            make_post_vote(second, post, 1.0)

        body = seeded.client.get('/find_voters').get_data(as_text=True)

        assert str(first.id) not in body
        assert str(second.id) not in body

    def test_three_accounts_with_one_list_are_reported_as_one_group(self, seeded):
        ids = [self.downvoter(seeded, f'trio{n}', seeded.posts[:11]).id for n in range(3)]

        body = seeded.client.get('/find_voters').get_data(as_text=True)

        for user_id in ids:
            assert str(user_id) in body

    def test_an_ordinary_account_is_refused(self, seeded):
        """The answer says how other people vote."""
        first = self.downvoter(seeded, 'ringmember1', seeded.posts[:11])
        second = self.downvoter(seeded, 'ringmember2', seeded.posts[:11])
        ordinary = make_user(seeded.baseline.instance_local, 'nosytester', local=True)
        ordinary.verified = True
        db.session.commit()

        response = signed_in_client(seeded.app, ordinary).get('/find_voters')

        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']
        # a redirect that still carried the report in its body would pass on the status alone
        assert str(first.id) not in response.get_data(as_text=True)
        assert str(second.id) not in response.get_data(as_text=True)

    def test_a_signed_out_visitor_is_sent_to_the_login_page(self, seeded):
        response = seeded.anonymous.get('/find_voters')

        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']


class TestWhatTheFrontPageDefaultsTo:

    def test_an_anonymous_visitor_is_never_given_the_subscribed_filter(self, env):
        """A visitor has joined nothing. Without the change to "popular" the page would still load, but with the posts
        of every community. The unpopular community tells the two apart.
        """
        env.site.default_filter = 'subscribed'
        author = make_user(env.baseline.instance_local, 'filterauthor', local=True)
        popular = make_community('everyoneshere')
        popular.show_popular = True
        unpopular = make_community('nobodyshere')
        unpopular.show_popular = False
        make_community_member(author, popular)
        db.session.commit()
        make_post(popular, author, ap_id='https://test.piefed.local/pf/1',
                  title='a popular post')
        make_post(unpopular, author, ap_id='https://test.piefed.local/pf/2',
                  title='an unpopular post')
        db.session.commit()

        response = env.anonymous.get('/')

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert 'a popular post' in body
        assert 'an unpopular post' not in body

    def test_a_site_with_no_default_filter_falls_back_by_viewer(self, env):
        """`Site.default_filter` is nullable: popular for a visitor, subscribed for an account. The community the reader
        joined is not a popular one, so each page shows the one post that the other lacks.
        """
        env.site.default_filter = None
        db.session.commit()
        author = make_user(env.baseline.instance_local, 'defaultauthor', local=True)
        reader = make_user(env.baseline.instance_local, 'defaultreader', local=True)
        reader.verified = True
        reader.default_filter = None
        popular, joined = make_community('everyoneshere'), make_community('mineonly')
        popular.show_popular, joined.show_popular = True, False
        make_community_member(reader, joined)
        db.session.commit()
        make_post(popular, author, ap_id='https://test.piefed.local/pf/1', title='a popular post')
        make_post(joined, author, ap_id='https://test.piefed.local/pf/2', title='a joined post')
        db.session.commit()

        anonymous = env.anonymous.get('/').get_data(as_text=True)
        forget_login()
        signed_in = signed_in_client(env.app, reader).get('/').get_data(as_text=True)

        assert 'a popular post' in anonymous and 'a joined post' not in anonymous
        assert 'a joined post' in signed_in and 'a popular post' not in signed_in

    @pytest.fixture
    def a_long_list(self, env):
        author = make_user(env.baseline.instance_local, 'listauthor', local=True)
        community = make_community('longlist')
        make_community_member(author, community)
        db.session.commit()
        for n in range(8):
            make_post(community, author, ap_id=f'https://test.piefed.local/l/{n}',
                      title=f'listed post {n}')
        db.session.commit()
        return env

    def _shown(self, body):
        return [n for n in range(8) if f'listed post {n}' in body]

    def test_a_shorter_page_length_preference_is_honoured(self, a_long_list):
        """The feed is /home/hot/all, because an account's default is "subscribed", and one that has joined nothing
        would see no posts at all.
        """
        reader = make_user(a_long_list.baseline.instance_local, 'shortpages', local=True)
        reader.verified = True
        reader.page_length = 5
        db.session.commit()

        body = signed_in_client(a_long_list.app, reader).get(
            '/home/hot/all').get_data(as_text=True)

        assert len(self._shown(body)) == 5

    def test_the_preference_cannot_lengthen_the_page(self, a_long_list, monkeypatch):
        """The preference can only shorten the page: the instance's length is the limit."""
        monkeypatch.setitem(a_long_list.app.config, 'PAGE_LENGTH', 3)
        reader = make_user(a_long_list.baseline.instance_local, 'greedypages', local=True)
        reader.verified = True
        reader.page_length = 5
        db.session.commit()

        body = signed_in_client(a_long_list.app, reader).get(
            '/home/hot/all').get_data(as_text=True)

        assert len(self._shown(body)) == 3

    def test_an_account_with_no_preference_gets_the_instance_page_length(self,
                                                                        a_long_list,
                                                                        monkeypatch):
        """The column is nullable, and None cannot be compared with the page length."""
        monkeypatch.setitem(a_long_list.app.config, 'PAGE_LENGTH', 4)
        reader = make_user(a_long_list.baseline.instance_local, 'nopreference', local=True)
        reader.verified = True
        reader.page_length = None
        db.session.commit()

        body = signed_in_client(a_long_list.app, reader).get(
            '/home/hot/all').get_data(as_text=True)

        assert len(self._shown(body)) == 4

    def test_the_fragment_view_returns_only_the_posts(self, env):
        """The infinite-scroll script appends the answer to the page, so it must not carry a document of its own."""
        community = make_community('fragmentland')
        author = make_user(env.baseline.instance_local, 'fragmentauthor', local=True)
        make_community_member(author, community)
        db.session.commit()
        make_post(community, author, ap_id='https://test.piefed.local/f/1',
                  title='a fragment post')
        db.session.commit()

        full = env.anonymous.get('/')
        fragment = env.anonymous.get('/?fragment=1')

        assert fragment.status_code == 200
        assert 'a fragment post' in fragment.get_data(as_text=True)
        assert '<!doctype html>' not in fragment.get_data(as_text=True).lower()
        assert '<!doctype html>' in full.get_data(as_text=True).lower()


class TestTheVerificationWarning:
    """The warning is all that tells an account that its email address is still unconfirmed."""

    def test_an_unverified_account_is_told_to_check_its_inbox(self, env):
        reader = make_user(env.baseline.instance_local, 'unverified', local=True)
        reader.verified = False
        db.session.commit()

        body = signed_in_client(env.app, reader).get('/communities').get_data(as_text=True)

        assert 'verify your account' in body

    def test_a_verified_account_is_not(self, env):
        reader = make_user(env.baseline.instance_local, 'verified', local=True)
        reader.verified = True
        db.session.commit()

        body = signed_in_client(env.app, reader).get('/communities').get_data(as_text=True)

        assert 'verify your account' not in body

    def test_an_anonymous_visitor_is_not_either(self, env):
        """The anonymous user has no `verified` attribute."""
        body = env.anonymous.get('/communities').get_data(as_text=True)

        assert 'verify your account' not in body
