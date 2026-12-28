"""The filters of get_deduped_post_ids that keep blocked and banned content out of a viewer's feed.

Each filter has a pair of tests: the post is absent when the filter catches it, and present when not. The first alone
would also pass for a filter that dropped everything. No post here has cross_posts, so dedupe_post_ids never removes one
and an absence is always the filter's.

Every viewer turns hide_nsfw and hide_nsfl off. Both default to on, and would quietly drop a post marked NSFW or NSFL.
"""
import pytest

from app import db
from tests.factories import (ban_user_from_community, feed_ids, make_community, make_community_block,
                             make_domain, make_domain_block, make_flair_block, make_instance,
                             make_instance_block, make_post, make_post_flair, make_user,
                             make_user_block)


class TestFilteredOutCommunities:
    """The viewer's `community_keyword_filter`, matched against community names and titles. In the second test the
    keyword matches nothing.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_filtered_communitys_post_is_absent(self, app, db_session, redis_double):
        make_instance('fltout.example')
        viewer = make_user(None, 'fltoutviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'fltoutauthor', local=True)
        community = make_community('fltoutmatch')
        post = make_post(community, author, 'https://fltout.example/posts/1')
        viewer.community_keyword_filter = 'fltoutmatch'
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unfiltered_communitys_post_is_present(self, app, db_session, redis_double):
        make_instance('fltoutpresent.example')
        viewer = make_user(None, 'fltoutpviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'fltoutpauthor', local=True)
        community = make_community('fltoutpresent')
        post = make_post(community, author, 'https://fltoutpresent.example/posts/1')
        viewer.community_keyword_filter = 'somethingelsequitedifferent'
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedOrBannedInstancesCommunitySide:
    """A blocked instance that hosts the community. The author is local, so only the community's side of the filter can
    act.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_communitys_instance_post_is_absent(self, app, db_session, redis_double):
        make_instance('csblkhome.example')  # id 1: the viewer's and the author's
        remote = make_instance('csblkremote.example')  # the community's
        viewer = make_user(None, 'csblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'csblkauthor', local=True)
        community = make_community('csblkcomm')
        community.instance_id = remote.id
        db.session.commit()
        post = make_post(community, author, 'https://csblkhome.example/posts/1')
        make_instance_block(viewer, remote)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_communitys_instance_post_is_present(self, app, db_session, redis_double):
        make_instance('csokhome.example')
        remote = make_instance('csokremote.example')
        viewer = make_user(None, 'csokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'csokauthor', local=True)
        community = make_community('csokcomm')
        community.instance_id = remote.id
        db.session.commit()
        post = make_post(community, author, 'https://csokhome.example/posts/1')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedOrBannedInstancesPostSide:
    """A blocked instance that hosts the post's author. The community is local, so only the post's side of the filter
    can act.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_authors_instance_post_is_absent(self, app, db_session, redis_double):
        make_instance('psblkhome.example')  # id 1: the viewer's and the community's
        remote = make_instance('psblkremote.example')  # the author's
        viewer = make_user(None, 'psblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(remote, 'psblkauthor', local=False)
        community = make_community('psblkcomm')
        post = make_post(community, author, 'https://psblkremote.example/posts/1')
        make_instance_block(viewer, remote)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_authors_instance_post_is_present(self, app, db_session, redis_double):
        make_instance('psokhome.example')
        remote = make_instance('psokremote.example')
        viewer = make_user(None, 'psokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(remote, 'psokauthor', local=False)
        community = make_community('psokcomm')
        post = make_post(community, author, 'https://psokremote.example/posts/1')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedDomains:
    """The domains a viewer blocked, against the domain the post links to."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_domains_post_is_absent(self, app, db_session, redis_double):
        make_instance('domblk.example')
        viewer = make_user(None, 'domblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'domblkauthor', local=True)
        community = make_community('domblkcomm')
        domain = make_domain('blocked-domain.example')
        post = make_post(community, author, 'https://domblk.example/posts/1')
        post.domain_id = domain.id
        db.session.commit()
        make_domain_block(viewer, domain)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_domains_post_is_present(self, app, db_session, redis_double):
        make_instance('domokhome.example')
        viewer = make_user(None, 'domokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'domokauthor', local=True)
        community = make_community('domokcomm')
        domain = make_domain('unblocked-domain.example')
        post = make_post(community, author, 'https://domokhome.example/posts/1')
        post.domain_id = domain.id
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedCommunities:
    """The communities a viewer blocked."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_communitys_post_is_absent(self, app, db_session, redis_double):
        make_instance('commblk.example')
        viewer = make_user(None, 'commblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'commblkauthor', local=True)
        community = make_community('commblkcomm')
        post = make_post(community, author, 'https://commblk.example/posts/1')
        make_community_block(viewer, community)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_communitys_post_is_present(self, app, db_session, redis_double):
        make_instance('commokhome.example')
        viewer = make_user(None, 'commokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'commokauthor', local=True)
        community = make_community('commokcomm')
        post = make_post(community, author, 'https://commokhome.example/posts/1')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedUsers:
    """The accounts a viewer blocked."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_authors_post_is_absent(self, app, db_session, redis_double):
        make_instance('userblk.example')
        viewer = make_user(None, 'userblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'userblkauthor', local=True)
        community = make_community('userblkcomm')
        post = make_post(community, author, 'https://userblk.example/posts/1')
        make_user_block(viewer, author)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_authors_post_is_present(self, app, db_session, redis_double):
        make_instance('userokhome.example')
        viewer = make_user(None, 'userokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'userokauthor', local=True)
        community = make_community('userokcomm')
        post = make_post(community, author, 'https://userokhome.example/posts/1')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestCommunitiesBannedFrom:
    """The communities a viewer is banned from."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_banned_from_communitys_post_is_absent(self, app, db_session, redis_double):
        make_instance('banblk.example')
        viewer = make_user(None, 'banblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'banblkauthor', local=True)
        community = make_community('banblkcomm')
        post = make_post(community, author, 'https://banblk.example/posts/1')
        ban_user_from_community(viewer, community)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unbanned_communitys_post_is_present(self, app, db_session, redis_double):
        make_instance('banokhome.example')
        viewer = make_user(None, 'banokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'banokauthor', local=True)
        community = make_community('banokcomm')
        post = make_post(community, author, 'https://banokhome.example/posts/1')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestBlockedFlair:
    """The post flairs a viewer blocked, which apply in the feed of named communities and not in the "All" feed
    (`community_ids=[-1]`).
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_flairs_post_is_absent(self, app, db_session, redis_double):
        make_instance('flairblk.example')
        viewer = make_user(None, 'flairblkviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'flairblkauthor', local=True)
        community = make_community('flairblkcomm')
        post = make_post(community, author, 'https://flairblk.example/posts/1')
        flair = make_post_flair(post, name='spoiler')
        make_flair_block(viewer, flair)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unblocked_flairs_post_is_present(self, app, db_session, redis_double):
        make_instance('flairokhome.example')
        viewer = make_user(None, 'flairokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'flairokauthor', local=True)
        community = make_community('flairokcomm')
        post = make_post(community, author, 'https://flairokhome.example/posts/1')
        make_post_flair(post, name='spoiler')

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_blocked_flairs_post_is_present_when_querying_all_communities(
            self, app, db_session, redis_double):
        """Flair blocks belong to a community, so the "All" feed does not read them. This pins that."""
        make_instance('flairallhome.example')
        viewer = make_user(None, 'flairallviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'flairallauthor', local=True)
        community = make_community('flairallcomm')
        community.show_all = True
        db.session.commit()
        post = make_post(community, author, 'https://flairallhome.example/posts/1')
        flair = make_post_flair(post, name='spoiler')
        make_flair_block(viewer, flair)

        ids = feed_ids(app, viewer, [-1])

        assert post.id in ids
