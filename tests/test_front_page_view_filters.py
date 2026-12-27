"""Which posts each of the home page's view filters selects, for signed-out readers, members and strangers.

`local` and `popular` are SQL fragments that carry their own private-community gate. `all` passes the sentinel `[-1]` to
`get_deduped_post_ids`, which gates private communities for every viewer. Both gates are tested, so a private community
is in most tests here.

`make_community` leaves `show_all` and `show_popular` on. A test that expects a community to be absent from a tab for
another reason must check that the flag is not what keeps it out.

`render_template` is patched, and the assertions read the titles of the posts it was given: the whole page also has
titles in its sidebar.
"""
import pytest
from unittest.mock import patch

from flask import g

from app import db
from app.models import Community, CommunityMember, Site, utcnow
from tests.factories import (make_community, make_community_member, make_post,
                             make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'


def make_instance_local():
    """The local instance, made if it is not there yet."""
    from tests.factories import make_instance
    existing = db.session.get(Instance_(), 1)
    return existing if existing is not None else make_instance(HOST,
                                                              software='piefed')


def Instance_():
    from app.models import Instance
    return Instance


def _peer_instance():
    """The remote instance, made if it is not there yet."""
    from tests.factories import make_instance
    from app.models import Instance
    existing = Instance.query.filter_by(domain='peer.test').first()
    return existing if existing is not None else make_instance('peer.test')


def _titles(env, view_filter, user=None, **args):
    """The titles of the posts the front page was given for this filter, sorted. Make one call per test: flask_login
    answers a second request in the same test as the first one's user.
    """
    captured = {}

    def fake_render(template, **kwargs):
        captured.update(kwargs)
        return 'rendered'

    client = env.app.test_client()
    if user is not None:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True

    # Both are path segments. As query arguments they would be ignored, and the default filter used.
    with patch('app.main.routes.render_template', side_effect=fake_render):
        response = client.get(f'/home/new/{view_filter}', query_string=args)

    assert response.status_code == 200, response.status_code
    return sorted(post.title for post in captured['posts'])


ALL_LOCAL = ['post in local_hidden', 'post in local_open', 'post in local_quiet']


class TestTheLocalFilter:
    """The posts of this site's own communities."""
    def test_an_anonymous_reader_sees_local_public_communities(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'local')

        assert titles == ALL_LOCAL

    def test_a_remote_communitys_post_is_absent(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'local')

        assert 'post in remote_open' not in titles

    def test_a_private_community_is_absent_for_a_stranger(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'local', user=front_page_view_filters_env.stranger)

        assert 'post in local_private' not in titles

    def test_a_private_community_is_present_for_its_member(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'local', user=front_page_view_filters_env.reader)

        assert 'post in local_private' in titles
        assert titles == sorted(ALL_LOCAL + ['post in local_private'])

class TestThePopularFilter:
    """The communities with `show_popular`, local and remote."""
    def test_a_community_with_show_popular_off_is_absent(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'popular')

        assert 'post in local_quiet' not in titles
        assert 'post in local_open' in titles

    def test_an_anonymous_reader_gets_no_private_community(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'popular')

        assert 'post in local_private' not in titles

    def test_a_member_gets_their_private_community_when_it_is_popular(self, front_page_view_filters_env):
        """The fixture has `show_popular` off for it, so it is turned on here, or that would be what keeps the community
        out.
        """
        front_page_view_filters_env.communities['local_private'].show_popular = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'popular', user=front_page_view_filters_env.reader)

        assert 'post in local_private' in titles

    def test_a_member_still_does_not_get_a_community_that_is_not_popular(self, front_page_view_filters_env):
        """Signed-in readers have a query of their own, so the flag is checked for them too."""
        titles = _titles(front_page_view_filters_env, 'popular', user=front_page_view_filters_env.reader)

        assert 'post in local_quiet' not in titles
        assert 'post in local_open' in titles

    def test_a_stranger_does_not_get_it_even_when_it_is_popular(self, front_page_view_filters_env):
        front_page_view_filters_env.communities['local_private'].show_popular = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'popular', user=front_page_view_filters_env.stranger)

        assert 'post in local_private' not in titles

    def test_the_anonymous_arm_hides_low_quality_communities_outright(self, front_page_view_filters_env):
        """A signed-out reader has no preference to ask, so low-quality communities are always left out."""
        front_page_view_filters_env.communities['local_open'].low_quality = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'popular')

        assert 'post in local_open' not in titles

    def test_an_authenticated_reader_who_wants_them_sees_them(self, front_page_view_filters_env):
        front_page_view_filters_env.communities['local_open'].low_quality = True
        front_page_view_filters_env.reader.hide_low_quality = False
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'popular', user=front_page_view_filters_env.reader)

        assert 'post in local_open' in titles

    def test_an_authenticated_reader_who_hides_them_does_not(self, front_page_view_filters_env):
        front_page_view_filters_env.communities['local_open'].low_quality = True
        front_page_view_filters_env.reader.hide_low_quality = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'popular', user=front_page_view_filters_env.reader)

        assert 'post in local_open' not in titles


class TestTheAllFilter:
    """The communities with `show_all`, local and remote."""
    def test_a_community_with_show_all_off_is_absent(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'all')

        assert 'post in local_hidden' not in titles
        assert 'post in local_open' in titles

    def test_a_remote_communitys_post_is_present(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'all')

        assert 'post in remote_open' in titles

    def test_a_private_community_is_absent_for_a_stranger(self, front_page_view_filters_env):
        """`show_all` is turned on, so only the private gate in `get_deduped_post_ids` can keep it out."""
        front_page_view_filters_env.communities['local_private'].show_all = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'all', user=front_page_view_filters_env.stranger)

        assert 'post in local_private' not in titles

    def test_a_private_community_is_absent_for_an_anonymous_reader_too(self, front_page_view_filters_env):
        front_page_view_filters_env.communities['local_private'].show_all = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'all')

        assert 'post in local_private' not in titles

    def test_a_member_gets_their_private_community(self, front_page_view_filters_env):
        front_page_view_filters_env.communities['local_private'].show_all = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'all', user=front_page_view_filters_env.reader)

        assert 'post in local_private' in titles


class TestTheSubscribedFilter:
    """The communities the reader joined."""
    def test_it_holds_only_the_communities_they_joined(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'subscribed', user=front_page_view_filters_env.reader)

        assert titles == ['post in local_open', 'post in local_private']

    def test_a_reader_who_joined_nothing_gets_nothing(self, front_page_view_filters_env):
        """An empty list of communities must not mean every community."""
        titles = _titles(front_page_view_filters_env, 'subscribed', user=front_page_view_filters_env.stranger)

        assert titles == []

    def test_a_banned_membership_does_not_count(self, front_page_view_filters_env):
        membership = CommunityMember.query.filter_by(
            user_id=front_page_view_filters_env.reader.id,
            community_id=front_page_view_filters_env.communities['local_open'].id).one()
        membership.is_banned = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'subscribed', user=front_page_view_filters_env.reader)

        assert 'post in local_open' not in titles

    def test_an_anonymous_reader_asking_for_it_is_given_all(self, front_page_view_filters_env):
        """`subscribed` as a signed-out reader's default filter becomes `popular`, but named in the URL it gives `all`.
        This pins the difference, which is harmless, as both are public listings. `local_quiet` tells the two apart: it
        is in All and not in Popular.
        """
        titles = _titles(front_page_view_filters_env, 'subscribed')

        assert 'post in local_quiet' in titles
        assert 'post in remote_open' in titles
        assert 'post in local_hidden' not in titles


class TestTheModeratingFilter:
    """The communities the reader moderates."""
    def test_it_holds_the_communities_they_moderate(self, front_page_view_filters_env):
        membership = CommunityMember.query.filter_by(
            user_id=front_page_view_filters_env.reader.id,
            community_id=front_page_view_filters_env.communities['local_open'].id).one()
        membership.is_moderator = True
        db.session.commit()

        titles = _titles(front_page_view_filters_env, 'moderating', user=front_page_view_filters_env.reader)

        assert titles == ['post in local_open']

    def test_a_reader_who_moderates_nothing_gets_nothing(self, front_page_view_filters_env):
        titles = _titles(front_page_view_filters_env, 'moderating', user=front_page_view_filters_env.reader)

        assert titles == []

    def test_an_anonymous_reader_is_given_all_instead(self, front_page_view_filters_env):
        """The remote community's post is what shows it, as in the All tab."""
        titles = _titles(front_page_view_filters_env, 'moderating')

        assert 'post in remote_open' in titles


def test_the_private_gate_in_each_fragment_is_belt_and_braces(app, front_page_view_filters_env):
    """`get_deduped_post_ids` gates private communities whatever the filter. So the gates that `local` and `popular`
    carry themselves are a second layer, and no test can see one of them missing.
    """
    front_page_view_filters_env.communities['local_private'].show_all = True
    db.session.commit()

    through_the_unconditional_gate_only = _titles(front_page_view_filters_env, 'all', user=front_page_view_filters_env.stranger)

    assert 'post in local_private' not in through_the_unconditional_gate_only
