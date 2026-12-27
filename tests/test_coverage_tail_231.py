"""The site's RSS feeds (`index_rss`): which communities' posts each feed type lists, for an anonymous reader and for
the holder of a token, and the fields of the feed and its entries. tests/test_main_index_rss.py covers the token
itself.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import Community, CommunityMember, Post, Site
from tests.factories import make_community, make_community_member, make_post, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    # a private instance answers 404 without a token
    site.private_instance = False
    g.site = site
    reader = make_user(api_baseline.instance_local, 'feedreader', local=True)
    reader.verified = True
    reader.private_key = 'x'
    reader.rss_token = 'r' * 20
    db.session.commit()
    return SimpleNamespace(app=app, client=app.test_client(), site=site, reader=reader,
                           baseline=api_baseline, token=reader.rss_token)


def a_private_community(name='innercircle'):
    community = make_community(name)
    community.private = True
    community.instance_id = 1
    db.session.commit()
    return community


def a_post_in(community, author, title, **kwargs):
    post = make_post(community, author, ap_id=f'https://test.piefed.local/p/{title}',
                     title=title, **kwargs)
    post.instance_id = 1
    db.session.commit()
    return post


class TestAPrivateCommunityInTheSiteFeed:
    """No RSS feed lists a private community, whoever's token it carries: a token is a secret that people paste into
    third-party readers.
    """

    @pytest.fixture
    def seeded(self, env):
        author = make_user(env.baseline.instance_local, 'feedauthor', local=True)
        public = make_community('townsquare')
        public.instance_id = 1
        private = a_private_community()
        db.session.commit()
        a_post_in(public, author, 'anyone-may-read-this')
        a_post_in(private, author, 'members-only-secret')
        db.session.commit()
        env.public = public
        env.private = private
        env.author = author
        return env

    def test_an_anonymous_reader_is_not_shown_the_private_community(self, seeded):
        response = seeded.client.get('/index/feed/local')

        assert response.status_code == 200
        assert 'anyone-may-read-this' in response.text
        assert 'members-only-secret' not in response.text

    def test_lang_keeps_the_posts_in_that_language(self, seeded):
        """`?lang=` filters the feed's posts by language code; a post with no language counts as English."""
        assert 'anyone-may-read-this' in seeded.client.get('/index/feed/local?lang=en').text
        assert 'anyone-may-read-this' not in seeded.client.get('/index/feed/local?lang=fr').text

    def test_a_token_holder_who_is_not_a_member_is_not_shown_it_either(self, seeded):
        response = seeded.client.get(f'/index/feed/local?token={seeded.token}')

        assert response.status_code == 200
        assert 'anyone-may-read-this' in response.text
        assert 'members-only-secret' not in response.text

    def test_a_member_with_a_token_is_not_shown_it_either(self, seeded):
        """`index_rss` reads as the token's account, so the query sees a member. `public_only=True` is what keeps the
        post out.
        """
        make_community_member(seeded.reader, seeded.private)
        db.session.commit()

        response = seeded.client.get(f'/index/feed/local?token={seeded.token}')

        assert response.status_code == 200
        assert 'anyone-may-read-this' in response.text
        assert 'members-only-secret' not in response.text

    def test_a_banned_member_is_not_shown_it(self, seeded):
        membership = make_community_member(seeded.reader, seeded.private)
        membership.is_banned = True
        db.session.commit()

        response = seeded.client.get(f'/index/feed/local?token={seeded.token}')

        assert response.status_code == 200
        assert 'members-only-secret' not in response.text

    def test_the_popular_feed_withholds_it_from_both(self, seeded):
        """The popular feed picks its communities with a query of its own."""
        seeded.private.show_popular = True
        seeded.public.show_popular = True
        db.session.commit()
        make_community_member(seeded.reader, seeded.private)
        db.session.commit()

        anonymous = seeded.client.get('/index/feed/popular')
        member = seeded.client.get(f'/index/feed/popular?token={seeded.token}')

        assert 'members-only-secret' not in anonymous.text
        assert 'members-only-secret' not in member.text


class TestTheTuplePadding:
    """A member of private communities still gets a well-formed feed, without the private posts. One membership and two
    are both tried, because one id in a SQL list is easy to get wrong.
    """

    def test_a_member_of_exactly_one_private_community_gets_a_feed(self, env):
        author = make_user(env.baseline.instance_local, 'padauthor', local=True)
        public = make_community('openhouse')
        public.instance_id = 1
        private = a_private_community('onlyone')
        db.session.commit()
        a_post_in(public, author, 'ordinary-post')
        a_post_in(private, author, 'padded-correctly')
        make_community_member(env.reader, private)
        db.session.commit()

        response = env.client.get(f'/index/feed/local?token={env.token}')

        assert response.status_code == 200
        assert 'ordinary-post' in response.text
        assert 'padded-correctly' not in response.text

    def test_a_member_of_two_private_communities_also_gets_a_feed(self, env):
        author = make_user(env.baseline.instance_local, 'padauthor', local=True)
        public = make_community('openhouse')
        public.instance_id = 1
        first = a_private_community('firstcircle')
        second = a_private_community('secondcircle')
        db.session.commit()
        a_post_in(public, author, 'ordinary-post')
        a_post_in(first, author, 'first-secret')
        a_post_in(second, author, 'second-secret')
        make_community_member(env.reader, first)
        make_community_member(env.reader, second)
        db.session.commit()

        response = env.client.get(f'/index/feed/local?token={env.token}')

        assert response.status_code == 200
        assert 'ordinary-post' in response.text
        assert 'first-secret' not in response.text and 'second-secret' not in response.text


class TestTheFeedsOwnDescription:

    def test_the_site_logo_becomes_the_feed_logo(self, env):
        # Site.logo is varchar(40), so it holds a path rather than a URL
        env.site.logo = '/static/images/sitelogo.png'
        db.session.commit()

        response = env.client.get('/index/feed')

        assert '/static/images/sitelogo.png' in response.text
        assert 'apple-touch-icon' not in response.text

    def test_the_site_description_becomes_the_subtitle(self, env):
        env.site.description = 'A place for testing things'
        db.session.commit()

        response = env.client.get('/index/feed')

        assert 'A place for testing things' in response.text

    def test_a_long_description_is_shortened(self, env):
        # Site.description is varchar(256): this fits, and is longer than the 150 characters the feed keeps
        env.site.description = 'x' * 200
        db.session.commit()

        response = env.client.get('/index/feed')

        assert 'x' * 200 not in response.text
        assert 'x' * 140 in response.text


class TestWhatAnEntryCarries:

    @pytest.fixture
    def seeded(self, env):
        author = make_user(env.baseline.instance_local, 'entryauthor', local=True)
        community = make_community('entryland')
        community.instance_id = 1
        db.session.commit()
        env.author = author
        env.community = community
        return env

    def test_a_post_with_a_slug_is_linked_by_its_slug(self, seeded):
        """The feed gives the post's canonical address, not `/post/<id>`."""
        post = a_post_in(seeded.community, seeded.author, 'has-a-slug')
        post.slug = '/post/has-a-slug'
        db.session.commit()

        response = seeded.client.get('/index/feed')

        assert 'https://test.piefed.local/post/has-a-slug' in response.text

    def test_a_post_linking_to_media_carries_an_enclosure(self, seeded):
        """A podcast client downloads what the entry carries as media."""
        post = a_post_in(seeded.community, seeded.author, 'has-audio')
        post.url = 'https://media.example/episode.mp3'
        db.session.commit()

        response = seeded.client.get('/index/feed')

        assert 'episode.mp3' in response.text
        assert 'media:content' in response.text   # the feed carries the file as media:content, not as an <enclosure>

    def test_a_post_linking_to_a_web_page_carries_no_enclosure(self, seeded):
        """The feed carries any linked address as media:content. An <enclosure> would tell podcast clients to download
        the HTML.
        """
        post = a_post_in(seeded.community, seeded.author, 'has-article')
        post.url = 'https://news.example/story.html'
        db.session.commit()

        response = seeded.client.get('/index/feed')

        assert 'has-article' in response.text
        assert 'enclosure' not in response.text

    def test_a_url_with_no_recognisable_type_carries_no_enclosure(self, seeded):
        post = a_post_in(seeded.community, seeded.author, 'has-bare-url')
        post.url = 'https://example.com/some/path'
        db.session.commit()

        response = seeded.client.get('/index/feed')

        assert 'has-bare-url' in response.text
        assert 'enclosure' not in response.text


class TestEachFeedTypeAnswersWithItsOwnCommunities:
    """Each feed type is told by a post that only it lists. The feed's title would not show a mix-up: it names the type
    that was asked for.
    """

    @pytest.fixture
    def seeded(self, env):
        author = make_user(env.baseline.instance_local, 'typeauthor', local=True)
        local = make_community('homebrew')
        local.instance_id = 1
        local.show_popular = False
        remote = make_community('faraway', host='remote.example')
        remote.instance_id = env.baseline.instance_remote.id
        remote.show_popular = True
        db.session.commit()
        a_post_in(local, author, 'local-only-post')
        remote_post = a_post_in(remote, author, 'remote-only-post')
        remote_post.instance_id = env.baseline.instance_remote.id
        db.session.commit()
        env.author = author
        return env

    def test_an_anonymous_popular_feed_is_not_the_local_feed(self, seeded):
        response = seeded.client.get('/index/feed/popular')

        assert response.status_code == 200
        assert 'remote-only-post' in response.text
        assert 'local-only-post' not in response.text

    def test_an_anonymous_all_feed_includes_remote_communities(self, seeded):
        response = seeded.client.get('/index/feed/all')

        assert 'local-only-post' in response.text
        assert 'remote-only-post' in response.text

    def test_the_local_feed_is_still_local(self, seeded):
        response = seeded.client.get('/index/feed/local')

        assert 'local-only-post' in response.text
        assert 'remote-only-post' not in response.text

    def test_a_token_holder_gets_the_same_three(self, seeded):
        local = seeded.client.get(f'/index/feed/local?token={seeded.token}')
        popular = seeded.client.get(f'/index/feed/popular?token={seeded.token}')
        every = seeded.client.get(f'/index/feed/all?token={seeded.token}')

        assert 'remote-only-post' not in local.text
        assert 'local-only-post' not in popular.text
        assert 'remote-only-post' in every.text

    def test_subscribed_without_a_token_falls_back_to_local(self, seeded):
        """Without a token there are no subscriptions to read."""
        response = seeded.client.get('/index/feed/subscribed')

        assert 'local-only-post' in response.text
        assert 'remote-only-post' not in response.text

    def test_an_unknown_feed_type_is_a_404_for_either_viewer(self, seeded):
        """It must not be answered as the feed of everything."""
        anonymous = seeded.client.get('/index/feed/FOO')
        with_token = seeded.client.get(f'/index/feed/FOO?token={seeded.token}')

        assert anonymous.status_code == with_token.status_code == 404
