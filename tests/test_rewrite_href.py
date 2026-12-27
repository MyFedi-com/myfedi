"""`rewrite_href` rewrites a remote ActivityPub href into a local path when a matching row exists here, and returns it
unchanged otherwise.

It has four rules, chosen by the URL's shape: post, comment, community, and a fallthrough for any other shape. One class
per rule, each with a match that rewrites and a lookup that misses, so the rewrite depends on the row and not on the
shape alone. A local community's URL is returned unchanged even though its row exists.
"""
from app import db
from app.utils import rewrite_href
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user


def _base(name_suffix):
    """An instance, an owner and a community. The owner must be user 1, which make_community names as its owner."""
    instance = make_instance('remote.example.com', software='piefed')
    owner = make_user(instance, f'owner{name_suffix}', local=True)
    community = make_community(f'community{name_suffix}')
    return instance, owner, community


class TestPostRule:
    """A `/post/`-shaped URL becomes the post's slug, or `/post/<id>` when it has none."""

    def test_matching_url_with_a_slug_rewrites_to_the_slug(self, app, db_session):
        instance, owner, community = _base('a')
        url = 'https://remote.example.com/post/123'
        post = make_post(community, owner, ap_id=url)
        post.slug = 'a-post-about-things'
        db.session.commit()

        assert rewrite_href(url) == 'a-post-about-things'

    def test_matching_url_with_no_slug_rewrites_to_the_post_path(self, app, db_session):
        instance, owner, community = _base('b')
        url = 'https://remote.example.com/post/456'
        post = make_post(community, owner, ap_id=url)
        assert post.slug is None

        assert rewrite_href(url) == f'/post/{post.id}'

    def test_matching_url_shape_but_lookup_misses_returns_the_original_url(self, app, db_session):
        instance, owner, community = _base('c')
        url = 'https://remote.example.com/post/does-not-exist'

        assert rewrite_href(url) == url


class TestCommentRule:
    """A `/comment/` URL becomes `/comment/<id>`."""

    def test_matching_url_with_a_reply_rewrites_to_the_comment_path(self, app, db_session):
        instance, owner, community = _base('d')
        url = 'https://remote.example.com/comment/789'
        post = make_post(community, owner, ap_id='https://remote.example.com/post/789-parent')
        reply = make_post_reply(post, owner)
        reply.ap_id = url
        db.session.commit()

        assert rewrite_href(url) == f'/comment/{reply.id}'

    def test_matching_url_shape_but_lookup_misses_returns_the_original_url(self, app, db_session):
        instance, owner, community = _base('e')
        url = 'https://remote.example.com/comment/does-not-exist'

        assert rewrite_href(url) == url


class TestCommunityRule:
    """A `/c/` URL becomes the community's local link, unless the community is ours: its own href is left alone."""

    def test_matching_url_for_a_remote_community_rewrites_to_the_community_link(self, app, db_session):
        instance, owner, community = _base('f')
        # the factory's community is local; an ap_id and another host's ap_profile_id make it remote
        community.ap_id = 'community-f'
        community.ap_profile_id = 'https://otherinstance.example.org/c/community-f'
        db.session.commit()
        assert community.is_local() is False

        url = community.ap_profile_id
        assert rewrite_href(url) == f'/c/{community.link()}'

    def test_matching_url_shape_but_lookup_misses_returns_the_original_url(self, app, db_session):
        instance, owner, community = _base('g')
        url = 'https://remote.example.com/c/no-such-community'

        assert rewrite_href(url) == url

    def test_matching_url_for_a_local_community_returns_the_original_url(self, app, db_session):
        instance, owner, community = _base('h')
        assert community.is_local() is True
        url = community.ap_profile_id

        assert rewrite_href(url) == url


class TestFallthroughElseRule:
    """A URL of no known shape, such as a Mastodon status, is looked up as a post and then as a reply."""

    FALLTHROUGH_URL = 'https://remote.example.com/users/alice/statuses/321'

    def test_matching_url_with_a_reply_rewrites_to_the_comment_path(self, app, db_session):
        instance, owner, community = _base('i')
        post = make_post(community, owner, ap_id='https://remote.example.com/post/321-parent')
        reply = make_post_reply(post, owner)
        reply.ap_id = self.FALLTHROUGH_URL
        db.session.commit()

        assert rewrite_href(self.FALLTHROUGH_URL) == f'/comment/{reply.id}'

    def test_matching_url_shape_but_neither_lookup_matches_returns_the_original_url(self, app, db_session):
        instance, owner, community = _base('j')

        assert rewrite_href(self.FALLTHROUGH_URL) == self.FALLTHROUGH_URL

    def test_a_post_match_in_the_fallthrough_rewrites_to_the_local_post(self, app, db_session):
        instance, owner, community = _base('k')
        post = make_post(community, owner, ap_id=self.FALLTHROUGH_URL)

        assert rewrite_href(self.FALLTHROUGH_URL) == (post.slug or f'/post/{post.id}')
