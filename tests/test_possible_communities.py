"""possible_communities(): the community picker of the new-post form. It lists communities as (id, display name) under
optional headings. A community that fits several headings appears once, under the first.

This file covers 'Moderating', 'Joined communities' and 'Others'. A signed-out viewer has no memberships and so can
only get 'Others'.
"""
import pytest

from flask_login import login_user

from app import db
from app.models import CommunityFavorite
from app.utils import possible_communities
from tests.factories import (make_community, make_community_member, make_instance, make_instance_ban,
                             make_user)


def make_other_community(name, instance=None, banned=False, ap_id=None, ap_domain=None, private=False):
    """A community that only the 'Others' query can return: nobody is made a member of it."""
    community = make_community(name)
    if instance is not None:
        community.instance_id = instance.id
    community.banned = banned
    community.private = private
    if ap_id is not None:
        community.ap_id = ap_id
        community.ap_domain = ap_domain
    db.session.commit()
    return community


def as_user(app, viewer):
    """possible_communities() for a signed-in viewer."""
    with app.test_request_context('/'):
        login_user(viewer)
        return possible_communities()


def anon(app):
    """possible_communities() for a signed-out viewer."""
    with app.test_request_context('/'):
        return possible_communities()


def ids_in(group):
    return [entry[0] for entry in group]


def names_in(group):
    return [entry[1] for entry in group]


class TestGrouping:
    """Each community lands under the heading its membership predicts, and an empty heading is left out."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_moderated_community_appears_under_moderating(self, app, db_session):
        make_instance('modgroup.example')
        viewer = make_user(None, 'modgroupviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        community = make_community('modgroupcomm')
        make_community_member(viewer, community, is_moderator=True)

        result = as_user(app, viewer)

        assert community.id in ids_in(result['Moderating'])

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_joined_but_not_moderated_community_appears_under_joined_communities(self, app, db_session):
        make_instance('joingroup.example')
        viewer = make_user(None, 'joingroupviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        community = make_community('joingroupcomm')
        make_community_member(viewer, community, is_moderator=False)

        result = as_user(app, viewer)

        assert community.id in ids_in(result['Joined communities'])
        assert 'Moderating' not in result

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unrelated_community_appears_under_others(self, app, db_session):
        make_instance('othergroup.example')
        viewer = make_user(None, 'othergroupviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        community = make_other_community('othergroupcomm')

        result = as_user(app, viewer)

        assert community.id in ids_in(result['Others'])
        assert 'Moderating' not in result
        assert 'Joined communities' not in result

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_empty_group_is_omitted_entirely(self, app, db_session):
        make_instance('emptygroup.example')
        viewer = make_user(None, 'emptygroupviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        make_other_community('emptygroupcomm')

        result = as_user(app, viewer)

        assert 'Moderating' not in result
        assert 'Joined communities' not in result
        assert 'Others' in result

    def test_no_eligible_communities_at_all_returns_an_empty_dict(self, app, db_session):
        result = anon(app)

        assert result == {}


class TestFavorites:
    """The communities a reader marked as favorites come first, under a heading of their own."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_favorite_appears_under_favorites_and_nowhere_else(self, app, db_session):
        """It is also joined, which would list it again further down."""
        make_instance('favorites.example')
        viewer = make_user(None, 'favoritesviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        second, first = make_community('favoritezebra'), make_community('favoriteapple')
        second.title, first.title = 'Zebra', 'Apple'
        joined = make_community('justjoined')
        for community in (second, first, joined):
            make_community_member(viewer, community)
        db.session.add_all([CommunityFavorite(user_id=viewer.id, community_id=community.id)
                            for community in (second, first)])
        db.session.commit()

        result = as_user(app, viewer)

        assert next(iter(result)) == 'Favorites'
        assert ids_in(result['Favorites']) == [first.id, second.id]
        assert ids_in(result['Joined communities']) == [joined.id]
        assert not {first.id, second.id} & set(ids_in(result.get('Others', [])))


class TestDedup:
    """The 'Others' query does not leave out a public community the user belongs to, so it also returns those already
    listed above it. A community cannot be both under 'Moderating' and 'Joined communities': one membership row decides
    which.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_moderated_community_also_qualifies_for_others_but_appears_only_once(self, app, db_session):
        make_instance('deduplicate.example')
        viewer = make_user(None, 'dedupmodviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        # This community satisfies every 'Others' condition too
        community = make_community('dedupmodcomm')
        make_community_member(viewer, community, is_moderator=True)

        result = as_user(app, viewer)

        assert ids_in(result['Moderating']) == [community.id]
        assert 'Others' not in result

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_joined_community_also_qualifies_for_others_but_appears_only_once(self, app, db_session):
        make_instance('deduplicatejoin.example')
        viewer = make_user(None, 'dedupjoinviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        community = make_community('dedupjoincomm')
        make_community_member(viewer, community, is_moderator=False)

        result = as_user(app, viewer)

        assert ids_in(result['Joined communities']) == [community.id]
        assert 'Others' not in result


class TestOthersExclusions:
    """What 'Others' leaves out. Each test has a control community, so an empty query cannot pass."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_banned_community_is_excluded_from_others(self, app, db_session):
        make_instance('bannedexcl.example')
        viewer = make_user(None, 'bannedexclviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        banned = make_other_community('bannedexclcomm', banned=True)
        control = make_other_community('bannedexclcontrol')

        result = as_user(app, viewer)

        assert banned.id not in ids_in(result['Others'])
        assert control.id in ids_in(result['Others'])

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_community_on_a_gone_forever_instance_is_excluded_from_others(self, app, db_session):
        make_instance('goneforeverexcl.example')
        viewer = make_user(None, 'goneforeverexclviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        dead_instance = make_instance('goneforeverdead.example')
        dead_instance.gone_forever = True
        db.session.commit()
        gone = make_other_community(
            'goneforeverexclcomm', instance=dead_instance, ap_id='https://goneforeverdead.example/c/goneforeverexclcomm',
            ap_domain='goneforeverdead.example')
        control = make_other_community('goneforeverexclcontrol')

        result = as_user(app, viewer)

        assert gone.id not in ids_in(result['Others'])
        assert control.id in ids_in(result['Others'])

    @pytest.mark.usefixtures('nsfw_shown')
    def test_the_local_microblogs_community_is_excluded_from_others(self, app, db_session):
        make_instance('localmicro.example')
        viewer = make_user(None, 'localmicroviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        microblogs = make_other_community('microblogs')
        control = make_other_community('localmicrocontrol')

        result = as_user(app, viewer)

        assert microblogs.id not in ids_in(result['Others'])
        assert control.id in ids_in(result['Others'])

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_remote_microblogs_community_is_also_excluded_from_others(self, app, db_session):
        """The exclusion is by name, wherever the community lives."""
        make_instance('remotemicro.example')
        viewer = make_user(None, 'remotemicroviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        peer = make_instance('remotemicropeer.example')
        remote_microblogs = make_other_community(
            'microblogs', instance=peer, ap_id='https://remotemicropeer.example/c/microblogs',
            ap_domain='remotemicropeer.example')
        control = make_other_community('remotemicrocontrol')

        result = as_user(app, viewer)

        assert remote_microblogs.id not in ids_in(result['Others'])
        assert control.id in ids_in(result['Others'])


class TestPrivateCommunitiesInOthers:
    """A private community is invite-only, so only its members may be offered it. The picker must not reveal its name
    to others; can_create_post is the authorisation check (tests/test_utils_can_post.py).
    """

    def test_a_private_community_is_hidden_from_a_non_member(self, app, db_session):
        make_instance('privhidden.example')
        viewer = make_user(None, 'privhiddenviewer', local=True)
        db.session.commit()
        private = make_other_community('privhiddencomm', private=True)
        control = make_other_community('privhiddencontrol')

        result = as_user(app, viewer)

        every_id = [c_id for group in result.values() for c_id in ids_in(group)]
        assert private.id not in every_id
        assert control.id in ids_in(result['Others'])

    def test_a_member_still_sees_their_private_community(self, app, db_session):
        """The 'Joined communities' heading claims it, so this does not reach the 'Others' filter; the next test does.
        """
        make_instance('privmember.example')
        viewer = make_user(None, 'privmemberviewer', local=True)
        db.session.commit()
        private = make_other_community('privmembercomm', private=True)
        make_community_member(viewer, private)

        result = as_user(app, viewer)

        every_id = [c_id for group in result.values() for c_id in ids_in(group)]
        assert private.id in every_id
        assert private.id in ids_in(result['Joined communities'])

    def test_a_member_who_has_blocked_the_communitys_instance_still_sees_it(self, app, db_session):
        """joined_communities leaves out communities on an instance the viewer has an InstanceBan for, and
        community_membership_private does not. So this member reaches the 'Others' query, which must still offer the
        community.
        """
        make_instance('privblocked.example')
        viewer = make_user(None, 'privblockedviewer', local=True)
        db.session.commit()
        peer = make_instance('privblockedpeer.example')
        private = make_other_community(
            'privblockedcomm', instance=peer, ap_id='https://privblockedpeer.example/c/privblockedcomm',
            ap_domain='privblockedpeer.example', private=True)
        make_community_member(viewer, private)
        make_instance_ban(viewer, peer)

        result = as_user(app, viewer)

        assert 'Joined communities' not in result
        assert private.id in ids_in(result['Others'])

    def test_a_non_private_community_is_unaffected(self, app, db_session):
        make_instance('privcontrol.example')
        viewer = make_user(None, 'privcontrolviewer', local=True)
        db.session.commit()
        ordinary = make_other_community('privcontrolcomm')

        result = as_user(app, viewer)

        assert ordinary.id in ids_in(result['Others'])


class TestDisplayNameBranch:
    """The 'Others' query selects columns rather than Community objects, so it builds the display name itself."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_local_communitys_display_name_is_its_title(self, app, db_session):
        make_instance('localdisplay.example')
        viewer = make_user(None, 'localdisplayviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        community = make_other_community('localdisplaycomm')

        result = as_user(app, viewer)

        entry = next(e for e in result['Others'] if e[0] == community.id)
        assert entry[1] == 'localdisplaycomm'

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_remote_communitys_display_name_is_title_at_ap_domain(self, app, db_session):
        make_instance('remotedisplay.example')
        viewer = make_user(None, 'remotedisplayviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        viewer.show_instance_details = True   # without them the label is the title alone (test_plain_names)
        db.session.commit()
        peer = make_instance('remotedisplaypeer.example')
        community = make_other_community(
            'remotedisplaycomm', instance=peer, ap_id='https://remotedisplaypeer.example/c/remotedisplaycomm',
            ap_domain='remotedisplaypeer.example')

        result = as_user(app, viewer)

        entry = next(e for e in result['Others'] if e[0] == community.id)
        assert entry[1] == 'remotedisplaycomm@remotedisplaypeer.example'


class TestOrdering:
    """The titles are created in reverse order, so insertion order cannot pass for title order."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_others_group_is_ordered_by_title_not_insertion_order(self, app, db_session):
        make_instance('orderexcl.example')
        viewer = make_user(None, 'orderexclviewer', local=True)
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        make_other_community('zzzorderlast')
        make_other_community('aaaorderfirst')

        result = as_user(app, viewer)

        assert names_in(result['Others']) == ['aaaorderfirst', 'zzzorderlast']
