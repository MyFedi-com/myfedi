"""`get_instance_stickies`: which of the posts pinned for the whole site a reader sees, and in what order.

Every rule that hides a post has a test in which only that rule applies, and one in which the post is shown. Rules for
signed-out and signed-in readers are separate code, so both are tested. Signed-in viewers hide NSFW and NSFL by default,
so the tests turn both off unless they are about them. What `hidden_here` hides (local-only posts, and ones a moderator
hid from the whole site) is not covered here, nor are deleted or unpublished posts.
"""
import pytest

from flask_login import login_user

from app import db
from app.utils import get_instance_stickies
from tests.factories import (hide_post, make_community, make_instance, make_post,
                             make_user, mark_post_read)


def make_sticky(community, user, ap_id, **kwargs):
    """A post pinned for the whole site."""
    post = make_post(community, user, ap_id, **kwargs)
    post.instance_sticky = True
    db.session.commit()
    return post


def anon_stickies(app, community_ids, sort='new'):
    """What a signed-out reader sees."""
    with app.test_request_context('/'):
        return get_instance_stickies(community_ids, sort)


def auth_stickies(app, viewer, community_ids, sort='new'):
    with app.test_request_context('/'):
        login_user(viewer)
        return get_instance_stickies(community_ids, sort)


def ids_of(posts):
    return [p.id for p in posts]


class TestAllCommunitiesFlag:
    """[-1] as the list of communities means all of them."""

    def test_a_sticky_from_any_community_is_present_to_anonymous_with_the_all_communities_marker(
            self, app, db_session):
        make_instance('allcommanon.example')
        author = make_user(None, 'allcommanonauthor', local=True)
        elsewhere = make_community('allcommanonelsewhere')
        post = make_sticky(elsewhere, author, 'https://allcommanon.example/posts/1')

        posts = anon_stickies(app, [-1])

        assert post.id in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_sticky_from_any_community_is_present_to_an_authenticated_viewer_with_the_all_communities_marker(
            self, app, db_session):
        make_instance('allcommauth.example')
        viewer = make_user(None, 'allcommauthviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'allcommauthauthor', local=True)
        elsewhere = make_community('allcommauthelsewhere')
        post = make_sticky(elsewhere, author, 'https://allcommauth.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [-1])

        assert post.id in ids_of(posts)


class TestAnonymousNsfwFilter:
    """Signed-out readers see no NSFW posts unless CONTENT_WARNING is set, which it is not in the test configuration."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_sticky_is_absent_to_anonymous_viewers(self, app, db_session):
        make_instance('anonnsfw.example')
        author = make_user(None, 'anonnsfwauthor', local=True)
        community = make_community('anonnsfwcomm')
        post = make_sticky(community, author, 'https://anonnsfw.example/posts/1')
        post.nsfw = True
        db.session.commit()

        posts = anon_stickies(app, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfw_sticky_is_present_to_anonymous_viewers(self, app, db_session):
        make_instance('anonnsfwok.example')
        author = make_user(None, 'anonnsfwokauthor', local=True)
        community = make_community('anonnsfwokcomm')
        post = make_sticky(community, author, 'https://anonnsfwok.example/posts/1')

        posts = anon_stickies(app, [community.id])

        assert post.id in ids_of(posts)


class TestAnonymousNsflFilter:
    """The same for NSFL posts, with a post that is not NSFW."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfl_sticky_is_absent_to_anonymous_viewers(self, app, db_session):
        make_instance('anonnsfl.example')
        author = make_user(None, 'anonnsflauthor', local=True)
        community = make_community('anonnsflcomm')
        post = make_sticky(community, author, 'https://anonnsfl.example/posts/1')
        post.nsfl = True
        db.session.commit()

        posts = anon_stickies(app, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfl_sticky_is_present_to_anonymous_viewers(self, app, db_session):
        make_instance('anonnsflok.example')
        author = make_user(None, 'anonnsflokauthor', local=True)
        community = make_community('anonnsflokcomm')
        post = make_sticky(community, author, 'https://anonnsflok.example/posts/1')

        posts = anon_stickies(app, [community.id])

        assert post.id in ids_of(posts)


class TestAnonymousContentWarningConfigured:
    """With CONTENT_WARNING set, signed-out readers do see these posts."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_sticky_is_present_to_anonymous_viewers_when_content_warning_is_configured(
            self, app, db_session):
        make_instance('anoncwon.example')
        author = make_user(None, 'anoncwonauthor', local=True)
        community = make_community('anoncwoncomm')
        post = make_sticky(community, author, 'https://anoncwon.example/posts/1')
        post.nsfw = True
        db.session.commit()

        original = app.config['CONTENT_WARNING']
        app.config['CONTENT_WARNING'] = 1
        try:
            posts = anon_stickies(app, [community.id])
        finally:
            app.config['CONTENT_WARNING'] = original

        assert post.id in ids_of(posts)


class TestAnonymousCommunityNotInView:
    def test_a_sticky_from_an_unviewed_community_is_absent_to_anonymous_viewers(
            self, app, db_session):
        make_instance('anoncomm.example')
        author = make_user(None, 'anoncommauthor', local=True)
        viewed = make_community('anoncommviewed')
        elsewhere = make_community('anoncommelsewhere')
        post = make_sticky(elsewhere, author, 'https://anoncomm.example/posts/1')

        posts = anon_stickies(app, [viewed.id])

        assert post.id not in ids_of(posts)

    def test_a_sticky_from_a_viewed_community_is_present_to_anonymous_viewers(
            self, app, db_session):
        make_instance('anoncommok.example')
        author = make_user(None, 'anoncommokauthor', local=True)
        viewed = make_community('anoncommokviewed')
        post = make_sticky(viewed, author, 'https://anoncommok.example/posts/1')

        posts = anon_stickies(app, [viewed.id])

        assert post.id in ids_of(posts)


class TestAuthenticatedCommunityNotInView:
    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_sticky_from_an_unviewed_community_is_absent_to_an_authenticated_viewer(
            self, app, db_session):
        make_instance('authcomm.example')
        viewer = make_user(None, 'authcommviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'authcommauthor', local=True)
        viewed = make_community('authcommviewed')
        elsewhere = make_community('authcommelsewhere')
        post = make_sticky(elsewhere, author, 'https://authcomm.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [viewed.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_sticky_from_a_viewed_community_is_present_to_an_authenticated_viewer(
            self, app, db_session):
        make_instance('authcommok.example')
        viewer = make_user(None, 'authcommokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'authcommokauthor', local=True)
        viewed = make_community('authcommokviewed')
        post = make_sticky(viewed, author, 'https://authcommok.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [viewed.id])

        assert post.id in ids_of(posts)


class TestAuthenticatedHideNsfl:
    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfl_sticky_is_absent_when_the_viewer_hides_nsfl(self, app, db_session):
        make_instance('authnsfl.example')
        viewer = make_user(None, 'authnsflviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 1
        author = make_user(None, 'authnsflauthor', local=True)
        community = make_community('authnsflcomm')
        post = make_sticky(community, author, 'https://authnsfl.example/posts/1')
        post.nsfl = True
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfl_sticky_is_present_when_the_viewer_hides_nsfl(self, app, db_session):
        make_instance('authnsflok.example')
        viewer = make_user(None, 'authnsflokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 1
        author = make_user(None, 'authnsflokauthor', local=True)
        community = make_community('authnsflokcomm')
        post = make_sticky(community, author, 'https://authnsflok.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id in ids_of(posts)


class TestAuthenticatedHideNsfw:
    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_sticky_is_absent_when_the_viewer_hides_nsfw(self, app, db_session):
        make_instance('authnsfw.example')
        viewer = make_user(None, 'authnsfwviewer', local=True)
        viewer.hide_nsfw = 1
        viewer.hide_nsfl = 0
        author = make_user(None, 'authnsfwauthor', local=True)
        community = make_community('authnsfwcomm')
        post = make_sticky(community, author, 'https://authnsfw.example/posts/1')
        post.nsfw = True
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfw_sticky_is_present_when_the_viewer_hides_nsfw(self, app, db_session):
        make_instance('authnsfwok.example')
        viewer = make_user(None, 'authnsfwokviewer', local=True)
        viewer.hide_nsfw = 1
        viewer.hide_nsfl = 0
        author = make_user(None, 'authnsfwokauthor', local=True)
        community = make_community('authnsfwokcomm')
        post = make_sticky(community, author, 'https://authnsfwok.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id in ids_of(posts)


class TestAuthenticatedHideReadPosts:
    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_read_sticky_is_absent_when_the_viewer_hides_read_posts(self, app, db_session):
        make_instance('authread.example')
        viewer = make_user(None, 'authreadviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        viewer.hide_read_posts = True
        author = make_user(None, 'authreadauthor', local=True)
        community = make_community('authreadcomm')
        post = make_sticky(community, author, 'https://authread.example/posts/1')
        db.session.commit()
        mark_post_read(viewer, post)

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unread_sticky_is_present_when_the_viewer_hides_read_posts(self, app, db_session):
        make_instance('authreadok.example')
        viewer = make_user(None, 'authreadokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        viewer.hide_read_posts = True
        author = make_user(None, 'authreadokauthor', local=True)
        community = make_community('authreadokcomm')
        post = make_sticky(community, author, 'https://authreadok.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id in ids_of(posts)


class TestAuthenticatedHiddenPost:
    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_hidden_sticky_is_absent_when_the_viewer_has_hidden_it(self, app, db_session):
        make_instance('authhidden.example')
        viewer = make_user(None, 'authhiddenviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'authhiddenauthor', local=True)
        community = make_community('authhiddencomm')
        post = make_sticky(community, author, 'https://authhidden.example/posts/1')
        db.session.commit()
        hide_post(viewer, post)

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id not in ids_of(posts)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_hidden_sticky_is_present_when_the_viewer_has_hidden_nothing(
            self, app, db_session):
        make_instance('authhiddenok.example')
        viewer = make_user(None, 'authhiddenokviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        author = make_user(None, 'authhiddenokauthor', local=True)
        community = make_community('authhiddenokcomm')
        post = make_sticky(community, author, 'https://authhiddenok.example/posts/1')
        db.session.commit()

        posts = auth_stickies(app, viewer, [community.id])

        assert post.id in ids_of(posts)


class TestInstanceStickyPostsSortBranches:
    """The orders other than 'new', which every other test here uses."""

    def test_empty_string_sort_also_orders_by_ranking_then_posted_at(self, app, db_session):
        """An empty sort means 'hot'. The rankings follow neither the order in which the posts were created nor its
        reverse, because an unsorted query may return either.
        """
        make_instance('sortemptyhot.example')
        author = make_user(None, 'sortemptyhotauthor', local=True)
        community = make_community('sortemptyhotcomm')
        first = make_sticky(community, author, 'https://sortemptyhot.example/posts/1')
        second = make_sticky(community, author, 'https://sortemptyhot.example/posts/2')
        third = make_sticky(community, author, 'https://sortemptyhot.example/posts/3')
        fourth = make_sticky(community, author, 'https://sortemptyhot.example/posts/4')
        first.ranking = 3.0
        second.ranking = 1.0
        third.ranking = 4.0
        fourth.ranking = 2.0
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='')

        assert ids_of(posts) == [third.id, first.id, fourth.id, second.id]

    def test_hot_sort_orders_by_ranking_then_posted_at(self, app, db_session):
        make_instance('sorthot.example')
        author = make_user(None, 'sorthotauthor', local=True)
        community = make_community('sorthotcomm')
        low = make_sticky(community, author, 'https://sorthot.example/posts/low')
        high = make_sticky(community, author, 'https://sorthot.example/posts/high')
        low.ranking = 1.0
        high.ranking = 2.0
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='hot')

        assert ids_of(posts) == [high.id, low.id]

    def test_scaled_sort_orders_by_ranking_scaled(self, app, db_session):
        make_instance('sortscaled.example')
        author = make_user(None, 'sortscaledauthor', local=True)
        community = make_community('sortscaledcomm')
        low = make_sticky(community, author, 'https://sortscaled.example/posts/low')
        high = make_sticky(community, author, 'https://sortscaled.example/posts/high')
        low.ranking_scaled = 1.0
        high.ranking_scaled = 2.0
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='scaled')

        assert ids_of(posts) == [high.id, low.id]

    def test_top_sort_orders_by_net_votes(self, app, db_session):
        make_instance('sorttop.example')
        author = make_user(None, 'sorttopauthor', local=True)
        community = make_community('sorttopcomm')
        low = make_sticky(community, author, 'https://sorttop.example/posts/low')
        high = make_sticky(community, author, 'https://sorttop.example/posts/high')
        low.up_votes, low.down_votes = 1, 0
        high.up_votes, high.down_votes = 10, 0
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='top')

        assert ids_of(posts) == [high.id, low.id]

    def test_old_sort_orders_by_posted_at_ascending(self, app, db_session):
        make_instance('sortold.example')
        author = make_user(None, 'sortoldauthor', local=True)
        community = make_community('sortoldcomm')
        earlier = make_sticky(community, author, 'https://sortold.example/posts/earlier')
        later = make_sticky(community, author, 'https://sortold.example/posts/later')
        earlier.posted_at = earlier.posted_at.replace(year=earlier.posted_at.year - 1)
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='old')

        assert ids_of(posts) == [earlier.id, later.id]

    def test_active_sort_orders_by_last_active(self, app, db_session):
        make_instance('sortactive.example')
        author = make_user(None, 'sortactiveauthor', local=True)
        community = make_community('sortactivecomm')
        stale = make_sticky(community, author, 'https://sortactive.example/posts/stale')
        fresh = make_sticky(community, author, 'https://sortactive.example/posts/fresh')
        stale.last_active = stale.last_active.replace(year=stale.last_active.year - 1)
        db.session.commit()

        posts = anon_stickies(app, [community.id], sort='active')

        assert ids_of(posts) == [fresh.id, stale.id]

    def test_an_unrecognized_sort_still_returns_every_matching_sticky(self, app, db_session):
        """The order is unspecified, so only the posts are compared."""
        make_instance('sortbogus.example')
        author = make_user(None, 'sortbogusauthor', local=True)
        community = make_community('sortboguscomm')
        one = make_sticky(community, author, 'https://sortbogus.example/posts/1')
        two = make_sticky(community, author, 'https://sortbogus.example/posts/2')

        posts = anon_stickies(app, [community.id], sort='not-a-real-sort')

        assert {one.id, two.id} == set(ids_of(posts))
