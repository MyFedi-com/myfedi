"""`can_upvote` and `can_downvote` in app/utils.py.

Most refusals have a test in which only that condition differs. `make_community` belongs to the instance and the user
with id 1, so every test makes those first.
"""
import pytest
from flask import g

from app.constants import (DOWNVOTE_ACCEPT_ALL, DOWNVOTE_ACCEPT_INSTANCE,
                           DOWNVOTE_ACCEPT_MEMBERS, DOWNVOTE_ACCEPT_NONE,
                           DOWNVOTE_ACCEPT_TRUSTED)
from app.models import Site, utcnow
from app.utils import can_downvote, can_upvote
from tests.factories import (ban_user_from_community, make_community, make_community_member,
                             make_instance, make_site, make_user)


class TestCanUpvote:
    """can_upvote."""

    def test_an_ordinary_user_may_upvote(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'voter', local=True)
        community = make_community('voteland')
        assert can_upvote(user, community) is True

    def test_a_none_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'owner', local=True)  # occupies id 1, make_community()'s owner FK
        assert can_upvote(None, make_community('voteland2')) is False

    def test_a_none_community_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        assert can_upvote(make_user(None, 'voter2', local=True), None) is False

    def test_a_banned_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'bannedvoter', local=True)
        user.banned = True
        community = make_community('voteland3')
        assert can_upvote(user, community) is False

    def test_a_bot_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'botvoter', local=True)
        user.bot = True
        community = make_community('voteland4')
        assert can_upvote(user, community) is False

    def test_a_user_banned_from_the_community_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'commbanned', local=True)
        community = make_community('voteland5')
        ban_user_from_community(user, community)
        assert can_upvote(user, community) is False

    def test_the_precomputed_ban_list_is_honoured(self, app, db_session):
        """Callers with many rows pass a list they fetched once, to avoid a query for each."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'listbanned', local=True)
        community = make_community('voteland6')
        assert can_upvote(user, community, communities_banned_from_list=[community.id]) is False

    def test_an_empty_precomputed_list_permits(self, app, db_session):
        """The list replaces the query: this user is banned in the database, but the list does not say so."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'listok', local=True)
        community = make_community('voteland7')
        ban_user_from_community(user, community)
        assert can_upvote(user, community, communities_banned_from_list=[]) is True


@pytest.mark.parametrize('may_vote', [can_upvote, can_downvote])
class TestRefusalsOfBoth:
    """Refusals that `can_upvote` and `can_downvote` each check. The vote is allowed first, so only the change refuses
    it."""

    @pytest.fixture
    def pair(self, app, db_session):
        """A person and a community they may vote in."""
        make_site()
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'bothvoter', local=True)
        return user, make_community('bothvotes')

    @pytest.mark.parametrize('flag', ['bot_override', 'ban_votes'])
    def test_a_flagged_user_is_refused(self, may_vote, pair, flag):
        user, community = pair
        assert may_vote(user, community) is True
        setattr(user, flag, True)
        assert may_vote(user, community) is False

    def test_a_community_that_is_gone_is_refused(self, may_vote, pair):
        user, community = pair
        assert may_vote(user, community) is True
        community.ap_deleted_at = utcnow()
        assert may_vote(user, community) is False


class TestCanDownvoteBasics:
    """The refusals `can_downvote` shares with `can_upvote`. It has its own copy of the check, so they are tested
    again.
    """

    def test_an_ordinary_user_may_downvote(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'downvoter', local=True)
        community = make_community('downland')
        assert can_downvote(user, community) is True

    def test_a_none_user_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'downowner', local=True)  # occupies id 1, make_community()'s owner FK
        assert can_downvote(None, make_community('downland1b')) is False

    def test_a_none_community_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        assert can_downvote(make_user(None, 'downvoter1c', local=True), None) is False

    def test_a_banned_user_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dbanned', local=True)
        user.banned = True
        assert can_downvote(user, make_community('downland2')) is False

    def test_a_bot_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dbot', local=True)
        user.bot = True
        assert can_downvote(user, make_community('downland3')) is False


class TestCanDownvoteSiteSetting:
    """can_downvote where the site has downvotes off."""

    def test_downvotes_disabled_site_wide_refuses_everyone(self, app, db_session, site):
        original = site.enable_downvotes
        site.enable_downvotes = False
        try:
            make_instance('test.piefed.local', software='piefed')
            user = make_user(None, 'sitedown', local=True)
            assert can_downvote(user, make_community('downland4')) is False
        finally:
            site.enable_downvotes = original


class TestCanDownvoteReputation:
    """can_downvote for a user of low attitude or reputation."""

    def test_a_negative_attitude_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'sour', local=True)
        user.attitude = -0.5
        assert can_downvote(user, make_community('downland5')) is False

    def test_a_none_attitude_does_not_refuse(self, app, db_session, site):
        """A new account has no attitude yet, and must not be refused for it."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'fresh', local=True)
        user.attitude = None
        assert can_downvote(user, make_community('downland6')) is True

    def test_low_reputation_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'lowrep', local=True)
        user.reputation = -11
        assert can_downvote(user, make_community('downland7')) is False

    def test_reputation_at_the_boundary_is_permitted(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'boundary', local=True)
        user.reputation = -10
        assert can_downvote(user, make_community('downland8')) is True


class TestCanDownvoteAcceptMode:
    """can_downvote for each mode of the community's downvote setting."""

    def test_accept_none_refuses(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dm1', local=True)
        community = make_community('dmnone')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_NONE
        assert can_downvote(user, community) is False

    def test_accept_members_refuses_a_non_member(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dm2', local=True)
        community = make_community('dmmembers')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_MEMBERS
        assert can_downvote(user, community) is False

    def test_accept_members_permits_a_member(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dm3', local=True)
        community = make_community('dmmembers2')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_MEMBERS
        make_community_member(user, community)
        assert can_downvote(user, community) is True

    def test_accept_instance_refuses_a_different_instance(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1: community's instance
        remote = make_instance('other.example')  # id 2; make_community() uses instance 1, made above
        user = make_user(remote, 'dm4')
        community = make_community('dminstance')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_INSTANCE
        assert can_downvote(user, community) is False

    def test_accept_instance_permits_the_same_instance(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1, shared by both
        user = make_user(None, 'dm4b', local=True)
        community = make_community('dminstance2')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_INSTANCE
        assert can_downvote(user, community) is True

    def test_accept_all_permits(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dm5', local=True)
        community = make_community('dmall')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_ALL
        assert can_downvote(user, community) is True

    def test_accept_trusted_permits_the_same_instance(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1, shared by both
        user = make_user(None, 'dm6', local=True)
        community = make_community('dmtrusted1')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_TRUSTED
        assert can_downvote(user, community) is True

    def test_accept_trusted_permits_a_trusted_remote_instance(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1: community's instance
        remote = make_instance('trusted.example')  # id 2
        remote.trusted = True
        user = make_user(remote, 'dm7')
        community = make_community('dmtrusted2')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_TRUSTED
        assert can_downvote(user, community) is True

    def test_accept_trusted_refuses_an_untrusted_remote_instance(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1: community's instance
        remote = make_instance('untrusted.example')  # id 2, trusted defaults False
        user = make_user(remote, 'dm8')
        community = make_community('dmtrusted3')
        community.downvote_accept_mode = DOWNVOTE_ACCEPT_TRUSTED
        assert can_downvote(user, community) is False

    def test_an_unrecognized_accept_mode_falls_through_permitted(self, app, db_session, site):
        """A mode this version does not know refuses nobody."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'dm9', local=True)
        community = make_community('dmunknown')
        community.downvote_accept_mode = 999
        assert can_downvote(user, community) is True


class TestCanDownvoteLocalOnly:
    """can_downvote in a local-only community."""

    def test_local_only_refuses_a_remote_user(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1: community's instance
        remote = make_instance('remote.example')  # id 2
        user = make_user(remote, 'downremote')
        community = make_community('downlocalonly')
        community.local_only = True
        assert can_downvote(user, community) is False

    def test_local_only_permits_a_local_user(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'downlocal', local=True)
        community = make_community('downlocalonly2')
        community.local_only = True
        assert can_downvote(user, community) is True


class TestCanDownvoteBan:
    """The community ban, checked through a query or through the caller's list, as in `TestCanUpvote`."""

    def test_a_user_banned_from_the_community_is_refused(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'downbanned', local=True)
        community = make_community('downbanland')
        ban_user_from_community(user, community)
        assert can_downvote(user, community) is False

    def test_the_precomputed_ban_list_is_honoured(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'downlistbanned', local=True)
        community = make_community('downbanland2')
        assert can_downvote(user, community, communities_banned_from_list=[community.id]) is False

    def test_an_empty_precomputed_list_permits(self, app, db_session, site):
        """The list replaces the query: this user is banned in the database, but the list does not say so."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'downlistok', local=True)
        community = make_community('downbanland3')
        ban_user_from_community(user, community)
        assert can_downvote(user, community, communities_banned_from_list=[]) is True


class TestCanDownvoteSiteLookup:
    """The request's domain sets `g.site`. Outside a normal request it is missing, and the row in the database is used.
    """

    def test_missing_g_site_falls_back_to_the_database_row(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'fallbacksite', local=True)
        community = make_community('downfallback')
        with app.test_request_context('/'):
            assert not hasattr(g, 'site')
            assert can_downvote(user, community) is True

    def test_a_set_g_site_is_used_instead_of_the_database_row(self, app, db_session, site):
        """`g.site` differs from the row: downvotes are off in it and on in the row."""
        make_instance('test.piefed.local', software='piefed')
        user = make_user(None, 'gsiteused', local=True)
        community = make_community('downgsite')
        with app.test_request_context('/'):
            g.site = Site(name='not the db row', enable_downvotes=False)
            assert can_downvote(user, community) is False
